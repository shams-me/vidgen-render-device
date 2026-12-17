"""What GPU the browser renders with: WebGL renderer name; software rendering (SwiftShader / llvmpipe) = no GPU."""
SOFTWARE = ("swiftshader", "llvmpipe", "software", "basic render")


def probe() -> tuple[str, bool]:
    """→ (renderer name, gpu_ok). Never raises."""
    try:
        from app.studio.engines.html import HtmlEngine
        name = HtmlEngine(device="gpu").renderer() or ""
    except Exception:  # noqa: BLE001 — no browser yet / headless quirks: treat as no GPU
        return "", False
    return name, bool(name) and not any(s in name.lower() for s in SOFTWARE)
