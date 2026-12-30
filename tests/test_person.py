"""The person's own token: exchanged at the panel, never mixed, withdrawn when the panel refuses."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections import deque
from collections.abc import AsyncIterator
from typing import Any, cast
from urllib.parse import parse_qs

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from pydantic import ValidationError
from websockets.asyncio.server import ServerConnection, serve

from ptero_mcp import server as server_module
from ptero_mcp.client import (
    PterodactylClient,
    PterodactylError,
    WebsocketCredentials,
    current_api_key,
    current_panel_url,
    use_credentials,
)
from ptero_mcp.config import Settings
from ptero_mcp.console_hub import ConsoleHub, TailOptions, WaitOptions, _Session
from ptero_mcp.exchange import ExchangeUnavailableError, TokenExchange, TokenRefusedError
from tests.conftest import PANEL_URL

pytestmark = pytest.mark.anyio

URL = "https://panel.example/extensions/tailnet-login/token"
WS_PATH = "/api/servers/00000000-0000-0000-0000-000000000000/ws"


class _Panel:
    """Answers the exchange: ``token-<name>`` becomes ``key-<name>`` for the people it knows."""

    def __init__(self, *people: str) -> None:
        self.people = set(people)
        self.calls = 0
        self.down = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self.down:
            raise httpx.ConnectError("down", request=request)
        assert str(request.url) == URL
        form = parse_qs(request.content.decode())
        assert form["grant_type"] == ["urn:ietf:params:oauth:grant-type:token-exchange"]
        name = form["subject_token"][0].removeprefix("token-")
        if name not in self.people:
            return httpx.Response(400, json={"error": "invalid_grant"})
        return httpx.Response(200, json={"access_token": f"key-{name}", "expires_in": 900})


def _settings(**values: Any) -> Settings:
    return Settings.model_validate({"token_exchange_url": URL, **values})


async def test_each_person_gets_their_own_key_and_the_panel_is_asked_once() -> None:
    panel = _Panel("casual", "lykou")
    exchange = TokenExchange(URL, httpx.MockTransport(panel))
    keys = await asyncio.gather(*(exchange.key_for(f"token-{n}") for n in ("casual", "lykou")))
    assert keys == ["key-casual", "key-lykou"]
    assert await exchange.key_for("token-casual") == "key-casual"
    assert panel.calls == 2


async def test_a_withdrawn_person_is_refused_after_the_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(TokenExchange, "CACHE_S", 0.0)
    panel = _Panel("casual")
    exchange = TokenExchange(URL, httpx.MockTransport(panel))
    await exchange.key_for("token-casual")
    panel.people.clear()
    with pytest.raises(TokenRefusedError):
        await exchange.key_for("token-casual")


async def test_a_panel_without_the_sign_in_refuses() -> None:
    exchange = TokenExchange(URL, httpx.MockTransport(lambda _: httpx.Response(404)))
    with pytest.raises(TokenRefusedError):
        await exchange.key_for("token-casual")


async def test_a_key_is_kept_no_longer_than_it_lives_and_no_cookie_travels() -> None:
    cookies: list[str | None] = []

    def panel(request: httpx.Request) -> httpx.Response:
        cookies.append(request.headers.get("cookie"))
        return httpx.Response(
            200,
            json={"access_token": "key", "expires_in": 0},
            headers={"Set-Cookie": "session=casual; Path=/"},
        )

    exchange = TokenExchange(URL, httpx.MockTransport(panel))
    await exchange.key_for("token-casual")
    await exchange.key_for("token-casual")
    assert cookies == [None, None]


async def test_a_panel_that_does_not_answer_is_not_a_refusal() -> None:
    panel = _Panel("casual")
    panel.down = True
    with pytest.raises(ExchangeUnavailableError):
        await TokenExchange(URL, httpx.MockTransport(panel)).key_for("token-casual")


async def test_requests_act_with_the_key_of_their_own_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    panel = _Panel("casual", "lykou")
    monkeypatch.setattr(
        server_module, "TokenExchange", lambda url: TokenExchange(url, httpx.MockTransport(panel))
    )
    seen: list[tuple[str | None, str | None]] = []

    async def list_servers(self: PterodactylClient, **_: Any) -> dict[str, Any]:
        seen.append((current_panel_url.get(), current_api_key.get()))
        return {"data": []}

    monkeypatch.setattr(PterodactylClient, "list_servers", list_servers)
    app = server_module.build_asgi_app(_settings())
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "list_servers", "arguments": {}},
    }

    async def post(headers: dict[str, str]) -> int:
        accept = {"Accept": "application/json, text/event-stream"}
        return (await http.post("/mcp", json=call, headers={**accept, **headers})).status_code

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as http,
    ):
        assert await post({"Authorization": "Bearer token-casual"}) == 200
        # The headers of the other mode choose neither the panel nor the key.
        other = {"X-Pterodactyl-Url": "https://evil.example", "X-Pterodactyl-Key": "stolen"}
        assert await post({"Authorization": "Bearer token-lykou", **other}) == 200
        assert await post({"Authorization": "Bearer token-stranger"}) == 401
        assert await post(other) == 401
        panel.down = True
        assert await post({"Authorization": "Bearer token-new"}) == 503

    assert seen == [
        ("https://panel.example", "key-casual"),
        ("https://panel.example", "key-lykou"),
    ]


async def test_read_only_hides_and_refuses_the_tools_that_act() -> None:
    mcp, _, _ = server_module.build_mcp(_settings(read_only=True))
    async with Client(mcp) as client:
        tools = await client.list_tools()
        assert "tail_console" in {t.name for t in tools}
        assert all(t.annotations and t.annotations.readOnlyHint for t in tools)
        assert not {"list_databases", "get_backup_download_url"} & {t.name for t in tools}
        assert "changes nothing" in (client.initialize_result.instructions or "")
        for name, arguments in {
            "power_action": {"signal": "stop"},
            "list_databases": {},
            "get_backup_download_url": {"backup_uuid": "0" * 8},
        }.items():
            with pytest.raises(ToolError, match="read-only"):
                await client.call_tool(name, {"server_id": "abcdefgh", **arguments})


async def test_without_read_only_every_tool_stays() -> None:
    mcp, _, _ = server_module.build_mcp(Settings.model_validate({"mcp_auth_token": "t"}))
    async with Client(mcp) as client:
        names = {t.name for t in await client.list_tools()}
        assert {"power_action", "list_databases", "get_backup_download_url"} <= names
        assert "Operate" in (client.initialize_result.instructions or "")


@pytest.mark.parametrize(
    "values",
    [
        {},
        {"mcp_auth_token": "t", "token_exchange_url": URL},
        {"token_exchange_url": "panel.example/token"},
    ],
)
def test_an_instance_has_exactly_one_way_in(
    values: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    with pytest.raises(ValidationError):
        Settings.model_validate(values)


@pytest.mark.parametrize(
    ("status", "kept"), [(401, False), (403, False), (404, False), (502, True)]
)
async def test_a_console_session_ends_when_the_panel_refuses_its_key(
    status: int, kept: bool
) -> None:
    class Refusing:
        async def get_websocket_credentials(self, server_id: str) -> None:
            raise PterodactylError("refused", status, None)

    hub = ConsoleHub(_settings(), cast(PterodactylClient, Refusing()))
    session = _Session("abcdefgh", PANEL_URL, "k", deque(maxlen=10), pinned=True)
    hub._sessions[(PANEL_URL, "k", "abcdefgh")] = session
    runner = asyncio.create_task(hub._run_session(session))
    await asyncio.sleep(0.05)
    assert bool(hub._sessions) is kept
    assert runner.done() is not kept
    runner.cancel()


class _LivePanel:
    """Grants the console of a real local socket until ``status`` says otherwise."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.status = 200
        self.calls = 0

    async def get_websocket_credentials(self, server_id: str) -> WebsocketCredentials:
        self.calls += 1
        if self.status != 200:
            raise PterodactylError("refused", self.status, None)
        return WebsocketCredentials(token="t", socket=f"ws://127.0.0.1:{self.port}{WS_PATH}")


