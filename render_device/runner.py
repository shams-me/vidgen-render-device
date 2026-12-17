"""The device loop: poll → download bundle / missing library models / vendor → render → upload the result zip."""
from __future__ import annotations

import hashlib
import logging
import shutil
import threading
import time
from collections import deque
from pathlib import Path

from gpu_agent.bundle import safe_extract
from gpu_agent.cache import LibraryCache
from render_device import __version__

log = logging.getLogger("render_device")

POLL_S = 3.0
MAX_BUNDLE_BYTES = 2 * 1024 ** 3
ERROR_BACKOFF_S = 15.0


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class Runner:
    def __init__(self, client, engine, data_dir: Path, gpu: str = "", gpu_ok: bool = False,
                 progress_every_s: float = 2.0):
        self.client, self.engine = client, engine
        self.data_dir = Path(data_dir)
        self.cache = LibraryCache(self.data_dir / "library-cache")
        self.vendor_root = self.data_dir / "vendor"
        self.jobs_dir = self.data_dir / "jobs"
        self.gpu, self.gpu_ok = gpu, gpu_ok
        self.progress_every_s = progress_every_s
        self.paused = False
        self.state: dict = {"status": "starting", "job": None, "progress": 0, "update_required": None,
                            "last_error": None, "done": 0}
        self.log: deque[str] = deque(maxlen=200)
        self._stop = threading.Event()

    # -- helpers --------------------------------------------------------------------------------
    def _note(self, text: str) -> None:
        log.info(text)
        self.log.append(time.strftime("%H:%M:%S ") + text)

    def vendor_version(self) -> str | None:
        cur = self.vendor_root / "current"
        try:
            return cur.read_text().strip() or None
        except OSError:
            return None

    def vendor_dir(self) -> Path | None:
        v = self.vendor_version()
        return self.vendor_root / v if v and (self.vendor_root / v).is_dir() else None

    def _cache_shas(self) -> list[str]:
        root = self.cache.root
        return sorted(p.stem for p in root.glob("*.glb")) if root.is_dir() else []

    def _get_vendor(self, vendor: dict) -> None:
        version = vendor["version"]
        dest = self.vendor_root / version
        if not dest.is_dir():
            self._note(f"Downloading the Studio libraries ({version[:8]})…")
            tar = self.data_dir / "tmp" / "vendor.tar.gz"
            self.client.download(vendor["url"], tar)
            tmp = self.vendor_root / f".{version}.tmp"
            shutil.rmtree(tmp, ignore_errors=True)
            safe_extract(tar, tmp, MAX_BUNDLE_BYTES)
            tmp.replace(dest)
            tar.unlink(missing_ok=True)
        (self.vendor_root / "current").write_text(version)

    def _get_library(self, missing: list[dict]) -> None:
        self.cache.root.mkdir(parents=True, exist_ok=True)
        for item in missing:
            target = self.cache.path(item["sha256"])
            if target.is_file():
                continue
            tmp = self.data_dir / "tmp" / f"{item['sha256']}.glb"
            self.client.download(item["url"], tmp)
            if _sha(tmp) != item["sha256"]:
                tmp.unlink(missing_ok=True)
                raise RuntimeError("A 3D model arrived damaged — will retry")
            tmp.replace(target)

    # -- one step -------------------------------------------------------------------------------
    def tick(self) -> str:
        """One poll; renders the job if there is one. → idle | paused | update_required | done | cancelled | failed."""
        res = self.client.poll({"gpu_ok": self.gpu_ok, "gpu": self.gpu, "version": __version__,
                                "paused": self.paused, "vendor_version": self.vendor_version(),
                                "cache_shas": self._cache_shas()})
        if res.get("update_required"):
            self.state.update(status="update required", update_required=res["update_required"])
            return "update_required"
        job = res.get("job")
        if not job:
            self.state.update(status="paused" if self.paused else "waiting for work", job=None, progress=0)
            return "paused" if self.paused else "idle"
        return self._run(job)

    def _run(self, job: dict) -> str:
        jid = job["id"]
        jdir = self.jobs_dir / jid
        shutil.rmtree(jdir, ignore_errors=True)
        jdir.mkdir(parents=True)
        self.state.update(status="rendering", job=jid, progress=0)
        self._note(f"Job {jid[:8]}: downloading the scene")
        stop = threading.Event()
        last = [0.0]

        def report(frac: float, state: str = "rendering", force: bool = False) -> None:
            pct = round(max(0.0, min(1.0, float(frac))) * 100, 1)
            self.state["progress"] = pct
            now = time.monotonic()
            if force or now - last[0] >= self.progress_every_s:
                last[0] = now
                try:
                    if self.client.progress(jid, pct, state):
                        stop.set()
                except Exception as e:  # noqa: BLE001 — a hiccup must not kill the render
                    self._note(f"progress not sent: {e}")
        try:
            if job.get("vendor"):
                self._get_vendor(job["vendor"])
            self._get_library(job.get("library_missing") or [])
            tar = self.client.download(job["bundle_url"], jdir / "bundle.tar.gz")
            safe_extract(tar, jdir / "bundle", MAX_BUNDLE_BYTES)
            if job.get("library"):
                self.cache.place(jdir / "bundle", job["library"])
            report(0, force=True)
            if stop.is_set():
                raise RuntimeError("stopped")
            self._note(f"Job {jid[:8]}: rendering")
            result = self.engine.render(jdir, job["spec"], report, stop.is_set)
            if stop.is_set():
                raise RuntimeError("stopped")
            report(1, "uploading", force=True)
            self._note(f"Job {jid[:8]}: uploading the video")
            self.client.upload_result(jid, Path(result))
            self.state["done"] += 1
            self._note(f"Job {jid[:8]}: done")
            return "done"
        except Exception as e:  # noqa: BLE001
            if stop.is_set():
                self._note(f"Job {jid[:8]}: stopped on the site")
                return "cancelled"
            self._note(f"Job {jid[:8]}: failed — {e}")
            self.state["last_error"] = str(e)[:300]
            try:
                self.client.fail(jid, str(e))
            except Exception:  # noqa: BLE001
                pass
            return "failed"
        finally:
            shutil.rmtree(jdir, ignore_errors=True)
            self.state.update(job=None, progress=0)

    def run_forever(self) -> None:
        while not self._stop.is_set():
            try:
                outcome = self.tick()
                self.state["last_error"] = None if outcome != "failed" else self.state["last_error"]
                wait = 0 if outcome in ("done", "cancelled", "failed") else POLL_S
            except Exception as e:  # noqa: BLE001 — network down, server restarting…
                self.state.update(status="can't reach the site", last_error=str(e)[:300])
                self._note(f"Can't reach the site: {e}")
                wait = ERROR_BACKOFF_S
            self._stop.wait(wait)

    def stop(self) -> None:
        self._stop.set()
