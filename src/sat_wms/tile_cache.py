"""Disk-based tile cache for WMTS rendered tiles."""
import heapq
import os
import re
import tempfile
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

_SAFE_NAME = re.compile(r"^[A-Za-z0-9_\-]+$")


def _is_safe(*names: str) -> bool:
    """Return True if every name matches the safe-name allowlist (alphanumerics, _, -)."""
    return all(_SAFE_NAME.match(n) for n in names)


class TileCache:
    """Cache rendered WMTS tiles to disk.

    Disabled when cache_dir is empty.  When max_size_mb > 0, the cache evicts the
    least-recently-used tiles (by mtime) to stay within the size limit.
    """

    def __init__(self, cache_dir: str, ttl_days: int = 7, max_size_mb: int = 0):
        """Initialise with a cache directory, TTL in days, and optional size cap in MB."""
        self._dir = cache_dir
        self._ttl_seconds = ttl_days * 86400
        self._max_size_bytes = max_size_mb * 1024 * 1024

    def _path(self, layer: str, tms_id: str, z: int, y: int, x: int,
               time_bucket: str, ext: str) -> Path:
        return Path(self._dir) / layer / tms_id / str(z) / str(y) / f"{x}_{time_bucket}.{ext}"

    def get(self, layer: str, tms_id: str, z: int, y: int, x: int,
            time_bucket: str, ext: str) -> bytes | None:
        """Return cached tile bytes or None (cache miss, expired, disabled, or unsafe name).

        Updates mtime on a hit so that eviction uses true last-access order (LRU).
        """
        if not self._dir or not _is_safe(layer, tms_id):
            return None
        p = self._path(layer, tms_id, z, y, x, time_bucket, ext)
        if not p.exists():
            return None
        age = time.time() - p.stat().st_mtime
        if age > self._ttl_seconds:
            p.unlink(missing_ok=True)
            return None
        try:
            data = p.read_bytes()
            p.touch()
            return data
        except FileNotFoundError:
            return None

    def put(self, layer: str, tms_id: str, z: int, y: int, x: int,
            time_bucket: str, ext: str, data: bytes) -> None:
        """Write tile bytes to disk atomically, then evict LRU tiles if over the size cap."""
        if self.write(layer, tms_id, z, y, x, time_bucket, ext, data):
            self.keep_within_limit(len(data))

    def write(self, layer: str, tms_id: str, z: int, y: int, x: int,
              time_bucket: str, ext: str, data: bytes) -> bool:
        """Write tile bytes to disk atomically, and tell whether `keep_within_limit` is to be called for them.

        This is the quick half of `put`. The other half can take long on a large cache (it walks the
        directory now and then), so a server calls it where it holds up nobody.
        """
        if not self._dir or not _is_safe(layer, tms_id):
            return False
        p = self._path(layer, tms_id, z, y, x, time_bucket, ext)
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=p.parent, suffix=".tmp")
        try:
            os.write(fd, data)
            os.close(fd)
            os.replace(tmp, p)
        except Exception:
            os.close(fd)
            Path(tmp).unlink(missing_ok=True)
            raise
        return bool(self._max_size_bytes)

    def keep_within_limit(self, written: int, written_at: float | None = None) -> None:
        """Account for the bytes just written and delete least-recently-used tiles while over the size cap.

        `written_at` is the `time.monotonic()` of the write, for a caller that does not call this right
        after it: bytes written before the cache was last measured are in that measure already.

        The directory is only walked to (re)measure the cache: on first use, every
        `_RESCAN_SECONDS` (other processes may share the directory), and when the remembered
        oldest tiles run out. Between walks the size is kept up to date from the writes.
        """
        usage = _USAGE.get(self._dir)
        if usage is None or time.monotonic() - usage.measured_at > _RESCAN_SECONDS:
            usage = _USAGE[self._dir] = _measure(self._dir)
        elif written_at is None or written_at >= usage.measured_at:
            usage.size += written

        measured_again = False
        while usage.size > self._max_size_bytes:
            if not usage.oldest:
                if measured_again:
                    break
                usage = _USAGE[self._dir] = _measure(self._dir)
                measured_again = True
                continue
            mtime, size, path = usage.oldest.popleft()
            try:
                if path.stat().st_mtime != mtime:
                    continue  # used since it was listed: no longer among the least recently used
                path.unlink()
            except FileNotFoundError:
                pass
            usage.size -= size


@dataclass
class _Usage:
    """What is known about a cache directory since it was last walked."""

    size: int
    oldest: deque
    measured_at: float


# Per cache directory: TileCache objects are short-lived (one per request), the bookkeeping is not.
_USAGE: dict[str, _Usage] = {}

# How long the size of a cache directory is trusted before it is measured again.
_RESCAN_SECONDS = 600

# How many of the least-recently-used tiles are remembered from a walk, as candidates for eviction.
_REMEMBERED_OLDEST = 10_000


def _measure(cache_dir: str) -> _Usage:
    total, entries = _scan(Path(cache_dir))
    return _Usage(size=total, oldest=deque(heapq.nsmallest(_REMEMBERED_OLDEST, entries, key=lambda e: e[:2])),
                  measured_at=time.monotonic())


def _scan(root: Path) -> tuple[int, list]:
    """Walk the cache directory: return its total size and its (mtime, size, path) entries."""
    entries = []
    total = 0
    for f in root.rglob("*"):
        if not f.is_file() or f.suffix == ".tmp":
            continue
        try:
            st = f.stat()
        except FileNotFoundError:
            continue
        entries.append((st.st_mtime, st.st_size, f))
        total += st.st_size
    return total, entries
