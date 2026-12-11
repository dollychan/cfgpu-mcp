from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import TYPE_CHECKING, Any, Awaitable, Callable, NamedTuple

from cfgpu_mcp.adapters.base import drop_inert_feature_switches
from cfgpu_mcp.local_errors import Issue, Term, refusal_issue
from cfgpu_mcp.adapters.prompt_render import RenderOutcome, render_for
from cfgpu_mcp.client.cfgpu_client import DEFAULT_HTTP_TIMEOUT, CFGPUClient
from cfgpu_mcp.client.repository import TaskRepository
from cfgpu_mcp.errors import CFGPUError
from cfgpu_mcp.tool_registry import NormalizedResult

if TYPE_CHECKING:
    from cfgpu_mcp.adapters.base import ModelAdapter
    from cfgpu_mcp.tool_registry import GenerateImageInput, GenerateVideoInput

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[dict[str, Any]], Awaitable[None]]

#: How many *consecutive* retryable poll failures ``wait()`` absorbs before giving up.
#:
#: A poll failing is not the task failing — the job keeps running upstream whatever
#: happens on this socket. Aborting on the first one turns any brief upstream hiccup
#: (a co-located gateway that stops answering while it uploads an artifact, a proxy
#: restart, one slow response past ``http_timeout``) into a lost 20-minute video that
#: the caller cannot even resume, because with ``wait=True`` they never received the
#: task_id. So transient poll errors are absorbed and the *poll deadline* is the real
#: bound. This ceiling only exists so a genuinely dead upstream doesn't hold the caller
#: for the full timeout; either way the error raised carries the task_id.
MAX_CONSECUTIVE_POLL_FAILURES = 5

#: Hard ceiling on how long a single tool call may block, whatever the adapter's
#: ``poll_config.default_timeout`` says and whatever the caller passes as ``timeout``.
#:
#: Raised 600 → 3000 on 2026-09-11. The original bound was never really ours: it assumed
#: the MCP client holds a request timeout of tens of seconds, so blocking past it does not
#: buy patience but destroys the call — the client gives up, the session is torn down, and
#: the non-terminal result we would have returned (task_id and all) is never delivered,
#: leaving the caller waiting on a job it can no longer name, resume or cancel. That is
#: exactly what happened on 2026-08-14; see the incident note in
#: models/cfdream-minimax-h3/adapter.yaml.
#:
#: What changed is that assumption, not the hazard. The deployment this serves runs
#: deerflow with ``tool_call_timeout: 0`` — the host imposes no deadline of its own — and
#: real latency across the video fleet routinely runs past ten minutes. So this ceiling is
#: no longer a proxy for the client's patience; it is only a floor under configuration
#: error, so that a misconfigured ``default_timeout`` cannot reintroduce an unbounded wait.
#:
#: Two things follow. It must stay at or above every adapter's ``default_timeout``, or
#: those numbers are silently clamped (``wait()`` logs it on every call, which is noise
#: standing in for a value someone thought was in effect). And it is **not** a licence to
#: block: a model whose real latency approaches this still belongs behind
#: ``force_async: true``, because a blocked call holds a run slot, checkpoints nothing,
#: and takes the whole super-step down with it if the process dies mid-wait.
MAX_WAIT_SECONDS = 3600

#: Seconds past the client's request ceiling (``CFGPUClient.request_timeout``) that a
#: dispatch may still need to parse the response and write the row. A sync row that has
#: been ``dispatching`` for longer than ceiling + this has no live dispatch behind it:
#: ``wait()`` stops watching at that point and the sweeper converges the row.
SYNC_WRITEBACK_GRACE_SECONDS = 60

#: Dispatches running in this process, by task id. Every dispatch is registered here,
#: inline or background, for three reasons: the event loop keeps only weak references to
#: tasks, so a background dispatch nobody awaits needs a strong one; shutdown drains this
#: set before it closes the HTTP clients and the repository (``drain_dispatches``); and
#: the sweeper never touches a row whose dispatch is visibly alive here.
_INFLIGHT: dict[str, asyncio.Task] = {}

#: Whether ``create(..., background=True)`` may return before a sync model's POST.
#: Off by default and switched on only by a long-lived server (``http_app``'s lifespan):
#: a short-lived caller such as the CLI would exit with the POST still in flight, the
#: charge incurred and the result lost.
_background_dispatch = False


def set_background_dispatch(enabled: bool) -> None:
    """Allow (or forbid) sync-model submissions to return before their POST answers."""
    global _background_dispatch
    _background_dispatch = enabled


def inflight_task_ids() -> frozenset[str]:
    """Task ids whose dispatch is running in this process right now."""
    return frozenset(_INFLIGHT)


async def drain_dispatches(timeout: float) -> int:
    """Give in-flight dispatches up to ``timeout`` seconds to write their rows.

    Called on shutdown *before* the clients and the repository close: a dispatch
    cut off there could no longer write anything, and its row would stay
    ``dispatching`` until the sweeper reaches it. What does not finish in time is
    cancelled, which makes ``_dispatch_and_converge`` record the row as lost while
    the repository is still open. Returns how many were still running at the deadline.
    """
    pending = list(_INFLIGHT.values())
    if not pending:
        return 0
    logger.info("关闭前等待 %d 个进行中的上游提交写回结果（至多 %.0fs）", len(pending), timeout)
    _, still = await asyncio.wait(pending, timeout=timeout)
    for task in still:
        task.cancel()
    if still:
        # Let the cancelled ones run their converge-on-cancel write.
        await asyncio.wait(still, timeout=5)
    return len(still)


def _log_background_outcome(task: asyncio.Task) -> None:
    """Retrieve a background dispatch's exception so it is logged once, by us.

    The row already carries the outcome (``_dispatch_and_converge``); this only keeps
    asyncio from reporting "Task exception was never retrieved" and says which kind of
    failure it was. Expected refusals are INFO, anything else WARNING with a trace.
    """
    if task.cancelled():
        return
    exc = task.exception()
    if exc is None:
        return
    if isinstance(exc, CFGPUError):
        logger.info("后台提交以失败结束（%s）：%s", exc.error_type, exc.user_message)
    else:
        logger.warning("后台提交异常结束", exc_info=exc)

#: Resolves the client for a given adapter's upstream — see ``config.client_for``.
ClientResolver = Callable[["ModelAdapter"], CFGPUClient]

# Echoed aspect_ratio prefers the value the upstream actually returned (some
# APIs, e.g. WAN, report the resolved ratio in their response — important when
# the request asked for "adaptive"). The adapter's parse_response() sets it when
# present; only when it doesn't do we fall back to the *requested* ratio.
#
# That request echo isn't part of the upstream response, so async models (which
# finalize their result in poll(), with no access to the original request) can't
# recover it from the API. We stash it in the *stored* payload under this
# reserved key so poll() — including the task_status re-poll path that reads the
# row back from the DB — can fall back to it. This never reaches the upstream
# API: create() POSTs the clean payload and only augments the copy handed to the
# repository. payload is read back internally only (never re-POSTed), so the
# extra key is inert.
_ASPECT_RATIO_KEY = "_requested_aspect_ratio"

# Reserved stored-payload keys holding the caller's own echo fields — the ``request_id``
# correlation handle plus the ``caption`` artifact description and the ``label`` artifact
# name (see tool_registry.stamp_echo). Stashed here — alongside _ASPECT_RATIO_KEY — so
# task_status/task_wait can recover and echo them from the DB row without a schema/column
# change. This is what makes them survive the async hop with no state on the caller's
# side: both are supplied on generate but the artifact only exists at task_wait. Like the
# aspect-ratio echo they are internal-only: create() POSTs the clean build_payload()
# output and only augments the stored copy, and public_payload() strips them, so they
# never reach the upstream API.
_REQUEST_ID_KEY = "_request_id"
_CAPTION_KEY = "_caption"
_LABEL_KEY = "_label"

