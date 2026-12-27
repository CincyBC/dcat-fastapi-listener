from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Iterable

from .hook import QueryBuffer
from .middleware import RequestContextMiddleware
from .shipper import Shipper

if TYPE_CHECKING:
    from fastapi import FastAPI
    from sqlalchemy import Engine


def attach_query_listener(
    app: FastAPI,
    engine: Engine | Iterable[Engine] | None,
    *,
    catalog_url: str,
    api_slug: str = "",
    flush_interval: float = 300.0,
    max_entries: int = 2048,
    payload_version: int = 1,
) -> tuple[QueryBuffer, Shipper]:
    """Capture the SQL each endpoint of ``app`` runs on ``engine``.

    ``engine`` is one engine or several, sync or async, or ``None``; more can be
    added later with ``shipper.attach_engine``.  Call this after anything that
    assigns ``app.router.lifespan_context``.
    """
    buf = QueryBuffer(max_entries=max_entries)
    shipper = Shipper(
        buf, catalog_url=catalog_url, api_slug=api_slug, payload_version=payload_version
    )

    app.add_middleware(RequestContextMiddleware)
    if engine is None:
        engines = []
    elif isinstance(engine, (list, tuple, set)):
        engines = list(engine)
    else:
        engines = [engine]
    for one in engines:
        shipper.attach_engine(one)

    original_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def _lifespan(a):
        timer: asyncio.TimerHandle | None = None

        async def _periodic_flush():
            nonlocal timer
            try:
                await shipper.flush()
            except Exception:
                pass
            loop = asyncio.get_running_loop()
            timer = loop.call_later(flush_interval, lambda: loop.create_task(_periodic_flush()))

        loop = asyncio.get_running_loop()
        timer = loop.call_later(flush_interval, lambda: loop.create_task(_periodic_flush()))

        try:
            async with original_lifespan(a) as state:
                yield state
        finally:
            if timer is not None:
                timer.cancel()
            await _flush_on_shutdown()

    async def _flush_on_shutdown():
        try:
            await shipper.flush()
        except Exception:
            pass

    app.router.lifespan_context = _lifespan
    app.router.on_shutdown.append(_flush_on_shutdown)

    return buf, shipper
