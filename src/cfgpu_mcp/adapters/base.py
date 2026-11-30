from __future__ import annotations

import math
from abc import ABC, abstractmethod
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from cfgpu_mcp.adapters.dialect import resolve_dialect_id
from cfgpu_mcp.adapters.inputs import (
    LEGACY_INPUT_KEYS,
    InputSlot,
    check_declared_inputs,
    parse_inputs,
    parse_outputs,
)
from cfgpu_mcp.local_errors import Reason, Term
from cfgpu_mcp.task_catalog import parse_tasks

if TYPE_CHECKING:
    from cfgpu_mcp.tool_registry import (
        GenerateAudioInput,
        GenerateImageInput,
        GenerateVideoInput,
        NormalizedResult,
        UnderstandVisionInput,
    )

def _default_expires_at() -> datetime:
    return datetime.now(UTC) + timedelta(hours=24)


# Global registry: adapter_id → Python Adapter class (Method B)
_PYTHON_ADAPTERS: dict[str, type["ModelAdapter"]] = {}


def register_python_adapter(cls: type["ModelAdapter"]) -> type["ModelAdapter"]:
    """Class decorator: register a Python Adapter so Registry can discover it."""
    _PYTHON_ADAPTERS[cls.adapter_id] = cls
    return cls


def get_python_adapters() -> dict[str, type["ModelAdapter"]]:
    return _PYTHON_ADAPTERS


def models_with_task(task: str) -> list[str]:
    """Public ``model_name``s declaring canonical ``task``, or ``[]`` if the registry is unreachable.

    For refusal messages that need to name the alternatives. Read from the registry rather
    than hard-coded so the advice cannot go stale as the fleet changes — and never allowed
    to raise, because building a nicer error is not a reason to lose the real one.
    """
    try:
        from cfgpu_mcp.config import get_registry

        return sorted(a.model_name for a in get_registry().list_all() if task in a.tasks)
    except Exception:  # pragma: no cover - defensive: advice must never break validation
        return []


def enabled_model_name(key: str) -> str | None:
    """The public ``model_name`` of ``key`` (any spelling ``registry.get`` takes) if it is
    enabled here, else ``None``.

    For a refusal that suggests one specific model: an ``adapter_id`` is not a name a
    caller sees in ``list_models``, and a model in ``disabled_models`` is advice that can
    only fail again. Never raises, like ``models_with_task``.
    """
    try:
        from cfgpu_mcp.config import get_registry

        return get_registry().get(key).model_name
    except Exception:
        return None


#: Set while ``models_accepting_frames_with_references`` probes other adapters, whose own
#: refusal would otherwise probe the fleet again from inside the probe.
_probing_frame_combinations: ContextVar[bool] = ContextVar(
    "_probing_frame_combinations", default=False
)


def models_accepting_frames_with_references(req: Any, *, exclude: str) -> list[str]:
    """Public ``model_name``s that take this request's frames *and* references as given.

    Only the material is probed (frames and ``reference_*``), not resolution / ratio /
    duration: the question is "who can carry this combination at all", and the other
    parameters are adjusted per model as usual. A model whose frame is just the first
    item of a flat image list is left out (``pins_frames_with_references``) — it accepts
    the call but keeps no frame. Never raises, like ``models_with_task``: building a
    nicer refusal must not lose the real one.
    """
    if _probing_frame_combinations.get():
        return []
    token = _probing_frame_combinations.set(True)
    try:
        from cfgpu_mcp.config import get_registry
        from cfgpu_mcp.tool_registry import GenerateVideoInput

        material = {
            slot: getattr(req, slot, None)
            for slot in (
                "first_frame", "last_frame",
                "reference_images", "reference_videos", "reference_audios",
            )
        }
        probe = GenerateVideoInput(prompt="x", **material)
        return sorted(
            adapter.model_name
            for adapter in get_registry().list_all(task_type="video")
            if adapter.model_name != exclude
            and adapter.pins_frames_with_references
            and adapter.supports(probe)[0]
        )
    except Exception:  # pragma: no cover - defensive: advice must never break validation
        return []
    finally:
        _probing_frame_combinations.reset(token)