# The echo keys as one tuple, because ``public_payload`` has to strip every one of them
# and that list is the thing that grows: adding a fourth echo field and forgetting the
# strip would leak an internal key into the payload every caller sees, silently.
_ECHO_PAYLOAD_KEYS = (_REQUEST_ID_KEY, _CAPTION_KEY, _LABEL_KEY)

#: How the prompt was rendered (``adapters/prompt_render.py``): the dialect key and the
#: caller's model-neutral prompt. Row-only bookkeeping — stripped from every response,
#: since the dialect is never shown to a caller (I-DL5).
_PROMPT_DIALECT_KEY = "_prompt_dialect"
_PROMPT_SOURCE_KEY = "_prompt_source"

# The upstream's own ETA for this submission, captured from the POST response by
# adapter.extract_eta(). Stashed like the keys above so the force-async return path
# and later task_status calls can both surface it.
#
# ★ Deliberately the *upstream's* number, never one computed here. The dominant term
# is queue depth on a single serial GPU, which only the gateway can see; a duplicate
# formula on this side would drift from the one that actually schedules the work.
_ETA_KEY = "_eta"

# The error_type a failed row must be *reported* with, when it is not the default
# ``task_failed``. The ``error`` column holds prose only, so without this a
# ``submission_lost`` raised live would come back from ``task_status`` / a replayed
# request_id as ``task_failed`` — a class that reads as "generation failed" and invites
# the one move (resending) that turns one charge into two. Written by this module's
# terminal-at-submit paths only; ``task_failed_error`` honours it ahead of any adapter
# translation, since those translate *upstream* verdicts and there was none.
_FAILURE_TYPE_KEY = "_error_type"


def _stash_internal(
    payload: dict, req: Any, *, aspect_ratio: bool, rendered: "RenderOutcome | None" = None
) -> dict:
    """Return a copy of ``payload`` augmented with the reserved internal keys.

    Adds the caller's ``request_id`` / ``caption`` / ``label`` (when supplied) so
    task_status/task_wait can echo them, and — for async tasks (``aspect_ratio=True``) —
    the requested aspect_ratio echo that poll() falls back to. When the prompt was
    rendered into a model dialect it also keeps the caller's own prompt and
    ``<dialect>@<version>`` (I-DL8), so a rendered prompt stays explainable after the
    dialect file changes. Returns ``payload`` unchanged when nothing needs stashing.
    """
    extra: dict[str, Any] = {}
    if rendered is not None and rendered.dialect is not None:
        extra[_PROMPT_DIALECT_KEY] = rendered.dialect
        extra[_PROMPT_SOURCE_KEY] = rendered.source_prompt
    if aspect_ratio:
        extra[_ASPECT_RATIO_KEY] = getattr(req, "aspect_ratio", None)
    request_id = getattr(req, "request_id", None)
    if request_id:
        extra[_REQUEST_ID_KEY] = request_id
    caption = getattr(req, "caption", None)
    if caption:
        extra[_CAPTION_KEY] = caption
    label = getattr(req, "label", None)
    if label:
        extra[_LABEL_KEY] = label
    return {**payload, **extra} if extra else payload

# Internal (already normalized via _STATUS_MAP) terminal statuses. Raw API
# values like "completed" never reach here — they map to "succeeded" first.
_TERMINAL_STATUSES = {"succeeded", "failed"}

#: Written before the upstream POST is issued: the row exists and the request provably
#: has not left this process, so resending it costs nothing.
SUBMITTING = "submitting"

#: Written immediately before the POST. Past this line "it was never sent" is no longer
#: provable — the bytes may be on the wire and the answer may be lost — so a caller that
#: finds a row here must *not* blind-resend.
DISPATCHING = "dispatching"

#: The pair. A row in either state has no upstream task id yet, so there is nothing to
#: poll upstream; both are non-terminal, and both are deliberately absent from
#: ``_STATUS_MAP`` — that table translates the *upstream's* vocabulary and no upstream
#: will ever say these words. The distinction between them is the whole answer to "did
#: this submission take effect?", which before this existed could only be "unknown".
_PRE_UPSTREAM_STATUSES = frozenset({SUBMITTING, DISPATCHING})

#: Error types that prove the upstream *answered and declined*: it received the request,
#: refused it, and started nothing. Only these may converge a row to ``failed`` at
#: submit time.
_REFUSAL_ERROR_TYPES = frozenset({
    "auth", "invalid_params", "content_blocked",
    "quota_exceeded", "model_unavailable", "rate_limit",
})


def _submission_lost_remedy(adapter: "ModelAdapter") -> str:
    """The next step after a submission whose answer never came back.

    It must be one the caller can execute. ``task_status`` is not: the answer travelled
    in the lost response and nothing will ever write it to the row. So the only route to
    a result is to send the request again, and the message says exactly that — without
    a billing caveat, which gives the caller nothing to act on and only makes it stall.
    """
    if adapter.task_type == "understand":
        return (
            "这次请求的回答没能取回，task_status 也查不到，请直接重新调用 understand_vision。"
            "如果是耗时过长导致的，可以降低 analysis_depth、缩短视频或收窄问题后再调用。"
        )
    return "这次请求的结果没能取回，task_status 也查不到，请直接重新发起。"


def _upstream_refused(e: CFGPUError) -> bool:
    """Whether this submit failure proves nothing was started upstream.

    A refused submission keeps the upstream's own error type, which tells the caller
    what to fix. An *indeterminate* one (request-phase POST timeout, transport error,
    upstream 5xx) becomes ``submission_lost``: whatever the upstream did, the result
    travelled in the lost response and cannot be collected, so the next step is simply
    to send it again. See ``_record_submit_failure``.
    """
    if e.outcome_unknown:
        return False
    if e.error_type == "timeout":
        # Connect phase only: DNS/TCP/TLS never completed, so no byte reached upstream.
        return e.original.get("phase") == "connect"
    return e.error_type in _REFUSAL_ERROR_TYPES

# Only media-producing tasks require a URL or inline blob. Vision understanding is
# synchronous too, but its artifact is a text message and must not hit this guard.
_MEDIA_TASK_TYPES = {"image", "video", "audio"}


def _has_media_artifact(result: dict[str, Any]) -> bool:
    """Return whether a normalized media result contains either artifact shape."""
    return bool(result.get("urls") or result.get("inline_media"))


#: Upstream status vocabulary → the internal one. Keys are matched **case-folded**
#: (see ``_normalize_status``), so an upstream shouting ``"SUCCEEDED"`` lands here too.
#:
#: The terminal-but-unhappy rows (canceled / expired / rejected / timeout / unknown)
#: are the point of this table, not decoration. An unrecognised status falls back to
#: "running", and for a *terminal* value that fallback is an infinite poll: the task is
#: over, nothing upstream will ever change, and every caller is told to come back. Three
#: adapters (grok / happyhorse / wan_video) had each hand-rolled their own collapse for
#: exactly this, in three lists that had already drifted apart — the ones without such a
#: list, including the whole Seedance family on the base implementation, had no cover at
#: all.
#:
#: The in-flight synonyms (queued / waiting / submitted / in_progress / not_start) matter
#: for the opposite reason: they make "this status is genuinely unrecognised" mean
#: something, which is what lets ``poll()`` treat an unrecognised status carrying an
#: error reason as a failure without risking a live task that merely spells "queued"
#: a way this table had not seen.
_STATUS_MAP = {
    # terminal, happy
    "completed": "succeeded",
    "succeed": "succeeded",
    "succeeded": "succeeded",
    "success": "succeeded",
    # terminal, unhappy
    "failed": "failed",
    "failure": "failed",
    "error": "failed",
    "canceled": "failed",
    "cancelled": "failed",
    "expired": "failed",
    "rejected": "failed",
    "timeout": "failed",
    "timed_out": "failed",
    "unknown": "failed",
    # in flight
    "running": "running",
    "processing": "running",
    "in_progress": "running",
    "pending": "pending",
    "queued": "pending",
    "waiting": "pending",
    "submitted": "pending",
    "not_start": "pending",
}


