"""Small local page (http://127.0.0.1:8191): pair with a code, see status, pause / resume."""
from html import escape

from fastapi import FastAPI, Form
from fastapi.responses import HTMLResponse, RedirectResponse

from render_device import __version__

STYLE = ("body{font-family:-apple-system,Segoe UI,sans-serif;max-width:640px;margin:40px auto;padding:0 16px}"
         "input,button{font-size:16px;padding:8px;margin:4px 0}pre{background:#f4f4f4;padding:8px;"
         "max-height:300px;overflow:auto;font-size:12px}.err{color:#b00}")


def make_app(ctl) -> FastAPI:
    """`ctl`: object with .paired(), .pair(server, code, name) -> str|None (error), .runner (Runner|None),
    .server_default, .device_name."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/", response_class=HTMLResponse)
    def index(error: str = ""):
        head = f"<html><head><meta charset=utf-8><title>Render device</title><style>{STYLE}</style>" \
               "<meta http-equiv=refresh content=5></head><body>"
        if not ctl.paired():
            head = head.replace("<meta http-equiv=refresh content=5>", "")
            err = f"<p class=err>{escape(error)}</p>" if error else ""
            return head + f"""<h2>Connect this computer</h2>
<p>On the site open <b>Render devices → Add device</b> and type the code here.</p>{err}
<form method=post action=/pair>
<label>Site<br><input name=server size=40 value="{escape(ctl.server_default)}"></label><br>
<label>Code<br><input name=code size=12 autofocus></label><br>
<label>Name of this computer<br><input name=name size=30 value="{escape(ctl.device_name)}"></label><br>
<button>Connect</button></form><p><small>v{__version__}</small></p></body></html>"""
        r = ctl.runner
        st = r.state if r else {}
        upd = (f"<p class=err>Update required (site needs v{escape(st['update_required'])}+). Download the new "
               "version from the site.</p>") if st.get("update_required") else ""
        btn = ("<form method=post action=/resume><button>Resume</button></form>" if r and r.paused else
               "<form method=post action=/pause><button>Pause</button></form>")
        err = f"<p class=err>{escape(st.get('last_error') or '')}</p>" if st.get("last_error") else ""
        logs = escape("\n".join(list(r.log)[-40:])) if r else ""
        return head + f"""<h2>{escape(ctl.device_name)}</h2>{upd}
<p>Status: <b>{escape(str(st.get('status', '…')))}</b>{f" — {st.get('progress', 0)} %" if st.get('job') else ""}</p>
<p>GPU: {escape(r.gpu if r else '') or 'none (software rendering)'} · renders done: {st.get('done', 0)}</p>
{err}{btn}<pre>{logs}</pre><p><small>v{__version__}</small></p></body></html>"""

    @app.post("/pair")
    def pair(server: str = Form(...), code: str = Form(...), name: str = Form(...)):
        error = ctl.pair(server.strip(), code.strip(), name.strip())
        return RedirectResponse(f"/?error={error}" if error else "/", status_code=303)

    @app.post("/pause")
    def pause():
        if ctl.runner:
            ctl.runner.paused = True
        return RedirectResponse("/", status_code=303)

    @app.post("/resume")
    def resume():
        if ctl.runner:
            ctl.runner.paused = False
        return RedirectResponse("/", status_code=303)

    return app
