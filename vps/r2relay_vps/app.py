"""Authenticated VPS cache negotiation and R2 execution API."""
from __future__ import annotations

import asyncio
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from starlette.requests import ClientDisconnect
from pydantic import BaseModel, Field

from .cache import CacheStore, MD5_PATTERN, UploadTiming
from .config import DownloadSettings, load_download_settings
from .downloads import DownloadError, DownloadManager
from .worker import R2Worker

LOG = logging.getLogger('r2relay.vps')
DEFAULT_DATA_IDLE_TIMEOUT_SECONDS = 5


class DataBodyIdleTimeout(Exception):
    """The DATA body made no progress within its independent idle budget."""


async def _body_with_idle_timeout(chunks, seconds: int):
    """Limit only reads; empty chunks do not reset the progress budget."""
    iterator = aiter(chunks)
    while True:
        try:
            async with asyncio.timeout(seconds):
                while True:
                    chunk = await anext(iterator)
                    if chunk:
                        break
        except StopAsyncIteration:
            return
        except TimeoutError as exc:
            raise DataBodyIdleTimeout() from exc
        # Do not keep the timer active during cache writes/flush/fsync.
        yield chunk


def _configure_business_logging() -> None:
    """Use the server's existing handlers; do not reconfigure the root logger."""
    server = logging.getLogger("uvicorn")
    if not server.handlers:
        # Embedded ASGI callers own their logging configuration.
        return
    for name in ("r2relay.vps", "r2relay.worker"):
        logger = logging.getLogger(name)
        if not logger.handlers and logger.level == logging.NOTSET and logger.propagate:
            logger.handlers = list(server.handlers)
            logger.setLevel(logging.INFO)
            logger.propagate = False
    # HTTP client INFO/DEBUG can include signed URLs; business logs are redacted.
    for name in ("httpx", "httpcore"):
        logger = logging.getLogger(name)
        if logger.getEffectiveLevel() < logging.WARNING:
            logger.setLevel(logging.WARNING)


class R2Request(BaseModel):
    method: str
    url: str
    headers: list[tuple[str, str]] = Field(default_factory=list)


class Prepare(BaseModel):
    schema_version: int = 1
    request_id: str
    md5: str
    size: int = Field(ge=0)
    r2_request: R2Request


class DownloadCreate(BaseModel):
    schema_version: int = 1
    request_id: str
    url: str
    headers: list[tuple[str, str]] = Field(default_factory=list)


