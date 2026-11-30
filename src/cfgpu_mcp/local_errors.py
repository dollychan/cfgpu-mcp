"""Human-facing wording for parameter errors this server raises before anything is sent.

A local refusal has two readers, so it carries two texts. The agent reads
``content.message``: it names the parameter and spells out the remedy (corrected
args, handles, a sibling model), and stays exactly as it was. A person reads
``structuredContent.message_i18n``: what is wrong with the request, in zh and en,
and nothing addressed to the agent — no handle lists, no ``corrected_args``, no
"pass X in Y".

Unlike ``error_normalization`` (whose input is upstream prose we cannot control,
so it can only be matched after the fact), these texts are ours. They are not
recovered from the agent message by pattern; each raise site states a ``code`` and
its ``params``, and ``humanize`` renders the catalog entry. Rewording the agent text
therefore cannot lose a translation.

Three carriers, one ``Issue``:

- ``Reason`` — a ``str`` subclass returned by ``supports()``. It is the agent text, so
  every existing comparison, f-string and test keeps working; ``.issue`` rides along.
- ``LocalValueError`` — a ``ValueError`` raised by a pydantic validator. pydantic
  keeps the exception in ``ctx["error"]``, which is where ``humanize_validation_error``
  finds it; ``str()`` is still the agent text ``format_validation_error`` prints.
- ``CFGPUError.issues`` — set by the router / preflight choke points.

A ``supports()`` refusal that has not been given a code yet still gets a human message
at those choke points (``model_rejects_params``): vaguer, but never agent advice.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Iterable

if TYPE_CHECKING:
    from pydantic import ValidationError


@dataclass(frozen=True)
class Term:
    """A vocabulary word rendered per locale (a slot name, a task type)."""

    key: str


@dataclass(frozen=True)
class Issue:
    code: str
    params: dict[str, Any] = field(default_factory=dict)

    def __hash__(self) -> int:  # params holds lists; identity is enough here
        return id(self)


class Reason(str):
    """A ``supports()`` refusal: the agent text, plus the ``Issue`` it describes."""

    issue: Issue

    def __new__(cls, text: str, code: str, **params: Any) -> "Reason":
        obj = super().__new__(cls, text)
        obj.issue = Issue(code, params)
        return obj


class LocalValueError(ValueError):
    """A schema validator's ``ValueError`` that also says what went wrong for a person."""

    def __init__(self, text: str, code: str, **params: Any) -> None:
        super().__init__(text)
        self.issue = Issue(code, params)


# ── Vocabulary ───────────────────────────────────────────────────────────────

TERMS: dict[str, tuple[str, str]] = {
    # task types
    "image": ("图片生成", "image generation"),
    "video": ("视频生成", "video generation"),
    "audio": ("语音合成", "speech synthesis"),
    "understand": ("图片/视频理解", "image/video understanding"),
    # parameters (tool names)
    "prompt": ("提示词", "prompt"),
    "text": ("文本", "text"),
    "model": ("模型", "model"),
    "aspect_ratio": ("宽高比", "aspect ratio"),
    "resolution": ("分辨率", "resolution"),
    "duration_seconds": ("视频时长", "video duration"),
    "n": ("图片数量", "number of images"),
    "quality_tier": ("质量档位", "quality tier"),
    "analysis_depth": ("分析深度", "analysis depth"),
    "voice": ("音色", "voice"),
    "audio_format": ("音频格式", "audio format"),
    "sample_rate": ("采样率", "sample rate"),
    "bitrate": ("码率", "bitrate"),
    "speed": ("语速", "speed"),
    "volume": ("音量", "volume"),
    "pitch": ("音调", "pitch"),
    "emotion": ("情绪", "emotion"),
    "images": ("图片", "images"),
    "video": ("视频", "video"),
    "reference_images": ("参考图片", "reference images"),
    "reference_videos": ("参考视频", "reference videos"),
    "reference_audios": ("参考音频", "reference audio"),
    "first_frame": ("首帧图片", "first frame"),
    "last_frame": ("尾帧图片", "last frame"),
    "regions": ("标注区域", "marked regions"),
    "image_refs": ("图片引用", "image references"),
    "video_refs": ("视频引用", "video references"),
    "audio_refs": ("音频引用", "audio references"),
    "negative_prompt": ("反向提示词", "negative prompt"),
    "model_specific": ("模型专属参数", "model-specific parameters"),
    "timeout": ("超时时间", "timeout"),
    "max_tokens": ("最大输出长度", "max tokens"),
    "temperature": ("温度", "temperature"),
    "system_prompt": ("系统提示词", "system prompt"),
}

