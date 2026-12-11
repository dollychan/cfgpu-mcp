"""Sync models under ``wait=False``: background dispatch, row convergence, the sweeper.

sync-model-to-async.md §1.2 (3) / request-id-durability.md D5 + D7. Before this, a sync
model's ``generate_*(wait=False)`` held the call for the whole generation (its result
arrives in the POST answer), ``task_wait`` on a ``dispatching`` sync row returned at once,
and any failure the dispatch did not anticipate — or the process dying — left the row
``dispatching`` forever. Each test below pins one of those closed.

As in test_request_id_durability.py, assertions are made against the persisted row: it is
what every later reader (task_status, task_wait, a host's recovery path) actually sees.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from cfgpu_mcp import task_manager
from cfgpu_mcp.client import db as db_ops
from cfgpu_mcp.client.repository import SqliteTaskRepository
from cfgpu_mcp.errors import CFGPUError
from cfgpu_mcp.task_manager import TaskManager, single_client
from cfgpu_mcp.task_sweeper import TaskSweeper, dispatching_ceiling
from cfgpu_mcp.tool_registry import GenerateImageInput, GenerateVideoInput, NormalizedResult


@pytest.fixture(autouse=True)
def _background_switch():
    """Background dispatch is process-wide state; every test starts with it off."""
    task_manager.set_background_dispatch(False)
    yield
    task_manager.set_background_dispatch(False)


async def _make_tm():
    db = await db_ops.open_db(":memory:")
    repo = SqliteTaskRepository(db)
    return TaskManager(single_client(AsyncMock()), repo), db, repo


def _sync_adapter():
    adapter = MagicMock()
    adapter.adapter_id = "doubao-seedream-5-0-pro"
    adapter.model_name = "doubao-seedream-5-0-pro"
    adapter.task_type = "image"
    adapter.is_async = False
    adapter.endpoint = "/v1/images/generations"
    adapter.build_payload.return_value = {"model": "test", "prompt": "x"}
    adapter.parse_response.return_value = NormalizedResult(
        urls=["https://cdn/img.jpg"],
        expires_at=datetime.now(UTC) + timedelta(hours=24),
        task_id=None, model_used="test", seed=None, usage=None,
    )
    return adapter


def _async_adapter():
    adapter = MagicMock()
    adapter.adapter_id = "wan-2-0"
    adapter.model_name = "wan-video"
    adapter.task_type = "video"
    adapter.is_async = True
    adapter.endpoint = "/v1/video/tasks"
    adapter.build_payload.return_value = {"model": "wan-video"}
    adapter.extract_task_id.return_value = "cfgpu-1"
    adapter.extract_eta.return_value = None
    return adapter


async def _until(predicate, *, tries: int = 300):
    for _ in range(tries):
        value = await predicate()
        if value:
            return value
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


def _blocking_post(gate: asyncio.Event, body: dict | None = None):
    async def _post(endpoint, payload):
        await gate.wait()
        return body or {"data": [{"url": "https://cdn/img.jpg"}]}
    return _post


# ── Background dispatch ──────────────────────────────────────────────────────


async def test_background_returns_dispatching_before_the_post_answers():
    """The bug as observed: a sync submission under wait=False must not hold the call
    for the generation. It returns the row as it stands, and the result lands on the
    row when the POST answers."""
    task_manager.set_background_dispatch(True)
    tm, db, repo = await _make_tm()
    gate = asyncio.Event()
    tm._client_for(None).post = _blocking_post(gate)

    task = await asyncio.wait_for(
        tm.create(_sync_adapter(), GenerateImageInput(prompt="x", request_id="bg-1"), background=True),
        timeout=1,
    )
    assert task.id == "bg-1"
    assert task.status == "dispatching"
    assert (await repo.get_task("bg-1"))["status"] == "dispatching"
    assert "bg-1" in task_manager.inflight_task_ids()

    gate.set()
    row = await _until(lambda: _row_if(repo, "bg-1", "succeeded"))
    assert row["result"]["urls"] == ["https://cdn/img.jpg"]
    await _until(lambda: _async_true("bg-1" not in task_manager.inflight_task_ids()))
    await db.close()


async def _row_if(repo, task_id, status):
    row = await repo.get_task(task_id)
    return row if row and row["status"] == status else None


async def _async_true(value):
    return value


async def test_background_is_ignored_unless_the_server_enabled_it():
    """A short-lived caller (CLI) never enables it: it would exit with the POST running,
    the charge incurred and the result lost."""
    tm, db, repo = await _make_tm()
    tm._client_for(None).post = AsyncMock(return_value={"data": [{"url": "u"}]})

    task = await tm.create(_sync_adapter(), GenerateImageInput(prompt="x", request_id="cli"), background=True)

    assert task.status == "succeeded"
    await db.close()


async def test_async_models_keep_the_inline_submission():
    """An async model's POST answers in seconds with its upstream id; backgrounding it
    would only hide that id from the receipt."""
    task_manager.set_background_dispatch(True)
    tm, db, repo = await _make_tm()
    tm._client_for(None).post = AsyncMock(return_value={"id": "cfgpu-1"})

    task = await tm.create(_async_adapter(), GenerateVideoInput(prompt="x", request_id="v"), background=True)

    assert task.status == "pending"
    await db.close()


async def test_a_replay_during_background_dispatch_sends_nothing_new():
    task_manager.set_background_dispatch(True)
    tm, db, repo = await _make_tm()
    gate = asyncio.Event()
    calls = []

    async def _post(endpoint, payload):
        calls.append(1)
        await gate.wait()
        return {"data": [{"url": "u"}]}

    tm._client_for(None).post = _post
    req = GenerateImageInput(prompt="x", request_id="dup")
    await tm.create(_sync_adapter(), req, background=True)
    again = await tm.create(_sync_adapter(), req, background=True)

    assert again.status == "dispatching"
    gate.set()
    await _until(lambda: _row_if(repo, "dup", "succeeded"))
    assert len(calls) == 1
    await db.close()


# ── Convergence: no exit from a dispatch leaves the row dispatching ──────────


@pytest.mark.parametrize("background", [False, True])
async def test_a_parse_failure_converges_the_row(background):
    """An adapter raising while it reads the answer used to escape ``_dispatch`` with the
    row still ``dispatching`` — and nothing ever wrote it again."""
    task_manager.set_background_dispatch(background)
    tm, db, repo = await _make_tm()
    adapter = _sync_adapter()
    adapter.parse_response.side_effect = KeyError("data")
    tm._client_for(None).post = AsyncMock(return_value={"unexpected": True})

    req = GenerateImageInput(prompt="x", request_id="parse")
    if background:
        await tm.create(adapter, req, background=True)
    else:
        with pytest.raises(KeyError):
            await tm.create(adapter, req)

    row = await _until(lambda: _row_if(repo, "parse", "failed"))
    assert row["payload"]["_error_type"] == "submission_lost"
    assert "KeyError" in row["error"]
    assert "请直接重新发起" in row["error"]
    await db.close()


async def test_a_recorded_refusal_is_not_overwritten_by_the_converge():
    """``_record_submit_failure`` knows more than the catch-all: a 4xx refusal keeps its
    own type, it is not relabelled ``submission_lost``."""
    tm, db, repo = await _make_tm()
    tm._client_for(None).post = AsyncMock(side_effect=CFGPUError(
        error_type="invalid_params", user_message="尺寸不支持", original={},
    ))

    with pytest.raises(CFGPUError):
        await tm.create(_sync_adapter(), GenerateImageInput(prompt="x", request_id="refused"))

    row = await repo.get_task("refused")
    assert row["status"] == "failed"
    assert row["error"] == "尺寸不支持"
    assert "_error_type" not in row["payload"]
    await db.close()


async def test_drain_cancels_a_stuck_dispatch_and_records_it_lost():
    """Shutdown: what does not finish within the drain is cancelled while the repository
    is still open, so the row says what happened instead of ``dispatching``."""
    task_manager.set_background_dispatch(True)
    tm, db, repo = await _make_tm()
    tm._client_for(None).post = _blocking_post(asyncio.Event())  # never answers

    await tm.create(_sync_adapter(), GenerateImageInput(prompt="x", request_id="stuck"), background=True)
    left = await task_manager.drain_dispatches(0.05)

    assert left == 1
    row = await repo.get_task("stuck")
    assert row["status"] == "failed"
    assert row["payload"]["_error_type"] == "submission_lost"
    assert "服务在等待上游结果时停止" in row["error"]
    await db.close()


# ── wait(): a sync row still in flight is watched, not returned ──────────────


async def test_wait_follows_a_dispatching_sync_row_to_its_result():
    """``task_wait`` on a background submission: before, the sync early-return answered
    ``dispatching`` instantly, round after round, until the caller gave up."""
    task_manager.set_background_dispatch(True)
    tm, db, repo = await _make_tm()
    gate = asyncio.Event()
    tm._client_for(None).post = _blocking_post(gate)
    adapter = _sync_adapter()
    req = GenerateImageInput(prompt="x", request_id="w")

    task = await tm.create(adapter, req, background=True)
    waiting = asyncio.create_task(tm.wait(task, adapter, req))
    await asyncio.sleep(0.05)
    assert not waiting.done()

    gate.set()
    outcome = await asyncio.wait_for(waiting, timeout=5)
    assert outcome.task.status == "succeeded"
    assert outcome.task.result["urls"] == ["https://cdn/img.jpg"]
    await db.close()


async def test_wait_raises_a_sync_row_that_failed_while_watched():
    task_manager.set_background_dispatch(True)
    tm, db, repo = await _make_tm()
    gate = asyncio.Event()
    adapter = _sync_adapter()
    adapter.parse_response.side_effect = ValueError("bad body")
    tm._client_for(None).post = _blocking_post(gate)
    req = GenerateImageInput(prompt="x", request_id="wf")

    task = await tm.create(adapter, req, background=True)
    waiting = asyncio.create_task(tm.wait(task, adapter, req))
    gate.set()
    with pytest.raises(CFGPUError) as exc:
        await asyncio.wait_for(waiting, timeout=5)
    assert exc.value.error_type == "submission_lost"
    await db.close()


async def test_wait_on_a_dead_dispatching_row_stops_at_its_budget():
    """Nothing in this process is writing the row: the wait hands it back non-terminal
    when its budget runs out instead of watching a dead row."""
    tm, db, repo = await _make_tm()
    adapter = _sync_adapter()
    await repo.insert_task("dead", adapter.adapter_id, "dispatching", {})
    task = await tm.status("dead")

    outcome = await asyncio.wait_for(tm.wait(task, adapter, GenerateImageInput(prompt="x"), timeout=1), timeout=5)

    assert outcome.task.status == "dispatching"
    await db.close()


async def test_sync_wait_budget_follows_the_client_ceiling():
    client = MagicMock()
    client.request_timeout = 90.0
    tm = TaskManager(single_client(client), MagicMock())

    assert tm._sync_wait_budget(_sync_adapter()) == 90 + task_manager.SYNC_WRITEBACK_GRACE_SECONDS


async def test_wait_still_returns_a_terminal_sync_row_untouched():
    tm, db, repo = await _make_tm()
    tm._client_for(None).post = AsyncMock(return_value={"data": [{"url": "u"}]})
    adapter = _sync_adapter()
    req = GenerateImageInput(prompt="x")
    task = await tm.create(adapter, req)

    outcome = await tm.wait(task, adapter, req)

    assert outcome.task is task
    await db.close()


# ── The sweeper ──────────────────────────────────────────────────────────────


def _sweeper(repo, **kw):
    async def _repo():
        return repo
    return TaskSweeper(
        _repo, interval=30, dispatching_after=kw.get("dispatching_after", 240),
        submitting_after=kw.get("submitting_after", 60),
        adapter_for=kw.get("adapter_for"),
    )


async def _aged(repo, db, task_id, status, age, now):
    await repo.insert_task(task_id, "doubao-seedream-5-0-pro", status, {"model": "m"})
    await db.execute("UPDATE tasks SET updated_at=? WHERE id=?", (now - age, task_id))
    await db.commit()


async def test_sweeper_converges_only_rows_past_their_ceiling():
    tm, db, repo = await _make_tm()
    now = 10_000.0
    await _aged(repo, db, "old-dispatch", "dispatching", 300, now)
    await _aged(repo, db, "young-dispatch", "dispatching", 100, now)
    await _aged(repo, db, "old-submit", "submitting", 120, now)
    await _aged(repo, db, "async-running", "running", 9_000, now)

    converged = await _sweeper(repo, adapter_for=lambda _id: _sync_adapter()).sweep_once(now=now)

    assert converged == 2
    lost = await repo.get_task("old-dispatch")
    assert lost["status"] == "failed"
    assert lost["payload"]["_error_type"] == "submission_lost"
    assert "300 秒" in lost["error"] and "请直接重新发起" in lost["error"]
    submit = await repo.get_task("old-submit")
    assert submit["status"] == "failed"
    assert "没有计费" in submit["error"]
    assert (await repo.get_task("young-dispatch"))["status"] == "dispatching"
    assert (await repo.get_task("async-running"))["status"] == "running"  # has an upstream id
    await db.close()


async def test_sweeper_skips_a_dispatch_alive_in_this_process():
    task_manager.set_background_dispatch(True)
    tm, db, repo = await _make_tm()
    gate = asyncio.Event()
    tm._client_for(None).post = _blocking_post(gate)
    await tm.create(_sync_adapter(), GenerateImageInput(prompt="x", request_id="alive"), background=True)

    converged = await _sweeper(repo, dispatching_after=0).sweep_once(now=10**10)

    assert converged == 0
    gate.set()
    await _until(lambda: _row_if(repo, "alive", "succeeded"))
    await db.close()


async def test_sweeper_loses_to_a_verdict_written_after_its_read():
    """Compare-and-set: the real answer arriving between the sweeper's read and its write
    is kept."""
    tm, db, repo = await _make_tm()
    now = 10_000.0
    await _aged(repo, db, "race", "dispatching", 300, now)
    real_list = repo.list_stale_tasks

    async def _list_then_answer(*a, **kw):
        rows = await real_list(*a, **kw)
        if any(r["id"] == "race" for r in rows):
            await repo.update_task("race", "succeeded", result={"urls": ["u"]})
        return rows

    repo.list_stale_tasks = _list_then_answer
    converged = await _sweeper(repo).sweep_once(now=now)

    assert converged == 0
    assert (await repo.get_task("race"))["status"] == "succeeded"
    await db.close()


async def test_sweeper_wording_survives_a_model_no_longer_loaded():
    tm, db, repo = await _make_tm()
    now = 10_000.0
    await _aged(repo, db, "gone", "dispatching", 300, now)

    def _missing(_id):
        raise KeyError(_id)

    await _sweeper(repo, adapter_for=_missing).sweep_once(now=now)

    row = await repo.get_task("gone")
    assert row["status"] == "failed" and "请直接重新发起" in row["error"]
    await db.close()


async def test_sweeper_run_stops_on_the_event():
    calls = []

    async def _repo():
        calls.append(1)
        repo = MagicMock()
        repo.list_stale_tasks = AsyncMock(return_value=[])
        return repo

    sweeper = TaskSweeper(_repo, interval=0.01, dispatching_after=1, submitting_after=1)
    stop = asyncio.Event()
    runner = asyncio.create_task(sweeper.run(stop))
    await _until(lambda: _async_true(len(calls) >= 2))
    stop.set()
    await asyncio.wait_for(runner, timeout=1)


def test_dispatching_ceiling_covers_the_slowest_provider():
    from cfgpu_mcp.settings import ProviderSettings, Settings

    s = Settings(http_timeout=120.0)
    s.providers = {
        "cfgpu": ProviderSettings(name="cfgpu", base_url="x", http_timeout=120.0),
        "comfy": ProviderSettings(name="comfy", base_url="y", http_timeout=300.0),
    }
    assert dispatching_ceiling(s) == 300.0 + task_manager.SYNC_WRITEBACK_GRACE_SECONDS + s.dispatch.sweep_margin