class State:
    def __init__(self, store: CacheStore, token: str, worker: R2Worker):
        self.store = store
        self.token = token
        self.worker = worker
        self.transfers: dict[str, tuple[str, Prepare, float]] = {}
        self.executions: dict[str, dict] = {}
        self.tasks: set[asyncio.Task] = set()
        self.receiving: set[str] = set()
        self.metrics = {
            "prepare_hit": 0, "prepare_miss": 0, "staged_bytes": 0,
            "r2_executions_finished": 0, "r2_attempts": 0,
            "r2_success": 0, "r2_failed": 0, "cache_unavailable": 0,
        }
        self.max_executions = int(os.environ.get("R2_RELAY_MAX_EXECUTIONS", "512"))
        self.max_concurrent = int(os.environ.get("R2_RELAY_MAX_CONCURRENT", "16"))
        self.execution_ttl = int(os.environ.get("R2_RELAY_EXECUTION_TTL", "900"))
        self.data_idle_timeout_seconds = int(os.environ.get(
            "R2_RELAY_DATA_IDLE_TIMEOUT_SECONDS", str(DEFAULT_DATA_IDLE_TIMEOUT_SECONDS)
        ))
        if self.data_idle_timeout_seconds < 1:
            raise ValueError("R2_RELAY_DATA_IDLE_TIMEOUT_SECONDS must be a positive integer")
        self.semaphore = asyncio.Semaphore(self.max_concurrent)
        # Cap retained base64 response payloads independently of execution count.
        self.max_retained_result_bytes = int(
            os.environ.get("R2_RELAY_MAX_RETAINED_RESULT_BYTES", str(64 * 1024 * 1024))
        )
        self.retained_result_bytes = 0
        self.retained_sizes: dict[int, int] = {}

    def prune(self):
        now = time.time()
        expired = [key for key, record in self.executions.items()
                   if record["status"] in ("FAILED", "SUCCEEDED")
                   and now - record.get("finished_at", now) >= self.execution_ttl]
        for key in expired:
            item = self.executions.pop(key, None)
            if item is not None:
                self.retained_result_bytes -= self.retained_sizes.pop(id(item), 0)
        stale = [key for key, (_execution_id, _p, created) in self.transfers.items()
                 if now - created >= self.execution_ttl and key not in self.receiving]
        for key in stale:
            execution_id, _p, _created = self.transfers.pop(key)
            record = self.executions.get(execution_id)
            if (record and record["status"] == "QUEUED"
                    and record.get("upload_phase") != "STAGED"):
                record["status"] = "FAILED"
                record["finished_at"] = now
                record["relay_error"] = {"type": "TransferExpired", "message": "no body uploaded before TTL"}

    async def run(self, record: dict, path: Path):
        async with self.semaphore:
            try:
                await self.worker.execute(record, path)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                record["status"] = "FAILED"
                record["relay_error"] = {"type": type(exc).__name__, "message": "R2 worker failed"}
            finally:
                # A full response body can be up to 8 MiB. Without a separate
                # retention budget, 512 terminal records could exhaust VPS RAM.
                upstream = record.get("upstream_response")
                retained = len(upstream.get("body_base64", "")) if upstream else 0
                if retained and self.retained_result_bytes + retained > self.max_retained_result_bytes:
                    record.pop("upstream_response", None)
                    record["status"] = "FAILED"
                    record["relay_error"] = {
                        "type": "ResultMemoryBudgetExceeded",
                        "message": "R2 result cannot be safely retained",
                    }
                else:
                    self.retained_result_bytes += retained
                    self.retained_sizes[id(record)] = retained
                record["finished_at"] = time.time()
                self.metrics["r2_executions_finished"] += 1
                self.metrics["r2_attempts"] += record.get("attempts", 0)
                if record["status"] == "SUCCEEDED":
                    self.metrics["r2_success"] += 1
                else:
                    self.metrics["r2_failed"] += 1

    def fail_before_worker(self, execution_id: str, reason: str, *, error_type: str | None = None):
        """Terminalize an execution known not to have scheduled a worker.

        This is deliberately not a cache-rejection proof for direct fallback.
        """
        record = self.executions[execution_id]
        record["status"] = "FAILED"
        if record["request"].get("schema_version") == 2:
            record["upload_phase"] = "FAILED"
        record["relay_error"] = {"type": reason, "message": "execution could not start"}
        record["finished_at"] = time.time()
        LOG.warning("upload_start_failed execution_id=%s error_type=%s reason=%s",
                    execution_id, error_type or reason, reason)

    def start(self, execution_id: str):
        record = self.executions[execution_id]
        record["execution_id"] = execution_id
        try:
            entry = self.store.get(record["request"]["md5"])
            if entry is None:
                self.fail_before_worker(execution_id, "CacheUnavailable")
                return
            coroutine = self.run(record, entry.path)
            try:
                task = asyncio.create_task(coroutine)
            except Exception:
                coroutine.close()
                raise
        except Exception as exc:
            self.fail_before_worker(execution_id, "WorkerStartFailed",
                                    error_type=type(exc).__name__)
            return
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)


