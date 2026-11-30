"""MD5-only durable byte cache with fixed 1800-second expiry."""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import tempfile
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator

MD5_PATTERN = re.compile(r"^[0-9a-f]{32}$")


@dataclass(frozen=True)
class CacheEntry:
    md5: str
    path: Path
    size: int
    created_at: float

    @property
    def expires_at(self) -> float:
        return self.created_at + 1800


@dataclass
class UploadTiming:
    """Per-DATA attempt timing; no request content or credentials retained."""
    started: float = field(default_factory=time.perf_counter)
    bytes_received: int = 0
    chunks: int = 0
    first_ms: float = -1.0
    last_ms: float = -1.0
    eof_ms: float = -1.0
    max_read_wait_ms: float = 0.0
    cache_mode: str = "unknown"
    durations: dict[str, float] = field(default_factory=dict)

    @contextmanager
    def activate(self):
        token = _upload_timing.set(self)
        try:
            yield
        finally:
            _upload_timing.reset(token)

    @contextmanager
    def measure(self, name: str):
        start = time.perf_counter()
        try:
            yield
        finally:
            elapsed = (time.perf_counter() - start) * 1000
            self.durations[name] = self.durations.get(name, 0.0) + elapsed
            if name == "read_wait":
                self.max_read_wait_ms = max(self.max_read_wait_ms, elapsed)

    async def observe(self, chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        iterator = aiter(chunks)
        while True:
            try:
                with self.measure("read_wait"):
                    chunk = await anext(iterator)
            except StopAsyncIteration:
                self.eof_ms = (time.perf_counter() - self.started) * 1000
                return
            if chunk:
                now = (time.perf_counter() - self.started) * 1000
                if self.chunks == 0:
                    self.first_ms = now
                self.last_ms = now
                self.chunks += 1
                self.bytes_received += len(chunk)
            yield chunk


_upload_timing: ContextVar[UploadTiming | None] = ContextVar("upload_timing", default=None)


class CacheStore:
    """One-process cache index. File mtime records original commit time.

    Incomplete .tmp files never become cache hits. This intentionally does not
    deduplicate two concurrent initial writes of the same MD5.
    """

    def __init__(self, root: Path, *, clock=time.time):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.entries: dict[str, CacheEntry] = {}
        self.rebuild()

    def _path(self, md5: str) -> Path:
        if not MD5_PATTERN.fullmatch(md5):
            raise ValueError("invalid md5")
        return self.root / md5[:2] / f"{md5}.part"

    def _remove(self, entry: CacheEntry) -> None:
        self.entries.pop(entry.md5, None)
        entry.path.unlink(missing_ok=True)

    def get(self, md5: str) -> CacheEntry | None:
        path = self._path(md5)
        entry = self.entries.get(md5)
        if entry is None:
            return None
        if self.clock() >= entry.expires_at or not path.is_file():
            self._remove(entry)
            return None
        return entry

    def rebuild(self) -> None:
        self.entries.clear()
        for path in self.root.glob("*/*.part"):
            try:
                if not MD5_PATTERN.fullmatch(path.stem) or path.parent.name != path.stem[:2]:
                    continue
                stat = path.stat()
                entry = CacheEntry(path.stem, path, stat.st_size, stat.st_mtime)
                if self.clock() >= entry.expires_at:
                    path.unlink(missing_ok=True)
                else:
                    self.entries[entry.md5] = entry
            except FileNotFoundError:
                continue
        # Uncommitted files are never reusable, including after restart.
        for path in self.root.glob("*/*.tmp"):
            path.unlink(missing_ok=True)

    def cleanup(self) -> int:
        count = 0
        for entry in tuple(self.entries.values()):
            if self.clock() >= entry.expires_at:
                self._remove(entry)
                count += 1
        return count

    async def put(self, md5: str, chunks: AsyncIterator[bytes], expected_size: int) -> CacheEntry:
        """Publish only the first complete writer; never reset a live entry's TTL.

        All writers consume and validate the declared request body. We deliberately
        do not hash bytes on the VPS: the local client supplies the MD5 cache key.
        A hard-link publish is atomic and fails if another first writer won.
        """
        timing = _upload_timing.get() or UploadTiming()
        chunks = timing.observe(chunks)
        if expected_size < 0:
            raise ValueError("invalid size")
        path = self._path(md5)

        async def consume() -> None:
            size = 0
            async for chunk in chunks:
                size += len(chunk)
                if size > expected_size:
                    raise ValueError("body exceeds declared length")
            if size != expected_size:
                raise ValueError("body length mismatch")

        existing = self.get(md5)
        if existing is not None:
            timing.cache_mode = "existing"
            await consume()
            return existing

        timing.cache_mode = "new"
        with timing.measure("setup"):
            path.parent.mkdir(parents=True, exist_ok=True)
            min_free = int(os.environ.get("R2_RELAY_MIN_FREE_BYTES", str(128 * 1024 * 1024)))
            if shutil.disk_usage(path.parent).free < expected_size + min_free:
                raise OSError("VPS cache disk space below configured reserve")
            fd, name = tempfile.mkstemp(prefix=f"{md5}-", suffix=".tmp", dir=path.parent)
        tmp = Path(name)
        size = 0
        try:
            with os.fdopen(fd, "wb") as out:
                async for data in chunks:
                    size += len(data)
                    if size > expected_size:
                        raise ValueError("body exceeds declared length")
                    with timing.measure("write"):
                        await asyncio.to_thread(out.write, data)
                if size != expected_size:
                    raise ValueError("body length mismatch")
                with timing.measure("flush"):
                    await asyncio.to_thread(out.flush)
                with timing.measure("file_fsync"):
                    await asyncio.to_thread(os.fsync, out.fileno())
            # A different writer may have committed during our streaming write.
            existing = self.get(md5)
            if existing is not None:
                return existing

            created = self.clock()
            os.utime(tmp, (created, created))
            try:
                # Unlike os.replace(), os.link() cannot overwrite a first writer.
                os.link(tmp, path)
            except FileExistsError:
                existing = self.get(md5)
                if existing is None:
                    # An out-of-band file is not trusted as a valid index entry.
                    raise OSError("cache destination exists without a live index entry")
                return existing
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                with timing.measure("dir_fsync"):
                    os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            entry = CacheEntry(md5, path, size, created)
            self.entries[md5] = entry
            return entry
        finally:
            tmp.unlink(missing_ok=True)
