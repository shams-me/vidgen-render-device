"""html engine — the scene (index.html + window.STUDIO) rendered frame by frame in headless Chromium.

Network is blocked (only file:// loads); the virtual clock in runtime/studio-runtime.js makes every frame a pure
function of its time, so the same t gives byte-identical pictures. Frames are PNG screenshots piped to `encode`.
Uses the sync Playwright API: call from a plain thread (Celery worker thread / CLI), never inside a running loop.
"""
import logging
import math
import os
import signal
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Iterator
from urllib.parse import urlparse
from urllib.request import url2pathname

import psutil

from app.studio.engines.base import RenderError, encode, still_path

log = logging.getLogger(__name__)

_KILL = getattr(signal, "SIGKILL", signal.SIGTERM)   # Windows has no SIGKILL (os.kill → TerminateProcess)

RUNTIME_JS = Path(__file__).resolve().parent.parent / "runtime" / "studio-runtime.js"
VENDOR_DIR = Path(os.environ.get("STUDIO_VENDOR_DIR", "/opt/studio/vendor"))
LIBRARY_DIR = Path(os.environ.get("STUDIO_ASSETS_DIR", "/workspace/studio/assets"))   # shared 3D asset library
STILL_TIMEOUT_S = 120
LAYOUT_TIMEOUT_S = 900
LAYOUT_MAX_SAMPLES = 400

LAUNCH_ARGS = [
    "--allow-file-access-from-files",        # ES modules / fetch between file:// files (vendor/three …)
    "--use-angle=swiftshader",               # WebGL on CPU — same pixels on every machine
    "--enable-unsafe-swiftshader",
    "--font-render-hinting=none",
    "--force-color-profile=srgb",
    "--hide-scrollbars",
    "--mute-audio",
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
    "--disable-backgrounding-occluded-windows",
]

def gpu_launch_args(platform: str | None = None) -> list[str]:
    """Real-GPU Chromium flags: ANGLE on Metal for macOS (render devices on Macs), D3D11 everywhere else (as before)."""
    import sys
    platform = platform or sys.platform
    angle = "metal" if platform == "darwin" else "d3d11"
    args = [a for a in LAUNCH_ARGS if a not in ("--use-angle=swiftshader", "--enable-unsafe-swiftshader")]
    args[1:1] = [f"--use-angle={angle}", "--enable-gpu", "--ignore-gpu-blocklist"]
    return args


GPU_LAUNCH_ARGS = gpu_launch_args()


def launch_args(device: str) -> list[str]:
    if device == "cpu":
        return LAUNCH_ARGS
    if device == "gpu":
        return GPU_LAUNCH_ARGS
    raise ValueError(f"unknown device {device!r} (cpu | gpu)")


_TIMEOUT = "STUDIO_TIMEOUT"
_MISSING = "STUDIO_MISSING"
STOP_POLL_S = 1.0          # watchdog: how often should_stop() is asked while a frame is running
WATCH_TICK_S = 0.2


# ── process watchdog ──
# A scene stuck in synchronous JS (e.g. `while (performance.now() < x)` under the frozen virtual clock) blocks the
# renderer, so neither the JS budget timer nor page.evaluate ever return. The watchdog SIGKILLs this session's
# Chromium process tree (found by a unique marker switch on the browser command line); Playwright then fails the
# pending call and the session maps it to "timed out" / "stopped".

def _proc_table() -> dict[int, tuple[int, str]]:
    """pid → (ppid, cmdline) for all processes (psutil: Linux + Windows)."""
    table = {}
    for p in psutil.process_iter(["pid", "ppid", "cmdline"]):
        try:
            info = p.info
            table[info["pid"]] = (info["ppid"] or 0, " ".join(info["cmdline"] or []))
        except (psutil.Error, OSError):
            continue
    return table


def kill_browser_tree(marker: str) -> int:
    """SIGKILL every process whose command line has `marker` plus all their descendants. Returns count."""
    table = _proc_table()
    roots = {pid for pid, (_, cmd) in table.items() if marker in cmd}
    victims, frontier = set(roots), list(roots)
    while frontier:
        parent = frontier.pop()
        for pid, (ppid, _) in table.items():
            if ppid == parent and pid not in victims:
                victims.add(pid)
                frontier.append(pid)
    for pid in victims:
        try:
            os.kill(pid, _KILL)
        except OSError:
            pass
    return len(victims)


