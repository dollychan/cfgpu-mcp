"""Stale-row sweeper — converges rows whose dispatch is gone (request-id-durability.md D7).

A row is ``submitting`` or ``dispatching`` only while a dispatch in *some* process is
about to write its verdict. When that process dies (restart, crash, OOM) nothing ever
writes it, and every reader keeps reporting "still in flight" — ``task_status`` forever,
``task_wait`` until its budget runs out, a host's hosted-task pool until its own
deadline. This sweeper is the only thing that can end that.

It does exactly one thing: write an accurate terminal state. It **never resends**:

- ``submitting`` past ``submitting_after`` — the POST provably never left, so nothing
  ran and nothing was billed. ``failed`` / ``submission_lost``; resending is safe.
- ``dispatching`` past the dispatch ceiling — the POST may have run and been billed,
  but its answer (a sync model's whole result, an async model's upstream id) travelled
  in a response nobody will ever read. ``failed`` / ``submission_lost`` with the same
  remedy ``_record_submit_failure`` gives: send the request again.
- ``pending`` / ``running`` are never touched: those have an upstream id, and
  ``task_status`` re-polls them.

The ceiling for ``dispatching`` is a bound, not a guess. One POST cannot outlive its
client's request timeout (``CFGPUClient.request_timeout``), the write-back gets
``SYNC_WRITEBACK_GRACE_SECONDS``, and ``sweep_margin`` absorbs clock skew between the
instances that share the store. A row older than that has no live dispatch anywhere.
Rows whose dispatch is visibly alive in *this* process are skipped regardless.

Several instances may sweep at once. That is safe without a lock: the write is a
compare-and-set on ``(status, updated_at)`` (``TaskRepository.fail_if_unchanged``), so
one instance writes each row and the others find it already changed — and a dispatch
that writes its real verdict in the meantime wins too.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from cfgpu_mcp.task_manager import (
    _FAILURE_TYPE_KEY,
    DISPATCHING,
    SUBMITTING,
    SYNC_WRITEBACK_GRACE_SECONDS,
    _submission_lost_remedy,
    inflight_task_ids,
)

if TYPE_CHECKING:
    from cfgpu_mcp.adapters.base import ModelAdapter
    from cfgpu_mcp.client.repository import TaskRepository

logger = logging.getLogger(__name__)

#: Rows converged per status per pass; the next pass takes the rest of a backlog.
SWEEP_BATCH = 100

SUBMITTING_LOST_MESSAGE = (
    "这次提交没有发出：服务在发送前中断，上游没有执行，也没有计费。可以直接重新发起。"
)


def _dispatching_lost_message(age: float, adapter: "ModelAdapter | None") -> str:
    lead = f"服务在等待上游结果期间中断，这个任务已有 {int(age)} 秒没有写回结果。"
    if adapter is None:
        return lead + "这次请求的结果没能取回，task_status 也查不到，请直接重新发起。"
    return lead + _submission_lost_remedy(adapter)


class TaskSweeper:
    """Periodically converges stale ``submitting`` / ``dispatching`` rows.

    Args:
        repo: returns the repository (``config.get_task_repository``), resolved per pass
            so a sweeper started before the first request does not open it early.
        dispatching_after: seconds of silence after which a ``dispatching`` row has no
            live dispatch — the longest request ceiling plus write-back and skew margins.
        submitting_after: the same for ``submitting``.
        adapter_for: maps an ``adapter_id`` to its adapter, for the message; may raise
            (a model disabled since) and then the generic wording is used.
    """

    def __init__(
        self,
        repo: Callable[[], Awaitable["TaskRepository"]],
        *,
        interval: float,
        dispatching_after: float,
        submitting_after: float,
        adapter_for: Callable[[str], "ModelAdapter"] | None = None,
    ) -> None:
        self._repo = repo
        self._interval = interval
        self._dispatching_after = dispatching_after
        self._submitting_after = submitting_after
        self._adapter_for = adapter_for

    def _adapter(self, adapter_id: str) -> "ModelAdapter | None":
        if self._adapter_for is None:
            return None
        try:
            return self._adapter_for(adapter_id)
        except Exception:  # noqa: BLE001 — wording only; the row still converges
            return None

    async def sweep_once(self, now: float | None = None) -> int:
        """One pass. Returns how many rows this call converged."""
        now = time.time() if now is None else now
        repo = await self._repo()
        alive = inflight_task_ids()
        converged = 0
        for status, after in (
            (SUBMITTING, self._submitting_after),
            (DISPATCHING, self._dispatching_after),
        ):
            rows = await repo.list_stale_tasks((status,), now - after, limit=SWEEP_BATCH)
            for row in rows:
                if row["id"] in alive:
                    continue
                age = now - row["updated_at"]
                if status == SUBMITTING:
                    error = SUBMITTING_LOST_MESSAGE
                else:
                    error = _dispatching_lost_message(age, self._adapter(row["adapter_id"]))
                written = await repo.fail_if_unchanged(
                    row["id"],
                    status=status,
                    updated_at=row["updated_at"],
                    error=error,
                    payload={**row["payload"], _FAILURE_TYPE_KEY: "submission_lost"},
                )
                if written:
                    converged += 1
                    logger.warning(
                        "清扫器：任务 %s（%s）停在 %s 已 %ds，没有存活的提交，标记为 submission_lost",
                        row["id"], row["adapter_id"], status, int(age),
                    )
        return converged

    async def run(self, stop: asyncio.Event) -> None:
        """Sweep every ``interval`` seconds until ``stop`` is set. Never raises."""
        while not stop.is_set():
            try:
                await self.sweep_once()
            except Exception:  # noqa: BLE001 — a failed pass must not end the loop
                logger.exception("清扫器本轮失败，下一轮重试")
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._interval)
            except TimeoutError:
                pass


def dispatching_ceiling(settings) -> float:
    """The longest any dispatch can legitimately stay ``dispatching`` under ``settings``.

    Taken over every configured provider, since one sweeper sees every model's rows.
    """
    timeouts = [settings.http_timeout]
    for provider in (settings.providers or {}).values():
        if provider.http_timeout is not None:
            timeouts.append(provider.http_timeout)
    return max(timeouts) + SYNC_WRITEBACK_GRACE_SECONDS + settings.dispatch.sweep_margin
