"""Upload v2 retries must reuse the original task and fail closed after restart."""
import asyncio
import hashlib
import json
import logging

import httpx
import pytest

from r2relay_local.relay import RelayClient, RelayOutcomeUnknown, RelayUnavailable, RelayStorageUnavailable
from r2relay_vps.app import create_app
from r2relay_vps.cache import CacheStore

URL = "https://acct.r2.cloudflarestorage.com/b/k?uploadId=x&partNumber=1"
BODY = b"upload retry bytes"


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["prepare_ack", "data_ack", "data_interrupted", "query", "restart"])
async def test_upload_recovery(tmp_path, caplog, fault):
    calls = []
    def r2(request):
        calls.append(request.content)
        return httpx.Response(200, headers={"ETag": '"actual"'})

    app = create_app(CacheStore(tmp_path / "cache"), token="test",
                     r2_transport=httpx.MockTransport(r2), retry_delays=())
    transport = httpx.ASGITransport(app=app)
    lost = False
    request_ids = []

    async def handler(request):
        nonlocal lost, transport
        path = request.url.path
        if path.endswith("/prepare"):
            request_ids.append(json.loads(request.content)["request_id"])
        if fault == "data_interrupted" and "/data/" in path and not lost:
            lost = True
            async def interrupted():
                yield BODY[:3]
                raise httpx.ReadError("simulated interruption")
            # A direct ASGI disconnect reproduces server staging failure.
            broken = httpx.Request("PUT", request.url, headers=request.headers,
                                   content=interrupted())
            with pytest.raises(httpx.ReadError):
                await transport.handle_async_request(broken)
            raise httpx.ReadError("simulated interruption")
        response = await transport.handle_async_request(request)
        if not lost and ((fault in ("prepare_ack", "restart") and path.endswith("/prepare"))
                         or (fault == "data_ack" and "/data/" in path)
                         or (fault == "query" and "/executions/" in path)):
            lost = True
            await response.aclose()
            if fault == "restart":
                replacement = create_app(CacheStore(tmp_path / "replacement"), token="test",
                                         r2_transport=httpx.MockTransport(r2))
                transport = httpx.ASGITransport(app=replacement)
            raise httpx.ReadError("private URL and token must not be logged")
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        relay = RelayClient("https://vps", "test", client=client, poll_interval=0.01)
        relay.upload_retry_delays = (0, 0, 0)
        with caplog.at_level(logging.WARNING):
            if fault == "restart":
                with pytest.raises(RelayOutcomeUnknown):
                    await relay.upload(URL, [], BODY)
            else:
                result = await relay.upload(URL, [], BODY)
                assert result.status == 200
                assert any(k.lower() == "etag" and v == '"actual"' for k, v in result.headers)
    assert lost
    assert len(set(request_ids)) == 1
    assert len(app.state.relay.executions) == 1
    assert calls == ([] if fault == "restart" else [BODY])
    assert "error_type=ReadError" in caplog.text
    assert "private URL and token" not in caplog.text
    assert "elapsed_ms=" in caplog.text
    assert "execution_id=" in caplog.text


