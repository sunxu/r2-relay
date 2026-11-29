import hashlib

import httpx
import pytest

from r2relay_vps.app import create_app
from r2relay_vps.cache import CacheStore


@pytest.mark.asyncio
async def test_vps_execution_capacity_returns_503_without_creating_more(tmp_path, monkeypatch):
    monkeypatch.setenv("R2_RELAY_MAX_EXECUTIONS", "1")
    app = create_app(CacheStore(tmp_path), token="test")
    payload = {
        "request_id": "one", "md5": hashlib.md5(b"abc").hexdigest(), "size": 3,
        "r2_request": {"method": "PUT",
            "url": "https://abc.r2.cloudflarestorage.com/b/k?uploadId=a&partNumber=1"}
    }
    auth = {"Authorization": "Bearer test"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        first = await client.post("/v1/parts/prepare", headers=auth, json=payload)
        assert first.status_code == 200
        second = await client.post("/v1/parts/prepare", headers=auth, json=payload)
        assert second.status_code == 503
        assert len(app.state.relay.executions) == 1
        assert len(app.state.relay.transfers) == 1


def test_stale_transfer_is_failed_and_record_eventually_removed(tmp_path, monkeypatch):
    now = [1000]
    monkeypatch.setenv("R2_RELAY_EXECUTION_TTL", "10")
    app = create_app(CacheStore(tmp_path), token="test")
    state = app.state.relay
    state.transfers["test"] = ("e1", None, now[0])
    state.executions["e1"] = {"status": "QUEUED", "created_at": now[0]}
    monkeypatch.setattr("r2relay_vps.app.time.time", lambda: 1011)
    state.prune()
    assert "test" not in state.transfers
    assert state.executions["e1"]["status"] == "FAILED"
    monkeypatch.setattr("r2relay_vps.app.time.time", lambda: 1022)
    state.prune()
    assert "e1" not in state.executions


@pytest.mark.asyncio
async def test_default_upload_limit_is_512_mib_without_large_allocation(tmp_path, monkeypatch):
    monkeypatch.delenv("R2_RELAY_MAX_PART_BYTES", raising=False)
    app = create_app(CacheStore(tmp_path), token="test")
    payload = {"schema_version": 2, "request_id": "boundary", "md5": "a" * 32,
               "size": 512 * 1024 * 1024,
               "r2_request": {"method": "PUT",
                   "url": "https://abc.r2.cloudflarestorage.com/b/k?uploadId=a&partNumber=1"}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        headers = {"Authorization": "Bearer test"}
        accepted = await client.post("/v1/parts/prepare", headers=headers, json=payload)
        assert accepted.status_code == 200 and accepted.json()["status"] == "MISS"
        rejected = await client.post("/v1/parts/prepare", headers=headers,
            json={**payload, "request_id": "over", "size": payload["size"] + 1})
        assert rejected.status_code == 413
    assert len(app.state.relay.executions) == 1
    assert not app.state.relay.tasks



@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["prepare_lookup", "hit_start_lookup", "miss_start_lookup"])
async def test_cache_lookup_failure_terminal_and_pruned(tmp_path, monkeypatch, stage):
    store = CacheStore(tmp_path)
    body = b"abc"
    digest = hashlib.md5(body).hexdigest()
    async def chunks():
        yield body
    if stage == "hit_start_lookup":
        await store.put(digest, chunks(), len(body))
    original_get = store.get
    checks = 0
    def faulty_get(md5):
        nonlocal checks
        checks += 1
        if stage == "prepare_lookup" or (stage == "hit_start_lookup" and checks == 2):
            raise OSError("injected cache lookup error")
        return original_get(md5)
    monkeypatch.setattr(store, "get", faulty_get)
    calls = []
    app = create_app(store, token="test", r2_transport=httpx.MockTransport(
        lambda request: calls.append(request) or httpx.Response(200)))
    state = app.state.relay
    payload = {"schema_version": 2, "request_id": "fault", "md5": digest, "size": len(body),
               "r2_request": {"method": "PUT",
                   "url": "https://abc.r2.cloudflarestorage.com/b/k?uploadId=a&partNumber=1"}}
    auth = {"Authorization": "Bearer test"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        prep = await client.post("/v1/parts/prepare", headers=auth, json=payload)
        eid, record = next(iter(state.executions.items()))
        if stage == "prepare_lookup":
            assert prep.status_code == 500
            replay = await client.post("/v1/parts/prepare?replay_only=true", headers=auth, json=payload)
            assert replay.status_code == 409
        else:
            assert prep.status_code == 200
            if stage == "miss_start_lookup":
                transfer = prep.json()["transfer_id"]
                # Fail only the lookup at State.start, not cache staging itself.
                original_start = state.start
                def start_with_failure(execution_id):
                    with monkeypatch.context() as patch:
                        def failed_lookup(md5):
                            raise OSError("injected start lookup error")
                        patch.setattr(store, "get", failed_lookup)
                        original_start(execution_id)
                monkeypatch.setattr(state, "start", start_with_failure)
                path = "/v1/parts/data/" + transfer
                data_headers = {**auth, "X-Content-MD5-Hex": digest}
                assert (await client.put(path, headers=data_headers, content=body)).status_code == 200
                repeat = await client.put(path, headers=data_headers, content=body)
                assert repeat.status_code == 409
                assert "X-R2-Relay-Cache-Rejected" not in repeat.headers
            replay = await client.post("/v1/parts/prepare?replay_only=true", headers=auth, json=payload)
            assert replay.json()["execution_id"] == eid
        result = (await client.get("/v1/executions/" + eid, headers=auth)).json()
        assert result["status"] == "FAILED"
        assert result["upload_phase"] == "FAILED"
        assert result["attempts"] == 0
        assert result["relay_error"]["type"] in ("PrepareCacheLookupFailed", "WorkerStartFailed")
        assert result["relay_error"]["type"] != "CacheStorageUnavailable"
        assert not state.tasks and not calls
        assert len(state.executions) == 1
        # Advance only the existing execution TTL, not the cache clock.
        monkeypatch.setattr("r2relay_vps.app.time.time",
                            lambda: record["finished_at"] + state.execution_ttl + 1)
        state.prune()
        assert not state.executions and not state.transfers