#: Separator a list param is joined with, per locale.
_LIST_SEP = ("、", ", ")


# ── Catalog ──────────────────────────────────────────────────────────────────
#
# Problem only, written for a person: no remedy aimed at the agent, no tool or
# parameter mechanics the person never sees (handles, corrected_args). Placeholders
# must match between zh and en (``test_local_errors.py``).

CATALOG: dict[str, tuple[str, str]] = {
    # routing
    "model_unknown": ("模型 {model} 不存在或当前不可用。", "Model {model} does not exist or is not available."),
    "model_list_empty": ("候选模型列表为空。", "The list of candidate models is empty."),
    "model_list_unknown": (
        "候选模型中有不存在或不适用于{task_type}的模型：{models}。",
        "Some candidate models do not exist or cannot do {task_type}: {models}.",
    ),
    "no_model_fits": (
        "没有可用的模型能按当前参数执行。首选模型的原因：{reason}",
        "No available model can run the request with these parameters. The first-choice model's reason: {reason}",
    ),
    "model_rejects_params": (
        "模型 {model} 不支持当前的参数组合。",
        "Model {model} does not support this combination of parameters.",
    ),
    "wrong_task_type": (
        "模型 {model} 用于{model_type}，不能用于{task_type}。",
        "Model {model} is for {model_type}, not {task_type}.",
    ),
    # output shape
    "aspect_ratio_unsupported": (
        "模型 {model} 不支持宽高比 {value}，可选：{allowed}。",
        "Model {model} does not support aspect ratio {value}. Supported: {allowed}.",
    ),
    "resolution_unsupported": (
        "模型 {model} 不支持分辨率 {value}，可选：{allowed}。",
        "Model {model} does not support resolution {value}. Supported: {allowed}.",
    ),
    "quality_tier_unsupported": (
        "模型 {model} 不支持质量档位 {value}，可选：{allowed}。",
        "Model {model} does not support quality tier {value}. Supported: {allowed}.",
    ),
    "n_too_large": (
        "模型 {model} 单次最多生成 {max} 张图片，当前请求 {value} 张。",
        "Model {model} generates at most {max} images per request; {value} were requested.",
    ),
    "n_out_of_range": ("图片数量须在 1–15 之间，当前为 {value}。", "The number of images must be 1–15; got {value}."),
    "prompt_required": ("没有提供任何图片或视频素材时，提示词不能为空。", "A prompt is required when no image or video material is provided."),
    # duration
    "duration_out_of_range": (
        "模型 {model} 支持的视频时长为 {min}–{max} 秒，当前为 {value} 秒。",
        "Model {model} supports video durations of {min}–{max} seconds; got {value} seconds.",
    ),
    "duration_required": (
        "模型 {model} 不能自动决定视频时长，需要指定 {min}–{max} 秒。",
        "Model {model} cannot choose the video duration itself; a duration of {min}–{max} seconds is required.",
    ),
    "duration_out_of_schema_range": (
        "视频时长须在 2–30 秒之间，当前为 {value} 秒。",
        "The video duration must be 2–30 seconds; got {value} seconds.",
    ),
    # material
    "input_not_accepted": ("模型 {model} 不接受{slot}。", "Model {model} does not accept {slot}."),
    "input_too_many": (
        "模型 {model} 最多接受 {max} 个{slot}，当前为 {value} 个。",
        "Model {model} accepts at most {max} {slot}; got {value}.",
    ),
    "audio_only_input": (
        "模型 {model} 不支持只提供参考音频，需要同时提供图片或视频。",
        "Model {model} does not accept reference audio on its own; an image or video is also required.",
    ),
    # regions
    "region_edit_unsupported": ("模型 {model} 不支持按标注区域编辑图片。", "Model {model} cannot edit an image by marked regions."),
    "region_understanding_unsupported": ("模型 {model} 不支持按标注区域理解图片。", "Model {model} cannot read an image by marked regions."),
    "layer_decomposition_unsupported": ("模型 {model} 不支持图层分解。", "Model {model} cannot split an image into layers."),
    "transparent_background_unsupported": ("模型 {model} 不支持透明背景。", "Model {model} cannot produce a transparent background."),
    "regions_too_many": (
        "模型 {model} 每张图片最多接受 {max} 个标注区域，第 {image} 张图片上有 {value} 个。",
        "Model {model} accepts at most {max} marked regions per image; image {image} has {value}.",
    ),
    "regions_without_image": ("提供了标注区域，但没有提供被标注的图片。", "Regions were marked, but the marked image was not provided."),
    "region_image_missing": (
        "标注区域位于第 {image} 张图片上，但只提供了 {count} 张图片。",
        "A region is marked on image {image}, but only {count} image(s) were provided.",
    ),
    "region_image_index_invalid": ("标注区域所在的图片序号无效。", "A marked region points at an invalid image number."),
    "region_box_invalid": ("标注框的坐标格式不正确。", "A marked region's box is malformed."),
    "region_box_out_of_range": ("标注框超出了图片范围。", "A marked region's box lies outside the image."),
    "region_box_empty": ("标注框的面积为零或坐标颠倒。", "A marked region's box is empty or inverted."),
    "region_image_size_invalid": ("标注区域附带的图片尺寸无效。", "A marked region carries an invalid image size."),
    "region_image_size_conflict": (
        "第 {image} 张图片上的标注区域给出了互相矛盾的图片尺寸。",
        "The regions marked on image {image} report conflicting image sizes.",
    ),
    # prompt references and structure
    "refs_length_mismatch": (
        "{slot}的引用数量与素材数量不一致。",
        "The number of references does not match the number of {slot}.",
    ),
    "ref_handle_invalid": ("素材的引用名不可用。", "A material's reference name is not usable."),
    "ref_handle_duplicate": ("同一个引用名指向了多个素材。", "One reference name points at more than one material."),
    "placeholder_unresolved": (
        "提示词中有 {count} 处素材引用找不到对应的素材。",
        "{count} material reference(s) in the prompt match no provided material.",
    ),
    "placeholder_ambiguous": (
        "提示词中的一处引用可以指向多个素材或标注区域。",
        "A reference in the prompt could mean more than one material or marked region.",
    ),
    "placeholder_names_frame": (
        "提示词引用了{slot}，但首帧/尾帧图片不能在提示词中被引用。",
        "The prompt refers to the {slot}, which cannot be referred to in the prompt.",
    ),
    "placeholder_names_region": (
        "视频生成不支持在提示词中引用标注区域。",
        "Video generation cannot refer to marked regions in the prompt.",
    ),
    "prompt_ref_kind_unsupported": (
        "模型 {model} 不能在提示词中引用{slot}。",
        "Model {model} cannot refer to {slot} in the prompt.",
    ),
    "references_unnamed": (
        "模型 {model} 只使用提示词中引用到的参考素材，有 {count} 个参考素材没有被引用。",
        "Model {model} uses only the references the prompt names; {count} reference(s) are not named.",
    ),
    "prompt_markup_malformed": ("提示词中的结构标记格式有误。", "The prompt's structure markup is malformed."),
    "prompt_marker_unsupported": (
        "模型 {model} 不支持提示词中的这种结构标记。",
        "Model {model} does not support this kind of structure markup in the prompt.",
    ),
    "shot_past_duration": (
        "分镜 {start}–{end} 秒超出了视频时长（{duration} 秒）。",
        "Shot {start}–{end}s runs past the video duration ({duration}s).",
    ),
}

