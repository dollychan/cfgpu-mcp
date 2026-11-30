from __future__ import annotations

from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from mcp.types import CallToolResult
    from pydantic import ValidationError


ErrorType = Literal[
    "rate_limit",
    "quota_exceeded",
    "content_blocked",
    "invalid_params",
    "model_unavailable",
    "task_failed",
    # A submission whose result can no longer be collected: its response was lost, or
    # came back without the handle needed to poll. Deliberately not "task_failed": the
    # task did not fail. Retryable, because nothing on this side can ever produce this
    # request's result again, so resending is the caller's only route to one — warning
    # about a possible upstream charge would only stall a caller that has no other move.
    "submission_lost",
    "auth",
    "timeout",
    "unknown",
]

_RETRYABLE: set[ErrorType] = {"rate_limit", "model_unavailable", "unknown", "submission_lost"}

_CARD_HINT_TYPES: set[ErrorType] = {"invalid_params", "model_unavailable", "content_blocked"}

_HTTP_STATUS_MAP: dict[int, ErrorType] = {
    401: "auth",
    403: "auth",
    429: "rate_limit",
    400: "invalid_params",
    422: "invalid_params",
}

_BODY_CODE_MAP: dict[str, ErrorType] = {
    "quota_exceeded": "quota_exceeded",
    "content_blocked": "content_blocked",
    "content_policy_violation": "content_blocked",
    "model_not_found": "model_unavailable",
    "model_unavailable": "model_unavailable",
    "task_failed": "task_failed",
    "invalid_request": "invalid_params",
}

# Body codes / message phrases that mean the endpoint is permanently gone or the
# token has no access to it. Upstream sometimes signals this with HTTP 200 + an
# error body (OpenAI-compatible shape), so it can't be inferred from the status.
# These must NOT be retryable — retrying a dead endpoint never succeeds.
_DEAD_ENDPOINT_CODES: set[str] = {"model_not_found"}
_DEAD_ENDPOINT_PHRASES: tuple[str, ...] = (
    "does not exist",
    "do not have access",
    "does not have access",
    "no access to",
)


def _is_dead_endpoint(code: str, raw_msg: str) -> bool:
    if code in _DEAD_ENDPOINT_CODES:
        return True
    msg = raw_msg.lower()
    return any(phrase in msg for phrase in _DEAD_ENDPOINT_PHRASES)


