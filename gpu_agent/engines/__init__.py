from __future__ import annotations

from pathlib import Path
from typing import Callable, Protocol


class AgentEngine(Protocol):
    name: str
    version: str

    def render(self, job_dir: Path, spec: dict, on_progress: Callable[[float], None],
               should_stop: Callable[[], bool]) -> Path:
        """Render the extracted bundle (job_dir/bundle); return the result file."""

    def stills(self, job_dir: Path, spec: dict, should_stop: Callable[[], bool]) -> Path:
        """Render preview stills; return a zip file."""


# name -> factory(cfg); real adapters register here (imported lazily, never at module import)
def load_engines(names: list[str], cfg) -> dict[str, AgentEngine]:
    engines: dict[str, AgentEngine] = {}
    for name in names:
        if name == "html_gpu":
            from gpu_agent.engines.html_gpu import HtmlGpuEngine   # lazy: pulls in playwright

            vendor_root = Path(cfg.work_dir) / "vendor"

            def vendor_dir() -> Path | None:
                try:
                    cur = vendor_root / (vendor_root / "current").read_text().strip()
                except OSError:
                    return None
                return cur if cur.is_dir() else None

            engines[name] = HtmlGpuEngine(cfg.device, vendor_dir)
    return engines
