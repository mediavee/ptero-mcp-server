"""FastMCP application wiring: lifespan, custom routes, auth, transport."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

import uvicorn
from fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount
from starlette.types import ASGIApp

from ptero_mcp import __version__
from ptero_mcp.auth import bearer_auth, bearer_token, unauthorized
from ptero_mcp.client import (
    PterodactylClient,
    current_api_key,
    current_panel_url,
    use_credentials,
)
from ptero_mcp.config import Settings, load_settings
from ptero_mcp.console_hub import ConsoleHub
from ptero_mcp.context import ToolContext
from ptero_mcp.exchange import ExchangeUnavailableError, TokenExchange, TokenRefusedError
from ptero_mcp.logging import configure_logging, get_logger
from ptero_mcp.tools import register_all
from ptero_mcp.urls import normalise_panel_origin

log = get_logger(__name__)


def build_mcp(
    settings: Settings,
) -> tuple[FastMCP, ConsoleHub, PterodactylClient]:
    """Build the FastMCP server, register tools and the health route.

    Returns the configured FastMCP plus the long-lived components driven by
    the ASGI lifespan (so they can be reused in tests or alternate transports).
    """

    client = PterodactylClient(settings)
    console_hub = ConsoleHub(settings, client)
    ctx = ToolContext(settings=settings, client=client, console_hub=console_hub)

    mcp = FastMCP(
        name="ptero-mcp",
        version=__version__,
        instructions=(
            "Look at Pterodactyl-managed servers: state, console (live tail/wait), backups, "
            "schedules, activity log. This connection changes nothing."
            if settings.read_only
            else "Operate Pterodactyl-managed servers: power, console (live tail/wait/run), "
            "backups, databases, schedules, activity log."
        ),
    )
    register_all(mcp, ctx)

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_request: Request) -> Response:
        return JSONResponse({"status": "ok", "version": __version__})

    return mcp, console_hub, client


def build_asgi_app(settings: Settings) -> Starlette:
    """Build the full ASGI app: FastMCP + bearer auth + console hub lifespan."""

    mcp, console_hub, client = build_mcp(settings)

    # FastMCP 3.x returns a fully-formed Starlette app rooted at ``path``.
    # We wrap it in a parent Starlette so we can:
    # (1) layer our bearer auth across every route,
    # (2) chain the console hub's lifespan with FastMCP's own session-manager
    #     lifespan in the right order.
    exchange = TokenExchange(settings.token_exchange_url) if settings.token_exchange_url else None
    # A person's request stands alone: an MCP session would keep the key of its first request.
    mcp_app = mcp.http_app(path="/mcp", stateless_http=exchange is not None)

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        # Start the FastMCP session manager first; it owns the in-flight
        # MCP transports and must outlive any request.
        async with mcp_app.router.lifespan_context(app):
            await console_hub.start()
            log.info(
                "ptero_mcp_started",
                version=__version__,
                buffer_size=settings.console_buffer_size,
                idle_ttl_s=settings.console_idle_ttl,
                credentials_source="token_exchange" if exchange else "per_request_headers",
            )
            try:
                yield
            finally:
                log.info("ptero_mcp_shutting_down")
                await console_hub.shutdown()
                await client.aclose()
                if exchange is not None:
                    await exchange.aclose()

    if exchange is not None:
        gate = Middleware(_PersonMiddleware, exchange=exchange, panel_url=settings.exchange_panel)
    else:
        assert settings.mcp_auth_token is not None  # Settings requires one of the two
        gate = Middleware(
            _AuthMiddleware,
            expected_token=settings.mcp_auth_token.get_secret_value(),
            allowed_panels=settings.allowed_panel_origins,
        )
    return Starlette(routes=[Mount("/", app=mcp_app)], middleware=[gate], lifespan=lifespan)


class _PersonMiddleware(BaseHTTPMiddleware):
    """Acts with the panel key of the person whose token the request carries. Skipped on /healthz."""

    def __init__(self, app: ASGIApp, exchange: TokenExchange, panel_url: str) -> None:
        super().__init__(app)
        self._exchange = exchange
        self._panel_url = normalise_panel_origin(panel_url)

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if request.url.path == "/healthz":
            return await call_next(request)
        token = bearer_token(request)
        if token is None:
            return unauthorized()
        try:
            key = await self._exchange.key_for(token)
        except TokenRefusedError:
            return unauthorized(
                "The panel refused this sign-in, or has no account for this person."
            )
        except ExchangeUnavailableError:
            return _exchange_unavailable_response()
        with use_credentials(self._panel_url, key):
            return await call_next(request)


class _AuthMiddleware(BaseHTTPMiddleware):
    """Bearer-token + per-request panel/key gate. Skipped on /healthz."""

    def __init__(self, app: ASGIApp, expected_token: str, allowed_panels: frozenset[str]) -> None:
        super().__init__(app)
        self._guard = bearer_auth(expected_token)
        self._allowed_panels = allowed_panels

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if request.url.path == "/healthz":
            return await call_next(request)

        async def with_credentials(req: Request) -> Response:
            raw_panel_url = req.headers.get("x-pterodactyl-url", "").strip()
            api_key = req.headers.get("x-pterodactyl-key", "").strip()
            if not raw_panel_url or not api_key:
                return _missing_creds_response()
            try:
                panel_url = normalise_panel_origin(raw_panel_url)
            except ValueError:
                return _bad_panel_url_response()
            if self._allowed_panels and panel_url not in self._allowed_panels:
                return _panel_not_allowed_response()
            url_token = current_panel_url.set(panel_url)
            key_token = current_api_key.set(api_key)
            try:
                return await call_next(req)
            finally:
                current_api_key.reset(key_token)
                current_panel_url.reset(url_token)

        return await self._guard(request, with_credentials)


def _missing_creds_response() -> JSONResponse:
    return JSONResponse(
        {
            "jsonrpc": "2.0",
            "error": {
                "code": -32602,
                "message": (
                    "Missing X-Pterodactyl-Url and/or X-Pterodactyl-Key header. "
                    "Configure your MCP client to send the panel URL and a Client "
                    "API key on every request."
                ),
            },
            "id": None,
        },
        status_code=400,
    )


def _bad_panel_url_response() -> JSONResponse:
    return JSONResponse(
        {
            "jsonrpc": "2.0",
            "error": {
                "code": -32602,
                "message": (
                    "X-Pterodactyl-Url must be an http(s) origin: scheme and host, "
                    "with an optional port. A path, query, fragment, or userinfo is not allowed."
                ),
            },
            "id": None,
        },
        status_code=400,
    )


def _exchange_unavailable_response() -> JSONResponse:
    return JSONResponse(
        {
            "jsonrpc": "2.0",
            "error": {"code": -32603, "message": "The panel did not answer the sign-in. Retry."},
            "id": None,
        },
        status_code=503,
    )


def _panel_not_allowed_response() -> JSONResponse:
    return JSONResponse(
        {
            "jsonrpc": "2.0",
            "error": {
                "code": -32602,
                "message": "This server does not serve the panel named in X-Pterodactyl-Url.",
            },
            "id": None,
        },
        status_code=403,
    )


async def run() -> None:
    settings = load_settings()
    configure_logging(level=settings.log_level, json_output=settings.log_json)

    app = build_asgi_app(settings)

    config = uvicorn.Config(
        app,
        host=settings.http_host,
        port=settings.http_port,
        log_config=None,  # let structlog/stdlib bridge handle uvicorn logs
        access_log=False,
        timeout_graceful_shutdown=10,
    )
    server = uvicorn.Server(config)

    log.info(
        "ptero_mcp_listening",
        host=settings.http_host,
        port=settings.http_port,
        mcp_url=f"http://{settings.http_host}:{settings.http_port}/mcp",
    )
    with contextlib.suppress(asyncio.CancelledError):
        await server.serve()