class CFGPUError(Exception):
    def __init__(
        self,
        error_type: ErrorType,
        user_message: str,
        original: dict | None = None,
        retryable: bool | None = None,
        model_id: str | None = None,
        request_id: str | None = None,
        card_hint: bool | None = None,
        outcome_unknown: bool = False,
        issues: list | None = None,
    ) -> None:
        super().__init__(user_message)
        self.error_type: ErrorType = error_type
        self.user_message = user_message
        self.original: dict = original or {}
        self.retryable: bool = retryable if retryable is not None else error_type in _RETRYABLE
        # Agent-facing model identifier (the public model_name, exposed as
        # ``model_id``). Never the internal adapter_id / cfgpu_model_id — see
        # model-selection hint.
        self.model_id: str | None = model_id
        # Caller-supplied correlation handle (see tool_registry.stamp_echo), echoed on
        # the error result so a failure can be joined back to the request. Deliberately
        # the only echo field carried here: the sibling ``caption`` labels an artifact,
        # and a failed call produced none.
        self.request_id: str | None = request_id
        # Opt-out for the generic "adjust or reselect" sentence. ``None`` (the
        # default) keeps the per-error_type behaviour; ``False`` suppresses it.
        #
        # The hint is generic, and a generic step displaces a concrete one. A raiser
        # that already knows the concrete remedy sets this to False and states it.
        # Neither the hint nor any remedy names a tool: which tools exist is the
        # host's config (``disabled_tools``), and Mode B / the CLI have other names
        # or none — so messages name the data instead (a task ID, a field).
        #
        # It can only ever suppress: a type that has no hint never gains one.
        self.card_hint: bool | None = card_hint
        # "The upstream may have accepted (and billed) this request, and there is
        # nothing on this side to reconcile it against."
        #
        # Both halves are required, and the second one is what has narrowed. The flag
        # was written for a request-phase timeout on a submit POST, back when
        # ``TaskManager.create`` POSTed *before* writing the task row: no task_id came
        # back and no row existed, so the question had no answer anywhere. Rows are now
        # written before the POST (see request-id-durability.md I1), so that case has a
        # row, and ``TaskManager._record_submit_failure`` converges it to
        # ``submission_lost`` — a type that says "may have been billed, unrecoverable"
        # far more precisely than a boolean can — and clears the flag.
        #
        # What is left for it is the residual hole: the row write itself failing. Do not
        # widen it back out. Every other error answers "did this take effect?"
        # definitively, and collapsing an answerable case into this flag costs the
        # caller its next move.
        self.outcome_unknown: bool = outcome_unknown
        # What a *person* should read about a parameter error raised here, before
        # anything was sent (``local_errors.Issue``). Rendered into
        # ``structuredContent.message_i18n`` by ``tool_error_result``; never into
        # ``content``, which keeps ``user_message`` and its agent-facing remedy. A
        # ``supports()`` reason handed over as ``user_message`` brings its own.
        if issues is None:
            from cfgpu_mcp.local_errors import issue_of

            own = issue_of(user_message)
            issues = [own] if own is not None else None
        self.issues: list | None = issues

    def __repr__(self) -> str:
        return f"CFGPUError(type={self.error_type!r}, retryable={self.retryable}, msg={self.user_message!r})"

    @staticmethod
    def from_http_response(status: int, body: dict) -> "CFGPUError":
        # 优先从响应体中的 code/type 字段识别错误类型
        code = (
            body.get("error", {}).get("code")
            or body.get("error", {}).get("type")
            or body.get("code")
            or ""
        )
        error_type: ErrorType = (
            _BODY_CODE_MAP.get(str(code))
            or _HTTP_STATUS_MAP.get(status)
            or "unknown"
        )
        raw_msg = (
            body.get("error", {}).get("message")
            or body.get("message")
            or f"HTTP {status}"
        )
        # A retired/inaccessible endpoint is permanent — classify it as
        # model_unavailable and force retryable=False so callers fail fast
        # instead of retrying a model that will never come back.
        retryable: bool | None = None
        if _is_dead_endpoint(str(code), str(raw_msg)):
            error_type = "model_unavailable"
            retryable = False
        user_messages: dict[ErrorType, str] = {
            "rate_limit": "请求过于频繁，请稍后重试。",
            "quota_exceeded": "账户配额不足，请检查余额。",
            "content_blocked": "内容被审核拦截，请修改 prompt 后重试。",
            "invalid_params": f"请求参数错误：{raw_msg}",
            "model_unavailable": "所选模型暂不可用，请尝试其他模型。",
            "task_failed": f"任务执行失败：{raw_msg}",
            "auth": "API Token 无效或已过期，请检查 CFGPU_API_TOKEN。",
            "timeout": "等待超时，任务可能仍在运行，可用 task_status 查询。",
            "submission_lost": f"提交已被上游接受但结果无法取回：{raw_msg}",
            "unknown": f"未知错误（HTTP {status}）：{raw_msg}",
        }
        return CFGPUError(
            error_type=error_type,
            user_message=user_messages[error_type],
            original=body,
            retryable=retryable,
        )

    def to_tool_result_dict(self) -> dict:
        message = self.user_message
        if self.card_hint is not False and self.model_id and self.error_type in _CARD_HINT_TYPES:
            message += " 请根据校验原因调整通用参数，或重新选择支持该任务的模型。"
        result: dict = {
            "error": True,
            "error_type": self.error_type,
            "message": message,
            "retryable": self.retryable,
        }
        if self.model_id:
            result["model_id"] = self.model_id
        # Surface task_id (carried in ``original`` by task_failed / timeout errors)
        # so the caller can re-query or report the exact failed task — but only when
        # there is no ``request_id`` below, which is the same value under a name the
        # caller already knows (``request-id-durability.md`` D1). Two keys holding one
        # string is how a caller learns to carry the one that stops being true; see
        # ``tool_registry.stamp_echo``, which enforces the same single-handle rule on
        # every success and pending envelope. The surviving case is worth keeping: a
        # "Task 'x' not found" carries the id that was asked for and no request_id,
        # because no row was there to hold one.
        task_id = self.original.get("task_id")
        if task_id and not self.request_id:
            result["task_id"] = task_id
        # Which half of an HTTP timeout this was. "connect" is provably before any
        # byte reached the upstream; "request" means the bytes went out and the
        # answer did not come back. Only the second one can leave work behind, so a
        # caller deciding whether to resend needs it — and reading it out of prose
        # is exactly what a structured field is for.
        phase = self.original.get("phase")
        if phase:
            result["phase"] = phase
        if self.outcome_unknown:
            result["outcome_unknown"] = True
        # Echo the caller's correlation handle so a failed generate/task can be joined
        # back to the originating request (works even for sync models with no task_id).
        if self.request_id:
            result["request_id"] = self.request_id
        return result

    # NOTE: there used to be a ``CFGPUError.timeout(task_id, elapsed)`` constructor for
    # "the wait ran out but the task is alive". That case no longer produces an error at
    # all — ``TaskManager.wait`` hands the task back as a non-terminal result instead
    # (see ``WaitOutcome``), because an ``error: True`` about a healthy running job is
    # what forced callers to reconstruct "is this over?" from ``error_type`` x
    # ``task_id``. The constructor is gone rather than merely unused so it cannot be
    # reached for again.