@pytest.mark.asyncio
async def test_duplicate_prepare_and_data_start_only_one_worker(tmp_path):
    calls = []
    app = create_app(CacheStore(tmp_path), token="test",
                     r2_transport=httpx.MockTransport(
                         lambda request: calls.append(request.content) or httpx.Response(200)))
    md5 = hashlib.md5(BODY).hexdigest()
    payload = {"schema_version": 2, "request_id": "same", "md5": md5, "size": len(BODY),
               "r2_request": {"method": "PUT", "url": URL}}
    headers = {"Authorization": "Bearer test"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://vps") as client:
        first = (await client.post("/v1/parts/prepare", json=payload, headers=headers)).json()
        repeat = (await client.post("/v1/parts/prepare?replay_only=true", json=payload, headers=headers)).json()
        assert repeat == first
        conflict = await client.post("/v1/parts/prepare", json={**payload, "size": 1}, headers=headers)
        assert conflict.status_code == 409
        path = "/v1/parts/data/" + first["transfer_id"]
        data_headers = {**headers, "X-Content-MD5-Hex": md5}
        responses = await asyncio.gather(*(client.put(path, content=BODY, headers=data_headers)
                                           for _ in range(2)))
        assert sorted(r.status_code for r in responses) in ([200, 200], [200, 409])
        assert (await client.put(path, content=BODY, headers=data_headers)).status_code == 200
        for _ in range(100):
            result = (await client.get("/v1/executions/" + first["execution_id"], headers=headers)).json()
            if result["status"] == "SUCCEEDED":
                break
            await asyncio.sleep(0.01)
        assert result["status"] == "SUCCEEDED"
    assert calls == [BODY]
    assert len(app.state.relay.executions) == 1


@pytest.mark.asyncio
async def test_total_budget_applies_across_prepare_and_data():
    paths = []
    async def handler(request):
        paths.append(request.url.path)
        if request.url.path.endswith("/prepare"):
            await asyncio.sleep(0.02)
            return httpx.Response(200, json={"status": "MISS", "execution_id": "e",
                                            "transfer_id": "t"})
        await asyncio.sleep(10)
        return httpx.Response(200)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        default = RelayClient("https://vps", "test", client=client)
        assert default.execution_timeout == 75
        assert default.poll_interval == 0.6
        relay = RelayClient("https://vps", "test", client=client, execution_timeout=0.15)
        with pytest.raises(RelayOutcomeUnknown):
            await asyncio.wait_for(relay.upload(URL, [], BODY), timeout=2)
    assert paths == ["/v1/parts/prepare", "/v1/parts/data/t"]


@pytest.mark.asyncio
async def test_terminal_ack_recovery_needs_no_second_query():
    polls = []
    def handler(request):
        if request.url.path.endswith("/prepare"):
            return httpx.Response(200, json={"status": "MISS", "execution_id": "e", "transfer_id": "t"})
        if "/data/" in request.url.path:
            raise httpx.ReadError("ack lost")
        polls.append(request.url.path)
        assert len(polls) == 1
        return httpx.Response(200, json={"status": "SUCCEEDED", "upload_phase": "STAGED",
            "attempts": 1, "upstream_response": {"status_code": 200,
                "headers": [["ETag", '"actual"']], "body_base64": ""}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await RelayClient("https://vps", "test", client=client).upload(URL, [], BODY)
    assert result.headers == [("ETag", '"actual"')]
    assert len(polls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["connect", "pool", "capacity", "ambiguous"])
async def test_prepare_admission_retry(tmp_path, fault):
    calls = []
    app = create_app(CacheStore(tmp_path), token="test",
                     r2_transport=httpx.MockTransport(lambda r: calls.append(r.content) or httpx.Response(200)))
    state = app.state.relay
    transport = httpx.ASGITransport(app=app)
    prepares = []
    async def handler(request):
        if request.url.path.endswith("/prepare"):
            prepares.append(request.url.params.get("replay_only"))
            if len(prepares) == 1:
                if fault == "connect":
                    raise httpx.ConnectError("not connected")
                if fault == "pool":
                    raise httpx.PoolTimeout("not sent")
                if fault == "ambiguous":
                    raise httpx.ReadError("possibly delivered")
                original = state.max_executions
                state.max_executions = 0
                try:
                    return await transport.handle_async_request(request)
                finally:
                    state.max_executions = original
        return await transport.handle_async_request(request)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        relay = RelayClient("https://vps", "test", client=client, poll_interval=0.01)
        relay.upload_retry_delays = (0, 0, 0)
        if fault == "ambiguous":
            with pytest.raises(RelayOutcomeUnknown):
                await relay.upload(URL, [], BODY)
            assert prepares == [None, "true"]
            assert not state.executions
            assert not calls
        else:
            assert (await relay.upload(URL, [], BODY)).status == 200
            assert prepares == [None, None]
            assert len(state.executions) == 1
            assert calls == [BODY]


@pytest.mark.asyncio
async def test_expired_receiver_releases_temp_and_transfer(tmp_path):
    app = create_app(CacheStore(tmp_path), token="test")
    state = app.state.relay
    state.execution_ttl = 0.2
    digest = hashlib.md5(BODY).hexdigest()
    payload = {"schema_version": 2, "request_id": "receiver", "md5": digest, "size": len(BODY),
               "r2_request": {"method": "PUT", "url": URL}}
    headers = {"Authorization": "Bearer test"}
    async def stalled():
        yield BODY[:3]
        await asyncio.sleep(10)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://vps") as client:
        prep = (await client.post("/v1/parts/prepare", json=payload, headers=headers)).json()
        response = await asyncio.wait_for(client.put("/v1/parts/data/" + prep["transfer_id"],
            content=stalled(), headers={**headers, "X-Content-MD5-Hex": digest}), 2)
        assert response.status_code == 408
        record = state.executions[prep["execution_id"]]
        assert record["status"] == "FAILED"
    assert not state.receiving
    assert not state.transfers
    assert not state.tasks
    assert not list(tmp_path.rglob("*.tmp"))
    assert not list(tmp_path.rglob("*.part"))


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["capacity", "capacity_connect", "ambiguous_connect",
                                   "capacity_ambiguous", "wrong_marker", "pool_only"])
async def test_capacity_fallback_requires_all_attempts_definitive(tmp_path, fault):
    app = create_app(CacheStore(tmp_path), token="test")
    state = app.state.relay
    state.max_executions = 0
    transport = httpx.ASGITransport(app=app)
    attempts = []
    async def handler(request):
        assert request.url.path == "/v1/parts/prepare"
        attempts.append(request.url.params.get("replay_only"))
        n = len(attempts)
        if fault == "pool_only":
            raise httpx.PoolTimeout("not sent")
        if fault == "wrong_marker":
            return httpx.Response(503, headers={"X-R2-Relay-Not-Admitted": "different"})
        if fault == "ambiguous_connect":
            if n == 1:
                raise httpx.ReadError("unknown")
            raise httpx.ConnectError("not connected")
        if fault == "capacity_ambiguous" and n == 2:
            raise httpx.ReadError("unknown")
        if fault == "capacity_connect" and n > 1:
            raise httpx.ConnectError("not connected")
        return await transport.handle_async_request(request)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        relay = RelayClient("https://vps", "test", client=client)
        relay.upload_retry_delays = (0, 0, 0)
        if fault in ("capacity", "capacity_connect"):
            with pytest.raises(RelayUnavailable) as caught:
                await relay.upload(URL, [], BODY)
            assert caught.value.http_status == 503
            assert attempts == [None, None, None]
        else:
            with pytest.raises(RelayOutcomeUnknown):
                await relay.upload(URL, [], BODY)
            if fault == "ambiguous_connect":
                assert attempts == [None, "true", "true"]
            if fault == "capacity_ambiguous":
                assert attempts == [None, None, "true"]
    assert not state.executions
    assert not state.tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", [False, True])
async def test_real_cache_refusal_is_safe_even_if_ack_lost(tmp_path, monkeypatch, lost):
    store = CacheStore(tmp_path)
    async def refused(*args):
        raise OSError("disk full")
    monkeypatch.setattr(store, "put", refused)
    calls = []
    app = create_app(store, token="test", r2_transport=httpx.MockTransport(
        lambda r: calls.append(r) or httpx.Response(200)))
    transport = httpx.ASGITransport(app=app)
    polls = []
    async def handler(request):
        response = await transport.handle_async_request(request)
        if "/data/" in request.url.path:
            assert response.status_code == 507
            if lost:
                await response.aclose()
                raise httpx.ReadError("lost 507")
        if "/executions/" in request.url.path:
            polls.append(request.url.path)
        return response
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        relay = RelayClient("https://vps", "test", client=client)
        with pytest.raises(RelayStorageUnavailable) as caught:
            await relay.upload(URL, [], BODY)
        assert caught.value.http_status == 507
    assert len(polls) == int(lost)
    record = next(iter(app.state.relay.executions.values()))
    assert record["status"] == "FAILED" and record["attempts"] == 0
    assert not app.state.relay.tasks and not calls


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"execution_id": "other"}, {"execution_id": None}, {"attempts": 1},
    {"attempts": False}, {"attempts": None}, {"upload_phase": "STAGED"},
    {"relay_error": {"type": "TransferExpired"}},
    {"upstream_response": {"status_code": 507}},
])
async def test_cache_refusal_recovery_requires_complete_evidence(change):
    def handler(request):
        if request.url.path.endswith("/prepare"):
            return httpx.Response(200, json={"status": "MISS", "execution_id": "e", "transfer_id": "t"})
        if "/data/" in request.url.path:
            raise httpx.ReadError("ack lost")
        return httpx.Response(200, json={
            "execution_id": "e", "status": "FAILED", "upload_phase": "FAILED",
            "attempts": 0, "relay_error": {"type": "CacheStorageUnavailable"}, **change})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(RelayOutcomeUnknown):
            await RelayClient("https://vps", "test", client=client).upload(URL, [], BODY)


