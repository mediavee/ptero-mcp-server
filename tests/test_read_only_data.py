"""What the panel's answers may reveal: kept for operators, never given to a read-only connection."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastmcp import Client

from ptero_mcp import server as server_module
from ptero_mcp.client import use_credentials
from ptero_mcp.config import Settings

pytestmark = pytest.mark.anyio

SECRET = "fictive-secret"


def _server(identifier: str, *, reads_startup: bool = True) -> dict[str, Any]:
    """A server as the panel's client ServerTransformer writes it (1.11), with made-up values."""
    variable = {
        "object": "egg_variable",
        "attributes": {
            "name": "Database password",
            "description": "",
            "env_variable": "DB_PASSWORD",
            "default_value": f"{SECRET}-default",
            "server_value": f"{SECRET}-value",
            "is_editable": True,
            "rules": "required|string",
        },
    }
    allocation = {
        "object": "allocation",
        "attributes": {
            "id": 1,
            "ip": "192.0.2.1",
            "ip_alias": None,
            "port": 25565,
            "notes": None,
            "is_default": True,
        },
    }
    return {
        "object": "server",
        "attributes": {
            "server_owner": False,
            "identifier": identifier,
            "internal_id": 1,
            "uuid": f"{identifier}-0000-4000-8000-000000000000",
            "name": f"Lobby {identifier}",
            "node": "node-test",
            "is_node_under_maintenance": False,
            "sftp_details": {"ip": "node.example", "port": 2022},
            "description": "",
            "limits": {
                "memory": 4096,
                "swap": 0,
                "disk": 10240,
                "io": 500,
                "cpu": 200,
                "threads": None,
                "oom_disabled": True,
            },
            "invocation": f"java -Ddb.password={SECRET}-command -jar server.jar",
            "docker_image": "ghcr.io/example/java:21",
            "egg_features": ["eula"],
            "feature_limits": {"databases": 1, "allocations": 1, "backups": 2},
            "status": None,
            "is_suspended": False,
            "is_installing": False,
            "is_transferring": False,
            "relationships": {
                "allocations": {"object": "list", "data": [allocation]},
                "variables": {"object": "list", "data": [variable]}
                if reads_startup
                else {"object": "null_resource", "attributes": None},
            },
        },
    }


SERVERS = [_server("aaaaaaaa"), _server("bbbbbbbb"), _server("cccccccc", reads_startup=False)]


def _event(name: str, properties: dict[str, Any], *, system: bool = False) -> dict[str, Any]:
    """An entry as the panel's ActivityLogResource writes it (2.0.0), with made-up values."""
    actor = {
        "object": "user",
        "attributes": {
            "uuid": "00000000-0000-4000-8000-000000000001",
            "identifier": "00000000",
            "username": "casual",
            "email": f"{SECRET}@example.com",
            "image": f"https://avatars.example/{SECRET}",
            "avatar": None,
            "2fa_enabled": False,
            "created_at": "2026-01-01T00:00:00+00:00",
        },
    }
    return {
        "object": "activity_log",
        "attributes": {
            "id": f"hash-of-{name}",
            "batch": None,
            "event": name,
            "is_api": True,
            "ip": f"192.0.2.10-{SECRET}",
            "description": f"free text {SECRET}",
            "properties": properties,
            "has_additional_metadata": True,
            "timestamp": "2026-12-30T12:00:00+00:00",
            "a_later_field": SECRET,
            "relationships": {
                "actor": {"object": "null_resource", "attributes": None} if system else actor
            },
        },
    }


EVENTS = [
    _event(
        "server:startup.edit",
        {"variable": "DB_PASSWORD", "old": f"{SECRET}-old", "new": f"{SECRET}-new"},
    ),
    _event("server:console.command", {"command": f"login {SECRET}"}),
    _event("server:file.pull", {"directory": "/", "url": f"https://x.example/?token={SECRET}"}),
    _event("auth:fail", {"username": SECRET, "useragent": SECRET, "ip": "[hidden]"}, system=True),
    _event("server:sftp.write", {"files": [SECRET], "count": 1, "session": {"token": SECRET}}),
    _event("server:power.start", {}, system=True),
]


def _panel(request: httpx.Request) -> httpx.Response:
    path = request.url.path.removeprefix("/api/client").strip("/")
    if path.endswith("/activity"):
        assert request.url.params["include"] == "actor"
        return _page(request, EVENTS)
    if path:
        name = path.removeprefix("servers/")
        return httpx.Response(
            200, json=next(s for s in SERVERS if s["attributes"]["identifier"] == name)
        )
    return _page(request, SERVERS)


