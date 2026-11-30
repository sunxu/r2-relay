"""Local-memory MD5 negotiation client. Does not manufacture R2 success."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import base64
import hashlib
import logging
import os
import random
import re
import socket
import struct
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

import httpcore
import httpx

from .config import (
    DEFAULT_UPLOAD_TOTAL_TIMEOUT_SECONDS, DEFAULT_UPLOAD_POLL_INTERVAL_MS,
    DEFAULT_UPLOAD_DATA_MIN_MBPS, DEFAULT_UPLOAD_DATA_MIN_TIMEOUT_SECONDS,
)

HOP_HEADERS = frozenset({
    "connection", "keep-alive", "proxy-connection", "transfer-encoding",
    "te", "trailer", "upgrade", "proxy-authenticate", "proxy-authorization",
})
EXECUTION_TERMINAL = frozenset({"SUCCEEDED", "FAILED"})
LOG = logging.getLogger("r2relay.local.timing")


def data_attempt_timeout(
    size_bytes: int, min_mbps: float = DEFAULT_UPLOAD_DATA_MIN_MBPS,
    min_timeout_seconds: float = DEFAULT_UPLOAD_DATA_MIN_TIMEOUT_SECONDS,
) -> float:
    """Decimal line rate and minimum attempt duration, including DATA ACK."""
    return max(float(min_timeout_seconds), size_bytes * 8 / (min_mbps * 1_000_000))


def is_r2_get(method: str, url: str) -> bool:
    """Match all GET requests to the same HTTPS R2 endpoint boundary as uploads."""
    if method.upper() != "GET":
        return False
    try:
        parts = urlsplit(url)
        allowed_port = parts.port in (None, 443)
    except ValueError:
        return False
    hostname = parts.hostname or ""
    return (
        parts.scheme == "https"
        and allowed_port
        and hostname.endswith(".r2.cloudflarestorage.com")
        and hostname != ".r2.cloudflarestorage.com"
    )


def is_upload_part(method: str, url: str) -> bool:
    if method.upper() != "PUT":
        return False
    try:
        parts = urlsplit(url)
        allowed_port = parts.port in (None, 443)
    except ValueError:
        return False
    if parts.scheme != "https" or not allowed_port:
        return False
    hostname = parts.hostname or ""
    if not hostname.endswith(".r2.cloudflarestorage.com"):
        return False
    query = parse_qs(parts.query, keep_blank_values=False)
    try:
        return bool(query["uploadId"][0]) and int(query["partNumber"][0]) >= 1
    except (KeyError, IndexError, ValueError):
        return False


@dataclass(frozen=True)
class UpstreamResult:
    status: int
    headers: list[tuple[str, str]]
    body: bytes


class RelayUnavailable(Exception):
    """A VPS transport/protocol failure; caller may bypass to original R2."""


class RelayStorageUnavailable(RelayUnavailable):
    """A definitive VPS cache write refusal, before any R2 worker starts."""


class RelayOutcomeUnknown(Exception):
    """VPS may already be uploading to R2; do not start a competing direct PUT."""


class DownloadPartTransportError(RelayOutcomeUnknown):
    """A READY immutable Part read was interrupted; retrying the same GET is safe."""


class _DataAbortTrace:
    """Arm an abortive close before httpcore performs its normal socket close.

    A fresh, exclusive HTTP/1.1 DATA connection is required. Never use this
    for a reused/shared connection or HTTP/2 (where other streams may exist).
    httpcore's trace extension exposes the network stream; the asyncio
    transport itself is an AnyIO implementation detail. If it is unavailable,
    preserve ordinary HTTPX cancellation and the existing reconciliation.
    """

    def __init__(self):
        self.sock = None
        self.abort = None
        self.requested = False

    async def __call__(self, event, info):
        if event == "connection.connect_tcp.complete":
            stream = info["return_value"]
            self.sock = stream.get_extra_info("socket")
            transport = getattr(getattr(stream, "_stream", None), "_transport", None)
            self.abort = getattr(transport, "abort", None)
            return
        if (self.requested or not event.startswith("http11.")
                or not event.endswith(".failed")
                or not isinstance(info.get("exception"),
                                  (httpcore.TimeoutException, asyncio.CancelledError))):
            return
        self.requested = True
        local_port = "na"
        if self.sock is None or not callable(self.abort):
            LOG.warning("upload_data_abortive_close outcome=unavailable event=%s", event)
            return
        try:
            local_port = self.sock.getsockname()[1]
            # A zero linger timeout makes close abortive. Just setting linger
            # is insufficient: AnyIO's normal close calls write_eof (FIN).
            # Abort the underlying transport before that graceful-close path.
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                 struct.pack("ii", 1, 0))
            self.abort()
        except (OSError, RuntimeError, AttributeError, TypeError, ValueError) as exc:
            LOG.warning("upload_data_abortive_close outcome=unavailable event=%s "
                        "local_port=%s error_type=%s",
                        event, local_port, type(exc).__name__)
            return
        LOG.info("upload_data_abortive_close outcome=requested event=%s local_port=%s",
                 event, local_port)


class RelayClient:
    def __init__(
        self, endpoint: str, token: str, *,
        client: httpx.AsyncClient | None = None,
        request_timeout: float = 30.0,
        execution_timeout: float = DEFAULT_UPLOAD_TOTAL_TIMEOUT_SECONDS,
        poll_interval: float = DEFAULT_UPLOAD_POLL_INTERVAL_MS / 1000,
        data_min_mbps: float = DEFAULT_UPLOAD_DATA_MIN_MBPS,
        data_min_timeout_seconds: float = DEFAULT_UPLOAD_DATA_MIN_TIMEOUT_SECONDS,
    ):
        if not endpoint.startswith("https://") and client is None:
            raise ValueError("VPS relay must use HTTPS")
        self.endpoint = endpoint.rstrip("/")
        self.token = token
        self._owns_client = client is None
        self._data_client = None
        if client is None:
            options = dict(http2=False, timeout=request_timeout, trust_env=False,
                           verify=os.environ.get("R2_RELAY_VPS_CA_FILE") or True,
                           follow_redirects=False)
            self.client = httpx.AsyncClient(**options)
            # No reuse or multiplexing: the trace owns exactly one DATA
            # socket. Keep a bounded pool, separate from control/download.
            self._data_client = httpx.AsyncClient(
                limits=httpx.Limits(max_connections=100, max_keepalive_connections=0),
                **options,
            )
        else:
            self.client = client
        self.request_timeout = request_timeout
        self.execution_timeout = execution_timeout
        self.upload_retry_delays = (0.5, 1.0, 2.0)
        self.poll_interval = poll_interval
        self.data_min_mbps = data_min_mbps
        self.data_min_timeout_seconds = data_min_timeout_seconds
        self.download_http_versions: list[str] = []

    async def close(self) -> None:
        if self._owns_client:
            try:
                if self._data_client is not None:
                    await self._data_client.aclose()
            finally:
                await self.client.aclose()

    async def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        client = self.client
        headers = {"Authorization": f"Bearer {self.token}", **kwargs.pop("headers", {})}
        if self._data_client is not None and method == "PUT" and path.startswith("/v1/parts/data/"):
            client = self._data_client
            headers["Connection"] = "close"
            kwargs["extensions"] = {**kwargs.get("extensions", {}), "trace": _DataAbortTrace()}
        try:
            result = await client.request(
                method, self.endpoint + path,
                headers=headers,
                **kwargs,
            )
            if result.status_code == 507:
                if method == "PUT" and path.startswith("/v1/parts/data/"):
                    # Only the data endpoint promises no R2 worker started.
                    exc = RelayStorageUnavailable("VPS rejected cache write before R2")
                    exc.http_status = 507
                    exc.cache_rejected_execution = result.headers.get("X-R2-Relay-Cache-Rejected")
                    raise exc
                exc = RelayOutcomeUnknown("unexpected VPS HTTP 507 outside cache staging")
                exc.http_status = 507
                raise exc
            if result.status_code >= 500:
                # A reverse proxy can emit 5xx after the backend has accepted
                # Prepare and started a HIT PUT. Only failed TCP connect is
                # provably safe for a direct fallback.
                exc = RelayOutcomeUnknown(f"VPS HTTP {result.status_code} is ambiguous")
                exc.http_status = result.status_code
                payload = kwargs.get("json")
                exc.prepare_not_admitted = (
                    method == "POST" and path == "/v1/parts/prepare"
                    and result.status_code == 503 and isinstance(payload, dict)
                    and bool(payload.get("request_id"))
                    and result.headers.get("X-R2-Relay-Not-Admitted") == payload["request_id"]
                )
                raise exc
            if not 200 <= result.status_code < 300:
                # Authentication/configuration and invalid protocol are not
                # evidence of network unavailability; never bypass to R2.
                exc = RelayOutcomeUnknown(f"VPS protocol HTTP {result.status_code}")
                exc.http_status = result.status_code
                raise exc
            return result
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            # Connection was not established: safe to bypass the VPS.
            raise RelayUnavailable(f"VPS connect: {type(exc).__name__}") from exc
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            # After a connection is established, a lost acknowledgement is
            # ambiguous. The VPS might have started the R2 UploadPart already.
            raise RelayOutcomeUnknown(f"VPS request outcome unknown: {type(exc).__name__}") from exc

    async def _download_request(self, method: str, path: str, **kwargs) -> httpx.Response:
        try:
            response = await self.client.request(
                method,
                self.endpoint + path,
                headers={"Authorization": f"Bearer {self.token}", **kwargs.pop("headers", {})},
                **kwargs,
            )
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            raise RelayOutcomeUnknown(
                f"VPS 下载请求结果未知：{type(exc).__name__}"
            ) from exc
        self.download_http_versions.append(response.http_version)
        LOG.info(
            "download_relay_http_version=%s method=%s",
            response.http_version, method,
        )
        if response.status_code >= 400:
            raise RelayOutcomeUnknown(
                f"VPS 下载 API 返回 HTTP {response.status_code}"
            )
        return response

    async def download_create(
        self, request_id: str, url: str, headers: list[tuple[str, str]]
    ) -> dict:
        response = await self._download_request(
            "POST",
            "/v1/downloads",
            json={
                "schema_version": 1,
                "request_id": request_id,
                "url": url,
                "headers": [[key, value] for key, value in headers if key.lower() not in HOP_HEADERS],
            },
            timeout=15.0,
        )
        if response.status_code != 202:
            raise RelayOutcomeUnknown("VPS 未接受下载任务")
        try:
            result = response.json()
            if not result.get("task_id"):
                raise ValueError("missing task_id")
            return result
        except (ValueError, TypeError) as exc:
            raise RelayOutcomeUnknown("VPS 下载任务响应格式无效") from exc

    async def download_manifest(self, task_id: str) -> dict:
        response = await self._download_request(
            "GET", f"/v1/downloads/{task_id}",
            timeout=15.0,
        )
        try:
            result = response.json()
            if result.get("task_id") != task_id:
                raise ValueError("task_id mismatch")
            return result
        except (ValueError, TypeError) as exc:
            raise RelayOutcomeUnknown("VPS 下载 manifest 格式无效") from exc

    @asynccontextmanager
    async def download_part_stream(self, task_id: str, part_number: int):
        try:
            async with self.client.stream(
                "GET",
                self.endpoint + f"/v1/downloads/{task_id}/parts/{part_number}",
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=httpx.Timeout(90.0, connect=15.0, read=90.0, write=30.0),
            ) as response:
                self.download_http_versions.append(response.http_version)
                yield response
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            raise DownloadPartTransportError(
                f"VPS READY Part 读取中断：{type(exc).__name__}"
            ) from exc

    async def download_body(self, task_id: str, *, max_bytes: int) -> bytearray:
        body = bytearray()
        try:
            async with self.client.stream(
                "GET",
                self.endpoint + f"/v1/downloads/{task_id}/body",
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=httpx.Timeout(90.0, connect=15.0, read=90.0, write=30.0),
            ) as response:
                self.download_http_versions.append(response.http_version)
                if response.status_code != 200:
                    raise RelayOutcomeUnknown(
                        f"VPS 小响应 API 返回 HTTP {response.status_code}"
                    )
                async for chunk in response.aiter_raw():
                    if len(body) + len(chunk) > max_bytes:
                        raise RelayOutcomeUnknown("VPS 小响应超过本地内存上限")
                    body.extend(chunk)
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            raise RelayOutcomeUnknown(
                f"VPS 小响应取回结果未知：{type(exc).__name__}"
            ) from exc
        # Return the owned bytearray directly: converting to bytes doubles the
        # full response payload at peak while both objects coexist.
        return body

    async def download_delete(self, task_id: str) -> None:
        try:
            response = await self.client.request(
                "DELETE",
                self.endpoint + f"/v1/downloads/{task_id}",
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=15.0,
            )
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            raise RelayOutcomeUnknown(
                f"VPS 下载清理确认未知：{type(exc).__name__}"
            ) from exc
        self.download_http_versions.append(response.http_version)
        LOG.info(
            "download_relay_http_version=%s method=DELETE",
            response.http_version,
        )
        if response.status_code not in (200, 404):
            raise RelayOutcomeUnknown(
                f"VPS 下载清理 API 返回 HTTP {response.status_code}"
            )

    async def upload(
        self, url: str, headers: list[tuple[str, str]], body: bytes
    ) -> UpstreamResult:
        started_at = time.perf_counter()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.execution_timeout
        content_md5 = hashlib.md5(body, usedforsecurity=False).hexdigest()
        prepare = {
            "schema_version": 2,
            "request_id": __import__("secrets").token_urlsafe(12),
            "md5": content_md5,
            "size": len(body),
            "r2_request": {
                "method": "PUT",
                "url": url,
                "headers": [[k, v] for k, v in headers if k.lower() not in HOP_HEADERS],
            },
        }
        execution_id = None
        retries = {"prepare": 0, "data": 0, "query": 0}
        recovered = None
        recovery_used = False
        r2_attempts = None
        final_status = None
        outcome = "unknown"
        poll_count = 0

        def retryable(exc):
            return (isinstance(exc, RelayUnavailable)
                    or isinstance(exc.__cause__, (httpx.TransportError, TimeoutError))
                    or getattr(exc, "http_status", None) in (408, 429, 500, 502, 503, 504))

        async def backoff(attempt):
            delay = self.upload_retry_delays[min(attempt, len(self.upload_retry_delays) - 1)]
            delay += random.uniform(0, delay * 0.2)
            if loop.time() + delay >= deadline:
                raise RelayOutcomeUnknown("upload retry budget exhausted") from TimeoutError()
            await asyncio.sleep(delay)

        async def request(stage, method, path, **kwargs):
            start = time.perf_counter()
            try:
                remaining = deadline - loop.time()
                budget = remaining
                if stage == "data":
                    budget = min(remaining, data_attempt_timeout(
                        len(body), self.data_min_mbps, self.data_min_timeout_seconds,
                    ))
                try:
                    if budget <= 0:
                        raise TimeoutError()
                    return await asyncio.wait_for(self._request(method, path, **kwargs),
                                                  timeout=budget)
                except TimeoutError as exc:
                    raise RelayOutcomeUnknown(
                        "DATA attempt budget exhausted" if stage == "data" and budget < remaining
                        else "upload request budget exhausted"
                    ) from exc
            except (RelayUnavailable, RelayOutcomeUnknown) as exc:
                LOG.warning(
                    "upload_request_failed stage=%s request_id=%s execution_id=%s "
                    "error_type=%s http_status=%s elapsed_ms=%.1f",
                    stage, prepare["request_id"], execution_id or "unknown",
                    type(exc.__cause__ or exc).__name__, getattr(exc, "http_status", "na"),
                    (time.perf_counter() - start) * 1000,
                )
                raise

        def valid_id(value):
            return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value)

        async def query():
            nonlocal poll_count, r2_attempts
            for attempt in range(4):
                try:
                    if attempt:
                        retries["query"] += 1
                    response = await request("query", "GET", f"/v1/executions/{execution_id}")
                    poll_count += 1
                    try:
                        data = response.json()
                        if (not isinstance(data, dict)
                                or data.get("execution_id", execution_id) != execution_id
                                or data.get("status") not in ("QUEUED", "RUNNING", "RETRY_WAIT", "SUCCEEDED", "FAILED")
                                or data.get("upload_phase") not in (None, "AWAITING_DATA", "RECEIVING", "STAGED", "FAILED")):
                            raise ValueError("invalid execution result")
                        attempts = data.get("attempts")
                        if type(attempts) is int and attempts >= 0:
                            r2_attempts = attempts
                        return data
                    except (ValueError, TypeError) as exc:
                        raise RelayOutcomeUnknown("VPS malformed execution result") from exc
                except (RelayUnavailable, RelayOutcomeUnknown) as exc:
                    if attempt == 3 or not retryable(exc):
                        raise RelayOutcomeUnknown("VPS task exists but result query failed") from exc
                    await backoff(attempt)

        async def run():
            nonlocal execution_id, recovered, recovery_used, final_status
            # Once any prepare might have arrived, never create another execution.
            # v2 replay_only is rejected by an old server or a restarted server with
            # no matching record, rather than launching an untracked R2 PUT.
            ambiguous = False
            all_connect_failures = True
            capacity_refused = False
            for attempt in range(3):
                try:
                    if attempt:
                        retries["prepare"] += 1
                    reply = await request("prepare", "POST", "/v1/parts/prepare",
                                          params={"replay_only": "true"} if ambiguous else {},
                                          json=prepare)
                    recovery_used = ambiguous
                    break
                except (RelayUnavailable, RelayOutcomeUnknown) as exc:
                    definite = (isinstance(exc, RelayUnavailable)
                                or isinstance(exc.__cause__, httpx.PoolTimeout)
                                or getattr(exc, "prepare_not_admitted", False))
                    all_connect_failures = all_connect_failures and isinstance(exc, RelayUnavailable)
                    capacity_refused = capacity_refused or getattr(exc, "prepare_not_admitted", False)
                    ambiguous = ambiguous or not definite
                    if attempt == 2 or not retryable(exc):
                        if not ambiguous and capacity_refused:
                            refusal = RelayUnavailable("VPS capacity refused all possible admissions")
                            refusal.http_status = 503
                            raise refusal from exc
                        if isinstance(exc, RelayUnavailable) and (ambiguous or not all_connect_failures):
                            raise RelayOutcomeUnknown("VPS prepare outcome unknown") from exc
                        raise
                    await backoff(attempt)
            prepared_at = time.perf_counter()
            vps_http_version = reply.http_version
            data_upload_ms: float | None = None
            data_mbps: float | None = None
            try:
                decision = reply.json()
                status = decision["status"]
                eid = decision["execution_id"]
                if status not in ("HIT", "MISS") or not valid_id(eid):
                    raise ValueError("invalid prepare decision")
                execution_id = eid
            except (ValueError, TypeError, KeyError) as exc:
                raise RelayOutcomeUnknown("VPS invalid prepare response") from exc
            if status == "MISS":
                try:
                    transfer = decision["transfer_id"]
                    if not valid_id(transfer):
                        raise ValueError("invalid transfer id")
                except (KeyError, ValueError) as exc:
                    raise RelayOutcomeUnknown("VPS missing transfer_id") from exc
                recovered = None
                for attempt in range(3):
                    data_started_at = time.perf_counter()
                    try:
                        if attempt:
                            retries["data"] += 1
                        await request("data", "PUT", f"/v1/parts/data/{transfer}",
                                      headers={"X-Content-MD5-Hex": content_md5,
                                               "Content-Type": "application/octet-stream"},
                                      content=body)
                        data_upload_ms = (time.perf_counter() - data_started_at) * 1000
                        recovered = None
                        recovery_used = recovery_used or attempt > 0
                        break
                    except (RelayUnavailable, RelayOutcomeUnknown) as exc:
                        if (isinstance(exc, RelayStorageUnavailable)
                                and exc.cache_rejected_execution == execution_id):
                            raise
                        if isinstance(exc, RelayStorageUnavailable):
                            # An unmarked 507 from a proxy is not proof of a safe fallback.
                            exc = RelayOutcomeUnknown("unverified VPS cache refusal")
                        # Reconcile even after the last attempt; only re-send if the
                        # server explicitly confirms the same execution awaits bytes.
                        try:
                            recovered = await query()
                            while recovered.get("upload_phase") == "RECEIVING":
                                await asyncio.sleep(min(self.poll_interval, max(0, deadline - loop.time())))
                                recovered = await query()
                        except RelayOutcomeUnknown as query_exc:
                            raise RelayOutcomeUnknown("VPS data transfer acknowledgement was lost") from query_exc
                        if recovered.get("upload_phase") == "STAGED" or recovered["status"] in EXECUTION_TERMINAL:
                            recovery_used = True
                            break
                        if (attempt == 2 or recovered.get("upload_phase") != "AWAITING_DATA"
                                or not (retryable(exc) or getattr(exc, "http_status", None) == 409)):
                            raise RelayOutcomeUnknown("VPS data transfer acknowledgement was lost") from exc
                        await backoff(attempt)
                if data_upload_ms is not None and data_upload_ms > 0:
                    data_mbps = len(body) * 8 / (data_upload_ms * 1000)
            elif status != "HIT":
                raise RelayOutcomeUnknown(f"VPS invalid cache status {status!r}")

            execution_started_at = time.perf_counter()
            data = recovered
            while data is not None or loop.time() < deadline:
                if data is None:
                    data = await query()
                try:
                    current = data["status"]
                except (ValueError, TypeError, KeyError) as exc:
                    raise RelayOutcomeUnknown("VPS malformed execution result") from exc
                if current in EXECUTION_TERMINAL:
                    upstream = data.get("upstream_response")
                    # A matching terminal cache-write refusal is the same
                    # safe evidence as a marked data 507, even if its ACK was lost.
                    reason = data.get("relay_error")
                    if (status == "MISS" and current == "FAILED"
                            and data.get("execution_id") == execution_id
                            and data.get("upload_phase") == "FAILED"
                            and type(data.get("attempts")) is int and data["attempts"] == 0
                            and isinstance(reason, dict) and reason.get("type") == "CacheStorageUnavailable"
                            and upstream is None):
                        recovery_used = True
                        refusal = RelayStorageUnavailable("VPS cache rejection recovered from execution result")
                        refusal.http_status = 507
                        raise refusal
                    if upstream is not None:
                        try:
                            if not isinstance(upstream, dict) or upstream.get("body_truncated"):
                                raise ValueError("invalid upstream response")
                            code = upstream["status_code"]
                            raw_headers = upstream["headers"]
                            if (type(code) is not int or not 100 <= code <= 599
                                    or (current == "SUCCEEDED") != (200 <= code < 300)
                                    or not isinstance(raw_headers, list)):
                                raise ValueError("invalid upstream status or headers")
                            clean_headers = []
                            for pair in raw_headers:
                                if (not isinstance(pair, (list, tuple)) or len(pair) != 2
                                        or not all(isinstance(x, str) for x in pair)):
                                    raise ValueError("invalid upstream header")
                                k, v = pair
                                if not k or any(c in k+v for c in ("\r", "\n", "\x00")):
                                    raise ValueError("invalid upstream header")
                                k.encode("latin-1")
                                v.encode("latin-1")
                                if k.lower() not in HOP_HEADERS:
                                    clean_headers.append((k, v))
                            upstream_result = UpstreamResult(
                                status=code, headers=clean_headers,
                                body=base64.b64decode(upstream["body_base64"], validate=True),
                            )
                        except (KeyError, ValueError, TypeError) as exc:
                            raise RelayOutcomeUnknown("VPS malformed R2 result") from exc
                        final_status = upstream_result.status
                        finished_at = time.perf_counter()
                        LOG.info(
                            "relay_timing cache=%s size_bytes=%d prepare_ms=%.1f "
                            "data_upload_ms=%s data_mbps=%s execution_wait_ms=%.1f "
                            "total_relay_ms=%.1f polls=%d r2_status=%d vps_http_version=%s "
                            "prepare_retries=%d data_retries=%d query_retries=%d r2_attempts=%s "
                            "recovered=%s remaining_ms=%.1f outcome=%s",
                            status, len(body), (prepared_at - started_at) * 1000,
                            f"{data_upload_ms:.1f}" if data_upload_ms is not None else "na",
                            f"{data_mbps:.2f}" if data_mbps is not None else "na",
                            (finished_at - execution_started_at) * 1000,
                            (finished_at - started_at) * 1000, poll_count,
                            upstream_result.status, vps_http_version,
                            retries["prepare"], retries["data"], retries["query"],
                            r2_attempts if r2_attempts is not None else "na", recovery_used,
                            max(0, deadline - loop.time()) * 1000,
                            "success" if 200 <= upstream_result.status < 300 else "r2_failure",
                        )
                        if not 200 <= upstream_result.status < 300:
                            LOG.warning("upload_final_failure execution_id=%s http_status=%s elapsed_ms=%.1f",
                                        execution_id, upstream_result.status,
                                        (finished_at - started_at) * 1000)
                        return upstream_result
                    # No R2 status existed. Do not claim the error came from R2.
                    reason = data.get("relay_error") or {}
                    if not isinstance(reason, dict):
                        reason = {}
                    LOG.warning("upload_execution_failed execution_id=%s error_type=%s http_status=na elapsed_ms=%.1f",
                                execution_id, reason.get("type") if valid_id(reason.get("type")) else "unknown",
                                (time.perf_counter() - started_at) * 1000)
                    raise RelayOutcomeUnknown("VPS execution ended without R2 response")
                if current not in ("QUEUED", "RUNNING", "RETRY_WAIT"):
                    raise RelayOutcomeUnknown(f"VPS invalid execution status {current!r}")
                data = None
                await asyncio.sleep(min(self.poll_interval, max(0, deadline - loop.time())))
            LOG.warning("upload_execution_timeout execution_id=%s error_type=TimeoutError http_status=na elapsed_ms=%.1f",
                        execution_id, (time.perf_counter() - started_at) * 1000)
            raise RelayOutcomeUnknown("VPS execution timeout; R2 result is unknown") from TimeoutError()

        error_type = "na"
        try:
            result = await run()
            outcome = "success" if 200 <= result.status < 300 else "r2_failure"
            return result
        except RelayUnavailable as exc:
            outcome = "safe_direct_fallback"
            error_type = type(exc.__cause__ or exc).__name__
            final_status = getattr(exc, "http_status", None)
            raise
        except asyncio.CancelledError:
            outcome = "cancelled"
            error_type = "CancelledError"
            raise
        except Exception as exc:
            root = exc
            while root.__cause__ is not None:
                root = root.__cause__
            error_type = type(root).__name__
            cause = exc
            while cause is not None:
                if getattr(cause, "http_status", None) is not None:
                    final_status = cause.http_status
                    break
                cause = cause.__cause__
            if isinstance(exc, RelayOutcomeUnknown):
                raise
            raise RelayOutcomeUnknown("unexpected upload relay error") from exc
        finally:
            LOG.log(logging.INFO if outcome == "success" else logging.WARNING,
                    "upload_outcome request_id=%s execution_id=%s outcome=%s error_type=%s "
                    "http_status=%s elapsed_ms=%.1f prepare_retries=%d data_retries=%d "
                    "query_retries=%d r2_attempts=%s recovered=%s remaining_ms=%.1f",
                    prepare["request_id"], execution_id or "unknown", outcome, error_type,
                    final_status if final_status is not None else "na",
                    (time.perf_counter() - started_at) * 1000,
                    retries["prepare"], retries["data"], retries["query"],
                    r2_attempts if r2_attempts is not None else "na", recovery_used,
                    max(0, deadline - loop.time()) * 1000)