@pytest.mark.asyncio
async def test_hit_ack_lost_then_restart_does_not_create_competing_worker(tmp_path):
    store = CacheStore(tmp_path)
    async def chunks():
        yield BODY
    await store.put(hashlib.md5(BODY).hexdigest(), chunks(), len(BODY))
    calls = []
    r2 = httpx.MockTransport(lambda r: calls.append(r.content) or httpx.Response(200))
    first = create_app(store, token="test", r2_transport=r2)
    transport = httpx.ASGITransport(app=first)
    replacement = None
    async def handler(request):
        nonlocal transport, replacement
        response = await transport.handle_async_request(request)
        if replacement is None:
            await response.aread()
            assert response.json()["status"] == "HIT"
            await asyncio.gather(*list(first.state.relay.tasks))
            await response.aclose()
            replacement = create_app(CacheStore(tmp_path), token="test", r2_transport=r2)
            transport = httpx.ASGITransport(app=replacement)
            raise httpx.ReadError("lost HIT ack and restart")
        assert request.url.params.get("replay_only") == "true"
        return response
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        relay = RelayClient("https://vps", "test", client=client)
        relay.upload_retry_delays = (0, 0, 0)
        with pytest.raises(RelayOutcomeUnknown):
            await relay.upload(URL, [], BODY)
    assert calls == [BODY]
    assert replacement is not None and not replacement.state.relay.executions


