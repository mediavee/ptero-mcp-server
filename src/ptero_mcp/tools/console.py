"""Live console tools backed by ConsoleHub."""

from __future__ import annotations

import time
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Annotated, Any

from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from pydantic import AliasChoices, Field

from ptero_mcp.client import PterodactylError
from ptero_mcp.console_hub import (
    ProgressCallback,
    RunCommandOptions,
    TailOptions,
    WaitOptions,
)
from ptero_mcp.context import ToolContext
from ptero_mcp.tools._common import (
    IDEMPOTENT,
    READ_ONLY,
    WRITE,
    map_panel_errors,
    ok,
)

# Keeps a single wait_console call (+ default 10s ready_timeout_ms) inside standard 60s
# MCP client RPC timeouts even when the client does not reset timeouts on progress ticks.
MAX_WAIT_MS = 45_000


def register(mcp: FastMCP, ctx: ToolContext) -> None:
    @mcp.tool(
        name="send_command",
        description=(
            "Fire-and-forget console command. Server must be running. "
            "Prefer run_command when you need the output."
        ),
        annotations=WRITE,
    )
    async def send_command(
        server_id: Annotated[str, Field(description="Server identifier")],
        command: Annotated[
            str,
            Field(min_length=1, description="The command to inject into the server console"),
        ],
    ) -> dict[str, Any]:
        try:
            await ctx.client.send_command(server_id, command)
        except PterodactylError as exc:
            if exc.status == 502:
                raise ToolError(
                    f"Cannot send command: server {server_id} is not running (502 from panel)."
                ) from exc
            raise ToolError(f"Pterodactyl API error ({exc.status}): {exc}") from exc
        sent_at_ms = int(time.time() * 1000)
        return ok(
            server_id=server_id,
            command=command,
            sent_at=datetime.now(UTC).isoformat(),
            sent_at_ms=sent_at_ms,
            note=(
                "Send receipt only: the panel accepted the command, its effect is unknown. "
                "Read it with tail_console(since_ms=sent_at_ms), wait_console, "
                "or run_command with expect."
            ),
        )

    @mcp.tool(
        name="run_command",
        description=(
            "Send command and capture output atomically. Use `expect` regex to short-circuit "
            "on match. Returns only lines produced during the capture window."
        ),
        annotations=WRITE,
    )
    async def run_command(
        server_id: Annotated[str, Field(description="Server identifier")],
        command: Annotated[
            str,
            Field(min_length=1, description="The command to inject into the server console"),
        ],
        wait_ms: Annotated[
            int | None,
            Field(ge=0, le=30_000, description="Output collection time in ms. Default 1500."),
        ] = None,
        expect: Annotated[
            str | None,
            Field(
                validation_alias=AliasChoices("expect", "pattern"),
                description=(
                    "Regex to match against console lines (parameter name is `expect`); "
                    "return early on a match. `matched` is set only with this."
                ),
            ),
        ] = None,
        ready_timeout_ms: Annotated[
            int | None,
            Field(ge=100, le=60_000, description="Max WS ready wait in ms. Default 10000."),
        ] = None,
        mcp_ctx: Context | None = None,
    ) -> dict[str, Any]:
        try:
            result = await ctx.console_hub.run_command(
                server_id,
                command,
                RunCommandOptions(
                    wait_ms=wait_ms or 1500,
                    expect=expect,
                    ready_timeout_ms=ready_timeout_ms or 10_000,
                ),
                on_progress=_make_progress_callback(mcp_ctx, server_id),
            )
        except PterodactylError as exc:
            if exc.status == 502:
                raise ToolError(
                    f"Cannot send command: server {server_id} is not running (502 from panel)."
                ) from exc
            raise ToolError(f"Pterodactyl API error ({exc.status}): {exc}") from exc

        return _result_to_dict(result)

    @mcp.tool(
        name="tail_console",
        description=(
            "Read recent lines from the console ring buffer. Use `match` for regex filtering. "
            "First call opens a persistent WS; idle sessions are reaped after ~10 min."
        ),
        annotations=READ_ONLY,
    )
    async def tail_console(
        server_id: Annotated[str, Field(description="Server identifier")],
        limit: Annotated[
            int,
            Field(
                ge=1,
                le=10_000,
                description="Max lines to return (most recent). Default: 100.",
            ),
        ] = 100,
        since_ms: Annotated[
            int | None,
            Field(description="Only return lines newer than this epoch-ms."),
        ] = None,
        match: Annotated[
            str | None,
            Field(description="Regex filter; only matching lines are returned."),
        ] = None,
        ready_timeout_ms: Annotated[
            int | None,
            Field(ge=100, le=60_000, description="Max WS ready wait in ms. Default 10000."),
        ] = None,
    ) -> dict[str, Any]:
        try:
            result = await ctx.console_hub.tail(
                server_id,
                TailOptions(
                    limit=limit,
                    since_ms=since_ms,
                    match=match,
                    ready_timeout_ms=ready_timeout_ms or 10_000,
                ),
            )
        except ValueError as exc:  # invalid regex
            raise ToolError(str(exc)) from exc
        return _result_to_dict(result)

    @mcp.tool(
        name="wait_console",
        description=(
            "Block until new output arrives, `wait_ms` elapses (max 45000), or the `expect` "
            "regex matches. Emits MCP progress updates while waiting. "
            "Use `since_ms` to include buffered history or chain longer waits across calls. "
            "Prefer over polling tail_console."
        ),
        annotations=READ_ONLY,
    )
    async def wait_console(
        server_id: Annotated[str, Field(description="Server identifier")],
        wait_ms: Annotated[
            int | None,
            Field(
                ge=0,
                le=MAX_WAIT_MS,
                description=(
                    f"Wait time in ms. Default 5000. Max {MAX_WAIT_MS} (keeps each call within "
                    "standard 60s MCP client timeouts; call again with since_ms for longer waits)."
                ),
            ),
        ] = None,
        expect: Annotated[
            str | None,
            Field(
                validation_alias=AliasChoices("expect", "pattern"),
                description=(
                    "Regex to match against console lines (parameter name is `expect`); "
                    "return early on a match. `matched` is set only with this."
                ),
            ),
        ] = None,
        since_ms: Annotated[
            int | None,
            Field(
                description="Include buffered lines with ts >= since_ms and scan them for expect."
            ),
        ] = None,
        ready_timeout_ms: Annotated[
            int | None,
            Field(ge=100, le=60_000, description="Max WS ready wait in ms. Default 10000."),
        ] = None,
        mcp_ctx: Context | None = None,
    ) -> dict[str, Any]:
        try:
            result = await ctx.console_hub.wait_for_output(
                server_id,
                WaitOptions(
                    wait_ms=wait_ms if wait_ms is not None else 5000,
                    expect=expect,
                    since_ms=since_ms,
                    ready_timeout_ms=ready_timeout_ms or 10_000,
                ),
                on_progress=_make_progress_callback(mcp_ctx, server_id),
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        return _result_to_dict(result)

    @mcp.tool(
        name="watch_server",
        description="Pin a console session to prevent idle reaping. Call unwatch_server to release.",
        annotations=IDEMPOTENT,
    )
    @map_panel_errors
    async def watch_server(
        server_id: Annotated[str, Field(description="Server identifier")],
    ) -> dict[str, Any]:
        return await ctx.console_hub.watch(server_id)

    @mcp.tool(
        name="unwatch_server",
        description="Remove pin from watch_server. Session reaped after normal idle TTL.",
        annotations=IDEMPOTENT,
    )
    async def unwatch_server(
        server_id: Annotated[str, Field(description="Server identifier")],
    ) -> dict[str, Any]:
        return ctx.console_hub.unwatch(server_id)

    @mcp.tool(
        name="list_console_sessions",
        description="List active console sessions with state, buffer size, and pin status.",
        annotations=READ_ONLY,
    )
    async def list_console_sessions() -> dict[str, Any]:
        return {"sessions": [asdict(s) for s in ctx.console_hub.list_sessions()]}


def _make_progress_callback(
    mcp_ctx: Context | None,
    server_id: str,
) -> ProgressCallback | None:
    if mcp_ctx is None:
        return None

    async def on_progress(elapsed_ms: int, total_ms: int, lines_captured: int) -> None:
        await mcp_ctx.report_progress(
            progress=elapsed_ms,
            total=total_ms,
            message=(
                f"Waiting for console output on {server_id} "
                f"({elapsed_ms / 1000:.1f}s / {total_ms / 1000:.1f}s, "
                f"{lines_captured} lines captured)"
            ),
        )

    return on_progress


def _result_to_dict(result: Any) -> dict[str, Any]:
    """Serialize a hub result dataclass, converting nested ConsoleLine entries."""
    data = asdict(result)
    for optional in ("warning", "matched"):
        if optional in data and data[optional] is None:
            data.pop(optional)
    return data
