"""Where the utility keeps its token and files (owner-only), and pairing."""
import json
import os
import sys
from pathlib import Path

APP = "VidgenRenderDevice"


def data_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or Path.home()) / APP
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / APP


def config_path() -> Path:
    return data_dir() / "config.json"


def load() -> dict:
    try:
        return json.loads(config_path().read_text())
    except (OSError, ValueError):
        return {}


def save(cfg: dict) -> None:
    p = config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(".config.json.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(cfg, f)
    os.chmod(tmp, 0o600)
    tmp.replace(p)


def pair(client, server: str, code: str, name: str, info: dict) -> dict:
    """Trade a pairing code for a device token and save it."""
    res = client.pair(code, name, info)
    cfg = {"server": server.rstrip("/"), "device_id": res["device_id"], "token": res["token"], "name": name}
    save(cfg)
    return cfg
