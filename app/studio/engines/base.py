"""Engine contract + the shared PNG-stream → H.264 encoder."""
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Callable, Iterator, Protocol


FFMPEG = "ffmpeg"


class RenderError(Exception):
    """Readable render failure (shown to the user / to Claude)."""


class Engine(Protocol):
    def render(self, project_dir: Path, out: Path, width: int, height: int, fps: int, duration_s: float,
               on_progress: Callable[[int], None], should_stop: Callable[[], bool], timeout_s: int) -> None:
        """Render the scene to `out` (mp4). on_progress gets a percentage 0–100. Raises RenderError."""

    def still(self, project_dir: Path, at: list[float], width: int, height: int) -> list[Path]:
        """Render single frames to `project_dir/previews/at_<t>.png`; returns the paths in `at` order."""


def still_path(project_dir: Path, t: float) -> Path:
    return Path(project_dir) / "previews" / f"at_{t:g}.png"


def _even(n: int) -> int:
    return max(2, int(n) // 2 * 2)


def encode(frames: Iterator[bytes], out: Path, width: int, height: int, fps: int, codec: str = "libx264") -> None:
    """Pipe PNG frames into ffmpeg → H.264 yuv420p mp4 with faststart.

    Writes to a temp file next to `out` and renames on success, so `out` never holds a partial video. Any
    exception raised by the `frames` iterator (stop, timeout, page error) kills ffmpeg and is re-raised.
    """
    out = Path(out)
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise RenderError(f"Cannot create output folder {out.parent}: {e}") from None
    tmp = out.with_name(f".{out.stem}.part{out.suffix}")
    w, h = _even(width), _even(height)
    if codec == "h264_nvenc":
        video_args = ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "20", "-b:v", "0"]
    else:
        video_args = ["-c:v", codec, "-preset", "medium", "-crf", "18"]
    cmd = [
        FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "image2pipe", "-c:v", "png", "-framerate", str(fps), "-i", "-",
        "-vf", f"scale={w}:{h}:flags=bicubic,format=yuv420p",
        *video_args, "-pix_fmt", "yuv420p",
        "-r", str(fps), "-movflags", "+faststart", "-an", str(tmp),
    ]
    count = 0
    with tempfile.TemporaryFile() as errlog:
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=errlog)
        except OSError as e:
            raise RenderError(f"Cannot start ffmpeg: {e}") from None
        try:
            for png in frames:
                try:
                    proc.stdin.write(png)
                except BrokenPipeError:
                    break   # ffmpeg died — its stderr explains why
                count += 1
            try:
                proc.stdin.close()
            except BrokenPipeError:
                pass
            code = proc.wait()
        except BaseException:
            proc.kill()
            proc.wait()
            tmp.unlink(missing_ok=True)
            raise
        if code != 0 or count == 0:
            tmp.unlink(missing_ok=True)
            errlog.seek(0)
            detail = errlog.read().decode(errors="replace").strip()[-2000:]
            if count == 0:
                raise RenderError("Render produced no frames")
            raise RenderError(f"ffmpeg failed (exit {code}): {detail}")
    try:
        os.replace(tmp, out)
    except OSError as e:
        tmp.unlink(missing_ok=True)
        raise RenderError(f"Cannot write {out}: {e}") from None


def unpack_render_zip(zpath: Path, out: Path, on_layout=None, label: str = "GPU") -> None:
    """A device / agent render result: video.mp4 (+ layout_samples.json) → `out` (+ on_layout(t, boxes) calls)."""
    import json
    import shutil
    import zipfile
    out_p = Path(out)
    try:
        with zipfile.ZipFile(zpath) as z:
            names = set(z.namelist())
            if "video.mp4" not in names:
                raise RenderError(f"{label} result has no video")
            out_p.parent.mkdir(parents=True, exist_ok=True)
            part = out_p.with_name(f".{out_p.stem}.part{out_p.suffix}")
            with z.open("video.mp4") as src, open(part, "wb") as dst:
                shutil.copyfileobj(src, dst)
            part.replace(out_p)
            samples = json.loads(z.read("layout_samples.json")) if "layout_samples.json" in names else []
    except (zipfile.BadZipFile, OSError, ValueError) as e:
        raise RenderError(f"Cannot unpack {label} result: {e}") from None
    if on_layout is not None:
        for t, boxes in samples:
            on_layout(t, boxes)