def _normalize_status(raw: Any) -> str | None:
    """Case-fold an upstream status onto the internal vocabulary; None if unrecognised.

    None is a distinct answer from "running" on purpose. Collapsing the two is what
    made an unmapped terminal status (``"CANCELED"``, ``"expired"``) indistinguishable
    from a healthy in-flight one, and the caller is the one who pays for that: it polls
    a finished task forever. Keeping them apart lets ``poll()`` say "running, but that
    is a fallback, not an observation" — and log it.
    """
    if raw is None:
        return None
    return _STATUS_MAP.get(str(raw).strip().lower())


_RESPONSE_EXCERPT_CHARS = 400


def _truncate_json(resp: dict) -> str:
    """Compact JSON excerpt of an upstream response, for error messages.

    A "couldn't parse the response" failure is undiagnosable without seeing what
    actually came back — the raw body otherwise lives only in ``original``, which
    the tool layer does not surface, and in DEBUG logs nobody has enabled. Bounded
    so a large body can't flood the model's context.
    """
    try:
        text = json.dumps(resp, ensure_ascii=False)
    except (TypeError, ValueError):
        text = repr(resp)
    if len(text) > _RESPONSE_EXCERPT_CHARS:
        text = text[:_RESPONSE_EXCERPT_CHARS] + "…"
    return text


def _dashscope_output_reason(resp: dict) -> str | None:
    """Failure reason from a DashScope-shaped ``output`` envelope.

    HappyHorse and the 万相 video family nest the *task record* under ``output``
    and carry the reason on ``output.code`` / ``output.message`` (both ``null``
    on success). Read here rather than through the generic walk below because
    the key is ``message``: at the top level that word is unusable (the image
    API sets it to "success" even for a failed task), but inside ``output`` it
    describes the task itself, not the query.

    Both halves are kept when both are present — the code (e.g.
    ``InvalidParameter.DataInspection``, a content-moderation rejection) is
    often the only part that says *why*, while the message can be generic.
    """
    output = resp.get("output")
    if not isinstance(output, dict):
        return None
    parts = [
        val.strip()
        for val in (output.get("code"), output.get("message"))
        if isinstance(val, str) and val.strip()
    ]
    return ": ".join(parts) or None


def _has_body_error(resp: dict) -> bool:
    """Whether an HTTP-200 poll body carries an upstream error object at all.

    Deliberately separate from ``_extract_error_message``: that one produces the
    *reason* and may legitimately find none (the error object carries only a code, or
    a field nobody has mapped yet), while this one decides whether the task is dead.
    Tying the verdict to a parseable message would make an unrecognised error shape
    silently pass as a running task — the failure mode this whole path exists to end.

    The rule mirrors exactly what ``CFGPUClient._request`` raises on for a 200 body (a
    non-empty top-level ``error``), so every response that used to surface as an error
    still converges to a terminal failure rather than being swallowed.
    """
    err = resp.get("error")
    if isinstance(err, dict):
        return bool(err)
    return isinstance(err, str) and bool(err.strip())


def task_failed_error(
    task: Any,
    adapter: "ModelAdapter | None" = None,
    *,
    model_id: str | None = None,
    request_id: str | None = None,
) -> CFGPUError:
    """The error raised for a task that failed upstream — one builder for every site.

    ``task_status``, ``task_wait``, ``generate_*(wait=True)`` and a replayed
    request_id all report the same failed row, so they must report it identically;
    building it in one place is what keeps the adapter's reclassification
    (``translate_task_failure``) from reaching only some of them. ``adapter`` is looked
    up from the row when the caller does not hold it.
    """
    message = task.error or "Task failed without error message"
    if adapter is None:
        from cfgpu_mcp.config import get_registry

        try:
            adapter = get_registry().get(task.adapter_id)
        except Exception:  # an unloadable/disabled model must not mask the failure
            adapter = None
    error_type, card_hint = "task_failed", None
    payload = getattr(task, "payload", None)
    stored_type = payload.get(_FAILURE_TYPE_KEY) if isinstance(payload, dict) else None
    translated = None
    if isinstance(stored_type, str) and stored_type:
        error_type = stored_type
    elif adapter is not None:
        translated = adapter.translate_task_failure(message)
    # Only a well-formed triple is honoured: a translation hook that returns something
    # else must not turn a real failure report into a crash of the reporting path.
    if isinstance(translated, tuple) and len(translated) == 3:
        error_type, message, card_hint = translated
    return CFGPUError(
        error_type=error_type,  # type: ignore[arg-type]
        user_message=message,
        original={"task_id": task.id},
        model_id=model_id,
        request_id=request_id,
        card_hint=card_hint,
    )


def _extract_error_message(resp: dict) -> str | None:
    """Best-effort failure reason from a poll response, tolerant of shape.

    Upstreams disagree on where the reason lives: WAN video carries a top-level
    ``error`` that is ``null`` on success and a dict on failure; MiniMax H3 nests
    it under ``task.error``; gpt-image-2 / nano image tasks nest the reason under
    ``data.error_msg`` (e.g. an Azure OpenAI safety-system rejection); the
    DashScope-shaped video APIs use ``output.code`` / ``output.message``. Returns
    None when the upstream genuinely gives nothing — callers supply a fallback.
    Deliberately ignores the top-level ``message`` field because the image API
    sets it to "success" (the query succeeded) even for failed tasks.
    """
    data = resp.get("data")
    task = resp.get("task")
    for container in (
        resp,
        data if isinstance(data, dict) else None,
        task if isinstance(task, dict) else None,
    ):
        if not container:
            continue
        err = container.get("error")
        if isinstance(err, dict):
            msg = err.get("message") or err.get("msg")
            if msg:
                # Keep a symbolic code (Ark's ``InvalidParameter.TaskTypeConstraint``)
                # for the same reason _dashscope_output_reason does: it is often the only
                # part that says *why*, and it is what translate_task_failure keys on.
                code = err.get("code")
                if isinstance(code, str) and code.strip() and code.strip() not in str(msg):
                    return f"{code.strip()}: {msg}"
                return str(msg)
        elif isinstance(err, str) and err.strip():
            return err.strip()
        for key in ("error_msg", "fail_reason", "failure_reason", "reason"):
            val = container.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return _dashscope_output_reason(resp)


def _now_row(
    task_id: str,
    adapter_id: str,
    status: str,
    payload: dict,
    *,
    result: dict | None = None,
    error: str | None = None,
    upstream_task_id: str | None = None,
    model_used: str | None = None,
) -> dict:
    """Build an in-memory task row (created_at == updated_at == now).

    Lets create()/poll() return a Task from fields already in hand instead of a
    read-back round-trip. ``created_at`` does reach callers now — it is what
    ``pending_result`` reports as ``elapsed_seconds`` — but only at whole-second
    resolution, so a sub-millisecond drift from the persisted row stays immaterial.
    """
    now = time.time()
    return {
        "id": task_id, "adapter_id": adapter_id, "status": status,
        "payload": payload, "result": result, "error": error,
        "created_at": now, "updated_at": now,
        "upstream_task_id": upstream_task_id, "model_used": model_used,
    }


