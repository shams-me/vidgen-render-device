"""html_gpu — the Studio html engine (headless Chromium + ffmpeg) on this PC's GPU."""
from __future__ import annotations

import json
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Callable

from app.studio.engines.base import still_path
from app.studio.engines.html import HtmlEngine
from gpu_agent import __version__

DEFAULT_TIMEOUT_S = 7200


def pick_codec(device: str) -> str:
    """h264_nvenc (Windows / NVIDIA) or h264_videotoolbox (macOS) when ffmpeg has it, else libx264."""
    if device != "gpu":
        return "libx264"
    try:
        out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True,
                             timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return "libx264"
    if sys.platform == "darwin":                      # Apple GPU encoder (render devices on Macs)
        return "h264_videotoolbox" if "h264_videotoolbox" in out else "libx264"
    return "h264_nvenc" if "h264_nvenc" in out else "libx264"


class HtmlGpuEngine:
    name = "html_gpu"

    def __init__(self, device: str, vendor_dir_fn: Callable[[], Path | None]):
        self.device = device
        self.version = f"html-{__version__}"
        self._vendor_dir_fn = vendor_dir_fn
        self._codec: str | None = None

    def _engine(self, quality: str | None = None) -> HtmlEngine:
        if self._codec is None:
            self._codec = pick_codec(self.device)
        return HtmlEngine(self.device, vendor_dir=self._vendor_dir_fn(), codec=self._codec, quality=quality)

    def render(self, job_dir: Path, spec: dict, on_progress: Callable[[float], None],
               should_stop: Callable[[], bool]) -> Path:
        job_dir = Path(job_dir)
        out_dir = job_dir / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        video = out_dir / "video.mp4"
        samples: list = []
        on_layout = (lambda t, boxes: samples.append([t, boxes])) if spec.get("layout") else None
        self._engine(spec.get("quality")).render(
            job_dir / "bundle", video, int(spec["width"]), int(spec["height"]), int(spec["fps"]),
            float(spec["duration_s"]), lambda pct: on_progress(pct / 100), should_stop,
            int(spec.get("timeout_s", DEFAULT_TIMEOUT_S)), on_layout=on_layout)
        result = out_dir / "result.zip"
        with zipfile.ZipFile(result, "w", zipfile.ZIP_STORED) as z:
            z.write(video, "video.mp4")
            if on_layout is not None:
                z.writestr("layout_samples.json", json.dumps(samples))
        return result

    def stills(self, job_dir: Path, spec: dict, should_stop: Callable[[], bool]) -> Path:
        job_dir = Path(job_dir)
        bundle = job_dir / "bundle"
        at = [float(t) for t in spec["at"]]
        self._engine().still(bundle, at, int(spec["width"]), int(spec["height"]))
        out_dir = job_dir / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        result = out_dir / "result.zip"
        with zipfile.ZipFile(result, "w", zipfile.ZIP_STORED) as z:
            for t in at:
                z.write(still_path(bundle, t), f"previews/{still_path(bundle, t).name}")
        return result