def frames_vs_references_reason(
    model_name: str,
    req: Any,
    *,
    reference_model: str | None = None,
    frame_model: str | None = None,
    framed_model: str | None = None,
) -> str:
    """The refusal for first/last frames mixed with ``reference_*`` media, with every fix.

    This is a *parameter* constraint of this model, not a task the request cannot reach,
    and the text must not read as the latter: a caller told "mutually exclusive" tells
    its user the job is impossible. Three intents, three routes: a frame is the video's
    literal opening picture, a reference only carries the subject into a newly composed
    shot, and "this picture opens the video *and* keep the other references" is either a
    model that takes both slots at once or the reference route with the prompt naming
    that picture as the opening / closing shot (approximate, not pixel-locked). Which one
    was meant is in the prompt, which only the caller can read — so each route is spelled
    out as the exact argument moves and the choice stays with the caller. Converting one
    into another here would be a silent substitution: a plausible, billed, different video.

    ``reference_model`` / ``frame_model`` describe the switch for that route when this
    model cannot take it (HappyHorse ships each scenario as its own model), inserted after
    "改用" verbatim — e.g. ``"model=happyhorse-1.0-r2v"``; ``None`` means this model takes
    it. ``framed_model`` is route ③'s switch (``framed_reference_video``); it defaults to
    ``reference_model``, since every model reading reference images claims that task.
    ``req`` is only read.
    """
    frames = [n for n in ("first_frame", "last_frame") if getattr(req, n, None)]
    refs = [
        n for n in ("reference_images", "reference_videos", "reference_audios")
        if getattr(req, n, None)
    ]
    frame_list = " / ".join(frames)
    ref_list = " / ".join(refs)
    frame_words = " / ".join({"first_frame": "首帧", "last_frame": "尾帧"}[n] for n in frames)

    if reference_model is None:
        keep_refs = f"，{'、'.join(n for n in refs if n != 'reference_images')} 保留" if any(
            n != "reference_images" for n in refs
        ) else ""
        merge = "（与已有参考图合并）" if "reference_images" in refs else ""
        route_ref = (
            f"把 {frame_list} 的图移入 reference_images{merge}，"
            f"删除 {frame_list}{keep_refs}"
        )
        prompt_switch = ""
    else:
        route_ref = (
            f"改用 {reference_model}，把 {frame_list} 的图放入 reference_images，"
            f"删除 {frame_list}"
        )
        prompt_switch = f"改用 {framed_model or reference_model}，"
    if frame_model is None:
        route_frame = f"保留 {frame_list}，删除 {ref_list}"
    else:
        route_frame = f"改用 {frame_model}，保留 {frame_list}，删除 {ref_list}"
    lost = "（reference_audios 删除后不再驱动配音/对口型）" if "reference_audios" in refs else ""

    native = models_accepting_frames_with_references(req, exclude=model_name)
    native_route = (
        f"改用直接接受这一素材组合的 {' / '.join(f'model={m}' for m in native[:3])}，"
        "素材参数不变；或"
        if native else ""
    )
    if len(frames) == 2:
        naming = "并在 prompt 里用两张图各自的句柄写明「以 [[<首帧句柄>]] 作为视频首帧、[[<尾帧句柄>]] 作为尾帧」"
    else:
        naming = f"并在 prompt 里用这张图的句柄写明「以 [[<句柄>]] 作为视频{frame_words}」"
    route_both = (
        f"{native_route}{prompt_switch}把 {frame_list} 的图也放进 reference_images、删除 {frame_list}，"
        f"{naming}（由提示词还原，画面接近但不保证与原图逐像素一致）"
    )

    return (
        f"{model_name}: {frame_list} is mutually exclusive with {ref_list} as parameters "
        f"on this model; the request itself is still achievable. "
        f"三种意图生成的是不同的视频，请按 prompt 的意图选一条："
        f"① 图片用于确定主体/人物形象，场景与构图由 prompt 重新描述 → {route_ref}；"
        f"② 图片需原样作为视频{frame_words}，其余参考可以不要 → {route_frame}{lost}；"
        f"③ 图片要作为视频{frame_words}，其余参考也要保留（framed_reference_video）→ {route_both}。"
    )


@dataclass
class PollConfig:
    base_interval: float = 5.0
    max_interval: float = 20.0
    backoff_factor: float = 1.3
    default_timeout: int = 600

    @classmethod
    def from_dict(cls, d: dict) -> "PollConfig":
        return cls(
            base_interval=d.get("base_interval", 5.0),
            max_interval=d.get("max_interval", 20.0),
            backoff_factor=d.get("backoff_factor", 1.3),
            default_timeout=d.get("default_timeout", 600),
        )


#: The quality tiers ``default_for`` may name — the same three
#: ``GenerateImageInput / GenerateVideoInput / GenerateAudioInput.quality_tier``
#: admits. Duplicated rather than imported from tool_registry, which imports this
#: module; ``test_quality_tier_vocabulary_matches_the_schema`` pins the two in
#: step, since a tier added to the schema but not here would be rejected as a
#: typo in every adapter.yaml that named it.
_QUALITY_TIERS = frozenset({"fast", "balanced", "best"})

#: Image-only tiers a model must opt into via ``quality_tiers:`` (hand-copy of
#: ``tool_registry.IMAGE_EXTRA_QUALITY_TIERS``, pinned by the same test). They are
#: not valid ``default_for`` names: a routing default belongs to the shared three.
_IMAGE_EXTRA_QUALITY_TIERS = frozenset({"xhigh", "max", "auto"})

#: ``UnderstandVisionInput.analysis_depth`` has a separate vocabulary from media
#: generation's quality tier. Keeping its defaults separate prevents an adapter's
#: generation ``default_for`` declaration from affecting vision routing.
_ANALYSIS_DEPTHS = frozenset({"fast", "balanced", "thorough"})

