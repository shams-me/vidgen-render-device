from __future__ import annotations

import posixpath
import tarfile
from pathlib import Path


class BundleError(Exception):
    pass


def safe_extract(tar_path: Path, dest: Path, max_bytes: int) -> None:
    """Extract regular files/dirs only; reject absolute/.. names, links, devices, oversize."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    total = 0
    try:
        with tarfile.open(tar_path, "r:*") as tar:
            for m in tar:
                name = m.name
                if not name or name.startswith(("/", "\\")) or "\\" in name or (len(name) > 1 and name[1] == ":"):
                    raise BundleError(f"bad member name: {name!r}")
                norm = posixpath.normpath(name)
                if norm == ".." or norm.startswith("../") or norm.startswith("/"):
                    raise BundleError(f"bad member name: {name!r}")
                if not (m.isfile() or m.isdir()):
                    raise BundleError(f"unsupported member type: {name!r}")
                target = (root / norm).resolve()
                if target != root and root not in target.parents:
                    raise BundleError(f"member escapes destination: {name!r}")
                if m.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                total += m.size
                if total > max_bytes:
                    raise BundleError("bundle too big")
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tar.extractfile(m)
                if src is None:
                    raise BundleError(f"unreadable member: {name!r}")
                with src, open(target, "wb") as out:
                    while chunk := src.read(1 << 20):
                        out.write(chunk)
    except (tarfile.TarError, EOFError, OSError) as e:
        raise BundleError(f"bad bundle: {e}") from e
