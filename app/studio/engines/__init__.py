"""Studio render engines: `get_engine("html" | "remotion")`."""
from app.studio.engines.base import Engine, RenderError

ENGINES = ("html", "remotion")


def get_engine(name: str) -> Engine:
    if name == "html":
        from app.studio.engines.html import HtmlEngine
        return HtmlEngine()
    if name == "remotion":
        from app.studio.engines.remotion import RemotionEngine
        return RemotionEngine()
    raise ValueError(f"unknown render engine '{name}' (known: {', '.join(ENGINES)})")


def cpu_engine(name: str, card: dict | None, plain=None) -> Engine:
    """Engine for a render on this machine's CPU. GPU-sized html kits (card.gpu preferred | required) render at
    preview quality — final quality (sub-frames, supersampling, AO) is far too slow without the GPU."""
    if name == "html" and (card or {}).get("gpu", "no") in ("preferred", "required"):
        from app.studio.engines.html import HtmlEngine
        return HtmlEngine(quality="preview")
    return (plain or get_engine)(name)


__all__ = ["Engine", "RenderError", "get_engine", "cpu_engine", "ENGINES"]
