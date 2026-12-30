"""Keycloak ``client_credentials`` token for a catalog that needs a login.

Nothing is sent unless a token URL, a client id and a secret are all set. No log line or error here holds a token,
a secret or the text of Keycloak's answer.
"""

from __future__ import annotations

import logging
import os
import time

import httpx

logger = logging.getLogger("dcat_listener")

TOKEN_TIMEOUT = httpx.Timeout(3.0, connect=2.0)
#: a token is renewed this many seconds before it expires (half its life if that is shorter)
RENEW_BEFORE = 30


class ClientCredentials:
    def __init__(self, token_url: str, client_id: str, client_secret: str):
        self._token_url = token_url
        self._client_id = client_id
        self._client_secret = client_secret
        self._token: str | None = None
        self._renew_at = 0.0
        self._warned = False

    @classmethod
    def from_settings(
        cls, token_url: str | None, client_id: str | None, client_secret: str | None
    ) -> ClientCredentials | None:
        """Arguments first, else ``DCAT_TOKEN_URL`` / ``DCAT_CLIENT_ID`` / ``DCAT_CLIENT_SECRET``."""
        settings = (
            token_url or os.environ.get("DCAT_TOKEN_URL"),
            client_id or os.environ.get("DCAT_CLIENT_ID"),
            client_secret or os.environ.get("DCAT_CLIENT_SECRET"),
        )
        return cls(*settings) if all(settings) else None

    def invalidate(self) -> None:
        self._token = None

    async def headers(self, client: httpx.AsyncClient) -> dict[str, str]:
        """The ``Authorization`` header, or none when Keycloak gives no token.  Never raises."""
        now = time.monotonic()
        if not self._token or now >= self._renew_at:
            self._token = None
            status = None
            try:
                resp = await client.post(
                    self._token_url,
                    data={
                        "grant_type": "client_credentials",
                        "client_id": self._client_id,
                        "client_secret": self._client_secret,
                    },
                    timeout=TOKEN_TIMEOUT,
                )
                status = resp.status_code
                body = resp.json()
                token = body["access_token"]
                lifetime = float(body.get("expires_in") or 0)
                if status != 200 or not (isinstance(token, str) and token):
                    raise ValueError
            except Exception as exc:
                if not self._warned:
                    # the status or the exception type only: never the answer
                    logger.warning(
                        "dcat lineage: no token from Keycloak (%s), sending without one",
                        f"status {status}" if status else type(exc).__name__,
                    )
                    self._warned = True
                return {}
            self._warned = False
            self._token = token
            self._renew_at = now + lifetime - min(RENEW_BEFORE, lifetime / 2)
        return {"Authorization": f"Bearer {self._token}"}
