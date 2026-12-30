"""Discovery & state tools."""

from __future__ import annotations

from typing import Annotated, Any

from fastmcp import FastMCP
from pydantic import Field

from ptero_mcp.context import ToolContext
from ptero_mcp.ids import SERVER_ID_PATTERN, ServerId
from ptero_mcp.tools._common import READ_ONLY, map_panel_errors


def _without_startup(answer: Any) -> Any:
    """Drop what the panel adds to every server and can hold secrets: the startup command, with its
    variables filled in, and the variables themselves. Takes one server or a page of them."""
    if not isinstance(answer, dict):
        return answer
    if isinstance(answer.get("data"), list):
        return {**answer, "data": [_without_startup(server) for server in answer["data"]]}
    if not isinstance(answer.get("attributes"), dict):
        return answer
    attributes = {k: v for k, v in answer["attributes"].items() if k != "invocation"}
    if isinstance(relationships := attributes.get("relationships"), dict):
        attributes["relationships"] = {k: v for k, v in relationships.items() if k != "variables"}
    return {**answer, "attributes": attributes}


def register(mcp: FastMCP, ctx: ToolContext) -> None:
    read_only = ctx.settings.read_only

    @mcp.tool(
        name="list_servers",
        description=(
            "List all servers with identifier, name, node, status, and limits. Paginated."
        ),
        annotations=READ_ONLY,
    )
    @map_panel_errors
    async def list_servers(
        page: Annotated[int | None, Field(description="Page number (1-indexed)", ge=1)] = None,
        per_page: Annotated[
            int | None, Field(description="Items per page (max 100)", ge=1, le=100)
        ] = None,
    ) -> Any:
        listed = await ctx.client.list_servers(page=page, per_page=per_page)
        return _without_startup(listed) if read_only else listed

    @mcp.tool(
        name="get_server",
        description=(
            "Get server details: limits, feature limits, docker image, status."
            if read_only
            else "Get full server details: limits, feature limits, startup, docker image, status."
        ),
        annotations=READ_ONLY,
    )
    @map_panel_errors
    async def get_server(
        server_id: Annotated[
            str,
            Field(
                pattern=SERVER_ID_PATTERN,
                description=(
                    "Server identifier (8 alphanumeric characters, from list_servers or the panel URL)"
                ),
            ),
        ],
    ) -> Any:
        server = await ctx.client.get_server(server_id)
        return _without_startup(server) if read_only else server

    @mcp.tool(
        name="get_resources",
        description=(
            "Get current resource utilization: state, memory, CPU, disk, network, uptime."
        ),
        annotations=READ_ONLY,
    )
    @map_panel_errors
    async def get_resources(
        server_id: ServerId,
    ) -> Any:
        return await ctx.client.get_resources(server_id)
