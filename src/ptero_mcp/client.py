"""Async wrapper around the Pterodactyl Client API.

Only methods used by the MCP tools are implemented. Responses are returned as
parsed JSON; the panel uses a JSON:API-flavored ``object``/``attributes``
fractal envelope — callers are responsible for unwrapping when they care.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from contextvars import ContextVar
from typing import Any, Literal

import httpx

from ptero_mcp.config import Settings
from ptero_mcp.ids import (
    require_backup_uuid,
    require_database_id,
    require_numeric_id,
    require_server_id,
)
from ptero_mcp.logging import get_logger
from ptero_mcp.tenants import check_server, current_servers
from ptero_mcp.urls import normalise_panel_origin, redact_url

log = get_logger(__name__)


PowerSignal = Literal["start", "stop", "restart", "kill"]
ScheduleAction = Literal["command", "power", "backup"]
ActivitySort = Literal["timestamp", "-timestamp"]


# Set per-request by the HTTP middleware from X-Pterodactyl-Url /
# X-Pterodactyl-Key headers. Read by every client method so a single
# PterodactylClient instance can serve any number of panels and operator
# keys with strict isolation.
current_panel_url: ContextVar[str | None] = ContextVar("ptero_panel_url", default=None)
current_api_key: ContextVar[str | None] = ContextVar("ptero_api_key", default=None)


class MissingCredentialsError(RuntimeError):
    """Raised when a tool runs without panel URL and API key in the request context."""


@contextlib.contextmanager
def use_credentials(panel_url: str, api_key: str) -> Iterator[None]:
    """Set both contextvars for the body of the ``with`` block.

    Used by the console hub's background tasks (run loop, refresh loop) to
    authenticate Pterodactyl calls outside the originating request task.
    """
    url_token = current_panel_url.set(panel_url)
    key_token = current_api_key.set(api_key)
    try:
        yield
    finally:
        current_api_key.reset(key_token)
        current_panel_url.reset(url_token)


def _server_path(server_id: str, *segments: str) -> str:
    require_server_id(server_id)
    check_server(server_id)
    return "/servers/" + "/".join((server_id, *segments))


def _backup_path(server_id: str, backup_uuid: str, *segments: str) -> str:
    require_backup_uuid(backup_uuid)
    return _server_path(server_id, "backups", backup_uuid, *segments)


def _database_path(server_id: str, database_id: str, *segments: str) -> str:
    require_database_id(database_id)
    return _server_path(server_id, "databases", database_id, *segments)


def _total(listed: Any) -> int | None:
    try:
        return int(listed["meta"]["pagination"]["total"])
    except (KeyError, TypeError, ValueError):
        return None


class PterodactylError(Exception):
    """Wraps a non-2xx response from the panel."""

    def __init__(self, message: str, status: int, body: object) -> None:
        super().__init__(message)
        self.status = status
        self.body = body


class WebsocketCredentials:
    __slots__ = ("socket", "token")

    def __init__(self, token: str, socket: str) -> None:
        self.token = token
        self.socket = socket


class PterodactylClient:
    """Thin async wrapper over the Pterodactyl Client API.

    Holds a long-lived TCP pool (``httpx.AsyncClient`` with no base URL),
    but reads the panel URL and API key from contextvars on every request
    so the same client serves any panel and any operator without leaking
    credentials between concurrent requests.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._http = httpx.AsyncClient(
            headers={"Accept": "application/json"},
            timeout=httpx.Timeout(30.0, connect=10.0),
            # Connect retries live in the GET loop below. Leaving them on the
            # transport would send a POST again after this method had stopped.
            transport=httpx.AsyncHTTPTransport(retries=0),
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    # ──────────────────────────── core request ────────────────────────────

    async def _request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: Any | None = None,
        retries: int = 3,
    ) -> Any:
        params = {k: v for k, v in (query or {}).items() if v is not None}

        panel_url = current_panel_url.get()
        api_key = current_api_key.get()
        if not panel_url or not api_key:
            raise MissingCredentialsError(
                "No Pterodactyl panel URL / API key in request context — "
                "the HTTP middleware should have rejected this request earlier."
            )

        # GET may be repeated. A write is sent once: a timeout can mean the panel
        # already applied it, and a second POST would apply it again.
        attempts = retries if method.upper() == "GET" else 1
        url = normalise_panel_origin(panel_url) + "/api/client" + (path or "")
        request_headers = {"Authorization": f"Bearer {api_key}"}

        last_exc: Exception | None = None
        backoff = 0.4
        for attempt in range(attempts):
            try:
                resp = await self._http.request(
                    method, url, params=params, json=body, headers=request_headers
                )
            except httpx.RequestError as exc:
                last_exc = exc
                detail = redact_url(str(exc))
                if attempt == attempts - 1:
                    log.error(
                        "panel_request_network_error",
                        method=method,
                        path=path,
                        attempt=attempt + 1,
                        error=detail,
                    )
                    raise PterodactylError(
                        f"Pterodactyl API {method} {path} network error: {detail}", 0, None
                    ) from exc
                log.warning(
                    "panel_request_network_retry",
                    method=method,
                    path=path,
                    attempt=attempt + 1,
                    backoff_s=backoff,
                    error=detail,
                )
                await asyncio.sleep(backoff)
                backoff *= 2
                continue

            if resp.status_code >= 500 and attempt < attempts - 1:
                log.warning(
                    "panel_request_server_error_retry",
                    method=method,
                    path=path,
                    status=resp.status_code,
                    attempt=attempt + 1,
                    backoff_s=backoff,
                )
                await asyncio.sleep(backoff)
                backoff *= 2
                continue

            if resp.status_code == 204:
                log.debug("panel_request", method=method, path=path, status=204)
                return None

            parsed: Any
            text = resp.text
            if text:
                try:
                    parsed = resp.json()
                except ValueError:
                    parsed = text
            else:
                parsed = None

            if not resp.is_success:
                log.warning(
                    "panel_request_failed",
                    method=method,
                    path=path,
                    status=resp.status_code,
                )
                raise PterodactylError(
                    f"Pterodactyl API {method} {path} failed: "
                    f"{resp.status_code} {resp.reason_phrase}",
                    resp.status_code,
                    parsed,
                )

            log.debug("panel_request", method=method, path=path, status=resp.status_code)
            return parsed

        # Unreachable: loop either returns or raises.
        raise PterodactylError(
            f"Pterodactyl API {method} {path} exhausted retries", 0, None
        ) from last_exc

    # ─────────────────────────────── servers ───────────────────────────────

    async def list_servers(self, page: int | None = None, per_page: int | None = None) -> Any:
        allowed = current_servers.get()
        if allowed is not None:
            data = [await self.get_server(sid) for sid in sorted(allowed)]
            return {"object": "list", "data": data}
        query: dict[str, Any] = {"page": page, "per_page": per_page}
        listed = await self._request("GET", "", query=query)
        if _total(listed) == 0:
            # Some panels list only owned servers unless asked for type=admin, which
            # leaves a subuser with an empty list; stock Pterodactyl answers it empty.
            listed = await self._request("GET", "", query={**query, "type": "admin"})
        return listed

    async def get_server(self, server_id: str) -> Any:
        return await self._request("GET", _server_path(server_id))

    async def get_resources(self, server_id: str) -> Any:
        return await self._request("GET", _server_path(server_id, "resources"))

    # ───────────────────────────────── power ───────────────────────────────

    async def send_power(self, server_id: str, signal: PowerSignal) -> None:
        await self._request("POST", _server_path(server_id, "power"), body={"signal": signal})

    # ──────────────────────────────── console ──────────────────────────────

    async def send_command(self, server_id: str, command: str) -> None:
        await self._request("POST", _server_path(server_id, "command"), body={"command": command})

    async def get_websocket_credentials(self, server_id: str) -> WebsocketCredentials:
        data = await self._request("GET", _server_path(server_id, "websocket"))
        payload = data["data"]
        return WebsocketCredentials(token=payload["token"], socket=payload["socket"])

    # ──────────────────────────────── activity ─────────────────────────────

    async def get_activity_log(
        self,
        server_id: str,
        *,
        page: int | None = None,
        per_page: int | None = None,
        event_filter: str | None = None,
        sort: ActivitySort | None = None,
    ) -> Any:
        return await self._request(
            "GET",
            _server_path(server_id, "activity"),
            query={
                "page": page,
                "per_page": per_page,
                "filter[event]": event_filter,
                "sort": sort,
                # Without this the panel omits the actor relationship and
                # entries only carry an anonymous event type — useless for
                # "who did X".
                "include": "actor",
            },
        )

    # ──────────────────────────────── backups ──────────────────────────────

    async def list_backups(
        self, server_id: str, page: int | None = None, per_page: int | None = None
    ) -> Any:
        return await self._request(
            "GET",
            _server_path(server_id, "backups"),
            query={"page": page, "per_page": per_page},
        )

    async def get_backup(self, server_id: str, backup_uuid: str) -> Any:
        return await self._request("GET", _backup_path(server_id, backup_uuid))

    async def create_backup(
        self,
        server_id: str,
        *,
        name: str | None = None,
        ignored: str | None = None,
        is_locked: bool | None = None,
    ) -> Any:
        return await self._request(
            "POST",
            _server_path(server_id, "backups"),
            body={"name": name, "ignored": ignored, "is_locked": is_locked},
        )

    async def delete_backup(self, server_id: str, backup_uuid: str) -> None:
        await self._request("DELETE", _backup_path(server_id, backup_uuid))

    async def toggle_backup_lock(self, server_id: str, backup_uuid: str) -> Any:
        return await self._request("POST", _backup_path(server_id, backup_uuid, "lock"))

    async def restore_backup(
        self, server_id: str, backup_uuid: str, truncate: bool = False
    ) -> None:
        await self._request(
            "POST",
            _backup_path(server_id, backup_uuid, "restore"),
            body={"truncate": truncate},
        )

    async def get_backup_download_url(self, server_id: str, backup_uuid: str) -> Any:
        return await self._request("GET", _backup_path(server_id, backup_uuid, "download"))

    # ─────────────────────────────── databases ─────────────────────────────

    async def list_databases(self, server_id: str) -> Any:
        return await self._request(
            "GET", _server_path(server_id, "databases"), query={"include": "password"}
        )

    async def create_database(self, server_id: str, database: str, remote: str) -> Any:
        return await self._request(
            "POST",
            _server_path(server_id, "databases"),
            body={"database": database, "remote": remote},
        )

    async def rotate_database_password(self, server_id: str, database_id: str) -> Any:
        return await self._request(
            "POST", _database_path(server_id, database_id, "rotate-password")
        )

    async def delete_database(self, server_id: str, database_id: str) -> None:
        await self._request("DELETE", _database_path(server_id, database_id))

    # ─────────────────────────────── schedules ─────────────────────────────

    async def list_schedules(self, server_id: str) -> Any:
        return await self._request("GET", _server_path(server_id, "schedules"))

    async def get_schedule(self, server_id: str, schedule_id: int) -> Any:
        return await self._request(
            "GET", _server_path(server_id, "schedules", require_numeric_id(schedule_id))
        )

    async def create_schedule(
        self,
        server_id: str,
        *,
        name: str,
        minute: str,
        hour: str,
        day_of_month: str,
        month: str,
        day_of_week: str,
        is_active: bool = True,
        only_when_online: bool = False,
    ) -> Any:
        return await self._request(
            "POST",
            _server_path(server_id, "schedules"),
            body={
                "name": name,
                "is_active": is_active,
                "only_when_online": only_when_online,
                "minute": minute,
                "hour": hour,
                "day_of_month": day_of_month,
                "month": month,
                "day_of_week": day_of_week,
            },
        )

    async def update_schedule(
        self,
        server_id: str,
        schedule_id: int,
        *,
        name: str,
        is_active: bool,
        minute: str,
        hour: str,
        day_of_month: str,
        month: str,
        day_of_week: str,
        only_when_online: bool = False,
    ) -> Any:
        return await self._request(
            "POST",
            _server_path(server_id, "schedules", require_numeric_id(schedule_id)),
            body={
                "name": name,
                "is_active": is_active,
                "only_when_online": only_when_online,
                "minute": minute,
                "hour": hour,
                "day_of_month": day_of_month,
                "month": month,
                "day_of_week": day_of_week,
            },
        )

    async def delete_schedule(self, server_id: str, schedule_id: int) -> None:
        await self._request(
            "DELETE", _server_path(server_id, "schedules", require_numeric_id(schedule_id))
        )

    async def execute_schedule(self, server_id: str, schedule_id: int) -> None:
        await self._request(
            "POST",
            _server_path(server_id, "schedules", require_numeric_id(schedule_id), "execute"),
        )

    async def create_schedule_task(
        self,
        server_id: str,
        schedule_id: int,
        *,
        action: ScheduleAction,
        time_offset: int,
        payload: str | None = None,
        sequence_id: int | None = None,
        continue_on_failure: bool = False,
    ) -> Any:
        return await self._request(
            "POST",
            _server_path(server_id, "schedules", require_numeric_id(schedule_id), "tasks"),
            body={
                "action": action,
                "payload": payload or "",
                "time_offset": time_offset,
                "sequence_id": sequence_id,
                "continue_on_failure": continue_on_failure,
            },
        )

    async def update_schedule_task(
        self,
        server_id: str,
        schedule_id: int,
        task_id: int,
        *,
        action: ScheduleAction,
        time_offset: int,
        payload: str | None = None,
        sequence_id: int | None = None,
        continue_on_failure: bool = False,
    ) -> Any:
        return await self._request(
            "POST",
            _server_path(
                server_id,
                "schedules",
                require_numeric_id(schedule_id),
                "tasks",
                require_numeric_id(task_id),
            ),
            body={
                "action": action,
                "payload": payload or "",
                "time_offset": time_offset,
                "sequence_id": sequence_id,
                "continue_on_failure": continue_on_failure,
            },
        )

    async def delete_schedule_task(self, server_id: str, schedule_id: int, task_id: int) -> None:
        await self._request(
            "DELETE",
            _server_path(
                server_id,
                "schedules",
                require_numeric_id(schedule_id),
                "tasks",
                require_numeric_id(task_id),
            ),
        )
