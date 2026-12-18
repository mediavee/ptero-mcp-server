"""Tenants: a bearer token bound server-side to one panel, one key and a closed list of servers.

A tenant's client sends only its bearer. The panel URL and key come from this file and the
process environment, so the client never holds the key, and every tool is limited to the
tenant's servers.
"""

from __future__ import annotations

import hashlib
import os
import tomllib
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from ptero_mcp.ids import require_server_id
from ptero_mcp.urls import normalise_panel_origin

# None outside tenant mode: header-mode operators reach every server their key reaches.
current_servers: ContextVar[frozenset[str] | None] = ContextVar("ptero_servers", default=None)


class ServerNotAllowedError(PermissionError):
    """A tool named a server outside the calling tenant's list."""

    def __init__(self, server_id: str) -> None:
        super().__init__(f"Server {server_id} is not one of this tenant's servers.")
        self.server_id = server_id


@dataclass(frozen=True, slots=True)
class Tenant:
    name: str
    panel_url: str
    api_key: str
    servers: frozenset[str]


def check_server(server_id: str) -> None:
    allowed = current_servers.get()
    if allowed is not None and server_id not in allowed:
        raise ServerNotAllowedError(server_id)


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def load_tenants(path: Path) -> dict[str, Tenant]:
    """Tenants by the SHA-256 hex digest of their bearer token.

    Each ``[tenants.<name>]`` table holds ``token_sha256``, ``panel_url``, ``key_env`` (the
    environment variable holding the panel Client API key) and ``servers``.
    """
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    tenants: dict[str, Tenant] = {}
    for name, entry in (data.get("tenants") or {}).items():
        digest = str(entry.get("token_sha256", "")).lower()
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError(f"tenant {name}: token_sha256 must be a SHA-256 hex digest")
        if digest in tenants:
            raise ValueError(f"tenant {name}: token_sha256 already used by {tenants[digest].name}")
        key_env = str(entry.get("key_env", ""))
        api_key = os.environ.get(key_env, "").strip() if key_env else ""
        if not api_key:
            raise ValueError(
                f"tenant {name}: environment variable {key_env or '(key_env)'} is empty"
            )
        servers = entry.get("servers") or []
        if not servers:
            raise ValueError(f"tenant {name}: servers must list at least one server id")
        try:
            ids = frozenset(require_server_id(str(s)) for s in servers)
        except ValueError as exc:
            raise ValueError(f"tenant {name}: {exc}") from exc
        tenants[digest] = Tenant(
            name=name,
            panel_url=normalise_panel_origin(str(entry.get("panel_url", ""))),
            api_key=api_key,
            servers=ids,
        )
    if not tenants:
        raise ValueError(f"{path}: no [tenants.<name>] table")
    return tenants