#: The fleet video-resolution vocabulary, ordered by output size. Read by
#: ``validation_corrections`` to pick the nearest supported tier *at or below* the
#: requested one, so a fallback never silently upgrades a caller into a pricier tier.
#: Every member of ``GenerateVideoInput.resolution`` must appear here — a missing one
#: is not an error but a silently skipped correction, which is why
#: ``test_resolution_order_covers_the_whole_schema_enum`` pins the two together.
_RESOLUTION_ORDER = {"480p": 0, "720p": 1, "768p": 2, "1080p": 3, "2k": 4, "4k": 5}


def _schema_ratios(task_type: str) -> list[str]:
    """The tool schema's own aspect_ratio enum — the only values a declaration may name."""
    from cfgpu_mcp.tool_registry import GenerateImageInput, GenerateVideoInput

    model = GenerateImageInput if task_type == "image" else GenerateVideoInput
    return model.model_json_schema()["properties"]["aspect_ratio"]["enum"]


def _parse_aspect_ratios(adapter_id: str, task_type: str, raw: Any) -> tuple[str, ...] | None:
    """Validate ``aspect_ratios:``. ``None`` = no local restriction.

    ``adaptive`` (the video default) is never listed: it is always accepted and each
    adapter decides what it means — listing it would make the default itself refusable,
    which is how MiniMax H3 once became unreachable under a 720p default.
    """
    if raw is None:
        return None
    if task_type not in ("image", "video"):
        raise ValueError(f"{adapter_id}: aspect_ratios is declared for image and video models only")
    allowed = [r for r in _schema_ratios(task_type) if r != "adaptive"]
    if not isinstance(raw, list) or not raw or any(r not in allowed for r in raw):
        raise ValueError(
            f"{adapter_id}: aspect_ratios must be a non-empty list drawn from {allowed} "
            "(adaptive is always accepted and never listed)"
        )
    return tuple(raw)


def _nearest_ratio(ratio: str, supported: tuple[str, ...]) -> str:
    """The supported ratio closest in shape (log of width/height); ties keep orientation."""
    def value(r: str) -> float:
        w, h = (int(v) for v in r.split(":"))
        return math.log(w / h)

    target = value(ratio)
    return min(supported, key=lambda r: (abs(value(r) - target), (value(r) >= 0) != (target >= 0)))


#: ``model_specific`` feature switches whose "on" position *is* a canonical task, keyed
#: by switch name: ``(tasks that switch it on, values that mean off)``. A model holding
#: none of those tasks has no such feature, so the switch in an off position asks it
#: for nothing — it is a leftover, typically from an approval card whose model was
#: changed after the arguments were written for another one. Such a leftover is
#: dropped, not refused: forwarding it gets a free-form passthrough model an upstream
#: 400 for an unknown field, and refusing it fails a call whose request is fully
#: honoured without it. The "on" values are never dropped; they stay a real request
#: and are refused by the base ``supports()`` (``feature_switch_refusal``).
_FEATURE_SWITCHES: dict[str, tuple[frozenset[str], frozenset[Any]]] = {
    "layer_decomposition": (frozenset({"layer_decomposition"}), frozenset({False, None, "off", "false"})),
    "background": (
        frozenset({"transparent_output", "transparent_source_edit"}),
        frozenset({None, False, "off", "none", "opaque", "auto"}),
    ),
}

#: ``local_errors.CATALOG`` code for refusing each switch's on position.
_FEATURE_SWITCH_CODES = {
    "layer_decomposition": "layer_decomposition_unsupported",
    "background": "transparent_background_unsupported",
}


def _is_off(value: Any, off_values: frozenset[Any]) -> bool:
    # `0 == False` and `hash(0) == hash(False)`: compare by type so a stray 0 is not
    # mistaken for the off position of a boolean switch.
    if isinstance(value, str):
        return value.strip().lower() in off_values
    if value is None or isinstance(value, bool):
        return value in off_values
    return False


def feature_switch_refusal(adapter: Any, req: Any) -> "Reason | None":
    """Why *adapter* cannot honour an on-position feature switch in *req*, or ``None``.

    The other half of ``drop_inert_feature_switches``: a switch *on* asks for a feature,
    so a model without the gating task must refuse it rather than forward it. Most
    adapters pass ``model_specific`` through verbatim and no upstream reports an unknown
    field, so before this check the call was billed and came back as an ordinary image
    (production 2026-11-30: cf-image-2 + ``layer_decomposition=true``). Checked in the
    base ``supports()``, so it covers every adapter and ``model="auto"`` routes to one
    holding the task. Conditions on a model that *does* hold the task (Seedream's
    one-reference rule, PNG output) stay in those adapters.
    """
    extra = getattr(req, "model_specific", None)
    if not isinstance(extra, dict) or not extra:
        return None
    tasks = set(getattr(adapter, "tasks", None) or ())
    for key, (gating_tasks, off_values) in _FEATURE_SWITCHES.items():
        if key not in extra or gating_tasks & tasks or _is_off(extra[key], off_values):
            continue
        return Reason(
            f"{adapter.model_name} does not support model_specific.{key}={extra[key]!r}: "
            f"use a model whose tasks include {' or '.join(sorted(gating_tasks))}, "
            "or drop the key",
            _FEATURE_SWITCH_CODES[key], model=adapter.model_name,
        )
    return None


