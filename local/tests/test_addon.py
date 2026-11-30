from pathlib import Path
from types import SimpleNamespace

import pytest
from mitmproxy import http

from r2relay_local.addon import R2RelayAddon
from r2relay_local.config import Settings
from r2relay_local.relay import RelayUnavailable, UpstreamResult

URL = "https://abc.r2.cloudflarestorage.com/b/k?uploadId=x&partNumber=1"

# Upload-only tests must not inherit the workstation's optional Local GET
# backend. Instantiating LocalRangeDownloader acquires an exclusive process
# lock, which these upload fixtures do not own or clean up.
def upload_only_settings():
    return Settings(
        max_part_bytes=128 * 1024 * 1024,
        global_budget_bytes=1024 * 1024 * 1024,
        source=Path("test-upload-only.toml"),
        download_enabled=False,
    )



class StubRelay:
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.calls = []

    async def upload(self, url, headers, body):
        self.calls.append((url, headers, body))
        if self.error is not None:
            raise self.error
        return self.result


def flow(url=URL, body=b"hello", method="PUT", length=None):
    headers = http.Headers()
    if length is not None:
        headers["content-length"] = str(length)
    sample = SimpleNamespace(
        request=SimpleNamespace(
            method=method, pretty_url=url, raw_content=body, headers=headers,
            stream=False,
        ),
        response=None, killed=False,
    )
    def kill():
        sample.killed = True
    sample.kill = kill
    return sample


@pytest.mark.asyncio
async def test_r2_502_kills_flow_no_direct_fallback():
    relay = StubRelay(UpstreamResult(
        502, [("ETag", '"test"'), ("Content-Length", "100")], b"R2 failed"
    ))
    addon = R2RelayAddon(relay, settings=upload_only_settings())
    f = flow(length=5)
    addon.requestheaders(f)
    await addon.request(f)
    assert len(relay.calls) == 1
    assert relay.calls[0][2] == b"hello"
    assert f.response is None
    assert f.killed


@pytest.mark.asyncio
async def test_vps_unavailable_leaves_original_flow_for_direct_r2():
    relay = StubRelay(error=RelayUnavailable("offline"))
    addon = R2RelayAddon(relay, settings=upload_only_settings())
    f = flow(length=5)
    addon.requestheaders(f)
    await addon.request(f)
    assert len(relay.calls) == 1
    assert f.response is None
    assert f.request.raw_content == b"hello"


@pytest.mark.asyncio
async def test_other_traffic_never_uses_relay():
    relay = StubRelay(UpstreamResult(200, [], b""))
    addon = R2RelayAddon(relay, settings=upload_only_settings())
    f = flow(url="https://example.com/", body=b"noop", length=4)
    await addon.request(f)
    assert relay.calls == []
    assert f.response is None


def test_large_or_unknown_upload_is_preemptively_streamed():
    addon = R2RelayAddon(
        StubRelay(),
        settings=Settings(
            max_part_bytes=10,
            global_budget_bytes=20,
            source=Path("test-config.toml"),
        ),
    )
    for length in (11, None):
        f = flow(body=b"hello", length=length)
        addon.requestheaders(f)
        assert f.request.stream is True
    f = flow(body=b"hello", length=5)
    addon.requestheaders(f)
    assert f.request.stream is False



def test_global_buffer_budget_is_reserved_and_released():
    addon = R2RelayAddon(
        StubRelay(),
        settings=Settings(
            max_part_bytes=10,
            global_budget_bytes=10,
            source=Path("test-config.toml"),
        ),
    )
    first = flow(body=b"12345678", length=8)
    addon.requestheaders(first)
    assert first.request.stream is False
    assert addon.reserved_bytes == 8

    over_budget = flow(body=b"123", length=3)
    addon.requestheaders(over_budget)
    assert over_budget.request.stream is True
    assert addon.reserved_bytes == 8

    addon.error(first)
    assert addon.reserved_bytes == 0

    after_release = flow(body=b"123", length=3)
    addon.requestheaders(after_release)
    assert after_release.request.stream is False
    assert addon.reserved_bytes == 3