#: pydantic's own error types, by ``type``. ``{field}`` is the parameter, localized.
PYDANTIC_CATALOG: dict[str, tuple[str, str]] = {
    "missing": ("缺少必填项：{field}。", "Missing required parameter: {field}."),
    "literal_error": ("{field}的取值无效，可选：{expected}。", "Invalid value for {field}. Expected: {expected}."),
    "enum": ("{field}的取值无效，可选：{expected}。", "Invalid value for {field}. Expected: {expected}."),
    "greater_than": ("{field}须大于 {gt}。", "{field} must be greater than {gt}."),
    "greater_than_equal": ("{field}须不小于 {ge}。", "{field} must be at least {ge}."),
    "less_than": ("{field}须小于 {lt}。", "{field} must be less than {lt}."),
    "less_than_equal": ("{field}须不大于 {le}。", "{field} must be at most {le}."),
    "too_short": ("{field}的长度过短。", "{field} is too short."),
    "too_long": ("{field}的长度过长。", "{field} is too long."),
    "extra_forbidden": ("不支持的参数：{field}。", "Unsupported parameter: {field}."),
}
#: Type errors (``string_type``, ``int_parsing``, ``list_type`` …) share one text.
_TYPE_ERROR = ("{field}的类型不正确。", "{field} has the wrong type.")
_FALLBACK_FIELD = ("{field}无效。", "{field} is invalid.")
_FALLBACK = ("请求参数无效。", "The request parameters are invalid.")


