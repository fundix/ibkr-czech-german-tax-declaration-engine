# src/webapp/app.py
"""FastAPI application factory for the local web GUI."""
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Optional

from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from src.webapp.routes import router
from src.webapp.serializers import (
    asset_url, format_cs_date, format_czk, format_quantity,
)
from src.webapp.services import RunService

_HERE = Path(__file__).resolve().parent

# The names this local GUI answers to (audit W22). A web page the browser
# opens elsewhere can still send requests to 127.0.0.1:8321: a page on a
# rebound DNS name reaches it under that name, which the Host check refuses,
# and a cross-site form or fetch carries its own Origin, which the Origin
# check refuses for every request that changes something.
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}
_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _host_name(value: str) -> str:
    """'127.0.0.1:8321' -> '127.0.0.1'; '[::1]:8321' -> '[::1]'."""
    value = (value or "").strip().lower()
    if value.startswith("["):
        return value.split("]", 1)[0] + "]"
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


def create_app(services: Optional[RunService] = None,
               bind_host: Optional[str] = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        app.state.services.runner.shutdown(wait=False)

    app = FastAPI(title="IBKR Tax Engine", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.services = services or RunService()

    templates = Jinja2Templates(directory=str(_HERE / "templates"))
    templates.env.filters["czk"] = format_czk
    templates.env.filters["qty"] = format_quantity
    templates.env.filters["csdate"] = format_cs_date
    templates.env.globals["today_year"] = lambda: date.today().year
    templates.env.globals["static_url"] = lambda name: asset_url(_HERE / "static", name)
    app.state.templates = templates

    app.mount("/static", StaticFiles(directory=str(_HERE / "static")), name="static")
    app.include_router(router)

    # Bound to every interface on purpose: the names it is reached by are not
    # known here, so the Host check is off -- the Origin check is not.
    check_host = bind_host not in ("0.0.0.0", "::")
    extra_hosts = {_host_name(bind_host)} if bind_host and check_host else set()

    @app.middleware("http")
    async def local_only(request, call_next):
        allowed = ALLOWED_HOSTS | extra_hosts
        if check_host and _host_name(request.headers.get("host", "")) not in allowed:
            return PlainTextResponse("Neplatná hlavička Host.", status_code=400)
        if request.method in _UNSAFE_METHODS:
            origin = request.headers.get("origin")
            if origin is not None:
                origin_host = _host_name(urlsplit(origin).netloc) if origin != "null" else ""
                if origin_host not in allowed and origin_host != _host_name(
                        request.headers.get("host", "")):
                    return PlainTextResponse(
                        "Požadavek z cizí stránky byl odmítnut.", status_code=403)
        return await call_next(request)

    return app
