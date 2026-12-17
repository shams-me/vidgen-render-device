"""python -m render_device [--server URL] [--port 8191] [--no-browser] — opens the local status page, pairs once,
then renders jobs from the site until stopped."""
import argparse
import logging
import platform
import socket
import threading
import webbrowser

import uvicorn

from render_device import config
from render_device.client import DeviceClient
from render_device.runner import Runner

DEFAULT_SERVER = "https://vidgen.geoshiftapp.com"


class Controller:
    def __init__(self, server_default: str):
        self.cfg = config.load()
        self.server_default = self.cfg.get("server") or server_default
        self.device_name = self.cfg.get("name") or socket.gethostname().split(".")[0]
        self.runner: Runner | None = None
        self.gpu, self.gpu_ok = "", False
        self._lock = threading.Lock()

    def paired(self) -> bool:
        return bool(self.cfg.get("token"))

    def pair(self, server: str, code: str, name: str) -> str | None:
        try:
            info = {"os": platform.system().lower(), "arch": platform.machine().lower(), "gpu": self.gpu,
                    "gpu_ok": self.gpu_ok}
            self.cfg = config.pair(DeviceClient(server, None), server, code, name or self.device_name, info)
        except Exception as e:  # noqa: BLE001 — shown on the page
            return str(e)[:200] or "Could not connect"
        self.device_name = self.cfg["name"]
        self.start()
        return None

    def start(self) -> None:
        with self._lock:
            if self.runner is not None or not self.paired():
                return
            from gpu_agent.engines.html_gpu import HtmlGpuEngine
            client = DeviceClient(self.cfg["server"], self.cfg["token"])
            runner = Runner(client, None, config.data_dir(), gpu=self.gpu, gpu_ok=self.gpu_ok)
            runner.engine = HtmlGpuEngine("gpu" if self.gpu_ok else "cpu", runner.vendor_dir)
            self.runner = runner
            threading.Thread(target=runner.run_forever, name="render-device", daemon=True).start()


def main() -> None:
    ap = argparse.ArgumentParser(prog="render_device")
    ap.add_argument("--server", default=DEFAULT_SERVER)
    ap.add_argument("--port", type=int, default=8191)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ctl = Controller(args.server)
    from render_device import gpu
    ctl.gpu, ctl.gpu_ok = gpu.probe()
    logging.info("GPU: %s (%s)", ctl.gpu or "none", "ok" if ctl.gpu_ok else "software rendering")
    ctl.start()
    from render_device.status_page import make_app
    url = f"http://127.0.0.1:{args.port}"
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    uvicorn.run(make_app(ctl), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