def _url_path(url: str, to_path=url2pathname) -> str:
    """file:// URL → OS path string; url2pathname keeps the Windows drive (`/C:/x` → `C:\\x`), no-op on POSIX."""
    return to_path(urlparse(url).path)


def _file_path(url: str) -> Path | None:
    try:
        return Path(_url_path(url)).resolve()
    except (OSError, ValueError):
        return None


def _link_dir(project_dir: Path, name: str, target: Path) -> None:
    """`<project>/<name>` → `target` (a junction on Windows); nothing when the link / a real dir already exists or
    the target is missing."""
    link = Path(project_dir) / name
    if link.exists() or link.is_symlink() or not target.is_dir():
        return
    try:
        if os.name == "nt":      # symlinks need admin / developer mode on Windows; a junction does not
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
        else:
            link.symlink_to(target, target_is_directory=True)
    except OSError as e:
        log.warning("studio: cannot link %s into %s: %s", name, project_dir, e)


def link_vendor(project_dir: Path, vendor_dir: Path | None = None) -> None:
    """`<project>/vendor` → the vendor dir (default /opt/studio/vendor), so scenes load libraries as `vendor/...`."""
    _link_dir(project_dir, "vendor", Path(vendor_dir) if vendor_dir is not None else VENDOR_DIR)


def link_library(project_dir: Path, library_dir: Path | None = None) -> None:
    """`<project>/library` → the shared asset library (default STUDIO_ASSETS_DIR), so scenes load uploaded assets as
    `library/<id>/model.glb` (+ `library/catalog.json`). A GPU bundle ships a real library/ folder — kept as is."""
    _link_dir(project_dir, "library", Path(library_dir) if library_dir is not None else LIBRARY_DIR)


def _grid(duration: float, step_s: float) -> list[float]:
    """Sample times 0, step, 2·step … < duration (step widened so there are at most LAYOUT_MAX_SAMPLES)."""
    duration = max(0.0, float(duration or 0))
    step = max(float(step_s), duration / LAYOUT_MAX_SAMPLES, 0.05)
    return [round(i * step, 3) for i in range(max(1, math.ceil(duration / step - 1e-9)))]


def _first_line(e: Exception) -> str:
    msg = str(e).strip()
    return msg.splitlines()[0] if msg else repr(e)