def format_validation_error(exc: "ValidationError") -> str:
    """A pydantic ``ValidationError`` as ``<field path>: <reason>`` lines, nothing else.

    ``str(exc)`` appends ``[type=…, input_value=…, input_type=…]`` and a
    "For further information visit https://errors.pydantic.dev/…" line to every entry.
    The caller here is usually an LLM, which reads the whole string as advice: the
    link is a dead end it cannot open, and ``input_value`` echoes back the argument it
    just wrote — sometimes kilobytes of prompt. Only the path and the reason say what
    to change. pydantic's "Value error, " prefix on a validator's own ``ValueError``
    is dropped for the same reason.
    """
    lines: list[str] = []
    for err in exc.errors(include_url=False, include_input=False, include_context=False):
        path = ".".join(str(part) for part in err.get("loc", ()))
        msg = str(err.get("msg", "")).removeprefix("Value error, ")
        lines.append(f"{path}: {msg}" if path else msg)
    count = len(lines)
    head = f"{count} 个参数校验未通过：" if count > 1 else "参数校验未通过："
    return head + ("\n" + "\n".join(lines) if count > 1 else (lines[0] if lines else ""))


def tool_error_result(e: Exception) -> dict | CallToolResult:
    """Keep the agent's error intact; attach translations for client display only.

    DeerFlow maps structuredContent to artifact['structured_content'] and merges
    it into the emitted tool_result event. It never enters the LLM context.
    Keep isError=False: failures already use content.error, and protocol errors
    can cause MCP adapters to raise and discard the structured side channel.
    """
    import json

    from mcp.types import CallToolResult, TextContent
    from cfgpu_mcp.error_normalization import localize_error

    from pydantic import ValidationError
    from cfgpu_mcp.local_errors import humanize, humanize_validation_error

    result = tool_error_dict(e)
    if isinstance(e, CFGPUError):
        # A local parameter error is rendered from its own Issue (problem only, no
        # agent remedy); anything else — upstream wording, our transport messages —
        # goes through the allowlisted translation tables.
        translations = humanize(e.issues or ()) or localize_error(e.user_message, e.original, e.error_type)
    elif isinstance(e, ValidationError):
        translations = humanize_validation_error(e)
    else:
        translations = None
    if translations is None:
        return result
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
        structuredContent={"message_i18n": translations},
        isError=False,
    )


def split_with_i18n(result: object, *, structured_keys: tuple[str, ...]) -> object:
    """``split_structured``, plus a client-only translation of ``last_error``.

    A non-terminal result (``task_status`` / ``task_wait``, or ``generate_*`` that ran
    out of budget) may carry ``last_error`` — the reason we lost sight of the task.
    It stays in ``content`` verbatim, since the model acts on it. The translated copy
    rides ``structuredContent.last_error`` as the whole dict plus ``message_i18n``, so a
    host that merges structuredContent over content (DeerFlow's
    MessageStreamMiddleware) ends up with every original field and the translation side
    by side — the same ``message`` / ``message_i18n`` pairing an error result has.
    """
    from mcp.types import CallToolResult
    from cfgpu_mcp.error_normalization import localize_error
    from cfgpu_mcp.tool_registry import split_structured

    last_error = result.get("last_error") if isinstance(result, dict) else None
    wire = split_structured(result, structured_keys=structured_keys)
    if not isinstance(wire, CallToolResult) or not isinstance(last_error, dict):
        return wire
    message = last_error.get("message")
    if not isinstance(message, str):
        return wire
    translations = localize_error(message, None, last_error.get("error_type"))
    if translations is None:
        return wire
    wire.structuredContent = {
        **(wire.structuredContent or {}),
        "last_error": {**last_error, "message_i18n": translations},
    }
    return wire


def tool_error_dict(e: Exception) -> dict:
    """Convert any exception to a structured dict suitable as a tool result.

    Returning an error dict (instead of raising) ensures the LLM always sees
    the failure reason in the tool result content rather than an opaque protocol error.
    """
    if isinstance(e, CFGPUError):
        return e.to_tool_result_dict()
    from pydantic import ValidationError

    if isinstance(e, ValidationError):
        return {"error": True, "error_type": "invalid_params", "message": format_validation_error(e), "retryable": False}
    return {"error": True, "message": str(e)}
