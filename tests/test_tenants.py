"""Tenant mode: a bearer bound to one panel, key and server list; and server listing."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from ptero_mcp.client import PterodactylClient, use_credentials
from ptero_mcp.config import Settings
from ptero_mcp.server import build_asgi_app
from ptero_mcp.tenants import load_tenants

pytestmark = pytest.mark.anyio

ALLOWED = "abcdefgh"
OTHER = "zzzzzzzz"
TENANT_TOKEN = "tenant-token"
PANEL_KEY = "tenant-panel-key"


def _tenants_file(tmp_path: Path, **overrides: Any) -> Path:
    entry = {
        "token_sha256": hashlib.sha256(TENANT_TOKEN.encode()).hexdigest(),
        "panel_url": "https://tenant-panel.example/",
        "key_env": "TENANT_PANEL_KEY",
        "servers": [ALLOWED],
        **overrides,
    }
    lines = ["[tenants.minegens]"]
    for key, value in entry.items():
        rendered = (
            "[" + ", ".join(f'"{v}"' for v in value) + "]"
            if isinstance(value, list)
            else f'"{value}"'
        )
        lines.append(f"{key} = {rendered}")
    path = tmp_path / "tenants.toml"
    path.write_text("\n".join(lines) + "\n")
    return path


class _Panel:
    """A fake panel behind the real client: records each request and answers per path."""

    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        path = request.url.path
        if path.startswith("/api/client/servers/"):
            sid = path.split("/")[4]
            return httpx.Response(200, json={"object": "server", "attributes": {"identifier": sid}})
        if path == "/api/client":
            admin = request.url.params.get("type") == "admin"
            data = [{"object": "server", "attributes": {"identifier": ALLOWED}}] if admin else []
            meta = {"pagination": {"total": len(data)}}
            return httpx.Response(200, json={"object": "list", "data": data, "meta": meta})
        return httpx.Response(404, json={})


@pytest.fixture
def panel(monkeypatch: pytest.MonkeyPatch) -> _Panel:
    fake = _Panel()
    monkeypatch.setattr(
        "ptero_mcp.client.httpx.AsyncHTTPTransport",
        lambda **_: httpx.MockTransport(fake.handle),
    )
    return fake


@pytest.fixture
async def connect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, panel: _Panel
) -> AsyncIterator[Callable[[dict[str, str]], Client[Any]]]:
    monkeypatch.setenv("TENANT_PANEL_KEY", PANEL_KEY)
    settings = Settings.model_validate(
        {"mcp_auth_token": "shared", "tenants_file": _tenants_file(tmp_path)}
    )
    app = build_asgi_app(settings)

    def factory(
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
        follow_redirects: bool = True,
    ) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            headers=headers,
            timeout=timeout or httpx.Timeout(30.0),
            auth=auth,
            follow_redirects=follow_redirects,
        )

    def client(headers: dict[str, str]) -> Client[Any]:
        return Client(
            StreamableHttpTransport(
                "http://test/mcp", headers=headers, httpx_client_factory=factory
            )
        )

    async with app.router.lifespan_context(app):
        yield client


TENANT = {
    "Authorization": f"Bearer {TENANT_TOKEN}",
    # Ignored for a tenant: its panel and key come from the tenants file.
    "X-Pterodactyl-Url": "https://elsewhere.example",
    "X-Pterodactyl-Key": "client-key",
}


async def test_tenant_reaches_its_server_with_the_server_side_key(
    connect: Callable[[dict[str, str]], Client[Any]], panel: _Panel
) -> None:
    async with connect(TENANT) as client:
        result = await client.call_tool("get_server", {"server_id": ALLOWED})
    assert not result.is_error
    assert [str(r.url) for r in panel.seen] == [
        f"https://tenant-panel.example/api/client/servers/{ALLOWED}"
    ]
    assert panel.seen[0].headers["authorization"] == f"Bearer {PANEL_KEY}"


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("get_server", {"server_id": OTHER}),
        ("power_action", {"server_id": OTHER, "signal": "stop"}),
        ("tail_console", {"server_id": OTHER}),
        ("list_databases", {"server_id": OTHER}),
    ],
)
async def test_tenant_is_refused_another_server_before_any_panel_call(
    connect: Callable[[dict[str, str]], Client[Any]],
    panel: _Panel,
    tool: str,
    args: dict[str, Any],
) -> None:
    async with connect(TENANT) as client:
        result = await client.call_tool(tool, args, raise_on_error=False)
    assert result.is_error
    assert "not one of this tenant's servers" in str(getattr(result.content[0], "text", ""))
    assert panel.seen == []


async def test_tenant_lists_exactly_its_servers(
    connect: Callable[[dict[str, str]], Client[Any]], panel: _Panel
) -> None:
    async with connect(TENANT) as client:
        result = await client.call_tool("list_servers", {})
    ids = [s["attributes"]["identifier"] for s in result.structured_content["data"]]
    assert ids == [ALLOWED]
    assert all(r.url.path != "/api/client" for r in panel.seen)


async def test_unknown_bearer_is_refused(
    connect: Callable[[dict[str, str]], Client[Any]],
) -> None:
    with pytest.raises(Exception, match="401"):
        async with connect({**TENANT, "Authorization": "Bearer nope"}) as client:
            await client.list_tools()


async def test_header_mode_still_works_beside_tenants(
    connect: Callable[[dict[str, str]], Client[Any]], panel: _Panel
) -> None:
    headers = {
        "Authorization": "Bearer shared",
        "X-Pterodactyl-Url": "https://operator.example",
        "X-Pterodactyl-Key": "operator-key",
    }
    async with connect(headers) as client:
        result = await client.call_tool("get_server", {"server_id": OTHER})
    assert not result.is_error
    assert panel.seen[0].url.host == "operator.example"


async def test_list_falls_back_to_type_admin_when_the_plain_list_is_empty(panel: _Panel) -> None:
    client = PterodactylClient(Settings.model_validate({"mcp_auth_token": "t"}))
    try:
        with use_credentials("https://panel.example", "key"):
            listed = await client.list_servers()
    finally:
        await client.aclose()
    assert [r.url.params.get("type") for r in panel.seen] == [None, "admin"]
    assert listed["data"][0]["attributes"]["identifier"] == ALLOWED


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"token_sha256": "abc"}, "SHA-256"),
        ({"key_env": "UNSET_PANEL_KEY"}, "UNSET_PANEL_KEY"),
        ({"servers": []}, "at least one"),
        ({"servers": ["abc/../x"]}, "Invalid server id"),
        ({"panel_url": "https://panel.example/path"}, "origin"),
    ],
)
def test_a_bad_tenant_stops_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overrides: dict[str, Any], message: str
) -> None:
    monkeypatch.setenv("TENANT_PANEL_KEY", PANEL_KEY)
    monkeypatch.delenv("UNSET_PANEL_KEY", raising=False)
    with pytest.raises(ValueError, match=message):
        load_tenants(_tenants_file(tmp_path, **overrides))