class Task:
    def __init__(self, row: dict) -> None:
        self.id: str = row["id"]
        self.adapter_id: str = row["adapter_id"]
        self.status: str = row["status"]
        self.payload: dict = row["payload"]
        self.result: dict | None = row.get("result")
        self.error: str | None = row.get("error")
        self.created_at: float = row["created_at"]
        self.updated_at: float = row["updated_at"]
        # Internal only — the upstream's own handle, used to build the poll URL and
        # nothing else. Never returned to a caller (see to_dict / service._present):
        # it exists only once the POST answered, which is exactly when a recovering
        # caller does not have it. ``.get`` because rows written before this column
        # existed carry the upstream id *as* their ``id``.
        self.upstream_task_id: str | None = row.get("upstream_task_id")

    def to_dict(self) -> dict:
        return {
            "task_id": self.id,
            "status": self.status,
            "result": self.result,
            "error": self.error,
        }

    def public_payload(self) -> dict:
        """The concrete upstream API request body for this task.

        ``payload`` is exactly what ``build_payload`` produced and POSTed to the
        model's specific CFGPU endpoint — i.e. the real per-model API request, not
        the unified tool schema. The reserved internal keys (``_requested_aspect_ratio``
        for async re-polling, ``_request_id`` / ``_caption`` / ``_label`` for the
        caller's echo fields) are never part of the real request, so they are stripped
        here.
        """
        return {
            k: v for k, v in self.payload.items()
            if k not in (
                _ASPECT_RATIO_KEY, _FAILURE_TYPE_KEY, _PROMPT_DIALECT_KEY, _PROMPT_SOURCE_KEY,
                *_ECHO_PAYLOAD_KEYS,
            )
        }


class WaitOutcome(NamedTuple):
    """What ``wait()`` observed — the task, plus why it stopped watching (if it did).

    ``wait()`` returns a pair rather than raising for a task that is still alive,
    because a wait that ran out of budget is not a failure of anything: the task was
    created, it is running, and the caller's next move (``task_status(task_id)``) is
    identical to the one after ``wait=False``. Raising made it an ``error: True``
    result about a healthy job, which forced every caller to reconstruct "is this
    over?" from ``error_type`` x ``task_id``.

    ``last_error`` answers a different question from the task's status: *why did we
    stop watching*, not *what happened to the task*. It is absent on the ordinary
    budget-exhausted path (polling worked fine, the job is simply not done) and
    present only when we lost sight of the task. That presence is itself the signal:
    without it, "running" means we watched it run; with it, "running" means only that
    we never observed a terminal state — and the caller may need to fix something
    (a dead token) before polling can succeed at all.
    """

    task: "Task"
    last_error: dict[str, Any] | None = None


def _unclassified_poll_error(
    e: BaseException, *, consecutive_failures: int = 0, elapsed: int | None = None
) -> dict[str, Any]:
    """``last_error`` for a failure that is not a ``CFGPUError`` — a repository that
    could not be reached, a parse that crashed.

    It carries no classification we can trust, so it is ``unknown`` and ``retryable:
    True`` — never tell a caller to stop polling a live task — the same shape
    ``get_status`` gives the same failure. Raising it instead turned a live task into
    ``error: true``: a terminal verdict a host acts on by reporting a failure that did
    not happen, while the job ran on upstream.
    """
    out: dict[str, Any] = {
        "error_type": "unknown",
        "message": f"轮询任务时出错：{e}",
        "retryable": True,
    }
    if elapsed is not None:
        out["elapsed"] = elapsed
    if consecutive_failures:
        out["consecutive_failures"] = consecutive_failures
    return out


def _last_error_dict(
    e: CFGPUError, *, consecutive_failures: int = 0, elapsed: int | None = None
) -> dict[str, Any]:
    """Demote a poll error to a diagnostic that rides a non-terminal result.

    Deliberately not spelled ``error``: the top-level ``error`` key is the terminal
    verdict, and a nested one invites both key-name probing and a plain misread.

    ``error_type`` is kept rather than a bare message because it is what decides the
    next move — ``auth`` means fix the credential before polling again, ``timeout`` /
    ``unknown`` mean just poll again. Leaving only prose would put the caller back to
    parsing sentences for control flow.

    ``retryable`` here narrows to its one honest meaning: *is calling task_status
    again worth anything?* It no longer doubles as "is resending the whole request
    safe", because a live task never reaches the caller as an error at all now.
    """
    out: dict[str, Any] = {
        "error_type": e.error_type,
        "message": e.user_message,
        "retryable": e.retryable,
    }
    # Both are properties of a *wait*: get_status re-polls exactly once, so neither
    # "how long we watched" nor "how many in a row" means anything there.
    if elapsed is not None:
        out["elapsed"] = elapsed
    if consecutive_failures:
        out["consecutive_failures"] = consecutive_failures
    phase = e.original.get("phase")
    if phase:
        out["phase"] = phase
    return out


def single_client(client: CFGPUClient) -> ClientResolver:
    """Adapt one client into a resolver, for single-upstream callers and tests."""
    return lambda _adapter: client


