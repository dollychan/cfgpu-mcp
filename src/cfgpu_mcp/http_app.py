"""Streamable-HTTP ASGI assembly for the cfgpu MCP server.

Wraps FastMCP's ``streamable_http_app()`` with a single pure-ASGI middleware
that handles the two things multi-tenant HTTP needs and stdio does not:

1. **Per-request token** — read the ``Authorization`` header and bind it to the
   request-scoped ContextVar so the HTTP client injects the caller's own CFGPU
   token. A *pure ASGI* middleware (not Starlette's ``BaseHTTPMiddleware``) is
   required: BaseHTTPMiddleware runs the endpoint in a separate task, so a
   ContextVar set in its ``dispatch`` would not propagate to the tool call.

2. **Process-level cleanup** — ``streamable_http_app()`` overrides the Starlette
   lifespan with the session manager's, and the FastMCP constructor lifespan
   runs per session (per request in stateless mode), so shared singletons must
   *not* be closed there. We close them once here, when the inner app signals
   ``lifespan.shutdown.complete``.

3. **Dispatch lifecycle** (``dispatch:`` in config.yaml) — at startup it lets sync-model
   submissions run in the background (``task_manager.set_background_dispatch``) and
   starts the stale-row sweeper (``task_sweeper.py``); at shutdown it stops the sweeper
   and drains in-flight dispatches *before* the clients and the repository close, so a
   POST already paid for can still write its row.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from cfgpu_mcp import config, task_manager
from cfgpu_mcp.context import reset_request_token, set_request_token

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP

    from cfgpu_mcp.settings import Settings


def _token_from_scope(scope: dict) -> str | None:
    """Extract a bearer token from the ASGI scope's Authorization header."""
    for key, value in scope.get("headers") or []:
        if key == b"authorization":
            val = value.decode("latin-1").strip()
            scheme, _, rest = val.partition(" ")
            if scheme.lower() == "bearer":
                return rest.strip() or None   # "Bearer" / "Bearer " → None
            return val or None
    return None


class RequestContextMiddleware:
    """Pure-ASGI middleware: token binding (http) + dispatch lifecycle and resource
    cleanup (lifespan).

    ``settings`` is optional so the middleware can wrap an app on its own (tests); without
    it no background dispatch is enabled and no sweeper runs.
    """

    def __init__(self, app, settings: "Settings | None" = None) -> None:
        self.app = app
        self._settings = settings
        self._sweeper_stop: asyncio.Event | None = None
        self._sweeper_task: asyncio.Task | None = None

    def _start_dispatch(self) -> None:
        if self._settings is None:
            return
        dispatch = self._settings.dispatch
        task_manager.set_background_dispatch(dispatch.background)
        if not dispatch.sweep:
            return
        from cfgpu_mcp.task_sweeper import TaskSweeper, dispatching_ceiling

        sweeper = TaskSweeper(
            config.get_task_repository,
            interval=dispatch.sweep_interval,
            dispatching_after=dispatching_ceiling(self._settings),
            submitting_after=dispatch.submitting_after,
            adapter_for=lambda adapter_id: config.get_registry().get(adapter_id),
        )
        self._sweeper_stop = asyncio.Event()
        self._sweeper_task = asyncio.create_task(sweeper.run(self._sweeper_stop))

    async def _stop_dispatch(self) -> None:
        task_manager.set_background_dispatch(False)
        if self._sweeper_stop is not None:
            self._sweeper_stop.set()
        if self._sweeper_task is not None:
            try:
                await asyncio.wait_for(self._sweeper_task, timeout=10)
            except Exception:  # noqa: BLE001 — shutdown goes on regardless
                logger.exception("stopping the task sweeper failed")
            self._sweeper_task = None
        drain = self._settings.dispatch.drain_seconds if self._settings is not None else 0
        if drain > 0:
            left = await task_manager.drain_dispatches(drain)
            if left:
                logger.warning("%d dispatch(es) still running after %.0fs; cancelled and recorded as lost", left, drain)

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            token = set_request_token(_token_from_scope(scope))
            try:
                await self.app(scope, receive, send)
            finally:
                reset_request_token(token)
            return

        if scope["type"] == "lifespan":
            async def send_wrapper(message):
                if message["type"] == "lifespan.startup.complete":
                    try:
                        self._start_dispatch()
                    except Exception:  # noqa: BLE001 — serve anyway, inline dispatch
                        logger.exception("dispatch lifecycle failed to start")
                    await send(message)
                    return
                # Clean up on either shutdown terminal state. The drain runs *before*
                # the message is forwarded — once uvicorn has it, the loop may be torn
                # down under anything still running — and is bounded by drain_seconds.
                # close() runs after forwarding so a slow/raising close() can't stall the
                # ASGI protocol.
                if message["type"] in ("lifespan.shutdown.complete", "lifespan.shutdown.failed"):
                    try:
                        await self._stop_dispatch()
                    except Exception:  # noqa: BLE001
                        logger.exception("dispatch drain failed during shutdown")
                    await send(message)
                    try:
                        await config.close()
                    except Exception:
                        logger.exception("config.close() failed during shutdown")
                else:
                    await send(message)

            await self.app(scope, receive, send_wrapper)
            return

        await self.app(scope, receive, send)


def build_http_app(mcp: "FastMCP", settings: "Settings"):
    """Configure FastMCP HTTP settings and return the wrapped ASGI app."""
    if not settings.http.stateless:
        # Per-request token isolation relies on the request-scoped ContextVar set
        # by RequestContextMiddleware. With stateless_http=False, FastMCP runs tool
        # calls inside a long-lived session task whose context is frozen at the
        # session's first request, so every later request would reuse the first
        # caller's token — a cross-tenant leak. Refuse the unsafe combination loudly
        # rather than shipping silent token bleed.
        raise ValueError(
            "http.stateless=false is incompatible with per-request CFGPU token "
            "isolation: MCP session tasks freeze the request token, leaking one "
            "tenant's token to others. Set http.stateless=true, or run single-tenant "
            "with a shared CFGPU_API_TOKEN."
        )
    mcp.settings.stateless_http = settings.http.stateless
    mcp.settings.host = settings.http.host
    mcp.settings.port = settings.http.port
    return RequestContextMiddleware(mcp.streamable_http_app(), settings)
