"""Library model cache: `<work>/library-cache/<sha256>.glb`, keyed by content hash, LRU by mtime.

The server uploads each library model once (PUT /cache/{sha256}); jobs then list `library_cache: [{id, sha256}]` and
`place` links the cached files into the scene at `library/<id>/model.glb`."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

SHA_RE = re.compile(r"^[0-9a-f]{64}$")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_PUT_BYTES = 500 * 1024 * 1024
MAX_CHECK_ITEMS = 500
TMP_MAX_AGE_S = 3600   # an upload temp file older than this was abandoned (agent killed mid-upload)
CHUNK = 1 << 20


class CacheMiss(Exception):
    def __init__(self, sha256: str):
        super().__init__(f"library cache miss: {sha256}")
        self.sha256 = sha256


class TooBig(Exception):
    pass


class HashMismatch(Exception):
    pass


def parse_items(items) -> list[dict]:
    """[{id, sha256}] with both checked; ValueError otherwise (paths are built from these)."""
    if not isinstance(items, list):
        raise ValueError("library_cache must be a list")
    out = []
    for it in items:
        if not isinstance(it, dict):
            raise ValueError("library_cache item must be an object")
        i, h = it.get("id"), it.get("sha256")
        if not isinstance(i, str) or not ID_RE.match(i):
            raise ValueError(f"bad library id: {i!r}")
        if not isinstance(h, str) or not SHA_RE.match(h):
            raise ValueError(f"bad sha256: {h!r}")
        out.append({"id": i, "sha256": h})
    return out


def _file_sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


class LibraryCache:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._evict_lock = threading.Lock()

    def path(self, sha256: str) -> Path:
        if not SHA_RE.match(sha256):
            raise ValueError(f"bad sha256: {sha256!r}")
        return self.root / f"{sha256}.glb"

    def _valid(self, path: Path, sha256: str) -> bool:
        try:
            return _file_sha(path) == sha256
        except OSError:
            return False

    def missing(self, items: list[dict]) -> list[str]:
        if isinstance(items, list) and len(items) > MAX_CHECK_ITEMS:
            raise ValueError(f"at most {MAX_CHECK_ITEMS} items")
        out: list[str] = []
        for it in parse_items(items):
            h = it["sha256"]
            if h not in out and not self.path(h).is_file():
                out.append(h)
        return out

    async def put(self, sha256: str, chunks) -> None:
        """Stream `chunks` (async iterator of bytes) into the cache; hash checked, atomic, temp removed on error."""
        final = self.path(sha256)
        tmp = self.root / f".upload-{uuid.uuid4().hex}.tmp"
        h = hashlib.sha256()
        size = 0
        try:
            with open(tmp, "wb") as f:
                async for chunk in chunks:
                    size += len(chunk)
                    if size > MAX_PUT_BYTES:
                        raise TooBig()
                    h.update(chunk)
                    f.write(chunk)
            if h.hexdigest() != sha256:
                raise HashMismatch()
            try:
                os.replace(tmp, final)
            except PermissionError:   # Windows: the existing copy is open (being hashed / read by a render)
                if not self._valid(final, sha256):
                    raise
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:   # left for the evict sweep
                pass

    def place(self, job_dir: Path, items: list[dict]) -> None:
        """Link (copy fallback) each cached model to `job_dir/library/<id>/model.glb`; CacheMiss if a file is gone
        or no longer matches its hash (then it is deleted)."""
        items = parse_items(items)
        verified: set[str] = set()
        for it in items:
            h = it["sha256"]
            src = self.path(h)
            if h not in verified:
                try:
                    ok = _file_sha(src) == h
                except FileNotFoundError:
                    raise CacheMiss(h)
                if not ok:
                    try:
                        src.unlink(missing_ok=True)
                    except OSError:   # open elsewhere (Windows); the re-upload replaces it or evict drops it
                        pass
                    raise CacheMiss(h)
                verified.add(h)
            dest = Path(job_dir) / "library" / it["id"] / "model.glb"
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.unlink(missing_ok=True)
            try:
                self._link_or_copy(src, dest)
            except FileNotFoundError:   # evicted between the check and the link
                raise CacheMiss(h)
            try:
                os.utime(src)
            except OSError:   # LRU stamp only; never fail a job over it
                pass

    @staticmethod
    def _link_or_copy(src: Path, dest: Path) -> None:
        try:
            os.link(src, dest)
        except FileNotFoundError:
            raise
        except OSError:   # other volume, FS without hard links
            shutil.copyfile(src, dest)

    def evict(self, cap_bytes: int, now: float | None = None) -> int:
        """Delete least recently used models until the cache is ≤ cap_bytes (files that can't be deleted right now,
        e.g. open on Windows, are skipped); also sweeps abandoned upload temp files. Returns models removed."""
        now = time.time() if now is None else now
        with self._evict_lock:
            for t in self.root.glob(".upload-*.tmp"):
                try:
                    if now - t.stat().st_mtime > TMP_MAX_AGE_S:
                        t.unlink()
                except OSError:
                    continue
            files = []
            for p in self.root.glob("*.glb"):
                try:
                    st = p.stat()
                except FileNotFoundError:
                    continue
                files.append((st.st_mtime, st.st_size, p))
            files.sort(key=lambda f: f[0])
            total = sum(f[1] for f in files)
            removed = 0
            for _, size, p in files:
                if total <= cap_bytes:
                    break
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    continue
                total -= size
                removed += 1
            return removed