def _page(request: httpx.Request, items: list[dict[str, Any]]) -> httpx.Response:
    page = int(request.url.params.get("page", 1))
    size = int(request.url.params.get("per_page", 50))
    data = items[(page - 1) * size : page * size]
    pagination = {
        "total": len(items),
        "count": len(data),
        "per_page": size,
        "current_page": page,
        "total_pages": -(-len(items) // size),
        "links": {},
    }
    return httpx.Response(
        200, json={"object": "list", "data": data, "meta": {"pagination": pagination}}
    )


async def _call(settings: Settings, name: str, **arguments: Any) -> tuple[dict[str, Any], str]:
    """The answer, and everything the client receives with it."""
    mcp, _, panel = server_module.build_mcp(settings)
    await panel._http.aclose()
    panel._http = httpx.AsyncClient(transport=httpx.MockTransport(_panel))
    try:
        with use_credentials("https://panel.example", "key"):
            async with Client(mcp) as client:
                result = await client.call_tool(name, arguments)
        content = [block.model_dump(mode="json") for block in result.content]
        return result.structured_content or {}, json.dumps([content, result.structured_content])
    finally:
        await panel.aclose()


def _person() -> Settings:
    url = "https://panel.example/extensions/tailnet-login/token"
    return Settings.model_validate({"token_exchange_url": url, "read_only": True})


def _expected(server: dict[str, Any]) -> dict[str, Any]:
    attributes = {k: v for k, v in server["attributes"].items() if k != "invocation"}
    attributes["relationships"] = {"allocations": attributes["relationships"]["allocations"]}
    return {"object": "server", "attributes": attributes}


def _assert_clean(received: str) -> None:
    for word in (SECRET, "invocation", "variables", "DB_PASSWORD"):
        assert word not in received


@pytest.mark.parametrize("server", SERVERS, ids=lambda s: s["attributes"]["identifier"])
async def test_a_person_gets_a_server_without_its_startup(server: dict[str, Any]) -> None:
    answer, received = await _call(
        _person(), "get_server", server_id=server["attributes"]["identifier"]
    )
    _assert_clean(received)
    assert answer["attributes"] == _expected(server)["attributes"]


@pytest.mark.parametrize("page", [None, 1, 2])
async def test_a_person_gets_every_page_without_startup(page: int | None) -> None:
    arguments = {"page": page, "per_page": 2} if page else {}
    answer, received = await _call(_person(), "list_servers", **arguments)
    _assert_clean(received)
    shown = SERVERS if page is None else SERVERS[(page - 1) * 2 : page * 2]
    assert answer["data"] == [_expected(s) for s in shown]
    assert answer["meta"]["pagination"]["total"] == len(SERVERS)
    assert answer["meta"]["pagination"]["current_page"] == (page or 1)


async def test_a_bot_still_gets_the_whole_answer() -> None:
    bot = Settings.model_validate({"mcp_auth_token": "t"})
    one, _ = await _call(bot, "get_server", server_id="aaaaaaaa")
    assert one["attributes"] == SERVERS[0]["attributes"]
    page, _ = await _call(bot, "list_servers", page=1, per_page=2)
    assert page["data"] == SERVERS[:2]


@pytest.mark.parametrize("page", [None, 1, 2, 3])
async def test_a_person_gets_events_without_their_detail(page: int | None) -> None:
    arguments = {"page": page, "per_page": 2} if page else {}
    answer, received = await _call(_person(), "get_activity_log", server_id="aaaaaaaa", **arguments)
    for word in (SECRET, "DB_PASSWORD", "properties", "192.0.2.10", "2fa", "email", "useragent"):
        assert word not in received
    shown = EVENTS if page is None else EVENTS[(page - 1) * 2 : page * 2]
    assert [e["attributes"]["event"] for e in answer["data"]] == [
        e["attributes"]["event"] for e in shown
    ]
    for entry, original in zip(answer["data"], shown, strict=True):
        attributes = entry["attributes"]
        assert attributes["timestamp"] == original["attributes"]["timestamp"]
        assert attributes["id"] == original["attributes"]["id"]
        actor = attributes["relationships"]["actor"]
        system = original["attributes"]["relationships"]["actor"]["attributes"] is None
        assert actor["attributes"] == (None if system else {"username": "casual"})
    assert answer["meta"]["pagination"]["total"] == len(EVENTS)
    assert answer["meta"]["pagination"]["current_page"] == (page or 1)


async def test_a_bot_still_gets_the_whole_log() -> None:
    bot = Settings.model_validate({"mcp_auth_token": "t"})
    answer, _ = await _call(bot, "get_activity_log", server_id="aaaaaaaa")
    assert answer["data"] == EVENTS