@pytest.mark.asyncio
async def test_local_backend_selects_direct_downloader_without_token(tmp_path, monkeypatch):
    from r2relay_local.local_range import LocalRangeDownloader
    from r2relay_local import addon as addon_module

    class FakeLocal:
        def __init__(self, settings):
            self.settings = settings
            self.closed = False

        async def close(self):
            self.closed = True

    class FakeClient:
        def __init__(self, endpoint, token, *, execution_timeout):
            self.endpoint, self.token = endpoint, token
            self.execution_timeout = execution_timeout

        async def close(self):
            pass

    monkeypatch.setattr(addon_module, "load_settings", lambda: Settings(
        max_part_bytes=10, global_budget_bytes=20, source=tmp_path / "config",
        download_enabled=True, download_backend="local", download_max_temp_bytes=64*1024*1024,
    ))
    monkeypatch.setattr(addon_module, "LocalRangeDownloader", FakeLocal)
    monkeypatch.setattr(addon_module, "RelayClient", FakeClient)
    monkeypatch.delenv("R2_RELAY_TOKEN", raising=False)
    obj = addon_module.build_addon()
    try:
        assert isinstance(obj.downloads, FakeLocal)
        assert obj.upload_relay_enabled is False
        assert obj.relay is None
        f = flow(body=b"hello", length=5)
        obj.requestheaders(f)
        await obj.request(f)
        assert f.response is None
        assert obj.reserved_bytes == 0
    finally:
        await obj.done()


@pytest.mark.asyncio
@pytest.mark.parametrize("selected_backend", ["remote", "local"])
async def test_startup_logs_only_selected_backend_and_safe_configuration(
    tmp_path, caplog, selected_backend,
):
    import logging

    class FakeDownload:
        async def close(self):
            return None

    cfg = Settings(
        max_part_bytes=32 * 1024 * 1024,
        global_budget_bytes=512 * 1024 * 1024,
        source=tmp_path / "config.toml",
        download_enabled=True,
        download_backend=selected_backend,
        download_max_temp_bytes=512 * 1024 * 1024,
        download_temp_dir=tmp_path / "downloads",
        download_max_concurrency=6,
        download_global_max_concurrency=12,
        download_small_memory_bytes=64 * 1024 * 1024,
        download_local_chunk_bytes=4 * 1024 * 1024,
        download_local_min_bytes=8 * 1024 * 1024,
        download_local_max_connections_per_get=3,
        download_local_global_max_connections=48,
        download_predownload_enabled=True,
        download_predownload_dir=tmp_path / "predownload",
    )
    with caplog.at_level(logging.INFO, logger="r2relay.local"):
        addon = R2RelayAddon(
            None, settings=cfg, download_coordinator=FakeDownload(),
            upload_relay_enabled=False,
        )
    try:
        out = caplog.text
        assert "upload buffer config loaded" in out
        assert "poll_interval_ms=600 data_min_mbps=8 data_min_timeout_seconds=10" in out
        assert "download config loaded enabled=True" in out
        assert f"backend={selected_backend}" in out
        assert "max_temp_mib=512" in out
        assert "predownload_enabled=True" in out
        assert f"directory={cfg.download_predownload_dir}" in out
        if selected_backend == "remote":
            assert "download.remote config loaded max_concurrency=6" in out
            assert "global_max_concurrency=12 small_response_memory_mib=64" in out
            assert "download.local config loaded" not in out
        else:
            assert "download.local config loaded chunk_size_mib=4 min_size_mib=8" in out
            assert "max_connections_per_get=3 global_max_connections=48" in out
            assert "download.remote config loaded" not in out
        assert "R2_RELAY_TOKEN" not in out
        assert "X-Amz-Signature" not in out
    finally:
        await addon.done()


@pytest.mark.asyncio
async def test_build_addon_uses_configured_upload_budget(tmp_path, monkeypatch):
    from r2relay_local import addon as addon_module
    path = tmp_path / "config.toml"
    path.write_text("[upload]\ntotal_timeout_seconds = 121\npoll_interval_ms = 125\n"
                    "data_min_mbps = 16\ndata_min_timeout_seconds = 3\n")
    monkeypatch.setenv("R2_RELAY_CONFIG", str(path))
    monkeypatch.setenv("R2_RELAY_TOKEN", "test")
    monkeypatch.setenv("R2_RELAY_VPS_URL", "https://vps.example")
    obj = addon_module.build_addon()
    try:
        assert obj.relay.execution_timeout == 121
        assert obj.relay.poll_interval == 0.125
        assert obj.relay.data_min_mbps == 16
        assert obj.relay.data_min_timeout_seconds == 3
        assert obj.relay.client.timeout.read == 30
    finally:
        await obj.done()
