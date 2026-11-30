"""Tool-boundary tests for wait_console progress notifications, wait_ms cap, and pattern alias."""

from __future__ import annotations

import re
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from ptero_mcp.console_hub import WaitOptions
from ptero_mcp.tools.console import MAX_WAIT_MS
from tests.conftest import Rig

pytestmark = pytest.mark.anyio


# ── 1. periodic MCP progress notifications ─────────────────────────────────


async def test_wait_console_emits_monotonic_progress_notifications(rig: Rig) -> None:
    rig.hub.PROGRESS_INTERVAL_S = 0.02

    events: list[tuple[float, float | None, str | None]] = []

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        events.append((progress, total, message))

    async with Client(rig.mcp, progress_handler=on_progress) as client:
        rig.emit_later("Loading spawn area: 50%", delay=0.03)
        result = await client.call_tool("wait_console", {"server_id": "abc", "wait_ms": 120})

    out = result.structured_content
    assert isinstance(out, dict)
    assert [ln["line"] for ln in out["lines"]] == ["Loading spawn area: 50%"]

    assert len(events) >= 2
    progresses = [p for p, _, _ in events]
    assert progresses == sorted(progresses)
    assert len(set(progresses)) == len(progresses), f"progress must strictly increase: {events}"
    for progress, total, message in events:
        assert 0 < progress < 120
        assert total == 120.0
        assert message is not None
        assert "abc" in message
    # Later tick after line arrival reflects the captured line count.
    assert "1 lines captured" in (events[-1][2] or "")


async def test_wait_console_short_circuits_on_match_after_progress(rig: Rig) -> None:
    rig.hub.PROGRESS_INTERVAL_S = 0.02

    events: list[tuple[float, float | None, str | None]] = []

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        events.append((progress, total, message))

    async with Client(rig.mcp, progress_handler=on_progress) as client:
        rig.emit_later("Done (3.1s)!", delay=0.05)
        result = await client.call_tool(
            "wait_console",
            {"server_id": "abc", "wait_ms": 500, "expect": r"Done \("},
        )

    out = result.structured_content
    assert isinstance(out, dict)
    assert out["matched"] is True
    assert out["waited_ms"] < 300
    assert len(events) >= 1


async def test_run_command_emits_progress_notifications_on_slow_wait(rig: Rig) -> None:
    rig.hub.PROGRESS_INTERVAL_S = 0.02
    events: list[tuple[float, float | None, str | None]] = []

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        events.append((progress, total, message))

    async with Client(rig.mcp, progress_handler=on_progress) as client:
        result = await client.call_tool(
            "run_command",
            {"server_id": "abc", "command": "save-all", "wait_ms": 100},
        )

    assert isinstance(result.structured_content, dict)
    assert len(events) >= 2


async def test_progress_callback_failure_does_not_abort_wait(rig: Rig) -> None:
    rig.hub.PROGRESS_INTERVAL_S = 0.02
    rig.emit_later("Still alive", delay=0.04)

    async def broken_progress(elapsed_ms: int, total_ms: int, lines_captured: int) -> None:
        raise RuntimeError("transport dropped")

    res = await rig.hub.wait_for_output(
        "abc",
        WaitOptions(wait_ms=80, expect="Still alive"),
        on_progress=broken_progress,
    )
    assert res.matched is True
    assert [ln.line for ln in res.lines] == ["Still alive"]


# ── 2. wait_ms cap stays inside standard 60s MCP client timeouts ───────────


async def test_wait_console_schema_caps_wait_ms_and_hides_context(rig: Rig) -> None:
    async with Client(rig.mcp) as client:
        tools = {t.name: t for t in await client.list_tools()}

    schema = tools["wait_console"].inputSchema
    props = schema["properties"]
    assert "mcp_ctx" not in props
    assert "pattern" not in props
    assert "expect" in props

    wait_schema = props["wait_ms"]
    int_variants = [
        v for v in wait_schema.get("anyOf", [wait_schema]) if v.get("type") == "integer"
    ]
    assert int_variants
    assert int_variants[0]["maximum"] == MAX_WAIT_MS == 45_000


async def test_wait_console_rejects_wait_ms_above_cap(labelled_rig: Rig) -> None:
    async with Client(labelled_rig.mcp) as client:
        with pytest.raises(ToolError, match=r"(?s)^\[panel dev\] .*45000"):
            await client.call_tool("wait_console", {"server_id": "abc", "wait_ms": 120_000})


async def test_wait_console_accepts_max_wait_ms(rig: Rig) -> None:
    rig.emit("Done (1.0s)!")
    async with Client(rig.mcp) as client:
        result = await client.call_tool(
            "wait_console",
            {"server_id": "abc", "wait_ms": MAX_WAIT_MS, "expect": "Done", "since_ms": 0},
        )
    assert isinstance(result.structured_content, dict)
    assert result.structured_content["matched"] is True


# ── 3. pattern alias for expect without schema ambiguity ───────────────────


async def test_wait_console_accepts_pattern_alias_on_match(rig: Rig) -> None:
    async with Client(rig.mcp) as client:
        rig.emit_later("Done (2.4s)!", delay=0.02)
        result = await client.call_tool(
            "wait_console",
            {"server_id": "abc", "wait_ms": 200, "pattern": r"Done \("},
        )
    out = result.structured_content
    assert isinstance(out, dict)
    assert out["matched"] is True
    assert "warning" not in out


async def test_wait_console_accepts_pattern_alias_on_miss(rig: Rig) -> None:
    async with Client(rig.mcp) as client:
        result = await client.call_tool(
            "wait_console",
            {"server_id": "abc", "wait_ms": 50, "pattern": "NeverSeen"},
        )
    out = result.structured_content
    assert isinstance(out, dict)
    assert out["matched"] is False
    assert re.fullmatch(r"expect not seen within \d+ ms; 0 lines captured", out["warning"])


async def test_wait_console_invalid_regex_via_pattern_alias(labelled_rig: Rig) -> None:
    async with Client(labelled_rig.mcp) as client:
        with pytest.raises(ToolError, match=r"^\[panel dev\] .*regex"):
            await client.call_tool(
                "wait_console", {"server_id": "abc", "wait_ms": 50, "pattern": "("}
            )


async def test_wait_console_rejects_both_expect_and_pattern(rig: Rig) -> None:
    async with Client(rig.mcp) as client:
        with pytest.raises(ToolError, match="pattern"):
            await client.call_tool(
                "wait_console",
                {"server_id": "abc", "wait_ms": 50, "expect": "a", "pattern": "b"},
            )


async def test_run_command_accepts_pattern_alias_and_keeps_clean_schema(rig: Rig) -> None:
    rig.client.reply = lambda: rig.emit("There are 3 players online")
    async with Client(rig.mcp) as client:
        tools = {t.name: t for t in await client.list_tools()}
        props: dict[str, Any] = tools["run_command"].inputSchema["properties"]
        assert "expect" in props
        assert "pattern" not in props
        assert "mcp_ctx" not in props

        result = await client.call_tool(
            "run_command",
            {
                "server_id": "abc",
                "command": "list",
                "wait_ms": 200,
                "pattern": "players online",
            },
        )
    out = result.structured_content
    assert isinstance(out, dict)
    assert out["matched"] is True
    assert "warning" not in out