@contextlib.asynccontextmanager
async def _console(settings: Settings) -> AsyncIterator[tuple[ConsoleHub, _LivePanel, _Session]]:
    async def wings(ws: ServerConnection) -> None:
        async for raw in ws:
            if json.loads(raw)["event"] == "auth":
                await ws.send(json.dumps({"event": "auth success"}))
                await ws.send(json.dumps({"event": "console output", "args": ["hello"]}))

    async with serve(wings, "127.0.0.1", 0) as listening:
        panel = _LivePanel(next(iter(listening.sockets)).getsockname()[1])
        hub = ConsoleHub(settings, cast(PterodactylClient, panel))
        with use_credentials(PANEL_URL, "k"):
            assert [ln.line for ln in (await hub.tail("abcdefgh", TailOptions())).lines] == [
                "hello"
            ]
            (session,) = hub._sessions.values()
            session.pinned = True
            yield hub, panel, session
        await hub.shutdown()


async def _ended(hub: ConsoleHub, session: _Session) -> None:
    assert session.runner_task is not None
    await asyncio.wait_for(asyncio.shield(session.runner_task), 2)
    assert session.closed and session.ws is None and not hub._sessions


@pytest.mark.parametrize("read", ["tail", "wait"])
async def test_a_person_who_lost_the_console_reads_no_buffered_line(read: str) -> None:
    async with _console(_settings()) as (hub, panel, session):
        panel.status = 403
        with pytest.raises(PterodactylError):
            if read == "tail":
                await hub.tail("abcdefgh", TailOptions())
            else:
                await hub.wait_for_output("abcdefgh", WaitOptions(expect="hello", since_ms=0))
        await _ended(hub, session)


async def test_a_panel_that_fails_the_check_gives_no_line_but_keeps_the_session() -> None:
    async with _console(_settings()) as (hub, panel, _):
        panel.status = 502
        with pytest.raises(PterodactylError):
            await hub.tail("abcdefgh", TailOptions())
        assert hub._sessions
        panel.status = 200
        assert (await hub.tail("abcdefgh", TailOptions())).lines


async def test_a_bot_reads_its_open_console_without_asking_the_panel_again() -> None:
    async with _console(Settings.model_validate({"mcp_auth_token": "t"})) as (hub, panel, _):
        await hub.tail("abcdefgh", TailOptions())
        assert panel.calls == 1


@pytest.mark.parametrize("path", ["periodic", "expiring"])
async def test_a_refused_refresh_closes_the_live_socket(
    path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if path == "periodic":
        monkeypatch.setattr(ConsoleHub, "TOKEN_REFRESH_INTERVAL_S", 0.2)
    async with _console(_settings()) as (hub, panel, session):
        panel.status = 403
        if path == "expiring":
            hub._handle_message(session, json.dumps({"event": "token expiring"}))
        await _ended(hub, session)


async def test_a_socket_that_fails_to_close_still_ends_the_session() -> None:
    class Broken:
        async def close(self) -> None:
            raise OSError("gone")

    hub = ConsoleHub(_settings(), cast(PterodactylClient, None))
    session = _Session("abcdefgh", PANEL_URL, "k", deque(maxlen=10), ws=cast(Any, Broken()))
    hub._sessions[(PANEL_URL, "k", "abcdefgh")] = session
    await hub._drop(session)
    assert session.closed and not hub._sessions
