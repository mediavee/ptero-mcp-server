"""Activity log tool."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from pydantic import Field

from ptero_mcp.context import ToolContext
from ptero_mcp.ids import ServerId
from ptero_mcp.tools._common import READ_ONLY, map_panel_errors

# What says which event happened, when and how. The rest is left out by default, as a later panel may
# add to it: `properties` holds the raw detail (startup values before and after, console commands,
# pulled URLs, addresses, browsers), `description` is free text.
KEPT = ("id", "batch", "event", "is_api", "timestamp")


def _without_detail(entry: dict[str, Any]) -> dict[str, Any]:
    """An event with its actor's displayed name, without what the panel recorded of its content."""
    attributes = entry["attributes"]
    kept = {k: attributes[k] for k in KEPT if k in attributes}
    actor = (attributes.get("relationships") or {}).get("actor")
    if actor is not None:
        who = actor.get("attributes")
        shown = None if who is None else {"username": who.get("username")}
        kept["relationships"] = {"actor": {"object": actor.get("object"), "attributes": shown}}
    return {"object": entry.get("object"), "attributes": kept}


def register(mcp: FastMCP, ctx: ToolContext) -> None:
    read_only = ctx.settings.read_only

    @mcp.tool(
        name="get_activity_log",
        description=(
            "Read panel audit log: which event (power, commands, backups, file edits), when and by "
            "whom, without its detail. Filter by event prefix."
            if read_only
            else "Read panel audit log (power, commands, backups, file edits). Filter by event "
            "prefix. Includes acting user when available."
        ),
        annotations=READ_ONLY,
    )
    @map_panel_errors
    async def get_activity_log(
        server_id: ServerId,
        page: Annotated[int | None, Field(ge=1)] = None,
        per_page: Annotated[int | None, Field(ge=1, le=100)] = None,
        event_filter: Annotated[
            str | None,
            Field(
                description=(
                    "Partial match on event name (e.g. 'power', 'backup', 'console.command')."
                )
            ),
        ] = None,
        sort: Annotated[
            Literal["timestamp", "-timestamp"] | None,
            Field(description="Sort by timestamp asc/desc. Default: panel default (descending)."),
        ] = None,
    ) -> Any:
        log = await ctx.client.get_activity_log(
            server_id,
            page=page,
            per_page=per_page,
            event_filter=event_filter,
            sort=sort,
        )
        if not read_only:
            return log
        return {**log, "data": [_without_detail(entry) for entry in log["data"]]}
