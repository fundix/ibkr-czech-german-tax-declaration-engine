# src/webapp/app.py
"""FastAPI application factory for the local web GUI."""
import ipaddress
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


def _is_ip_literal(name: str) -> bool:
    try:
        ipaddress.ip_address(name.strip("[]"))
        return True
    except ValueError:
        return False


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

    all_interfaces = bind_host in ("0.0.0.0", "::")
    extra_hosts = set()
    if bind_host and not all_interfaces:
        bound = bind_host.strip().lower()
        if ":" in bound and not bound.startswith("["):
            bound = f"[{bound}]"            # an IPv6 literal, as browsers send it
        extra_hosts.add(bound)

    def host_ok(name: str) -> bool:
        if name in ALLOWED_HOSTS or name in extra_hosts:
            return True
        # Bound to every interface, the GUI is reached by an IP from the LAN.
        # A DNS name is what rebinding needs, so other names stay refused.
        return all_interfaces and _is_ip_literal(name)

    @app.middleware("http")
    async def local_only(request, call_next):
        host_header = request.headers.get("host", "").strip().lower()
        if not host_ok(_host_name(host_header)):
            return PlainTextResponse("Neplatná hlavička Host.", status_code=400)
        if request.method in _UNSAFE_METHODS:
            origin = request.headers.get("origin")
            # Same origin exactly: host AND port of this very request. A page
            # served by another local port (a dev server, a notebook) is
            # another origin too.
            if origin is not None and (
                    origin == "null" or urlsplit(origin).netloc.lower() != host_header):
                return PlainTextResponse(
                    "Požadavek z cizí stránky byl odmítnut.", status_code=403)
        response = await call_next(request)
        # No foreign page may frame the GUI: framed, it would send its own
        # same-origin requests (the /runs page POSTs on load) and invite
        # clicks on delete and "Podáno".
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
        return response

    return app