def drop_inert_feature_switches(adapter: Any, req: Any) -> Any:
    """*req* without the off-position feature switches *adapter* has no feature for.

    Returns *req* itself when nothing is dropped, so the common path allocates nothing.
    Applied on every path that judges or sends a request — routing (``router``), the
    preflight and the billed submission (``task_manager``) — so the three never
    disagree about what the model was asked. A free function rather than a method:
    it must also accept the test doubles that stand in for an adapter.
    """
    extra = getattr(req, "model_specific", None)
    if not isinstance(extra, dict) or not extra:
        return req
    tasks = set(getattr(adapter, "tasks", None) or ())
    dropped = [
        key
        for key, (gating_tasks, off_values) in _FEATURE_SWITCHES.items()
        if key in extra and not (gating_tasks & tasks) and _is_off(extra[key], off_values)
    ]
    if not dropped:
        return req
    kept = {k: v for k, v in extra.items() if k not in dropped}
    return req.model_copy(update={"model_specific": kept or None})


class ModelAdapter(ABC):
    # Subclasses must declare these as class attributes
    adapter_id: str
    display_name: str
    cfgpu_model_id: str          # Only used in build_payload()
    model_name: str              # Public model identifier — the only one ever exposed to callers
    provider: str                # Which upstream serves this model; see settings.ProviderSettings
    task_type: Literal["image", "video", "audio", "understand"]
    endpoint: str
    is_async: bool
    poll_endpoint: str | None
    #: Never hold a tool call open for this model, whatever the caller passed for
    #: `wait`. For a model whose latency is dominated by an unbounded serial-GPU
    #: queue, blocking is structurally wrong: the wait outlives every MCP client
    #: timeout, so the caller loses the connection *and* the task_id, and can no
    #: longer reach a job that is running fine. See service/video.py.
    force_async: bool
    #: Canonical task IDs (``capabilities/media_tasks.yaml``), in display order. The one
    #: vocabulary for what this model can do: code gates (regions, 组图, layer
    #: decomposition, transparent background), routing preferences and the agent-facing
    #: ``list_model_profiles`` all read it. See ``task_catalog.py``.
    tasks: tuple[str, ...]
    cost_tier: int               # 1-5
    speed_tier: int              # 1-5
    #: Tie-break for ``model="auto"`` (all quality tiers). Without it a tie falls
    #: through to alphabetical ``adapter_id``, which encodes nothing about the
    #: model: eight of the ten image models share speed_tier 3 / cost_tier 2, so
    #: the whole family scored level and the alphabetically first — the *oldest* —
    #: name won every request. Default 0 = "no opinion", the previous behaviour.
    auto_priority: int
    #: Flagship declaration, read only by ``quality_tier="best"``. cost_tier used
    #: to stand in for this ("pricier tends to mean flagship"), which ranks the
    #: *billing tier* rather than the output — a premium-priced service tier of an
    #: older model outranked a newer flagship. The proxy remains for models that
    #: declare no rank. Default 0 = undeclared.
    quality_rank: int
    #: Image-only extra quality tiers (``_IMAGE_EXTRA_QUALITY_TIERS``) this model
    #: accepts. Empty = only fast / balanced / best.
    extra_quality_tiers: frozenset[str]
    #: Quality tiers this model is the declared default landing spot for, e.g.
    #: ``["balanced"]``. Empty = undeclared, which is what every model did before
    #: this existed.
    #:
    #: **Distinct from ``auto_priority``, and deliberately stronger.**
    #: ``auto_priority`` breaks ties *within* a score, so it can only ever pick
    #: among models the heuristic already rates equally — it cannot express "we
    #: have decided", only "when the heuristic is silent, prefer this one".
    #: Encoding a decision by inflating ``speed_tier`` / ``cost_tier`` until the
    #: heuristic agrees is the alternative, and it corrupts the inputs: those two
    #: feed *every* tier's score, so a number bent to win one tier silently moves
    #: the others, and the file then states a cost or a latency that is not true.
    #: This field keeps the estimate and the decision in separate places.
    #:
    #: Scoped per quality tier because "which model is the default" genuinely has
    #: different answers for different asks: the model we want for an ordinary
    #: request need not be the one we want when the caller explicitly asks for
    #: speed. It is applied only among candidates ``supports()`` already accepted,
    #: so it is a preference and not a pin — a model that cannot serve the request
    #: is gone before this is read, and the next-best candidate takes over.
    default_for: frozenset[str]
    #: Analysis depths for which this vision model is the declared automatic default.
    #: Only read for ``UnderstandVisionInput``; media tasks use ``default_for`` above.
    analysis_depth_default_for: frozenset[str]
    max_duration_seconds: int    # video only: longest explicit duration accepted
    min_duration_seconds: int    # video only: shortest explicit duration accepted
    default_duration_seconds: int
    #: Whether ``duration_seconds=-1`` ("the model picks the length") is accepted.
    #:
    #: A protocol fact, not a per-deployment setting, so it lives on the class: only the
    #: Seedance request schema has a smart-duration value. Everywhere else ``-1`` is
    #: refused by the one check in ``supports()`` below, whose message names this
    #: model's real range — the caller must write the seconds out, because a length
    #: this server picked would be a billed choice nobody made.
    accepts_smart_duration: bool = False
    #: Whether ``first_frame`` / ``last_frame`` stay pinned frames when ``supports()``
    #: lets them ride beside reference media (video only). False where the request body
    #: has one flat image list and the frame is just its first item (Grok), so the
    #: frames-vs-references refusal never offers such a model as the way to keep both.
    pins_frames_with_references: bool = True
    resolutions: list[str] | None  # video only: allowed resolution values, None = unrestricted
    aspect_ratios: tuple[str, ...] | None  # image/video: allowed ratios (adaptive always ok), None = unrestricted
    #: The tier used when the caller omits ``resolution`` (video only).
    #:
    #: The schema default is ``None`` ("you pick") rather than a concrete tier for the
    #: same reason ``duration_seconds`` is: ``resolution`` is checked by ``supports()``,
    #: so a fleet-wide concrete default is a value every model must offer or be filtered
    #: out of ``model="auto"`` by a request the caller never actually made. MiniMax H3
    #: offers 480p/768p/2k and no 720p at all, which under a ``"720p"`` schema default would
    #: have removed it from every ordinary call — including the plainest one,
    #: ``generate_video(prompt=...)`` — and made naming it explicitly a hard error.
    default_resolution: str
    #: Which material slots this model accepts and their counts (``adapters/inputs.py``,
    #: slots per task_type): video adds how a supplied audio track is used; image and
    #: understanding models carry ``regions.max_per_image`` — per-model, which is why it
    #: cannot live in the per-tool ``regions`` schema. ``None`` = undeclared, which a
    #: test forbids for every video, image and understanding model in the fleet.
    inputs: "dict[str, InputSlot] | None"
    #: Video only: what the output carries besides pictures — today only whether it
    #: has sound (``adapters/inputs.py`` AUDIO_OUTPUTS). ``None`` = undeclared.
    outputs: dict[str, str] | None
    #: Maximum number of images that can be requested in one generation call. ``None``
    #: means the shared request-schema limit is the only local restriction.
    max_images_per_request: int | None
    poll_config: PollConfig | None
    #: Id in ``capabilities/prompt_dialects.yaml`` naming how ``[[handle]]`` references
    #: in ``prompt`` are rendered for this model (``adapters/dialect.py``). Internal only:
    #: never part of any agent-facing surface (I-DL5). ``None`` for audio models.
    prompt_dialect: str | None
    extends: str | None          # parent adapter_id, or None
    card_base: str | None        # model dir to inherit card.md from; None = no inheritance

    @classmethod
    def from_config(cls, config: dict) -> "ModelAdapter":
        """Instantiate from merged YAML config. Supports variant models reusing a base class."""
        instance = cls.__new__(cls)
        instance.adapter_id = config["adapter_id"]
        instance.display_name = config.get("display_name", config["adapter_id"])
        instance.cfgpu_model_id = config["cfgpu_model_id"]
        # Falls back to adapter_id for configs/fixtures predating model_name.
        instance.model_name = config.get("model_name", config["adapter_id"])
        # Which upstream API serves this model. "cfgpu" is both the default and
        # what every model declared before providers existed, so an absent key
        # keeps the previous behaviour exactly.
        instance.provider = config.get("provider", "cfgpu")
        instance.task_type = config["task_type"]
        instance.endpoint = config["endpoint"]
        instance.is_async = config.get("is_async", True)
        instance.poll_endpoint = config.get("poll_endpoint")
        # Opt-in per model. Absent = previous behaviour (honour the caller's `wait`).
        instance.force_async = bool(config.get("force_async", False))
        if "capabilities" in config:
            raise ValueError(
                f"{instance.adapter_id}: the capabilities: vocabulary was retired — list "
                f"canonical task IDs under tasks: (task_catalog.py) and material slots under "
                f"inputs: (adapters/inputs.py)"
            )
        instance.tasks = parse_tasks(instance.adapter_id, instance.task_type, config.get("tasks"))
        instance.cost_tier = config.get("cost_tier", 3)
        instance.speed_tier = config.get("speed_tier", 3)
        # Both default to 0 = undeclared, so a model that says nothing routes
        # exactly as it did before these existed. Note they are inherited through
        # ``extends`` like every other field: a variant that must *not* inherit a
        # parent's rank has to zero it out explicitly (see the nano-banana chain).
        instance.auto_priority = config.get("auto_priority", 0)
        instance.quality_rank = config.get("quality_rank", 0)
        # A bare string is tolerated for the same reason disabled_models tolerates
        # one: forgetting YAML list syntax for a single entry is the common slip,
        # and reading it as a one-item list is unambiguous. An unknown tier name is
        # not tolerated — it would silently declare nothing, which looks exactly
        # like the model simply losing on score.
        default_for = config.get("default_for") or []
        if isinstance(default_for, str):
            default_for = [default_for]
        unknown = set(default_for) - _QUALITY_TIERS
        if unknown:
            raise ValueError(
                f"{instance.adapter_id}: default_for has unknown quality tiers "
                f"{sorted(unknown)} (valid: {sorted(_QUALITY_TIERS)})"
            )
        instance.default_for = frozenset(default_for)
        extra_quality_tiers = config.get("quality_tiers") or []
        unknown = set(extra_quality_tiers) - _IMAGE_EXTRA_QUALITY_TIERS
        if unknown:
            raise ValueError(
                f"{instance.adapter_id}: quality_tiers has unknown tiers {sorted(unknown)} "
                f"(valid: {sorted(_IMAGE_EXTRA_QUALITY_TIERS)}; fast/balanced/best are implicit)"
            )
        if extra_quality_tiers and instance.task_type != "image":
            raise ValueError(f"{instance.adapter_id}: quality_tiers is declared for image models only")
        instance.extra_quality_tiers = frozenset(extra_quality_tiers)
        analysis_depth_default_for = config.get("analysis_depth_default_for") or []
        if isinstance(analysis_depth_default_for, str):
            analysis_depth_default_for = [analysis_depth_default_for]
        unknown = set(analysis_depth_default_for) - _ANALYSIS_DEPTHS
        if unknown:
            raise ValueError(
                f"{instance.adapter_id}: analysis_depth_default_for has unknown depths "
                f"{sorted(unknown)} (valid: {sorted(_ANALYSIS_DEPTHS)})"
            )
        instance.analysis_depth_default_for = frozenset(analysis_depth_default_for)
        # GenerateVideoInput's own validator allows the widest range any model in
        # the fleet accepts (2–30; Wan 2.7 allows 2 seconds). Every model can
        # declare its real range here so supports() can reject locally instead
        # of letting the POST fail upstream. 15 was the schema-wide cap before
        # 2.5 arrived, so it stays the default and no existing model changes.
        instance.max_duration_seconds = config.get("max_duration_seconds", 15)
        instance.min_duration_seconds = config.get("min_duration_seconds", 4)
        instance.default_duration_seconds = config.get("default_duration_seconds", 5)
        # Resolution is a per-model value set, not a fleet-wide one: asking a model
        # for a resolution it does not offer fails upstream as "the parameter
        # resolution specified in the request is not valid for model X in i2v".
        # Models that have documented their set list it here; None means "no local
        # restriction", which is what every model did before this existed.
        instance.resolutions = config.get("resolutions")
        # Ratio is per-model the same way resolution is. Without it, an unsupported
        # ratio was refused only by validate_only's corrections while the billed path
        # sent it on — and Seedream / 万相 2.7 图像 silently rendered it square.
        instance.aspect_ratios = _parse_aspect_ratios(
            instance.adapter_id, instance.task_type, config.get("aspect_ratios")
        )
        # 720p was the schema-wide default before `resolution` became optional, so it
        # stays the default here and no existing model's behaviour changes. A model
        # whose set excludes it (MiniMax H3) must declare its own.
        instance.default_resolution = config.get("default_resolution", "720p")
        legacy = [key for key in LEGACY_INPUT_KEYS if key in config]
        if legacy:
            raise ValueError(
                f"{instance.adapter_id}: {legacy} moved into the inputs: block "
                f"(see adapters/inputs.py)"
            )
        instance.inputs = parse_inputs(
            instance.adapter_id, config.get("inputs"), instance.task_type
        )
        instance.outputs = parse_outputs(instance.adapter_id, config.get("outputs"))
        if instance.outputs is not None and instance.task_type != "video":
            raise ValueError(f"{instance.adapter_id}: outputs: is declared for video models only")
        instance.max_images_per_request = config.get("max_images_per_request")
        pc = config.get("poll_config")
        instance.poll_config = PollConfig.from_dict(pc) if pc else None
        instance.prompt_dialect = resolve_dialect_id(
            instance.adapter_id, instance.task_type, config.get("prompt_dialect")
        )
        instance.extends = config.get("extends")
        # "card_base" key absent → inherit from extends; "card_base: ~" → None (no inheritance)
        instance.card_base = (
            config["card_base"] if "card_base" in config else config.get("extends")
        )
        return instance

    @abstractmethod
    def build_payload(
        self, req: "GenerateImageInput | GenerateVideoInput | GenerateAudioInput | UnderstandVisionInput"
    ) -> dict:
        """Map unified schema → CFGPU API payload. Only place cfgpu_model_id is used."""

    @abstractmethod
    def parse_response(self, resp: dict) -> "NormalizedResult":
        """Map CFGPU response → NormalizedResult. Missing fields set to None."""

    def supports(
        self, req: "GenerateImageInput | GenerateVideoInput | GenerateAudioInput | UnderstandVisionInput"
    ) -> tuple[bool, str]:
        """Return (ok, reason). Subclasses can override for fine-grained checks."""
        from cfgpu_mcp.adapters.regions import check_regions
        from cfgpu_mcp.tool_registry import (
            GenerateAudioInput,
            GenerateImageInput,
            GenerateVideoInput,
            UnderstandVisionInput,
        )

        expected = {
            GenerateImageInput: "image",
            GenerateVideoInput: "video",
            GenerateAudioInput: "audio",
            UnderstandVisionInput: "understand",
        }
        for cls, tt in expected.items():
            if isinstance(req, cls) and self.task_type != tt:
                return False, Reason(
                    f"{self.model_name} is a {self.task_type} model, not a {tt} model",
                    "wrong_task_type", model=self.model_name, model_type=Term(self.task_type), task_type=Term(tt),
                )
        if isinstance(req, GenerateImageInput):
            refusal = feature_switch_refusal(self, req)
            if refusal:
                return False, refusal
        # Regions are checked here, for every adapter, rather than in the two adapters
        # that accept them — the gate exists precisely for the models that do *not*, and
        # one left unguarded silently drops the coordinates and bills for the wrong
        # picture.
        ok, reason = check_regions(self, req)
        if not ok:
            return False, reason
        # Video runs this further down, after its own checks; for image and
        # understanding models the declaration is the whole slot contract.
        if self.inputs is not None and not isinstance(req, (GenerateVideoInput, GenerateAudioInput)):
            ok, reason = check_declared_inputs(self.model_name, self.inputs, req, refuse_undeclared=True)
            if not ok:
                return False, reason
        if isinstance(req, (GenerateImageInput, GenerateVideoInput)):
            ok, reason = self._check_aspect_ratio(req)
            if not ok:
                return False, reason
        if (
            isinstance(req, GenerateImageInput)
            and req.quality_tier in _IMAGE_EXTRA_QUALITY_TIERS
            and req.quality_tier not in self.extra_quality_tiers
        ):
            allowed = ["fast", "balanced", "best", *sorted(self.extra_quality_tiers)]
            return False, Reason(
                f"{self.model_name} does not support quality_tier {req.quality_tier} "
                f"(supported: {', '.join(allowed)})",
                "quality_tier_unsupported", model=self.model_name, value=req.quality_tier, allowed=allowed,
            )
        if isinstance(req, GenerateImageInput) and (
            self.max_images_per_request is not None
            and req.n > self.max_images_per_request
        ):
            return False, Reason(
                f"{self.model_name} supports n values from 1 to "
                f"{self.max_images_per_request} (got {req.n})",
                "n_too_large", model=self.model_name, max=self.max_images_per_request, value=req.n,
            )
        if isinstance(req, GenerateVideoInput):
            if not req.prompt.strip() and not (
                req.first_frame
                or req.last_frame
                or req.reference_images
                or req.reference_videos
                or req.reference_audios
            ):
                return False, Reason("text-to-video requires a non-empty prompt", "prompt_required")
            duration_seconds = self.resolve_duration_seconds(req)
            if duration_seconds == -1 and not self.accepts_smart_duration:
                return False, Reason(
                    f"{self.model_name} requires an explicit duration: set duration_seconds "
                    f"to {self.min_duration_seconds}–{self.max_duration_seconds} seconds (-1, a model-chosen duration, "
                    f"is accepted only by the Seedance family)",
                    "duration_required", model=self.model_name,
                    min=self.min_duration_seconds, max=self.max_duration_seconds,
                )
            if duration_seconds != -1 and duration_seconds < self.min_duration_seconds:
                return False, Reason(
                    f"{self.model_name} supports explicit durations of "
                    f"{self.min_duration_seconds}–{self.max_duration_seconds} seconds",
                    "duration_out_of_range", model=self.model_name,
                    min=self.min_duration_seconds, max=self.max_duration_seconds, value=duration_seconds,
                )
            if duration_seconds != -1 and duration_seconds > self.max_duration_seconds:
                # Offer -1 only where it is accepted: suggesting it to every model sent
                # callers from one refusal straight into the next.
                smart = " (or -1 for a model-chosen duration)" if self.accepts_smart_duration else ""
                return False, Reason(
                    f"{self.model_name} supports explicit durations of "
                    f"{self.min_duration_seconds}–{self.max_duration_seconds} seconds{smart}",
                    "duration_out_of_range", model=self.model_name,
                    min=self.min_duration_seconds, max=self.max_duration_seconds, value=duration_seconds,
                )
            if self.inputs is not None:
                ok, reason = check_declared_inputs(self.model_name, self.inputs, req)
                if not ok:
                    return False, reason
            # How this model names a reference in `prompt`, and whether it ignores one it
            # is not told about. Here rather than at render time so model="auto" routes
            # around a model that would refuse, instead of failing after routing.
            from cfgpu_mcp.adapters.prompt_render import check_prompt_refs

            ok, reason = check_prompt_refs(self, req)
            if not ok:
                return False, reason
            resolution = self.resolve_resolution(req)
            if self.resolutions is not None and resolution not in self.resolutions:
                return False, Reason(
                    f"{self.model_name} does not support resolution "
                    f"{resolution} (supported: {', '.join(self.resolutions)})",
                    "resolution_unsupported", model=self.model_name, value=resolution, allowed=list(self.resolutions),
                )
        return True, ""

    def _check_aspect_ratio(self, req: Any) -> tuple[bool, str]:
        if self.aspect_ratios is None or req.aspect_ratio == "adaptive":
            return True, ""
        if req.aspect_ratio in self.aspect_ratios:
            return True, ""
        return False, Reason(
            f"{self.model_name} does not support aspect_ratio {req.aspect_ratio} "
            f"(supported: {', '.join(self.aspect_ratios)})",
            "aspect_ratio_unsupported", model=self.model_name, value=req.aspect_ratio, allowed=list(self.aspect_ratios),
        )

    def translate_task_failure(self, error: str) -> tuple[str, str, bool | None] | None:
        """Reclassify an asynchronous task failure the caller can fix.

        ``error`` is the stored reason (upstream code + message, as ``poll`` recorded
        it). Return ``(error_type, user_message, card_hint)`` to replace the default
        ``task_failed`` — which reads as "generation failed" and invites a retry that
        can never succeed when the cause is the request itself — or ``None`` to keep
        it. The upstream wording must stay first in ``user_message`` so a report
        remains joinable with the provider's own logs; the stored row is not rewritten.
        """
        return None

    def validation_corrections(
        self,
        req: "GenerateImageInput | GenerateVideoInput | GenerateAudioInput | UnderstandVisionInput",
    ) -> dict[str, Any]:
        """Safe tool-argument fallbacks used by ``validate_only``.

        Corrections are deliberately limited to output shape: an ordered resolution
        tier and the aspect ratio.  Dropping a reference, inventing a missing frame, or
        changing a voice would alter the caller's creative intent, so those remain hard
        validation errors.  A shape fallback is different: the model has a concrete
        supported value near the requested one, and reporting it in ``corrected_args``
        makes the choice explicit and reproducible on the billed call.
        """
        from cfgpu_mcp.tool_registry import GenerateImageInput, GenerateVideoInput

        corrected: dict[str, Any] = {}
        if isinstance(req, (GenerateImageInput, GenerateVideoInput)) and not self._check_aspect_ratio(req)[0]:
            corrected["aspect_ratio"] = _nearest_ratio(req.aspect_ratio, self.aspect_ratios)
        if not isinstance(req, GenerateVideoInput):
            return corrected
        # An omitted resolution is already this model's own tier, so there is nothing to
        # correct — and writing the resolved value into corrected_args would turn a
        # delegated choice into a pin the caller never asked for.
        if req.resolution is None:
            return corrected
        if self.resolutions is None or req.resolution in self.resolutions:
            return corrected

        order = _RESOLUTION_ORDER
        supported = [value for value in self.resolutions if value in order]
        if not supported:
            return corrected
        requested_rank = order[req.resolution]
        lower = [value for value in supported if order[value] <= requested_rank]
        fallback = max(lower, key=order.__getitem__) if lower else min(supported, key=order.__getitem__)
        corrected["resolution"] = fallback
        return corrected

    def effective_aspect_ratio(self, req: "GenerateImageInput | GenerateVideoInput") -> str:
        """The ``aspect_ratio`` that actually governs the output, in tool vocabulary.

        Pinned in ``validate_only``'s ``corrected_args``. A model that sends no ratio
        (the output follows the input) overrides this to ``adaptive``, so a preflight
        never reports a ratio the upstream request does not carry.
        """
        return req.aspect_ratio

    def resolve_resolution(self, req: "GenerateVideoInput") -> str:
        """Resolve an omitted unified resolution to this model's own default tier."""
        return req.resolution or self.default_resolution

    def resolve_duration_seconds(self, req: "GenerateVideoInput") -> int:
        """Resolve an omitted unified duration to this model's real default."""
        if req.duration_seconds is None:
            return self.default_duration_seconds
        return req.duration_seconds

    def extract_task_id(self, resp: dict) -> str | None:
        """Extract task_id from POST response. Override for non-standard response shapes."""
        return resp.get("id") or resp.get("task_id")

    def extract_status(self, resp: dict) -> str:
        """Extract status string from poll response. Override for non-standard response shapes."""
        return resp.get("status", "running")

    def extract_eta(self, resp: dict) -> dict[str, Any] | None:
        """Upstream's own ETA for a freshly submitted task, or None if it reports none.

        Override where the upstream returns one. Most do not, and inventing a number
        here would be worse than saying nothing: the caller would pace its polling
        against a guess.
        """
        return None

    def estimate_poll_timeout(
        self, req: "GenerateImageInput | GenerateVideoInput | GenerateAudioInput | UnderstandVisionInput"
    ) -> int:
        """Estimate polling timeout in seconds. Only meaningful for async models."""
        if not self.is_async:
            return 0
        if self.poll_config:
            return self.poll_config.default_timeout
        return 300

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}(id={self.adapter_id!r}, model={self.cfgpu_model_id!r})"
