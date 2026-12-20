# SPDX-License-Identifier: Apache-2.0
"""FastAPI application entry point."""

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import __version__, auth
from .api import router as api_router
from .config import get_settings
from .db import create_schema, init_engine, wait_for_db
from .web import router as web_router

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("dupfinder")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    if not settings.ui_password_hash:
        log.warning("UI_PASSWORD_HASH is not set: the web UI has no login. Run setup.cmd to set a password.")
    if not settings.agent_token:
        log.error("AGENT_TOKEN is not set: the agent can't connect. Run setup.cmd or set it in .env.")
    elif settings.agent_token in ("change-me", "replace-with-a-long-random-string"):
        log.warning("AGENT_TOKEN is still a placeholder. Run setup.cmd to generate a real one.")
    engine = init_engine(settings.database_url)
    wait_for_db(engine)
    create_schema(engine)
    yield


def create_app() -> FastAPI:
    app = FastAPI(title="DupFinder", version=__version__, lifespan=lifespan)

    @app.middleware("http")
    async def require_login(request: Request, call_next):
        """Every page needs the admin password; /api endpoints check their own credentials."""
        path = request.url.path
        public = path.startswith(("/api/", "/static/")) or path in ("/login", "/healthz", "/favicon.ico")
        if public or auth.is_logged_in(request):
            return await call_next(request)
        if path.startswith("/ui/"):
            return JSONResponse({"error": "Log in again"}, status_code=401)
        target = path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(f"/login?next={quote(target)}", status_code=303)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        h = response.headers
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("X-Frame-Options", "DENY")  # no clickjacking of the Delete buttons
        h.setdefault("Referrer-Policy", "same-origin")
        h.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
        )
        if request.url.path not in ("/healthz",) and not request.url.path.startswith("/static/"):
            h.setdefault("Cache-Control", "no-store")
        return response

    app.include_router(api_router)
    app.include_router(web_router)
    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        return {"status": "ok", "version": __version__}

    return app


app = create_app()