class _Session:
    """One browser + page with the scene loaded and set up; `frame(t)` → PNG bytes."""

    def __init__(self, project_dir: Path, width: int, height: int, timeout_s: float,
                 should_stop: Callable[[], bool] | None = None, layout: bool = False,
                 args: list[str] | None = None, vendor_dir: Path | None = None,
                 quality: str = "final", library_dir: Path | None = None):
        self.quality = quality                  # window.STUDIO_QUALITY: preview | final
        self.vendor_dir = Path(vendor_dir) if vendor_dir is not None else None
        self.library_dir = Path(library_dir) if library_dir is not None else LIBRARY_DIR
        self.args = list(LAUNCH_ARGS if args is None else args)
        self.project_dir = Path(project_dir).resolve()
        self.layout = layout                    # record where text lands (runtime layout hooks)
        self.duration = 0.0                     # STUDIO.duration as returned by setup()
        self.should_stop = should_stop
        self.marker = f"--studio-session={uuid.uuid4().hex}"
        self.killed: str | None = None          # "timeout" | "stop" once the watchdog killed the browser
        self._done = threading.Event()
        self._watchdog: threading.Thread | None = None
        self._allowed = [self.project_dir]
        vendor = self.vendor_dir if self.vendor_dir is not None else VENDOR_DIR
        if vendor.is_dir():
            self._allowed.append(vendor.resolve())
        self._library_root = self.library_dir.resolve() if self.library_dir.is_dir() else None
        if self._library_root is not None:
            self._allowed.append(self._library_root)
        # the kit always asks for library/catalog.json: a missing one (no library, or a library dir before its first
        # catalog — the upload endpoint makes .staging first) is answered with [] instead of a failed load
        self._library_catalogs = {self.project_dir / "library" / "catalog.json",
                                  self.library_dir.resolve() / "catalog.json"}
        self.width, self.height = int(width), int(height)
        self.timeout_s = timeout_s
        self.deadline = time.monotonic() + timeout_s
        self.page_errors: list[str] = []
        self.console_errors: list[str] = []
        self.blocked: list[str] = []
        self._pw = self._browser = self.page = None

    # ── lifecycle ──
    def __enter__(self) -> "_Session":
        index = self.project_dir / "index.html"
        if not index.is_file():
            raise RenderError(f"Scene file missing: {index}")
        if self.vendor_dir is None:
            link_vendor(self.project_dir)
        else:
            link_vendor(self.project_dir, self.vendor_dir)
        link_library(self.project_dir, self.library_dir)
        from playwright.sync_api import Error as PwError
        from playwright.sync_api import sync_playwright
        try:
            self._pw = sync_playwright().start()
            try:
                self._browser = self._pw.chromium.launch(headless=True, args=[*self.args, self.marker])
            except PwError as e:
                raise RenderError(f"Chromium failed to start: {_first_line(e)}") from None
            self._watchdog = threading.Thread(target=self._watch, name="studio-render-watchdog", daemon=True)
            self._watchdog.start()
            ctx = self._browser.new_context(
                viewport={"width": self.width, "height": self.height}, device_scale_factor=1,
                reduced_motion="no-preference", color_scheme="light", locale="en-US", timezone_id="UTC",
            )
            if self.layout:
                ctx.add_init_script(script="window.__studioLayoutOn = true;")
            ctx.add_init_script(script=f'window.STUDIO_QUALITY = "{self.quality}";')
            ctx.add_init_script(path=str(RUNTIME_JS))
            ctx.route("**/*", self._route)
            page = ctx.new_page()
            page.on("pageerror", lambda e: self.page_errors.append(str(e)))
            page.on("console", self._console)
            self.page = page
            try:
                page.goto(index.as_uri(), wait_until="load", timeout=self._remaining_ms())
            except PwError as e:
                self._fail(e, "Page load failed")
            self._check()
            try:
                self.duration = float(self._call("__studioSetup") or 0)
            except (TypeError, ValueError):
                self.duration = 0.0
            self._check()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        self._done.set()
        for closer in (self._browser, self._pw):
            if closer is None:
                continue
            try:
                closer.close() if closer is self._browser else closer.stop()
            except Exception:  # noqa: BLE001 — best effort cleanup
                pass
        self._browser = self._pw = self.page = None

    def _watch(self) -> None:
        next_stop_poll = time.monotonic() + STOP_POLL_S
        while not self._done.wait(WATCH_TICK_S):
            now = time.monotonic()
            reason = None
            if now >= self.deadline:
                reason = "timeout"
            elif self.should_stop is not None and now >= next_stop_poll:
                next_stop_poll = now + STOP_POLL_S
                try:
                    if self.should_stop():
                        reason = "stop"
                except Exception:  # noqa: BLE001 — a flaky stop check must not kill the render
                    log.exception("studio: should_stop failed")
            if reason:
                self.killed = reason
                n = kill_browser_tree(self.marker)
                log.warning("studio: render %s — killed %d chromium processes", reason, n)
                return

    # ── page hooks ──
    def _route(self, route) -> None:
        url = route.request.url
        if url.startswith("file://"):
            path = _file_path(url)
            if path is not None and path in self._library_catalogs and not path.is_file():
                route.fulfill(status=200, content_type="application/json", body="[]")   # no catalog = empty library
                return
            if path is not None and self._may_load(path):
                route.continue_()
                return
        self.blocked.append(url)
        route.abort()

    def _may_load(self, path: Path) -> bool:
        """Inside the project / vendor / library; never a hidden (dot) entry of the library (.staging = uploads)."""
        if self._library_root is not None and path.is_relative_to(self._library_root):
            return not any(part.startswith(".") for part in path.relative_to(self._library_root).parts)
        return any(path.is_relative_to(root) for root in self._allowed)

    def _console(self, msg) -> None:
        if msg.type != "error":
            return
        text = msg.text
        if text.startswith("Failed to load resource"):
            try:
                url = (msg.location or {}).get("url") or ""
            except Exception:  # noqa: BLE001 — location is best effort
                url = ""
            if url:
                text = f"{text} ({self._shown_url(url)})"
        self.console_errors.append(text)

    def _shown_url(self, url: str) -> str:
        """A failed load's URL as the scene names it: project-relative, else vendor/…, else the raw URL."""
        path = _file_path(url) if url.startswith("file://") else None
        if path is not None:
            if path.is_relative_to(self.project_dir):
                return path.relative_to(self.project_dir).as_posix()
            vendor = (self.vendor_dir if self.vendor_dir is not None else VENDOR_DIR).resolve()
            if path.is_relative_to(vendor):
                return "vendor/" + path.relative_to(vendor).as_posix()
            library = self.library_dir.resolve()
            if path.is_relative_to(library):
                return "library/" + path.relative_to(library).as_posix()
        return url

    # ── helpers ──
    def _remaining_ms(self) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise RenderError(f"Render timed out after {self.timeout_s:g} s")
        return max(1.0, left * 1000)

    def _killed_error(self) -> RenderError | None:
        if self.killed == "timeout":
            return RenderError(f"Render timed out after {self.timeout_s:g} s")
        if self.killed == "stop":
            return RenderError("Render stopped")
        return None

    def _error_text(self) -> str | None:
        first = (self.page_errors or self.console_errors or [None])[0]
        if self.blocked:
            urls = ", ".join(dict.fromkeys(self.blocked))
            note = ("blocked loads — only files inside the project folder, vendor/ and library/ can be loaded, "
                    f"no network: {urls}")
            return f"{first} ({note})" if first else note
        return first

    def _fail(self, e: Exception, what: str):
        """Map a Playwright error to a readable RenderError (watchdog kill, deadline, page errors, else `what`)."""
        killed = self._killed_error()
        if killed:
            raise killed from None
        if time.monotonic() >= self.deadline or _TIMEOUT in str(e):
            raise RenderError(f"Render timed out after {self.timeout_s:g} s") from None
        self._check()
        raise RenderError(f"{what}: {_first_line(e)}") from None

    def _check(self) -> None:
        text = self._error_text()
        if text:
            raise RenderError(f"Scene error: {text}")

    def _call(self, fn: str, *args) -> object:
        from playwright.sync_api import Error as PwError
        budget = self._remaining_ms()
        try:
            return self.page.evaluate(f"([a, b]) => window.{fn}(...(a), b)", [list(args), budget])
        except PwError as e:
            msg = str(e)
            if self.killed or _TIMEOUT in msg:
                self._fail(e, "Scene error")
            if _MISSING in msg:
                raise RenderError(
                    "Scene did not define window.STUDIO = { duration, setup?(), seek(t) }"
                    + (f" — {self._error_text()}" if self._error_text() else "")
                ) from None
            self._fail(e, "Scene error")

    def frame(self, t: float) -> bytes:
        from playwright.sync_api import Error as PwError
        self._call("__studioSeek", t)
        self._check()
        try:
            return self.page.screenshot(type="png", timeout=self._remaining_ms())
        except PwError as e:
            self._fail(e, "Screenshot failed")


    def seek(self, t: float) -> None:
        self._call("__studioSeek", t)
        self._check()

    def text_boxes(self) -> list[dict]:
        """Text boxes (window pixels) drawn by the last seek + visible DOM text. Needs layout=True."""
        from playwright.sync_api import Error as PwError
        try:
            boxes = self.page.evaluate("() => window.__studioTextBoxes ? window.__studioTextBoxes() : []")
        except PwError as e:
            self._fail(e, "Layout check failed")
        return boxes if isinstance(boxes, list) else []


