import asyncio

import pytest

from cfgpu_mcp.context import get_request_token
from cfgpu_mcp.http_app import RequestContextMiddleware, _token_from_scope


def test_token_from_scope_parses_bearer():
    scope = {"headers": [(b"authorization", b"Bearer abc123")]}
    assert _token_from_scope(scope) == "abc123"


def test_token_from_scope_bare_value_and_missing():
    assert _token_from_scope({"headers": [(b"authorization", b"rawtoken")]}) == "rawtoken"
    assert _token_from_scope({"headers": [(b"content-type", b"application/json")]}) is None
    assert _token_from_scope({"headers": []}) is None


def test_token_from_scope_empty_bearer_is_none():
    # "Bearer " (trailing space) and "Bearer" (no value) must not parse to the
    # literal "Bearer" — they fall back to None so env/auth-error handling kicks in.
    assert _token_from_scope({"headers": [(b"authorization", b"Bearer ")]}) is None
    assert _token_from_scope({"headers": [(b"authorization", b"Bearer")]}) is None


@pytest.mark.asyncio
async def test_middleware_binds_token_during_http_call_and_resets_after():
    seen = {}

    async def inner(scope, receive, send):
        seen["token"] = get_request_token()

    mw = RequestContextMiddleware(inner)
    scope = {"type": "http", "headers": [(b"authorization", b"Bearer tok-xyz")]}

    async def receive():
        return {}

    async def send(message):
        pass

    await mw(scope, receive, send)
    assert seen["token"] == "tok-xyz"        # endpoint task saw the token
    assert get_request_token() is None        # reset after the request


@pytest.mark.asyncio
async def test_middleware_closes_resources_on_lifespan_shutdown(monkeypatch):
    calls = {"n": 0}

    async def fake_close():
        calls["n"] += 1

    monkeypatch.setattr("cfgpu_mcp.config.close", fake_close)

    async def inner(scope, receive, send):
        # emulate the inner app completing its shutdown
        await send({"type": "lifespan.shutdown.complete"})

    mw = RequestContextMiddleware(inner)
    sent = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "lifespan.shutdown"}

    await mw({"type": "lifespan"}, receive, send)

    assert calls["n"] == 1                              # cleanup ran once
    assert sent == [{"type": "lifespan.shutdown.complete"}]  # and was forwarded


def test_build_http_app_rejects_stateful_mode():
    from cfgpu_mcp.http_app import build_http_app
    from cfgpu_mcp.settings import Settings, HttpSettings

    settings = Settings(http=HttpSettings(stateless=False))
    with pytest.raises(ValueError, match="stateless"):
        build_http_app(object(), settings)  # mcp arg never touched before the guard


@pytest.mark.asyncio
async def test_lifespan_runs_the_dispatch_lifecycle(monkeypatch):
    """Startup enables background dispatch and starts the sweeper; shutdown stops both
    and drains in-flight dispatches *before* shutdown.complete is forwarded (after it,
    uvicorn may tear the loop down under them) and before close()."""
    from cfgpu_mcp import task_manager
    from cfgpu_mcp.settings import Settings

    order = []

    async def fake_close():
        order.append("close")

    async def fake_drain(timeout):
        order.append(("drain", timeout))
        return 0

    class FakeSweeper:
        def __init__(self, *a, **kw):
            pass

        async def run(self, stop):
            order.append("sweeper-start")
            await stop.wait()
            order.append("sweeper-stop")

    monkeypatch.setattr("cfgpu_mcp.config.close", fake_close)
    monkeypatch.setattr(task_manager, "drain_dispatches", fake_drain)
    monkeypatch.setattr("cfgpu_mcp.task_sweeper.TaskSweeper", FakeSweeper)

    seen_background = {}

    async def inner(scope, receive, send):
        await send({"type": "lifespan.startup.complete"})
        await asyncio.sleep(0.01)  # let the sweeper task start
        seen_background["on"] = task_manager._background_dispatch
        await send({"type": "lifespan.shutdown.complete"})

    sent = []

    async def send(message):
        order.append(message["type"])
        sent.append(message)

    async def receive():
        return {}

    settings = Settings()
    settings.dispatch.drain_seconds = 7
    try:
        await RequestContextMiddleware(inner, settings)({"type": "lifespan"}, receive, send)
    finally:
        task_manager.set_background_dispatch(False)

    assert seen_background["on"] is True
    assert task_manager._background_dispatch is False
    assert order == [
        "lifespan.startup.complete",
        "sweeper-start",
        "sweeper-stop",
        ("drain", 7),
        "lifespan.shutdown.complete",
        "close",
    ]


@pytest.mark.asyncio
async def test_lifespan_without_settings_enables_nothing(monkeypatch):
    from cfgpu_mcp import task_manager

    async def fake_close():
        pass

    monkeypatch.setattr("cfgpu_mcp.config.close", fake_close)

    async def inner(scope, receive, send):
        await send({"type": "lifespan.startup.complete"})
        assert task_manager._background_dispatch is False
        await send({"type": "lifespan.shutdown.complete"})

    async def send(message):
        pass

    async def receive():
        return {}

    await RequestContextMiddleware(inner)({"type": "lifespan"}, receive, send)
