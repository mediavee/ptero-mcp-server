"""Server listing on panels that list only owned servers to a subuser."""

from __future__ import annotations

import httpx
import pytest

from ptero_mcp.client import PterodactylClient, use_credentials
from ptero_mcp.config import Settings

pytestmark = pytest.mark.anyio

SHARED = {"object": "server", "attributes": {"identifier": "abcdefgh"}}


def _panel(plain: list[dict[str, object]], seen: list[httpx.Request]) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        data = [SHARED] if request.url.params.get("type") == "admin" else plain
        meta = {"pagination": {"total": len(data)}}
        return httpx.Response(200, json={"object": "list", "data": data, "meta": meta})

    return httpx.MockTransport(handle)


async def _list(plain: list[dict[str, object]], seen: list[httpx.Request]) -> object:
    client = PterodactylClient(Settings.model_validate({"mcp_auth_token": "t"}))
    await client._http.aclose()
    client._http = httpx.AsyncClient(transport=_panel(plain, seen))
    try:
        with use_credentials("https://panel.example", "key"):
            return await client.list_servers()
    finally:
        await client.aclose()


async def test_empty_plain_list_is_asked_again_with_type_admin() -> None:
    seen: list[httpx.Request] = []
    listed = await _list([], seen)
    assert [r.url.params.get("type") for r in seen] == [None, "admin"]
    assert listed["data"] == [SHARED]  # type: ignore[index]


async def test_a_plain_list_with_servers_is_kept() -> None:
    seen: list[httpx.Request] = []
    own: dict[str, object] = {"object": "server", "attributes": {"identifier": "ownedsrv"}}
    listed = await _list([own], seen)
    assert len(seen) == 1
    assert listed["data"] == [own]  # type: ignore[index]
