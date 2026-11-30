"""DATA timing diagnostics must not change upload or cache semantics."""
import asyncio
import hashlib
import logging

import httpx
import pytest

from r2relay_vps.app import create_app
from r2relay_vps.cache import CacheStore, UploadTiming


@pytest.mark.asyncio
async def test_cache_timing_observes_stream_and_existing_entry(tmp_path):
    body = b"hello"
    key = hashlib.md5(body).hexdigest()
    cache = CacheStore(tmp_path)

    async def stream():
        yield b"he"
        await asyncio.sleep(0.02)
        yield b"llo"

    timing = UploadTiming()
    with timing.activate():
        entry = await cache.put(key, stream(), len(body))
    assert entry.path.read_bytes() == body
    assert timing.bytes_received == len(body)
    assert timing.chunks == 2
    assert 0 <= timing.first_ms <= timing.last_ms <= timing.eof_ms
    assert timing.max_read_wait_ms >= 10
    assert timing.cache_mode == "new"
    assert all(timing.durations[k] >= 0 for k in
               ("read_wait", "setup", "write", "flush", "file_fsync", "dir_fsync"))

    hit = UploadTiming()
    with hit.activate():
        assert await cache.put(key, stream(), len(body)) == entry
    assert hit.cache_mode == "existing"
    assert hit.bytes_received == len(body)
    assert "write" not in hit.durations
    assert "file_fsync" not in hit.durations


@pytest.mark.asyncio
@pytest.mark.parametrize("valid", [True, False])
async def test_data_timing_log_is_correlated_and_safe(tmp_path, caplog, valid):
    caplog.set_level(logging.INFO, logger="r2relay.vps")
    body = b"private-body"
    key = hashlib.md5(body).hexdigest()
    app = create_app(CacheStore(tmp_path), token="private-token",
                     r2_transport=httpx.MockTransport(lambda request: httpx.Response(200)))
    headers = {"Authorization": "Bearer private-token"}
    payload = {
        "schema_version": 2, "request_id": "timing", "md5": key,
        "size": len(body),
        "r2_request": {"method": "PUT", "url":
            "https://acct.r2.cloudflarestorage.com/b/k?uploadId=private-upload&partNumber=1"},
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://vps") as client:
        p = (await client.post("/v1/parts/prepare", headers=headers, json=payload)).json()
        response = await client.put("/v1/parts/data/" + p["transfer_id"],
                                    headers={**headers, "X-Content-MD5-Hex": key},
                                    content=body if valid else body[:-1])
        assert response.status_code == (200 if valid else 400)
        if valid:
            for _ in range(100):
                state = (await client.get("/v1/executions/" + p["execution_id"],
                                          headers=headers)).json()
                if state["status"] == "SUCCEEDED":
                    break
                await asyncio.sleep(0.01)
            assert state["status"] == "SUCCEEDED"
            assert state["attempts"] == 1
    lines = [r.getMessage() for r in caplog.records
             if r.getMessage().startswith("upload_data_timing ")]
    assert len(lines) == 1
    fields = dict(x.split("=", 1) for x in lines[0].split()[1:])
    assert fields["execution_id"] == p["execution_id"]
    assert fields["outcome"] == ("staged" if valid else "not_staged")
    assert int(fields["received_bytes"]) == len(body) - (0 if valid else 1)
    assert float(fields["total_ms"]) >= 0
    assert all(s not in lines[0] for s in ("private-token", "private-upload", "private-body"))


@pytest.mark.asyncio
async def test_timing_context_isolated_and_restored(tmp_path):
    cache = CacheStore(tmp_path)

    async def upload(body):
        timing = UploadTiming()
        async def stream():
            yield body[:1]
            await asyncio.sleep(0)
            yield body[1:]
        with timing.activate():
            await cache.put(hashlib.md5(body).hexdigest(), stream(), len(body))
        return timing

    first, second = await asyncio.gather(upload(b"abc"), upload(b"1234567"))
    assert (first.bytes_received, second.bytes_received) == (3, 7)
    assert first.chunks == second.chunks == 2
    # A subsequent uninstrumented call must not mutate either prior request.
    async def later():
        yield b"other"
    await cache.put(hashlib.md5(b"other").hexdigest(), later(), 5)
    assert (first.bytes_received, second.bytes_received) == (3, 7)