def create_app(store: CacheStore | None = None, token: str | None = None,
               r2_transport: httpx.AsyncBaseTransport | None = None,
               retry_delays: tuple[float, ...] = (2, 4, 8),
               download_transport: httpx.AsyncBaseTransport | None = None,
               download_settings: DownloadSettings | None = None,
               download_root: Path | None = None,
               download_config_path: Path | None = None,
               download_override_path: Path | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        _configure_business_logging()
        task = asyncio.create_task(_cleanup_loop(app.state.relay))
        try:
            yield
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            active = list(app.state.relay.tasks)
            for running in active:
                running.cancel()
            if active:
                await asyncio.gather(*active, return_exceptions=True)
            await app.state.downloads.close()

    app = FastAPI(title="R2 Relay VPS", lifespan=lifespan)
    cache_store = store or CacheStore(Path(os.environ.get("R2_RELAY_CACHE_DIR", "/var/lib/r2-relay/cache")))
    state = State(cache_store,
                  token if token is not None else os.environ.get("R2_RELAY_TOKEN", ""),
                  R2Worker(transport=r2_transport, delays=retry_delays))
    if not state.token:
        raise RuntimeError("R2_RELAY_TOKEN must be configured")
    settings = download_settings or load_download_settings(
        download_config_path, download_override_path
    )
    downloads = DownloadManager(
        download_root or Path("/var/lib/r2-relay/downloads"), settings,
        transport=download_transport,
    )
    state.downloads = downloads
    app.state.downloads = downloads
    app.state.relay = state

    def authorize(authorization: str | None):
        if not authorization or not secrets.compare_digest(authorization, f"Bearer {state.token}"):
            raise HTTPException(status_code=401, detail="unauthorized")

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok", "download_enabled": settings.enabled}

    # Dedicated network benchmark sink: authenticated, bounded, streamed and discarded.
    bench_max_bytes = int(os.environ.get("R2_RELAY_BENCH_MAX_BYTES", str(32 * 1024 * 1024)))
    bench_semaphore = asyncio.Semaphore(
        int(os.environ.get("R2_RELAY_BENCH_MAX_CONCURRENT", "4"))
    )

    @app.put("/v1/bench/sink")
    async def benchmark_sink(request: Request,
                             authorization: str | None = Header(default=None)):
        authorize(authorization)
        raw_length = request.headers.get("content-length")
        try:
            expected = int(raw_length) if raw_length is not None else -1
        except ValueError:
            expected = -1
        if expected < 0 or expected > bench_max_bytes:
            raise HTTPException(status_code=413, detail="invalid or excessive benchmark body size")

        async with bench_semaphore:
            started = time.perf_counter()
            received = 0
            async for chunk in request.stream():
                received += len(chunk)
                if received > expected or received > bench_max_bytes:
                    raise HTTPException(status_code=413, detail="benchmark body exceeds declared size")
            elapsed = time.perf_counter() - started
            if received != expected:
                raise HTTPException(status_code=400, detail="benchmark body length mismatch")
        mbps = (received * 8 / elapsed / 1_000_000) if elapsed > 0 else 0.0
        return {"status": "received_and_discarded", "received_bytes": received,
                "server_elapsed_ms": round(elapsed * 1000, 2),
                "server_mbps": round(mbps, 2)}

    @app.post("/v1/parts/prepare")
    async def prepare(p: Prepare, replay_only: bool = False,
                      authorization: str | None = Header(default=None)):
        authorize(authorization)
        if p.schema_version not in (1, 2) or not MD5_PATTERN.fullmatch(p.md5):
            raise HTTPException(status_code=400, detail="invalid schema or md5")
        max_part_bytes = int(os.environ.get("R2_RELAY_MAX_PART_BYTES", str(512 * 1024 * 1024)))
        if p.size > max_part_bytes:
            raise HTTPException(status_code=413, detail="part exceeds configured maximum")
        try:
            u = urlsplit(p.r2_request.url)
            query = parse_qs(u.query)
            valid_port = u.port in (None, 443)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid R2 UploadPart URL") from exc
        if (p.r2_request.method != "PUT" or u.scheme != "https" or not valid_port
                or not u.hostname or not u.hostname.endswith(".r2.cloudflarestorage.com")
                or u.hostname == ".r2.cloudflarestorage.com"
                or "uploadId" not in query or "partNumber" not in query):
            raise HTTPException(status_code=400, detail="invalid R2 UploadPart target")
        signed_host = [v for k, v in p.r2_request.headers if k.lower() == "host"]
        if signed_host and any(v.lower() != u.hostname.lower() for v in signed_host):
            raise HTTPException(status_code=400, detail="signed host mismatch")
        state.prune()
        if p.schema_version == 2:
            # Replay-only must never create a task, including after restart/TTL.
            for record in state.executions.values():
                previous = record["request"]
                if previous.get("schema_version") == 2 and previous["request_id"] == p.request_id:
                    if previous != p.model_dump():
                        raise HTTPException(status_code=409, detail="request_id conflict")
                    if "prepare_reply" not in record:
                        raise HTTPException(status_code=409, detail="original prepare failed")
                    return record["prepare_reply"]
            if replay_only:
                raise HTTPException(status_code=409, detail="original execution unavailable")
        if len(state.executions) >= state.max_executions or len(state.transfers) >= state.max_executions:
            # Explicit pre-admission refusal, not a generic proxy 503.
            headers = {"X-R2-Relay-Not-Admitted": p.request_id} if (
                p.schema_version == 2 and 1 <= len(p.request_id) <= 128
                and all(c.isascii() and (c.isalnum() or c in "_-") for c in p.request_id)
            ) else None
            raise HTTPException(status_code=503, detail="VPS execution capacity reached",
                                headers=headers)
        execution_id = secrets.token_urlsafe(20)
        state.executions[execution_id] = {
            "status": "QUEUED", "attempts": 0, "request": p.model_dump(), "created_at": time.time()
        }
        try:
            cached = state.store.get(p.md5)
        except Exception as exc:
            state.fail_before_worker(execution_id, "PrepareCacheLookupFailed",
                                     error_type=type(exc).__name__)
            raise HTTPException(status_code=500, detail="prepare cache lookup failed") from exc
        if cached is not None:
            state.metrics["prepare_hit"] += 1
            LOG.info("prepare HIT md5=%s size=%s execution=%s",
                     p.md5, p.size, execution_id)
            reply = {"status": "HIT", "execution_id": execution_id}
            if p.schema_version == 2:
                state.executions[execution_id].update(prepare_reply=reply, upload_phase="STAGED")
            state.start(execution_id)
            return reply
        state.metrics["prepare_miss"] += 1
        LOG.info("prepare MISS md5=%s size=%s execution=%s",
                 p.md5, p.size, execution_id)
        transfer_id = secrets.token_urlsafe(20)
        state.transfers[transfer_id] = (execution_id, p, time.time())
        reply = {"status": "MISS", "transfer_id": transfer_id, "execution_id": execution_id}
        if p.schema_version == 2:
            state.executions[execution_id].update(prepare_reply=reply, upload_phase="AWAITING_DATA")
        return reply

    @app.put("/v1/parts/data/{transfer_id}")
    async def upload_data(transfer_id: str, request: Request,
                          authorization: str | None = Header(default=None),
                          x_content_md5_hex: str | None = Header(default=None)):
        authorize(authorization)
        item = state.transfers.get(transfer_id)
        if item is None:
            raise HTTPException(status_code=404, detail="unknown transfer")
        execution_id, p, _created = item
        if x_content_md5_hex != p.md5:
            raise HTTPException(status_code=400, detail="md5 metadata mismatch")
        record = state.executions.get(execution_id)
        retry_protocol = p.schema_version == 2
        if retry_protocol:
            if record is None:
                raise HTTPException(status_code=404, detail="unknown execution")
            if record["upload_phase"] == "STAGED":
                return {"status": "STAGED", "md5": p.md5, "size": p.size,
                        "execution_id": execution_id}
            if record["upload_phase"] == "FAILED":
                if (record["status"] == "FAILED" and record.get("attempts") == 0
                        and record.get("relay_error", {}).get("type") == "CacheStorageUnavailable"
                        and record.get("upstream_response") is None):
                    raise HTTPException(status_code=507, detail="VPS cache unavailable",
                                        headers={"X-R2-Relay-Cache-Rejected": execution_id})
                raise HTTPException(status_code=409, detail="execution failed before worker")
            if transfer_id in state.receiving:
                raise HTTPException(status_code=409, detail="transfer already receiving")
            state.receiving.add(transfer_id)
            record["upload_phase"] = "RECEIVING"
        received_at = time.perf_counter()
        timing = UploadTiming(started=received_at)
        prepare_to_data_ms = (time.time() - _created) * 1000
        staged = False
        body = _body_with_idle_timeout(request.stream(), state.data_idle_timeout_seconds)
        try:
            if retry_protocol:
                remaining = state.execution_ttl - (time.time() - _created)
                if remaining <= 0:
                    raise TimeoutError()
                with timing.activate():
                    async with asyncio.timeout(remaining):
                        entry = await state.store.put(p.md5, body, p.size)
            else:
                with timing.activate():
                    entry = await state.store.put(p.md5, body, p.size)
            staged = True
        except DataBodyIdleTimeout as exc:
            # CacheStore has already unwound and removed its partial file.
            # Keep v2 replayable; the existing finally releases RECEIVING.
            LOG.warning(
                "upload_data_idle_timeout execution_id=%s error_type=%s http_status=408 "
                "idle_timeout_seconds=%d received_bytes=%d expected_bytes=%d elapsed_ms=%.1f",
                execution_id, type(exc).__name__, state.data_idle_timeout_seconds,
                timing.bytes_received, p.size, (time.perf_counter() - received_at) * 1000,
            )
            raise HTTPException(status_code=408, detail="DATA body idle timeout") from exc
        except TimeoutError as exc:
            if retry_protocol:
                record["status"] = "FAILED"
                record["upload_phase"] = "FAILED"
                record["finished_at"] = time.time()
                record["relay_error"] = {"type": "TransferExpired", "message": "transfer receive timeout"}
                state.transfers.pop(transfer_id, None)
            LOG.warning("upload_receive_timeout execution_id=%s error_type=%s http_status=408 elapsed_ms=%.1f",
                        execution_id, type(exc).__name__, (time.perf_counter() - received_at) * 1000)
            raise HTTPException(status_code=408, detail="transfer receive timeout") from exc
        except ClientDisconnect as exc:
            # The cache discards partial bodies; v2 retains the transfer for replay.
            raise HTTPException(status_code=408, detail="client disconnected") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except OSError as exc:
            state.metrics["cache_unavailable"] += 1
            LOG.warning("cache failure md5=%s execution_id=%s error_type=%s http_status=507 elapsed_ms=%.1f",
                        p.md5, execution_id, type(exc).__name__, (time.perf_counter() - received_at) * 1000)
            # No R2 worker has been started. HTTP 507 explicitly authorizes
            # local direct fallback without a competing upload.
            record = state.executions.get(execution_id)
            if record is not None:
                record["status"] = "FAILED"
                if retry_protocol:
                    record["upload_phase"] = "FAILED"
                record["finished_at"] = time.time()
                record["relay_error"] = {
                    "type": "CacheStorageUnavailable", "message": "VPS cache unavailable"
                }
            raise HTTPException(status_code=507, detail="VPS cache unavailable",
                                headers={"X-R2-Relay-Cache-Rejected": execution_id}) from exc
        finally:
            LOG.info(
                "upload_data_timing execution_id=%s outcome=%s cache_mode=%s "
                "expected_bytes=%d received_bytes=%d chunks=%d "
                "prepare_to_data_ms=%.1f first_body_ms=%.1f last_body_ms=%.1f "
                "body_eof_ms=%.1f read_wait_ms=%.1f max_read_wait_ms=%.1f "
                "setup_ms=%.1f write_ms=%.1f flush_ms=%.1f file_fsync_ms=%.1f "
                "dir_fsync_ms=%.1f total_ms=%.1f",
                execution_id, "staged" if staged else "not_staged", timing.cache_mode,
                p.size, timing.bytes_received, timing.chunks,
                prepare_to_data_ms, timing.first_ms, timing.last_ms, timing.eof_ms,
                timing.durations.get("read_wait", 0.0), timing.max_read_wait_ms,
                timing.durations.get("setup", 0.0), timing.durations.get("write", 0.0),
                timing.durations.get("flush", 0.0), timing.durations.get("file_fsync", 0.0),
                timing.durations.get("dir_fsync", 0.0),
                (time.perf_counter() - received_at) * 1000,
            )
            if retry_protocol:
                state.receiving.discard(transfer_id)
                if record["upload_phase"] == "RECEIVING":
                    record["upload_phase"] = "AWAITING_DATA"
            else:
                state.transfers.pop(transfer_id, None)
                # Legacy v1 consumes the transfer on failure; it cannot replay.
                if not staged and record is not None and record["status"] == "QUEUED":
                    state.fail_before_worker(execution_id, "LegacyTransferFailed")
        # No await between staging and starting: only one worker per execution.
        if retry_protocol:
            record["upload_phase"] = "STAGED"
        state.metrics["staged_bytes"] += entry.size
        LOG.info("staged md5=%s size=%s execution=%s",
                 p.md5, entry.size, execution_id)
        state.start(execution_id)
        return {"status": "STAGED", "md5": entry.md5, "size": entry.size,
                "execution_id": execution_id}

    @app.post("/v1/downloads", status_code=202)
    async def create_download(p: DownloadCreate, authorization: str | None = Header(default=None)):
        authorize(authorization)
        if p.schema_version != 1:
            raise HTTPException(status_code=400, detail="unsupported download schema_version")
        try:
            task = await downloads.create(p.request_id, p.url, p.headers)
        except DownloadError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"task_id": task.task_id, "status": task.status, "request_id": task.request_id}

    @app.get("/v1/downloads/{task_id}")
    async def download_manifest(task_id: str, authorization: str | None = Header(default=None)):
        authorize(authorization)
        try:
            return downloads.manifest(downloads.get(task_id))
        except DownloadError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    @app.get("/v1/downloads/{task_id}/parts/{part_number}")
    async def download_part(task_id: str, part_number: int,
                            authorization: str | None = Header(default=None)):
        authorize(authorization)
        try:
            task, path, part = await downloads.acquire_part(task_id, part_number)
        except DownloadError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        return StreamingResponse(
            downloads.stream_file(task, path),
            media_type="application/octet-stream",
            headers={
                "Content-Length": str(part["size"]),
                "X-Part-SHA256": part["sha256"],
                "X-Part-Number": str(part["part_number"]),
            },
        )

    @app.get("/v1/downloads/{task_id}/body")
    async def download_body(task_id: str, authorization: str | None = Header(default=None)):
        authorize(authorization)
        try:
            task, path = await downloads.acquire_body(task_id)
        except DownloadError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        return StreamingResponse(
            downloads.stream_file(task, path),
            media_type="application/octet-stream",
            headers={"Content-Length": str(task.total_size)},
        )

    @app.delete("/v1/downloads/{task_id}")
    async def delete_download(task_id: str, authorization: str | None = Header(default=None)):
        authorize(authorization)
        await downloads.delete(task_id)
        return {"status": "DELETED", "task_id": task_id}

    @app.get("/v1/metrics")
    async def metrics(authorization: str | None = Header(default=None)):
        authorize(authorization)
        state.prune()
        return {
            **state.metrics,
            "cache_entry_count": len(state.store.entries),
            "retained_result_bytes": state.retained_result_bytes,
            "execution_record_count": len(state.executions),
            "active_execution_count": sum(
                1 for item in state.executions.values()
                if item["status"] in ("QUEUED", "RUNNING", "RETRY_WAIT")
            ),
            "downloads": downloads.metrics(),
        }

    @app.get("/v1/executions/{execution_id}")
    async def execution(execution_id: str, authorization: str | None = Header(default=None)):
        authorize(authorization)
        result = state.executions.get(execution_id)
        if result is None:
            raise HTTPException(status_code=404, detail="unknown execution")
        return {k: v for k, v in result.items() if k not in ("request", "prepare_reply")} | {"execution_id": execution_id}

    return app


async def _cleanup_loop(state: State) -> None:
    while True:
        await asyncio.sleep(1)
        state.store.cleanup()
        state.prune()
        await state.downloads.cleanup()