# ── Rendering ────────────────────────────────────────────────────────────────

def _render_value(value: Any, locale: int) -> str:
    if isinstance(value, Term):
        pair = TERMS.get(value.key)
        return pair[locale] if pair else value.key
    if isinstance(value, Issue):
        return render(value, locale)
    if isinstance(value, (list, tuple)):
        return _LIST_SEP[locale].join(_render_value(v, locale) for v in value)
    return str(value)


def render(issue: Issue, locale: int) -> str:
    """One locale (0 = zh, 1 = en) of *issue*; unknown codes fall back to a generic text."""
    pair = CATALOG.get(issue.code, _FALLBACK)
    values = {k: _render_value(v, locale) for k, v in issue.params.items()}
    return pair[locale].format_map(_Missing(values))


class _Missing(dict):
    """A template placeholder with no param renders as nothing, never as a KeyError."""

    def __missing__(self, key: str) -> str:
        return ""


def humanize(issues: Iterable[Issue]) -> dict[str, str] | None:
    issues = list(issues)
    if not issues:
        return None
    return {
        "zh": "\n".join(render(i, 0) for i in issues),
        "en": "\n".join(render(i, 1) for i in issues),
    }


def issue_of(reason: Any) -> Issue | None:
    return getattr(reason, "issue", None) if isinstance(reason, str) else None


def refusal_issue(reason: Any, model_name: str) -> Issue:
    """The ``Issue`` for a ``supports()`` refusal, falling back to a generic one."""
    return issue_of(reason) or Issue("model_rejects_params", {"model": model_name})


def _field_term(loc: tuple, locale: int) -> str:
    parts = [str(p) for p in loc]
    # A model_validator's error carries an empty loc.
    if not parts:
        return ""
    path = ".".join(parts)
    pair = TERMS.get(parts[0])
    if pair is None:
        return f"参数「{path}」" if locale == 0 else path
    if len(parts) == 1:
        return pair[locale]
    return f"{pair[locale]}（{path}）" if locale == 0 else f"{pair[locale]} ({path})"


def _validation_issue_texts(err: dict, locale: int) -> str:
    error = (err.get("ctx") or {}).get("error")
    issue = getattr(error, "issue", None)
    if isinstance(issue, Issue):
        return render(issue, locale)
    kind = str(err.get("type", ""))
    field_text = _field_term(tuple(err.get("loc", ())), locale)
    ctx = {k: str(v) for k, v in (err.get("ctx") or {}).items() if k != "error"}
    if "expected" in ctx:
        # pydantic writes "'a', 'b' or 'c'"; a person reads a plain list.
        values = [v.strip().strip("'\"") for v in ctx["expected"].replace(" or ", ", ").split(",")]
        ctx["expected"] = _LIST_SEP[locale].join(v for v in values if v)
    if kind in PYDANTIC_CATALOG:
        pair = PYDANTIC_CATALOG[kind]
    elif kind.endswith(("_type", "_parsing")):
        pair = _TYPE_ERROR
    elif field_text:
        pair = _FALLBACK_FIELD
    else:
        pair = _FALLBACK
    text = pair[locale].format_map(_Missing({"field": field_text, **ctx}))
    return text[:1].upper() + text[1:]


def humanize_validation_error(exc: "ValidationError") -> dict[str, str]:
    errors = exc.errors(include_url=False, include_input=False, include_context=True)
    zh = [_validation_issue_texts(e, 0) for e in errors] or [_FALLBACK[0]]
    en = [_validation_issue_texts(e, 1) for e in errors] or [_FALLBACK[1]]
    return {"zh": "\n".join(dict.fromkeys(zh)), "en": "\n".join(dict.fromkeys(en))}
