"""Exchanges a person's token for their own panel API key (RFC 8693)."""

from __future__ import annotations

import hashlib
import time
from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx

from ptero_mcp.logging import get_logger

log = get_logger(__name__)


class TokenRefusedError(Exception):
    """The panel does not accept this token, or knows no account for the person."""


class ExchangeUnavailableError(Exception):
    """The panel did not answer the exchange."""


class TokenExchange:
    """Turns the bearer of a request into a panel API key; the panel checks the token."""

    # At most this long, a token is not checked again. The panel still judges every call made
    # with the key meanwhile.
    CACHE_S = 60.0

    def __init__(self, url: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._url = url
        self._http = httpx.AsyncClient(
            headers={"Accept": "application/json"},
            timeout=15.0,
            transport=transport,
            # One client serves everyone: a cookie the panel sets for one person stays unsent.
            cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])),
        )
        self._keys: dict[bytes, tuple[str, float]] = {}

    async def aclose(self) -> None:
        await self._http.aclose()

    async def key_for(self, token: str) -> str:
        now = time.monotonic()
        digest = hashlib.sha256(token.encode()).digest()
        self._keys = {k: v for k, v in self._keys.items() if v[1] > now}
        if digest in self._keys:
            return self._keys[digest][0]

        try:
            response = await self._http.post(
                self._url,
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
                    "subject_token": token,
                    "subject_token_type": "urn:ietf:params:oauth:token-type:id_token",
                },
            )
            # RFC 8693 answers a refused token with 400; 401 and 403 can come from a proxy,
            # and 404 from a panel where the sign-in is switched off.
            if response.status_code in (400, 401, 403, 404):
                raise TokenRefusedError
            answer = response.raise_for_status().json()
            key = answer["access_token"]
            lifetime = min(self.CACHE_S, float(answer.get("expires_in", self.CACHE_S)))
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            log.error("token_exchange_failed", error_type=type(exc).__name__)
            raise ExchangeUnavailableError from exc
        if not isinstance(key, str) or not key:
            raise ExchangeUnavailableError
        self._keys[digest] = (key, now + lifetime)
        return key