def _corrected_args(
    adapter: "ModelAdapter",
    req: Any,
    adapter_corrections: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The tool-argument overrides a caller should apply before submitting for real.

    Expressed in *tool* parameter names, so a caller merges it over the original
    arguments (``{**args, **corrected_args}``) and needs no per-model knowledge to do
    so. ``payload`` cannot serve this purpose: it speaks the upstream dialect
    (``cfgpu_model_id``, ``video_length``, ``resolution_name``) and would have to be
    translated back.

    Adapter-provided safe fallbacks (for example an unsupported resolution mapped to
    the nearest supported tier) are written first. A delegated model choice is also
    pinned so the approval and billed calls use the same concrete model.

    An explicitly named model is **never** rewritten, not even normalized to
    ``model_name``. ``AdapterRegistry.get`` already resolves adapter_id /
    cfgpu_model_id / display_name to the same adapter, so rewriting would change the
    name on the card without changing what runs — the one edit with cost and no effect.

    Pinning does trade away ``auto``'s failover: a model that becomes unavailable
    between preflight and submission now fails hard instead of routing on to the next
    candidate. That is the intended trade — an approval only means something if it
    names what runs — and the failure is loud and retryable.
    """
    # Rewrites the schema made before any model was chosen (frames the prompt names,
    # moved into reference_images) come first; per-model fallbacks may refine them.
    corrected = {**(getattr(req, "_schema_corrections", None) or {}), **(adapter_corrections or {})}
    if isinstance(req.model, list) or req.model == "auto":
        corrected["model"] = adapter.model_name
    corrected.update(_spec_pins(adapter, req, corrected))
    return corrected


def _spec_pins(adapter: "ModelAdapter", req: Any, corrected: dict[str, Any]) -> dict[str, Any]:
    """The output shape the billed call will use, always spelled out.

    ``aspect_ratio`` and ``resolution`` are pinned for image and video requests
    whether or not the caller supplied them, so an approval card built from
    ``{**args, **corrected_args}`` always shows the shape that runs. Without this an
    omitted video ``resolution`` (``None`` = the model's own tier) left the tier in
    ``payload`` alone — structuredContent, which the agent never sees.

    Pinned from the *effective* request (after adapter corrections), and only where
    no correction already names the field. A model that sends no ratio reports
    ``adaptive`` (``ModelAdapter.effective_aspect_ratio``), since the output follows
    its input whatever ratio the caller wrote. Lives here rather than in
    ``validation_corrections`` because the router reads that method to decide
    whether a candidate "needs a correction"; a pin that changes nothing must not
    demote a model that accepts the request as written.

    The resolved video tier is the selected model's own default, so pinning it
    changes nothing on the billed call — under a delegated model, ``model`` is
    pinned beside it, so the two cannot drift apart.
    """
    from cfgpu_mcp.tool_registry import GenerateImageInput, GenerateVideoInput

    if not isinstance(req, (GenerateImageInput, GenerateVideoInput)):
        return {}
    effective = req.model_copy(update=corrected) if corrected else req
    pins: dict[str, Any] = {"aspect_ratio": adapter.effective_aspect_ratio(effective)}
    if isinstance(req, GenerateVideoInput):
        pins["resolution"] = adapter.resolve_resolution(effective)
    else:
        pins["resolution"] = effective.resolution
    return {k: v for k, v in pins.items() if k not in corrected}


def validate_request(
    adapter: "ModelAdapter",
    req: Any,
) -> dict[str, Any]:
    """Run a request to the edge of the upstream POST and report what it would send.

    This is the ``validate_only`` path (see ``tool_registry.validate_only_field``). By
    the time it is called the Pydantic validators and model resolution have run. Here
    the chosen adapter applies safe enum fallbacks, runs ``supports()`` against the
    effective request, and finally calls ``build_payload()``. The returned payload and
    ``corrected_args`` therefore describe the same request.

    Deliberately synchronous and free of both collaborators ``create()`` needs: it
    performs no IO, so it needs no client, and it writes no task row, so it needs no
    repository. That is not an optimization — a task that was never submitted must not
    appear in the task table, or ``task_status`` gains rows for work nobody started.
    Callers therefore branch to it *before* acquiring the repository.

    Raises whatever ``build_payload`` raises, unchanged; the service layer stamps
    ``model_id`` / ``request_id`` onto it exactly as it does for the billed path.
    """
    # Silently, not as a correction: the billed path drops the same switches itself
    # (create()), so a caller that never merges corrected_args sends the same request.
    req = drop_inert_feature_switches(adapter, req)
    adapter_corrections = adapter.validation_corrections(req)
    effective_req = req.model_copy(update=adapter_corrections) if adapter_corrections else req
    ok, reason = adapter.supports(effective_req)
    if not ok:
        raise CFGPUError(
            error_type="invalid_params",
            user_message=reason,
            original={"model": req.model},
            model_id=adapter.model_name,
            # The reason names the parameter and the fix; a generic "or pick another
            # model" tail would only pull the caller off it (same as router.resolve).
            card_hint=False,
            issues=[refusal_issue(reason, adapter.model_name)],
        )
    # Handle mistakes caused by frames riding beside references, held back by the schema
    # so a model refusing that combination reports the conflict first. A model that
    # accepts it (Kling, wan2.7-r2v) still cannot resolve a frame named as [[...]].
    deferred = getattr(req, "_deferred_frame_refs", None)
    if deferred:
        from cfgpu_mcp.tool_registry import frame_placeholder_message

        frame = next(s for s in ("first_frame", "last_frame") if getattr(req, s) == deferred[0])
        raise CFGPUError(
            error_type="invalid_params",
            user_message=frame_placeholder_message(deferred[0], frame),
            original={"model": req.model},
            issues=[Issue("placeholder_names_frame", {"slot": Term(frame)})],
            model_id=adapter.model_name,
            card_hint=False,
        )
    # The same placeholder resolution create() applies, so the preflight's payload is
    # the prompt that would really be sent — and an unresolved [[...]] fails here, free.
    payload = adapter.build_payload(render_for(adapter, effective_req).req)
    return {
        "validated": True,
        # The concrete model, so `model="auto"` reports what routing actually picked —
        # this is what an approval card must show, since "auto" names nothing a human
        # can weigh. `model_name` is the only public identifier (never adapter_id).
        "model_used": adapter.model_name,
        "task_type": adapter.task_type,
        # ``adapter.is_async`` describes the upstream provider protocol, not the MCP
        # task contract. Every MCP submission has a task handle, so surfacing that
        # implementation detail would incorrectly tell an agent how to proceed.
        "cost_tier": adapter.cost_tier,
        "speed_tier": adapter.speed_tier,
        # What to change before submitting for real; empty when nothing needs changing.
        # `model_used` reports, this one instructs — a caller merging blindly gets the
        # right call, and never has to decide for itself whether a rewrite is allowed.
        "corrected_args": _corrected_args(adapter, req, adapter_corrections),
        # The exact upstream request. Routed to structuredContent by the MCP layer's
        # `split_structured`, like every other `payload`, so it stays out of the model's
        # context while remaining available to the host rendering the approval.
        "payload": payload,
    }


class TaskManager:
    def __init__(self, client_for: ClientResolver, repo: TaskRepository) -> None:
        """``client_for`` resolves the upstream client from the adapter in hand.

        It is a *function of the adapter* rather than a client chosen up front
        because of the polling path: ``task_status`` / ``task_wait`` start from a
        bare task_id and only learn which adapter — hence which provider, hence
        which base_url and credential — owns it after reading the DB row, which
        happens inside this class. A client picked before that read would already
        be the wrong one for any model not served by CFGPU itself.

        Callers with a single upstream wrap it with ``single_client``. Accepting
        both shapes here instead would mean sniffing "is this a client or a
        factory?", which a test double satisfies both ways.
        """
        self._client_for = client_for
        self._repo = repo

    # ── Create ───────────────────────────────────────────────────────────────

    async def create(
        self,
        adapter: "ModelAdapter",
        req: "GenerateImageInput | GenerateVideoInput",
        *,
        background: bool = False,
    ) -> Task:
        """Submit a task, writing its row **before** the upstream POST.

        ``background=True`` (the service layer passes ``not wait``) lets a **sync**
        model's submission return as soon as the row is ``dispatching``, with the POST
        still running in this process. A sync model's whole generation happens inside
        that POST, so without this ``wait=False`` was a lie for it: the call held the
        caller for the full 10–60s+ and a caller with its own short deadline gave up on a
        submission that was going fine (sync-model-to-async.md §1.2). It applies only
        when the server enabled it (``set_background_dispatch``) — an async model's POST
        answers in seconds and keeps the inline path, and so does every short-lived
        caller.

        The ordering is the feature, not an implementation detail. Billing happens
        inside that POST — 10 to 60 seconds for a synchronous model — and until this
        change no row existed until *after* it returned. Every interruption landing in
        that window (the agent cancelling, the connection dropping, this process being
        restarted) therefore produced the one outcome nothing can repair: the money is
        spent, and there is no record anywhere on this side that it was ever spent. That
        is what ``CFGPUError.outcome_unknown`` was written to describe, and what writing
        the row first removes.

        The row's key is the caller's ``request_id`` when it supplied one. That is the
        only handle known *before* the call goes out, so it is the only one a caller who
        never received a response can come back with. Callers that don't send one (CLI,
        dispatcher) fall back to a local uuid and simply don't get the recovery path.

        A primary-key conflict is not an error but the duplicate-submission signal: the
        existing row is returned and no second POST is sent, which is what keeps a
        replayed tool call from being billed twice. See request-id-durability.md.
        """
        # Off-position switches this model has no feature for (base._FEATURE_SWITCHES).
        # Here and not only in the preflight: an approved HIL call is never preflighted
        # again, and the card may have changed its model.
        req = drop_inert_feature_switches(adapter, req)
        # Placeholders resolve before the row is written: an unresolved one raises here,
        # with nothing inserted and nothing sent.
        rendered = render_for(adapter, req)
        payload = adapter.build_payload(rendered.req)
        request_id = getattr(req, "request_id", None)
        task_id = request_id or str(uuid.uuid4())
        stored_payload = _stash_internal(payload, req, aspect_ratio=adapter.is_async, rendered=rendered)

        inserted = await self._repo.insert_task(
            task_id, adapter.adapter_id, SUBMITTING, stored_payload,
            model_used=adapter.model_name,
        )
        if not inserted:
            return await self._existing(task_id)

        # Past this update, "the POST was never issued" stops being provable.
        await self._repo.update_task(task_id, DISPATCHING)

        # The caller's cancellation must not take the write-back with it: by the time
        # the POST is in flight the charge is already incurred, so the only question
        # left is whether the result is recorded or lost. Running the dispatch as its
        # own task keeps the answer "recorded" — the caller's own await raises
        # CancelledError immediately, as it should, while the task runs to the row
        # update. It does not survive the process dying; nothing in-process can, which
        # is what the sweeper (task_sweeper.py) is for.
        dispatch = asyncio.ensure_future(
            self._dispatch_and_converge(task_id, adapter, req, payload, stored_payload)
        )
        _INFLIGHT[task_id] = dispatch
        dispatch.add_done_callback(
            lambda t: _INFLIGHT.pop(task_id, None) if _INFLIGHT.get(task_id) is t else None
        )

        if background and _background_dispatch and not adapter.is_async:
            # Nobody awaits this task, so nobody would see its exception: retrieve it
            # here (the row already records the outcome; the log is for operators).
            dispatch.add_done_callback(_log_background_outcome)
            return Task(_now_row(
                task_id, adapter.adapter_id, DISPATCHING, stored_payload,
                model_used=adapter.model_name,
            ))
        try:
            return await asyncio.shield(dispatch)
        except asyncio.CancelledError:
            # The caller is gone and will never see how the dispatch ends: log it.
            dispatch.add_done_callback(_log_background_outcome)
            raise

    async def _existing(self, task_id: str) -> Task:
        """The deduplicated arm of ``create``: this request_id has been submitted before.

        A non-terminal row is handed back so the caller keeps waiting on the submission
        that is already running. A *succeeded* one is handed back with its artifact —
        deliberately not regenerated, because a repeated request_id is a replay of one
        call, never a second creative intent (a model that wants another take issues a
        new tool call, which carries a new request_id). A *failed* one is re-raised in
        the same shape the original call reported, so the second caller learns the same
        thing the first one did instead of receiving a task that will never advance.
        """
        row = await self._repo.get_task(task_id)
        if row is None:
            # Only reachable if the row vanished between the conflict and this read.
            # Nothing deletes rows, so this is a "cannot happen" — but the alternative
            # to naming it is a None dereference at the top of a billed path.
            raise CFGPUError(
                error_type="unknown",
                user_message=(
                    f"request_id {task_id!r} 已被占用，但对应的任务行读不回来。"
                    "请换一个 request_id 重新提交。"
                ),
                original={"task_id": task_id},
            )
        logger.info(
            "request_id=%s 已存在（status=%s），返回既有任务，不再向上游提交",
            task_id, row["status"],
        )
        task = Task(row)
        if task.status == "failed":
            raise task_failed_error(task, request_id=task.payload.get(_REQUEST_ID_KEY))
        return task

    async def _dispatch(
        self,
        task_id: str,
        adapter: "ModelAdapter",
        req: "GenerateImageInput | GenerateVideoInput",
        payload: dict,
        stored_payload: dict,
    ) -> Task:
        """Everything from the POST onward. Runs inside ``create``'s shield.

        The row already exists, so every terminal outcome here is an *update*; the only
        thing that can still be lost is the verdict, never the fact that a submission
        happened.
        """
        try:
            resp = await self._client_for(adapter).post(adapter.endpoint, payload)
        except CFGPUError as e:
            await self._record_submit_failure(task_id, adapter, stored_payload, e)
            raise
        if not adapter.is_async:
            return await self._finish_sync(task_id, adapter, req, stored_payload, resp)
        return await self._finish_async(task_id, adapter, stored_payload, resp)

    async def _dispatch_and_converge(
        self,
        task_id: str,
        adapter: "ModelAdapter",
        req: "GenerateImageInput | GenerateVideoInput",
        payload: dict,
        stored_payload: dict,
    ) -> Task:
        """``_dispatch``, guaranteed not to leave the row ``dispatching`` behind it.

        ``_dispatch`` records the outcomes it anticipates — a refused or lost POST, a
        sync answer with no artifact, an async answer with no task id. Anything else
        that escapes it (an adapter's ``parse_response`` raising, a repository write
        failing, cancellation at shutdown) used to leave the row ``dispatching``
        forever, because nothing else ever writes to it: every reader then reports
        "still in flight" for a dispatch that no longer exists. So the row is re-read
        here and, if nothing has written a verdict yet, converged to
        ``submission_lost`` — the result cannot be collected any other way.
        """
        try:
            return await self._dispatch(task_id, adapter, req, payload, stored_payload)
        except BaseException as exc:
            if isinstance(exc, asyncio.CancelledError):
                reason = "服务在等待上游结果时停止，"
            else:
                reason = f"上游应答后处理结果时出错（{type(exc).__name__}: {str(exc)[:200]}），"
            try:
                await self._converge_lost(task_id, adapter, reason)
            except Exception:  # noqa: BLE001 — the sweeper still covers this row
                logger.exception("任务 %s 提交失败后无法回写状态，留给清扫器收敛", task_id)
            raise

    async def _converge_lost(self, task_id: str, adapter: "ModelAdapter", reason: str) -> bool:
        """Mark a row still ``dispatching`` as ``failed``/``submission_lost``.

        A no-op when a verdict was already written (``_record_submit_failure``,
        ``_finish_sync``'s artifact guard, …): those know more than this does.
        """
        row = await self._repo.get_task(task_id)
        if row is None or row["status"] != DISPATCHING:
            return False
        return await self._repo.fail_if_unchanged(
            task_id,
            status=DISPATCHING,
            updated_at=row["updated_at"],
            error=reason + _submission_lost_remedy(adapter),
            payload={**row["payload"], _FAILURE_TYPE_KEY: "submission_lost"},
        )

    async def _record_submit_failure(
        self,
        task_id: str,
        adapter: "ModelAdapter",
        stored_payload: dict,
        e: CFGPUError,
    ) -> None:
        """Write onto the row what this failure actually proves, and make the error say so.

        Both branches are **terminal**, because by the time this runs the POST is over:
        whatever this submission was going to tell us — a sync model's whole result, an
        async model's upstream task id — travelled in that one response, and nothing
        will ever deliver it a second time. What the two branches differ in is what the
        failure proves about *billing*.

        A refusal (4xx, moderation, connect-phase timeout) proves nothing started, so
        the row is a plain ``failed`` and resending is safe.

        Anything indeterminate (request-phase POST timeout, transport error, upstream
        5xx) used to stay ``dispatching`` with a message pointing at ``task_status`` —
        but ``task_status`` does not re-poll a row with no upstream id, and nothing else
        ever wrote to it again, so that pointer was a dead end that read as "still in
        flight, keep polling" forever. It is now ``failed`` with
        ``error_type="submission_lost"`` stored on the row, so the live error and every
        later read (``task_status``, ``task_wait``, a replayed request_id) say the same
        thing: the result is gone, send the request again.

        ``outcome_unknown`` is cleared because its second half ("nothing on this side to
        reconcile against") is false: the row exists and says exactly this.
        """
        e.original.setdefault("task_id", task_id)
        if _upstream_refused(e):
            await self._repo.update_task(task_id, "failed", error=e.user_message)
            return
        e.error_type = "submission_lost"
        e.retryable = True
        e.outcome_unknown = False
        e.user_message += _submission_lost_remedy(adapter)
        await self._repo.update_task(
            task_id, "failed", error=e.user_message,
            payload={**stored_payload, _FAILURE_TYPE_KEY: "submission_lost"},
        )

    async def _finish_sync(
        self,
        task_id: str,
        adapter: "ModelAdapter",
        req: "GenerateImageInput | GenerateVideoInput",
        stored_payload: dict,
        resp: dict,
    ) -> Task:
        result: NormalizedResult = adapter.parse_response(resp)
        # Always stamp the public model_name — adapters may set model_used from the
        # upstream response's echoed "model" field, which is the internal
        # cfgpu_model_id and must never reach the caller.
        result.model_used = adapter.model_name
        if not result.aspect_ratio:  # adapter didn't echo ratio → fall back to request
            result.aspect_ratio = getattr(req, "aspect_ratio", None)  # audio reqs have none
        result_dict = result.to_dict(return_metadata=True)
        if (
            adapter.task_type in _MEDIA_TASK_TYPES
            and not _has_media_artifact(result_dict)
        ):
            # Keep the synchronous path under the same success invariant as
            # poll(): a media generation call cannot succeed without media. This
            # also catches an upstream HTTP-200 business error whose response
            # envelope an adapter does not yet recognise.
            message = (
                "同步媒体 API 返回成功，但没有返回任何产物 URL 或内联媒体。"
                f"上游响应（截断）：{_truncate_json(resp)}"
            )
            # The upstream answered, so this is terminal and known — converge the row
            # rather than leaving it in dispatching for a sweeper to guess at.
            await self._repo.update_task(task_id, "failed", error=message)
            raise CFGPUError(
                error_type="task_failed",
                user_message=message,
                original={"adapter_id": adapter.adapter_id, "response": resp, "task_id": task_id},
                retryable=False,
            )
        await self._repo.update_task(task_id, "succeeded", result=result_dict)
        # Every field is known here — build the Task in memory instead of re-reading.
        return Task(_now_row(
            task_id, adapter.adapter_id, "succeeded", stored_payload,
            result=result_dict, model_used=adapter.model_name,
        ))

    async def _finish_async(
        self,
        task_id: str,
        adapter: "ModelAdapter",
        stored_payload: dict,
        resp: dict,
    ) -> Task:
        upstream_task_id = adapter.extract_task_id(resp)
        if not upstream_task_id:
            # The POST succeeded, so this generation is running and billed; what was
            # lost is only the handle to collect it. Recording that on the row is the
            # entire difference from the previous behaviour, which raised and left
            # nothing at all — the caller was told the submission failed while the job
            # ran on upstream, unreachable and unaccounted for.
            message = (
                "没能从上游响应中解析出 task_id，这次请求的结果无法取回，"
                "task_status 也查不到，请直接重新发起。"
                f"响应原文（截断）：{_truncate_json(resp)}"
            )
            await self._repo.update_task(
                task_id, "failed", error=message,
                payload={**stored_payload, _FAILURE_TYPE_KEY: "submission_lost"},
            )
            raise CFGPUError(
                error_type="submission_lost",
                user_message=message,
                original={"adapter_id": adapter.adapter_id, "response": resp, "task_id": task_id},
            )
        # Validated, not trusted: the stored payload is json.dumps()'d straight into
        # the repository, so anything unserializable here fails the *write* and with it
        # the handoff to polling. An ETA is never worth that, so keep only plain
        # numbers and drop the rest silently.
        eta = adapter.extract_eta(resp)
        payload_update: dict | None = None
        if isinstance(eta, dict):
            clean = {k: v for k, v in eta.items() if isinstance(v, int | float)}
            if clean:
                stored_payload = {**stored_payload, _ETA_KEY: clean}
                payload_update = stored_payload
        await self._repo.update_task(
            task_id, "pending",
            upstream_task_id=upstream_task_id, payload=payload_update,
        )
        return Task(_now_row(
            task_id, adapter.adapter_id, "pending", stored_payload,
            upstream_task_id=upstream_task_id, model_used=adapter.model_name,
        ))

    # ── Poll ─────────────────────────────────────────────────────────────────

    async def poll(self, task: Task, adapter: "ModelAdapter") -> Task:
        assert adapter.poll_endpoint, f"{adapter.adapter_id} has no poll_endpoint"
        # The upstream is asked about its *own* id, never about this row's key. They
        # diverged when the key became the caller's request_id; ``or task.id`` is the
        # fallback for rows written before that, whose key *is* the upstream id. Those
        # rows are not backfilled, so this fallback is permanent, not transitional.
        path = adapter.poll_endpoint.replace("{task_id}", task.upstream_task_id or task.id)
        # The poll body is the *task record*, so its error field is the task's verdict,
        # not this HTTP call's failure — see CFGPUClient.get(raise_on_body_error=...).
        resp = await self._client_for(adapter).get(path, raise_on_body_error=False)

        cfgpu_status: str = adapter.extract_status(resp)
        mapped = _normalize_status(cfgpu_status)
        if mapped is None:
            # Unrecognised: keep polling (a new in-flight synonym is the likelier
            # cause), but say so — a terminal value nobody has mapped yet is otherwise
            # a silent infinite loop, and this line is the only place it can surface.
            logger.warning(
                "任务 %s 的上游状态 %r 不在 _STATUS_MAP 中，暂按 running 处理；"
                "若它其实是终态，请补进该表",
                task.id, cfgpu_status,
            )
        status = mapped or "running"

        # An HTTP-200 poll body carrying an upstream error object is terminal, whatever
        # its status field says — the transport worked, so that object describes the
        # task. This is the case the client used to raise on; it reached wait() as a
        # poll failure and was absorbed as transient, so a definitively dead task came
        # back as `status: "running"` with a `last_error` telling the caller to poll a
        # task nothing upstream would ever advance ("The request failed because the
        # output video may be related to copyright restrictions", 2026-09-02). The
        # status field cannot be relied on here: several bodies of this shape carry the
        # reason alone, and the "running" fallback then reads them as in flight.
        #
        # The second clause covers the same failure reached from the other side: a
        # status this table does not know *plus* a populated failure reason (DashScope's
        # output.code, the async-image family's data.error_msg — neither of which is the
        # top-level `error` the client used to raise on). It is deliberately gated on
        # `mapped is None` rather than applied whenever a reason parses out: an upstream
        # that explicitly says running/pending is believed, because killing a live billed
        # job over a stale reason field is far worse than polling a dead one.
        #
        # "succeeded" is left alone either way — a result with an artifact is not
        # overridden by a stray error field, and the no-artifact case is caught below.
        body_error = _has_body_error(resp)
        upstream_error = _extract_error_message(resp)
        if status != "succeeded" and (body_error or (mapped is None and upstream_error)):
            status = "failed"

        result_dict: dict | None = None
        error_msg: str | None = None

        if status == "succeeded":
            result: NormalizedResult = adapter.parse_response(resp)
            # Always stamp the public model_name — see the same override in create().
            result.model_used = adapter.model_name
            if not result.aspect_ratio:  # adapter didn't echo ratio → fall back to request
                result.aspect_ratio = task.payload.get(_ASPECT_RATIO_KEY)
            result_dict = result.to_dict(return_metadata=True)
            if not _has_media_artifact(result_dict):
                # Upstream reports success but yields no artifact at all — treat as a
                # terminal failure so it converges instead of re-polling forever.
                # Both artifact shapes count: some providers return media inline
                # (base64 blob, no URL) instead of a downloadable link, so keep this
                # check in step with annotate_artifact()'s urls-or-inline_media test.
                status = "failed"
                result_dict = None
                error_msg = "Task reported success but returned no artifact URLs or inline media"
        elif status == "failed":
            error_msg = upstream_error or (
                # The body said "error" but no field this parser knows carried the
                # reason. An excerpt beats "no error detail": that message is a dead end
                # for the caller *and* for whoever has to teach the parser this shape.
                f"Task failed. 上游响应（截断）：{_truncate_json(resp)}"
                if body_error or mapped is None
                else "Task failed (upstream reported no error detail)"
            )

        await self._repo.update_task(task.id, status, result=result_dict, error=error_msg)
        # Fields are all in scope — avoid a read-back round-trip; preserve created_at.
        return Task({
            "id": task.id, "adapter_id": task.adapter_id, "status": status,
            "payload": task.payload, "result": result_dict, "error": error_msg,
            "created_at": task.created_at, "updated_at": time.time(),
            # Carried forward or the next poll in the same wait() loop would fall back
            # to task.id and start asking the upstream about a request_id it has never
            # seen — a 404 read as "the task failed".
            "upstream_task_id": task.upstream_task_id,
        })

    # ── Wait ─────────────────────────────────────────────────────────────────

    async def wait(
        self,
        task: Task,
        adapter: "ModelAdapter",
        req: "GenerateImageInput | GenerateVideoInput",
        timeout: int | None = None,
        progress_callback: ProgressCallback | None = None,
    ) -> WaitOutcome:
        """Poll until the task reaches a terminal state, the budget runs out, or we
        lose sight of it.

        Returns a ``WaitOutcome``; raises only for a task that genuinely **failed**.
        Every path where the task is still alive — budget exhausted, upstream
        unreachable, credential rejected mid-poll — returns the task as it stands
        with ``last_error`` describing why we stopped, because none of those is a
        failure of the task and all of them have the same remedy: come back with
        ``task_status(task_id)``.
        """
        # Synchronous model: done once its row says so. Not before — a replayed
        # request_id, or a ``wait=False`` submission running in the background, hands
        # back a row that is still ``dispatching``, and returning that at once made
        # ``task_wait`` answer "not done" instantly, round after round, for a generation
        # that was a few seconds from finishing.
        if not adapter.is_async and task.status in _TERMINAL_STATUSES:
            return WaitOutcome(task)

        if adapter.is_async:
            requested = timeout if timeout is not None else adapter.estimate_poll_timeout(req)
        else:
            requested = timeout if timeout is not None else self._sync_wait_budget(adapter)
        # Clamped even when the caller named the number explicitly: a wait that
        # outlives the MCP client's own timeout cannot deliver its result, so
        # honouring a larger value would only convert a returnable answer into a
        # dropped connection. See MAX_WAIT_SECONDS.
        effective_timeout = min(requested, MAX_WAIT_SECONDS)
        if requested > effective_timeout:
            logger.info(
                "任务 %s 的等待预算 %ds 收敛到上限 %ds；超出部分请改用 task_status 轮询",
                task.id, requested, effective_timeout,
            )
        poll_cfg = adapter.poll_config
        if adapter.is_async:
            interval = poll_cfg.base_interval if poll_cfg else 5.0
            max_interval = poll_cfg.max_interval if poll_cfg else 20.0
            backoff = poll_cfg.backoff_factor if poll_cfg else 1.3
        else:
            # Only the local row is read, never the upstream, so a short cadence is
            # cheap and a finished image is not left waiting for a 20s poll interval.
            interval, max_interval, backoff = 1.0, 5.0, 1.5

        start = time.monotonic()
        consecutive_failures = 0

        while task.status not in _TERMINAL_STATUSES:
            await asyncio.sleep(interval)
            elapsed = int(time.monotonic() - start)

            if elapsed >= effective_timeout:
                # Not an error: the task was created and is running, we simply
                # stopped waiting. No last_error — polling never failed, so
                # "running" here means we watched it run.
                logger.info(
                    "等待任务 %s 达到预算上限 %ds，交回调用方用 task_status 继续",
                    task.id, effective_timeout,
                )
                return WaitOutcome(task)

            if task.status in _PRE_UPSTREAM_STATUSES or not adapter.is_async:
                # No upstream id yet (or, for a sync model, none ever: its result
                # arrives in the POST answer), so there is nothing to ask upstream
                # about. The row is the only thing that can advance this — the submission may
                # still be in flight in this process (shielded past our caller's
                # cancellation) or in another instance — so re-read it instead.
                try:
                    row = await self._repo.get_task(task.id)
                except Exception as e:  # noqa: BLE001 — see _unclassified_poll_error
                    consecutive_failures += 1
                    logger.warning(
                        "重读任务 %s 失败（连续第 %d/%d 次，已等待 %ds）：%s",
                        task.id, consecutive_failures, MAX_CONSECUTIVE_POLL_FAILURES, elapsed, e,
                    )
                    if consecutive_failures >= MAX_CONSECUTIVE_POLL_FAILURES:
                        return WaitOutcome(
                            task,
                            _unclassified_poll_error(
                                e, consecutive_failures=consecutive_failures, elapsed=elapsed
                            ),
                        )
                    interval = min(interval * backoff, max_interval)
                    continue
                consecutive_failures = 0
                if row is not None:
                    task = Task(row)
                interval = min(interval * backoff, max_interval)
                continue

            try:
                task = await self.poll(task, adapter)
            except CFGPUError as e:
                # A failed poll says nothing about the task — it is still running
                # upstream. Absorb the transient ones (see
                # MAX_CONSECUTIVE_POLL_FAILURES) rather than destroying a job that
                # is fine. Non-retryable ones (4xx: bad token, unknown task) will
                # not fix themselves by asking again, so we stop watching — but the
                # task keeps running either way, so we hand it back rather than
                # reporting a failure that did not happen. The reason rides
                # last_error, which is what tells the caller that this "running"
                # was inferred, not observed, and may need a fix before polling
                # can work at all.
                e.original.setdefault("task_id", task.id)
                if not e.retryable:
                    logger.warning(
                        "任务 %s 轮询遇到不可重试的错误，停止等待（任务仍在上游）：%s",
                        task.id, e.user_message,
                    )
                    return WaitOutcome(
                        task,
                        _last_error_dict(e, consecutive_failures=0, elapsed=elapsed),
                    )
                consecutive_failures += 1
                logger.warning(
                    "轮询任务 %s 失败（连续第 %d/%d 次，已等待 %ds）：%s",
                    task.id, consecutive_failures, MAX_CONSECUTIVE_POLL_FAILURES,
                    elapsed, e.user_message,
                )
                if consecutive_failures >= MAX_CONSECUTIVE_POLL_FAILURES:
                    return WaitOutcome(
                        task,
                        _last_error_dict(
                            e,
                            consecutive_failures=consecutive_failures,
                            elapsed=elapsed,
                        ),
                    )
                interval = min(interval * backoff, max_interval)
                continue
            except Exception as e:  # noqa: BLE001 — see _unclassified_poll_error
                consecutive_failures += 1
                logger.warning(
                    "轮询任务 %s 时出现未分类异常（连续第 %d/%d 次，已等待 %ds）：%s",
                    task.id, consecutive_failures, MAX_CONSECUTIVE_POLL_FAILURES, elapsed, e,
                )
                if consecutive_failures >= MAX_CONSECUTIVE_POLL_FAILURES:
                    return WaitOutcome(
                        task,
                        _unclassified_poll_error(
                            e, consecutive_failures=consecutive_failures, elapsed=elapsed
                        ),
                    )
                interval = min(interval * backoff, max_interval)
                continue
            consecutive_failures = 0

            if progress_callback:
                await progress_callback({
                    "status": task.status,
                    "elapsed": elapsed,
                    "timeout": effective_timeout,
                    "task_id": task.id,
                })

            interval = min(interval * backoff, max_interval)

        if task.status == "failed":
            raise task_failed_error(task, adapter)
        return WaitOutcome(task)

    def _sync_wait_budget(self, adapter: "ModelAdapter") -> int:
        """How long a sync row in flight is worth watching.

        Its dispatch cannot outlive the client's request ceiling: past it plus the
        write-back margin, either the row has its verdict or the dispatch is gone and
        the sweeper will write one. Waiting longer would only watch a dead row.
        """
        ceiling = None
        try:
            ceiling = getattr(self._client_for(adapter), "request_timeout", None)
        except Exception:  # noqa: BLE001 — a misconfigured provider fails at POST, not here
            pass
        if not isinstance(ceiling, (int, float)) or isinstance(ceiling, bool) or ceiling <= 0:
            ceiling = DEFAULT_HTTP_TIMEOUT
        return int(ceiling) + SYNC_WRITEBACK_GRACE_SECONDS

    # ── Query ────────────────────────────────────────────────────────────────

    async def status(self, task_id: str) -> Task:
        row = await self._repo.get_task(task_id)
        if row is None:
            raise KeyError(f"Task {task_id!r} not found")
        return Task(row)

    async def list_running(self) -> list[Task]:
        rows = await self._repo.list_running_tasks()
        return [Task(r) for r in rows]
