"""Refuses a tool call naming a server outside the calling tenant's list."""

from __future__ import annotations

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import ToolResult
from mcp import types as mt

from ptero_mcp.tenants import ServerNotAllowedError, check_server


class TenantServersMiddleware(Middleware):
    """Checked before the tool runs: console tools can answer from a buffer without a panel call."""

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        server_id = (context.message.arguments or {}).get("server_id")
        if server_id is not None:
            try:
                check_server(str(server_id))
            except ServerNotAllowedError as exc:
                raise ToolError(str(exc)) from exc
        return await call_next(context)
