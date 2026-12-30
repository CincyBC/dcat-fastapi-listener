from __future__ import annotations

import logging

import httpx

from .auth import ClientCredentials
from .hook import QueryBuffer, install_hook

logger = logging.getLogger("dcat_listener")


class Shipper:
    def __init__(
        self,
        buf: QueryBuffer,
        *,
        catalog_url: str,
        api_slug: str,
        payload_version: int = 1,
        credentials: ClientCredentials | None = None,
    ):
        if payload_version not in (1, 2):
            raise ValueError("payload_version must be 1 or 2")
        self._buf = buf
        self._catalog_url = catalog_url
        self._api_slug = api_slug
        self.payload_version = payload_version
        self._reported_unparsed = 0
        self._credentials = credentials
        self._warned_refused = False

    def attach_engine(self, engine) -> None:
        """Listen to one more engine, e.g. one created after startup.  Idempotent."""
        install_hook(engine, self._buf, self.payload_version)

    def build_payload(self, buf: QueryBuffer | None = None) -> dict:
        buf = self._buf if buf is None else buf
        if self.payload_version == 2:
            return {
                "api_slug": self._api_slug,
                "version": 2,
                "mappings": [
                    {
                        "method": method,
                        "path": path,
                        "database": database,
                        "reads": {t: sorted(c) for t, c in sorted(access["reads"].items())},
                        "writes": {t: sorted(c) for t, c in sorted(access["writes"].items())},
                    }
                    for (method, path, database), access in sorted(buf.snapshot_access().items())
                ],
            }
        col_snap = buf.snapshot_columns()
        return {
            "api_slug": self._api_slug,
            "mappings": [
                {
                    "method": method,
                    "path": path,
                    "tables": sorted(tables),
                    "columns": {
                        t: sorted(c)
                        for t, c in col_snap.get((method, path), {}).items()
                    } or None,
                }
                for (method, path), tables in buf.snapshot().items()
            ],
        }

    async def flush(self) -> None:
        unparsed = self._buf.unparsed
        if unparsed > self._reported_unparsed:
            logger.info(
                "dcat lineage: %d statements could not be parsed",
                unparsed - self._reported_unparsed,
            )
            self._reported_unparsed = unparsed
        if not len(self._buf):
            return
        taken = self._buf.drain()
        sent = False
        try:
            async with httpx.AsyncClient() as client:
                auth = {}
                if self._credentials:
                    headers = await self._credentials.headers(client)
                    if headers:
                        auth["headers"] = headers
                resp = await client.post(
                    self._catalog_url,
                    json=self.build_payload(taken),
                    timeout=10.0,
                    **auth,
                )
                if resp.status_code in (401, 403):
                    self._refused(resp.status_code)
                resp.raise_for_status()
            sent = True
            self._warned_refused = False
        except Exception:
            logger.debug("dcat lineage: flush failed, keeping the mappings")
        finally:
            if not sent:
                self._buf.merge(taken)

    def _refused(self, status: int) -> None:
        if self._credentials:
            self._credentials.invalidate()
        if not self._warned_refused:
            logger.warning(
                "dcat lineage: the catalog refused the flush (status %d), check the Keycloak client; "
                "keeping the mappings",
                status,
            )
            self._warned_refused = True
