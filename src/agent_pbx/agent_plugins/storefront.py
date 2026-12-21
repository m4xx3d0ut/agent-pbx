"""Same-origin, short-lived browser access to the local plugin catalog."""
from pathlib import Path
from secrets import token_urlsafe
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request
from fastapi.responses import FileResponse

from .routes import require_local_owner

ASSETS = Path(__file__).with_name("storefront_assets")
SESSION_SECONDS = 3600
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
}


def register_storefront(app, *, roster, install, activate, uninstall, description, install_model, activation_model, uninstall_model):
    sessions: dict[str, float] = {}
    lock = Lock()

    def local(request: Request):
        host = urlsplit(str(request.url)).hostname
        if (request.client is None or request.client.host not in {"127.0.0.1", "::1"}
                or host not in {"127.0.0.1", "::1", "localhost"}
                or "forwarded" in request.headers or "x-forwarded-for" in request.headers):
            raise HTTPException(403, "The plugin store is available on the local machine only.")
        if request.headers.get("origin") not in {None, str(request.base_url).rstrip("/")}:
            raise HTTPException(403, "Cross-origin store requests are refused.")

    def authorize(request: Request):
        local(request)
        key = request.headers.get("x-apbx-store-session", "")
        with lock:
            if sessions.get(key, 0) <= monotonic():
                raise HTTPException(401, "Store session expired. Open Plugin Store again in Agent PBX.")

    @app.post("/v1/catalogs/plugin/store-session", dependencies=[Depends(require_local_owner)], include_in_schema=False)
    def new_session(request: Request):
        local(request)
        if not request.app.state.config.token:
            raise HTTPException(403, "The plugin store requires an authenticated daemon owner.")
        key = token_urlsafe(32)
        with lock:
            now = monotonic()
            for old in list(sessions):
                if sessions[old] <= now:
                    del sessions[old]
            if len(sessions) >= 32:
                del sessions[next(iter(sessions))]
            sessions[key] = now + SESSION_SECONDS
        return {"path": "/plugin-store/#" + key}

    @app.get("/plugin-store/", dependencies=[Depends(local)], include_in_schema=False)
    def page():
        return FileResponse(ASSETS / "index.html", headers=HEADERS)

    @app.get("/plugin-store/{asset}", dependencies=[Depends(local)], include_in_schema=False)
    def assets(asset: str):
        if asset not in {"store.css", "store.js", "cm-logo.webp"}:
            raise HTTPException(404)
        return FileResponse(ASSETS / asset, headers=HEADERS)

    @app.get("/plugin-store/api/roster", dependencies=[Depends(authorize)], include_in_schema=False)
    def catalog():
        return roster("plugin")

    @app.post("/plugin-store/api/description", dependencies=[Depends(authorize)], include_in_schema=False)
    def repository_description(payload: install_model):
        return description(payload)

    @app.post("/plugin-store/api/review", dependencies=[Depends(authorize)], include_in_schema=False)
    def review(payload: install_model):
        return install("plugin", payload)

    @app.post("/plugin-store/api/install", dependencies=[Depends(authorize)], include_in_schema=False)
    def approved_install(payload: activation_model):
        return activate(payload)

    @app.post("/plugin-store/api/uninstall", dependencies=[Depends(authorize)], include_in_schema=False)
    def approved_uninstall(payload: uninstall_model):
        if uninstall is None:
            raise HTTPException(409, "Plugin uninstall is unavailable on this daemon.")
        return uninstall(payload)
