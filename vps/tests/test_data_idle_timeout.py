"""RLY-006/007/015, T04/T15/T18: independent DATA body idle budget."""
import asyncio
import hashlib

import httpx
import pytest

from r2relay_vps.app import (
    DEFAULT_DATA_IDLE_TIMEOUT_SECONDS,
    DataBodyIdleTimeout,
    _body_with_idle_timeout,
    create_app,
)
from r2relay_vps.cache import CacheStore


BODY = b"example upload data"
MD5 = hashlib.md5(BODY).hexdigest()
AUTH = {"Authorization": "Bearer test-token"}
DATA_HEADERS = {**AUTH, "X-Content-MD5-Hex": MD5}


def setup_app(tmp_path, monkeypatch, *, idle=1, ttl=900):
    monkeypatch.setenv("R2_RELAY_DATA_IDLE_TIMEOUT_SECONDS", str(idle))
    monkeypatch.setenv("R2_RELAY_EXECUTION_TTL", str(ttl))
    monkeypatch.setenv("R2_RELAY_MIN_FREE_BYTES", "0")
    calls = []

    async def r2(request):
        calls.append(await request.aread())
        return httpx.Response(200, headers={"ETag": '"mock-etag"'})

    store = CacheStore(tmp_path / "cache")
    app = create_app(store=store, token="test-token",
                     r2_transport=httpx.MockTransport(r2),
                     download_root=tmp_path / "downloads",
                     download_override_path=tmp_path / "missing.toml")
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                               base_url="http://test")
    return app, store, client, calls


async def prepare(client, schema=2):
    response = await client.post("/v1/parts/prepare", headers=AUTH, json={
        "schema_version": schema, "request_id": "idle-test", "md5": MD5,
        "size": len(BODY),
        "r2_request": {"method": "PUT",
                       "url": "https://test.r2.cloudflarestorage.com/b/k?uploadId=u&partNumber=1",
                       "headers": []},
    })
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "MISS"
    return result["execution_id"], "/v1/parts/data/" + result["transfer_id"]


async def query(client, eid):
    response = await client.get("/v1/executions/" + eid, headers=AUTH)
    assert response.status_code == 200
    return response.json()


@pytest.mark.parametrize("prefix", [b"", BODY[:4], BODY])
async def test_idle_408_cleanup_and_same_execution_retry(tmp_path, monkeypatch, caplog, prefix):
    app, store, client, calls = setup_app(tmp_path, monkeypatch)
    async with client:
        eid, path = await prepare(client)
        entered = asyncio.Event()
        blocked = asyncio.Event()

        async def stalled():
            if prefix:
                yield prefix
            entered.set()
            await blocked.wait()

        task = asyncio.create_task(client.put(path, headers=DATA_HEADERS, content=stalled()))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert (await query(client, eid))["upload_phase"] == "RECEIVING"
            competing = await client.put(path, headers=DATA_HEADERS, content=BODY)
            assert competing.status_code == 409
            response = await asyncio.wait_for(task, 5)
            assert response.status_code == 408
            assert response.json()["detail"] == "DATA body idle timeout"
            record = await query(client, eid)
            assert record["status"] == "QUEUED"
            assert record["upload_phase"] == "AWAITING_DATA"
            assert record["attempts"] == 0
            assert not app.state.relay.receiving
            assert not app.state.relay.tasks
            assert not calls
            assert store.get(MD5) is None
            assert not list(store.root.rglob("*.tmp"))
            assert "upload_data_idle_timeout" in caplog.text
            assert f"received_bytes={len(prefix)}" in caplog.text
            assert eid in caplog.text

            response = await client.put(path, headers=DATA_HEADERS, content=BODY)
            assert response.status_code == 200
            assert response.json()["execution_id"] == eid
            # Replaying a staged DATA does not create another worker.
            response = await client.put(path, headers=DATA_HEADERS, content=BODY)
            assert response.status_code == 200
            for _ in range(200):
                record = await query(client, eid)
                if record["status"] == "SUCCEEDED":
                    break
                await asyncio.sleep(0.01)
            assert record["status"] == "SUCCEEDED"
            assert record["attempts"] == 1
            assert calls == [BODY]
            assert store.get(MD5).path.read_bytes() == BODY
            assert not list(store.root.rglob("*.tmp"))
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if app.state.relay.tasks:
                await asyncio.gather(*list(app.state.relay.tasks))


async def test_outer_execution_ttl_remains_terminal(tmp_path, monkeypatch):
    app, store, client, calls = setup_app(tmp_path, monkeypatch, idle=5, ttl=1)
    async with client:
        eid, path = await prepare(client)

        async def stalled():
            yield BODY[:4]
            await asyncio.Event().wait()

        response = await asyncio.wait_for(client.put(path, headers=DATA_HEADERS,
                                                      content=stalled()), 5)
        assert response.status_code == 408
        record = await query(client, eid)
        assert record["status"] == record["upload_phase"] == "FAILED"
        assert record["relay_error"]["type"] == "TransferExpired"
        assert not app.state.relay.receiving
        assert not calls
        assert not list(store.root.rglob("*.tmp"))


async def test_legacy_idle_failure_consumes_transfer(tmp_path, monkeypatch):
    app, store, client, calls = setup_app(tmp_path, monkeypatch)
    async with client:
        eid, path = await prepare(client, schema=1)

        async def stalled():
            yield BODY[:4]
            await asyncio.Event().wait()

        response = await asyncio.wait_for(client.put(path, headers=DATA_HEADERS,
                                                      content=stalled()), 5)
        assert response.status_code == 408
        assert (await query(client, eid))["status"] == "FAILED"
        assert (await client.put(path, headers=DATA_HEADERS, content=BODY)).status_code == 404
        assert not calls
        assert not list(store.root.rglob("*.tmp"))


async def test_progress_resets_timer_but_consumer_time_is_not_idle():
    async def source():
        for chunk in (b"a", b"b", b"c"):
            await asyncio.sleep(0.04)
            yield chunk

    result = []
    async for chunk in _body_with_idle_timeout(source(), 0.2):
        result.append(chunk)
        await asyncio.sleep(0.22)  # Simulated slow disk write, outside read timer.
    assert result == [b"a", b"b", b"c"]


async def test_empty_chunks_do_not_reset_timer():
    async def source():
        while True:
            await asyncio.sleep(0.02)
            yield b""

    with pytest.raises(DataBodyIdleTimeout):
        await asyncio.wait_for(anext(_body_with_idle_timeout(source(), 0.15)), 2)


def test_default_and_invalid_config(tmp_path, monkeypatch):
    monkeypatch.delenv("R2_RELAY_DATA_IDLE_TIMEOUT_SECONDS", raising=False)
    store = CacheStore(tmp_path / "cache")
    app = create_app(store=store, token="test-token", download_root=tmp_path / "downloads",
                     download_override_path=tmp_path / "missing.toml")
    assert app.state.relay.data_idle_timeout_seconds == DEFAULT_DATA_IDLE_TIMEOUT_SECONDS == 5
    monkeypatch.setenv("R2_RELAY_DATA_IDLE_TIMEOUT_SECONDS", "0")
    with pytest.raises(ValueError, match="positive integer"):
        create_app(store=store, token="test-token", download_root=tmp_path / "downloads",
                   download_override_path=tmp_path / "missing.toml")
