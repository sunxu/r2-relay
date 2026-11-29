"""Upload v2 retries must reuse the original task and fail closed after restart."""
import asyncio
import hashlib
import json
import logging

import httpx
import pytest

from r2relay_local.relay import RelayClient, RelayOutcomeUnknown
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