class HtmlEngine:
    name = "html"

    def __init__(self, device: str = "cpu", vendor_dir: Path | None = None, codec: str = "libx264",
                 quality: str | None = None, library_dir: Path | None = None):
        if quality not in (None, "preview", "final"):
            raise ValueError(f"Unknown quality: {quality!r}")
        self.quality = quality
        self.device = device
        self.vendor_dir = vendor_dir
        self.library_dir = library_dir      # None = LIBRARY_DIR (STUDIO_ASSETS_DIR); used only when it exists
        self.codec = codec
        self.args = launch_args(device)     # ValueError on an unknown device

    def renderer(self, width: int = 64, height: int = 64) -> str:
        """WebGL UNMASKED_RENDERER_WEBGL of a blank page in this engine's browser ("" if unavailable)."""
        from playwright.sync_api import Error as PwError
        from playwright.sync_api import sync_playwright
        pw = sync_playwright().start()
        try:
            browser = pw.chromium.launch(headless=True, args=self.args)
            try:
                page = browser.new_page(viewport={"width": int(width), "height": int(height)})
                value = page.evaluate("""() => {
                    const gl = document.createElement('canvas').getContext('webgl');
                    if (!gl) return '';
                    const ext = gl.getExtension('WEBGL_debug_renderer_info');
                    return ext ? String(gl.getParameter(ext.UNMASKED_RENDERER_WEBGL)) : '';
                }""")
                return value or ""
            finally:
                browser.close()
        except PwError:
            return ""
        finally:
            pw.stop()

    def render(self, project_dir: Path, out: Path, width: int, height: int, fps: int, duration_s: float,
               on_progress: Callable[[int], None], should_stop: Callable[[], bool], timeout_s: int,
               on_layout: Callable[[float, list[dict]], None] | None = None, layout_every_s: float = 0.5) -> None:
        """on_layout(t, text_boxes) is called about every `layout_every_s` seconds of video (layout check samples
        taken during the real render — no extra frames)."""
        total = max(1, round(float(duration_s) * fps))
        every = max(1, round(layout_every_s * fps))
        started = time.monotonic()
        with _Session(project_dir, width, height, timeout_s, should_stop, layout=on_layout is not None,
                      args=self.args, vendor_dir=self.vendor_dir, quality=self.quality or "final",
                      library_dir=self.library_dir) as session:
            def frames() -> Iterator[bytes]:
                last = -1
                for i in range(total):
                    if should_stop():
                        raise RenderError("Render stopped")
                    png = session.frame(i / fps)
                    if on_layout is not None and i % every == 0:
                        on_layout(i / fps, session.text_boxes())
                    yield png
                    pct = (i + 1) * 100 // total
                    if pct != last:
                        last = pct
                        on_progress(pct)
                session._check()   # an error raised by a late timer after the last frame

            encode(frames(), Path(out), width, height, fps, self.codec)
        took = time.monotonic() - started
        log.info("studio html render: %d frames %dx%d in %.1f s (%.0f ms/frame)",
                 total, width, height, took, took * 1000 / total)

    def layout(self, project_dir: Path, width: int, height: int, step_s: float = 0.5, extra: tuple | list = (),
               timeout_s: float = LAYOUT_TIMEOUT_S) -> tuple[float, list[tuple[float, list[dict]]]]:
        """(duration, [(t, text boxes)]) without screenshots: every `step_s` over STUDIO.duration plus the `extra`
        times inside it."""
        samples = []
        with _Session(project_dir, width, height, timeout_s, layout=True, args=self.args,
                      vendor_dir=self.vendor_dir, quality=self.quality or "preview",
                      library_dir=self.library_dir) as session:
            dur = session.duration
            times = sorted({*_grid(dur, step_s), *(round(float(t), 3) for t in extra if 0 <= float(t) < dur)})
            for t in times:
                session.seek(float(t))
                samples.append((float(t), session.text_boxes()))
        return session.duration, samples

    def still(self, project_dir: Path, at: list[float], width: int, height: int) -> list[Path]:
        paths = []
        with _Session(project_dir, width, height, STILL_TIMEOUT_S, args=self.args,
                      vendor_dir=self.vendor_dir, quality=self.quality or "preview",
                      library_dir=self.library_dir) as session:
            for t in at:
                path = still_path(project_dir, float(t))
                png = session.frame(float(t))
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(png)
                except OSError as e:
                    raise RenderError(f"Cannot write preview {path}: {e}") from None
                paths.append(path)
        return paths
