from __future__ import annotations

from contextvars import ContextVar

from starlette.routing import Match

# The ASGI scope of the request being served.  The route is read from it when a
# query runs, because routing happens after this middleware is entered.
_current_scope: ContextVar[dict | None] = ContextVar("_current_scope", default=None)


def get_current_route() -> tuple[str, str] | None:
    scope = _current_scope.get()
    if scope is None:
        return None
    path = _path_template(scope)
    return (scope["method"], path) if path else None


def _path_template(scope) -> str | None:
    """The route's path as in OpenAPI.  Never the requested URL, which holds values."""
    # FastAPI >= 0.137 keeps included routers nested: scope["route"].path lacks
    # their prefixes and the full template is in the effective route context.
    context = (scope.get("fastapi") or {}).get("effective_route_context")
    path = getattr(context, "path", None)
    if path:
        return path
    path = getattr(scope.get("route"), "path", None)
    if path:
        return path
    app = scope.get("app")
    for route in getattr(app, "routes", []):
        match, _ = route.matches(scope)
        if match == Match.FULL:
            return getattr(route, "path", None)
    return None


class RequestContextMiddleware:
    """Pure ASGI, so streaming bodies and background tasks run inside the call."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        token = _current_scope.set(scope)
        try:
            await self.app(scope, receive, send)
        finally:
            _current_scope.reset(token)
