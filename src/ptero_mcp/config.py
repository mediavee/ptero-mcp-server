"""Typed configuration loaded from environment variables."""

from __future__ import annotations

from typing import Self
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from ptero_mcp.urls import normalise_panel_origin


class Settings(BaseSettings):
    """Server settings.

    Values are loaded from process environment, then ``.env`` (if present).
    Field names use snake_case; env vars use SCREAMING_SNAKE_CASE.

    Panel URL and API key are **not** loaded here — they are provided
    per-request via the ``X-Pterodactyl-Url`` and ``X-Pterodactyl-Key``
    HTTP headers so a single instance can serve any number of panels and
    operators with strict isolation (one console buffer per
    panel + key + server triple). With ``TOKEN_EXCHANGE_URL``, they come
    from the exchange of the person's own token instead.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    mcp_auth_token: SecretStr | None = Field(None, description="Bearer token for HTTP clients.")
    token_exchange_url: str = Field(
        "",
        description="Panel endpoint that exchanges a person's token for their API key (RFC 8693). "
        "Set, it replaces MCP_AUTH_TOKEN and the X-Pterodactyl-* headers.",
    )
    read_only: bool = Field(
        False,
        description="Serve only the tools that change nothing and give out no database "
        "password or backup link.",
    )

    @field_validator("mcp_auth_token", mode="after")
    @classmethod
    def _reject_blank_token(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and value.get_secret_value().strip() == "":
            raise ValueError("MCP_AUTH_TOKEN must not be empty")
        return value

    @model_validator(mode="after")
    def _one_way_in(self) -> Self:
        if (self.mcp_auth_token is None) == (self.token_exchange_url == ""):
            raise ValueError("set either MCP_AUTH_TOKEN or TOKEN_EXCHANGE_URL")
        if self.token_exchange_url:
            normalise_panel_origin(self.exchange_panel)
        return self

    allowed_panels: str = Field(
        "",
        description="Comma-separated panel origins this instance may call. Empty: any origin.",
    )

    @field_validator("allowed_panels", mode="after")
    @classmethod
    def _reject_bad_origin(cls, value: str) -> str:
        for origin in filter(None, map(str.strip, value.split(","))):
            normalise_panel_origin(origin)
        return value

    http_host: str = Field("0.0.0.0", description="HTTP bind host.")
    http_port: int = Field(3000, ge=1, le=65535, description="HTTP bind port.")

    console_buffer_size: int = Field(5000, ge=10, description="Per-server ring buffer size.")
    console_idle_ttl: int = Field(
        600, ge=10, description="Idle TTL in seconds before a console session is reaped."
    )

    panel_label: str | None = Field(
        None,
        description="Name for the panel this instance acts on (e.g. prod, dev), echoed in every "
        "tool result. Unset: the panel host.",
    )

    log_level: str = Field("INFO", description="Logger level (DEBUG, INFO, WARNING, ERROR).")
    log_json: bool = Field(False, description="Emit logs as JSON.")

    @property
    def exchange_panel(self) -> str:
        parsed = urlsplit(self.token_exchange_url)
        return f"{parsed.scheme}://{parsed.netloc}"

    @property
    def allowed_panel_origins(self) -> frozenset[str]:
        return frozenset(
            normalise_panel_origin(origin)
            for origin in filter(None, map(str.strip, self.allowed_panels.split(",")))
        )

    @property
    def console_idle_ttl_ms(self) -> int:
        return self.console_idle_ttl * 1000


def load_settings() -> Settings:
    return Settings()
