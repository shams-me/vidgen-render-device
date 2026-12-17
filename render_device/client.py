"""HTTP client for /api/v1/render-devices/agent/* (Bearer device token)."""
from pathlib import Path

import httpx

from render_device import __version__

API = "/api/v1/render-devices/agent"
PART_BYTES = 90 * 1024 * 1024          # Cloudflare caps a request body at 100 MB
TIMEOUT = httpx.Timeout(30.0, read=120.0)


class DeviceClient:
    def __init__(self, server: str, token: str | None, transport: httpx.BaseTransport | None = None):
        headers = {"User-Agent": f"vidgen-render-device/{__version__}"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self.http = httpx.Client(base_url=server.rstrip("/"), headers=headers, timeout=TIMEOUT, transport=transport,
                                 follow_redirects=True)

    def pair(self, code: str, name: str, info: dict) -> dict:
        r = self.http.post(f"{API}/pair", json={"code": code, "name": name, "version": __version__, **info})
        if r.status_code == 400:
            raise ValueError(r.json().get("detail") or "Wrong or expired code")
        r.raise_for_status()
        return r.json()

    def poll(self, body: dict) -> dict:
        r = self.http.post(f"{API}/poll", json=body)
        r.raise_for_status()
        return r.json()

    def download(self, url: str, dest: Path) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f".{dest.name}.part")
        with self.http.stream("GET", url) as r:
            r.raise_for_status()
            with open(tmp, "wb") as f:
                for chunk in r.iter_bytes(1024 * 1024):
                    f.write(chunk)
        tmp.replace(dest)
        return dest

    def progress(self, job_id: str, pct: float, state: str = "rendering") -> bool:
        """→ True when the server says stop (video stopped / job no longer ours)."""
        r = self.http.post(f"{API}/jobs/{job_id}/progress", json={"pct": pct, "state": state})
        if r.status_code == 404:
            return True
        r.raise_for_status()
        return bool(r.json().get("cancel"))

    def upload_result(self, job_id: str, zip_path: Path) -> None:
        size = zip_path.stat().st_size
        parts = max(1, -(-size // PART_BYTES))
        with open(zip_path, "rb") as f:
            for n in range(1, parts + 1):
                data = f.read(PART_BYTES)
                r = self.http.put(f"{API}/jobs/{job_id}/result", params={"part": n, "parts": parts}, content=data,
                                  timeout=httpx.Timeout(30.0, write=600.0, read=120.0))
                r.raise_for_status()

    def fail(self, job_id: str, error: str) -> None:
        self.http.post(f"{API}/jobs/{job_id}/fail", json={"error": error[:500]})