@pytest.mark.asyncio
async def test_budget_expiry_does_not_cancel_or_duplicate_running_worker(tmp_path):
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def r2(request):
        calls.append(request.content)
        entered.set()
        await release.wait()
        return httpx.Response(200)
    app = create_app(CacheStore(tmp_path), token="test", r2_transport=httpx.MockTransport(r2))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
        relay = RelayClient("https://vps", "test", client=client, execution_timeout=0.3)
        try:
            with pytest.raises(RelayOutcomeUnknown):
                await asyncio.wait_for(relay.upload(URL, [], BODY), 2)
            assert entered.is_set()
            assert len(app.state.relay.tasks) == 1
            assert calls == [BODY]
        finally:
            release.set()
            await asyncio.gather(*list(app.state.relay.tasks))
    assert len(app.state.relay.executions) == 1
    assert calls == [BODY]



@pytest.mark.asyncio
async def test_data_attempt_budget_retries_only_after_same_execution_awaits_data():
    # Exercise configured DATA timeout and safe recovery without a 10s sleep.
    paths = []
    data_attempts = 0
    first_cancelled = False
    polls = []

    async def handler(request):
        nonlocal data_attempts, first_cancelled
        path = request.url.path
        paths.append(path)
        if path.endswith("/prepare"):
            # Prepare must not inherit the DATA budget.
            await asyncio.sleep(0.08)
            return httpx.Response(200, json={"status": "MISS", "execution_id": "e",
                                            "transfer_id": "t"})
        if "/data/" in path:
            data_attempts += 1
            assert request.content == BODY
            if data_attempts == 1:
                try:
                    await asyncio.sleep(10)
                except asyncio.CancelledError:
                    first_cancelled = True
                    raise
            return httpx.Response(200, json={"status": "STAGED"})
        assert path == "/v1/executions/e"
        # Query must not inherit the DATA budget.
        polls.append(asyncio.get_running_loop().time())
        await asyncio.sleep(0.08)
        if data_attempts == 1:
            assert first_cancelled
            return httpx.Response(200, json={"status": "QUEUED",
                                            "upload_phase": "RECEIVING" if len(polls) == 1 else "AWAITING_DATA",
                                            "attempts": 0})
        if len(polls) == 3:
            return httpx.Response(200, json={"status": "RUNNING", "upload_phase": "STAGED", "attempts": 1})
        return httpx.Response(200, json={"status": "SUCCEEDED", "upload_phase": "STAGED",
            "attempts": 1, "upstream_response": {"status_code": 200,
                "headers": [["ETag", '"actual"']], "body_base64": ""}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        relay = RelayClient("https://vps", "test", client=client, execution_timeout=2,
                            poll_interval=0.03, data_min_mbps=16, data_min_timeout_seconds=0.05)
        relay.upload_retry_delays = (0, 0, 0)
        result = await relay.upload(URL, [], BODY)
    assert result.status == 200
    assert first_cancelled
    assert paths == ["/v1/parts/prepare", "/v1/parts/data/t", "/v1/executions/e",
                     "/v1/executions/e", "/v1/parts/data/t", "/v1/executions/e", "/v1/executions/e"]
    assert polls[1] - polls[0] >= 0.10
    assert polls[3] - polls[2] >= 0.10
