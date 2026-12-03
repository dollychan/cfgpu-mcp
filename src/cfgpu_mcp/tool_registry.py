from __future__ import annotations

import copy
import json
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Literal, Optional

from mcp.types import CallToolResult, TextContent
from pydantic import AfterValidator, BaseModel, BeforeValidator, Field, PrivateAttr, field_validator, model_validator

from cfgpu_mcp.local_errors import LocalValueError, Term


# ── Media (material) slot annotations ───────────────────────────────────────
#
# Eight parameters across four tools are *material slots*: they carry a reference to a
# media file rather than a scalar value. Which parameters those are — and what may be
# put in them — used to be knowable only by reading English prose ("List of public
# image URLs to use as reference"). That is not enough for a host that maintains its
# own reference layer (e.g. DeerFlow/cf-dream, where the model hands the agent a short
# material id like `m3` and the agent resolves it to a freshly-signed URL at the moment
# the tool fires). Such a host needs two things this schema could not previously give it:
#
#   1. **Which parameters to re-describe.** If the schema says "public image URL" while
#      the host's own ledger says "material id", the model mixes the two formats — and
#      the parameter-level description, being nearer the decision, tends to win.
#   2. **Which parameters to resolve on the way out.** Without a slot list, a host has to
#      inspect every string in the argument tree and guess by shape, which misfires on
#      ordinary values (`16/9`, `black-forest-labs/FLUX.1-dev`, a prompt that happens to
#      contain a path) and can never be closed.
#
# So each media slot carries a machine-readable ``x-cfgpu-media`` annotation next to its
# description, and the description prose is *generated* from that annotation
# (``_compose_media_description``) so the two cannot drift.
#
# The annotation describes the **wire contract only**: cfgpu is a remote service and can
# fetch only what it can reach, which is what ``accepts`` states. It deliberately says
# nothing about host dialects — a host that speaks one replaces the generated wire clause
# with its own, reusing ``slot`` (carried in the annotation for exactly that purpose) as
# the semantic half that is true for everyone.

MEDIA_ANNOTATION_KEY = "x-cfgpu-media"

# Closed vocabulary for ``accepts``. Base64 data URIs are *not* advertised even where an
# upstream model tolerates them: inlining megabytes of media into a tool call is never the
# right call for an LLM to make, and hosts that need it can still pass it.
_WIRE_FORMS: dict[str, str] = {
    "https_url": "a publicly reachable https:// URL",
    "asset_url": "an `asset://<ASSET_ID>` handle (supported by eligible video models only)",
    # A region is not a file — but it *is* a reference into one, and it is subject to
    # exactly the two problems the annotation exists to solve: a host with its own
    # annotation layer must know which parameter to re-describe (it hands the model a
    # mark token, not a coordinate) and which values to resolve on the way out. So it
    # is declared as a slot with its own role and its own wire form rather than left
    # as an ordinary field that hosts have to recognise by name.
    "region_spec": (
        "a region object `{image_index, box: [x1, y1, x2, y2], label?, note?, "
        "image_size?}` where the box is normalised to [0, 1] of the image's width and "
        "height, x first, origin top-left"
    ),
}


def _compose_media_description(slot: str, accepts: list[str], arity: str) -> str:
    """Compose a media slot's description = semantic half + generated wire clause.

    The wire clause is derived from ``accepts`` rather than hand-written, so adding a
    wire form to a slot updates its prose automatically and no slot can advertise a
    format its annotation does not declare.
    """
    forms = " or ".join(_WIRE_FORMS[a] for a in accepts)
    subject = "Each entry must be" if arity == "many" else "Must be"
    return f"{slot} {subject} {forms}."


def media_field(
    *,
    slot: str,
    role: Literal["image", "video", "audio", "region"],
    arity: Literal["one", "many"],
    accepts: list[str],
    refs: Optional[str] = None,
) -> Any:
    """Declare a material slot: a Field carrying ``x-cfgpu-media`` + generated prose.

    ``slot`` is the semantic half of the description — what this input *is* — and is
    stamped into the annotation as well so a host can rebuild the description around its
    own reference format without string surgery on the composed text.

    **The annotation carries permissive facts only** — what *may* appear in this slot —
    never restrictive ones. ``role`` / ``arity`` / ``accepts`` are true for the tool: a
    slot's role never varies, arity is its Python type, and ``accepts`` is a union over
    the models, so at worst a caller sends a form some model rejects, exactly as today.
    Caps and mutual exclusions are the opposite shape: they are per-model (this schema is
    per-tool), so a host that reads them as enforceable would reject calls that are legal
    on the model actually being used. There is deliberately no ``max_items`` / ``excludes``
    / ``requires`` key; such limits are owned by adapter validation. The agent-facing
    profile catalog is selection guidance, not a substitute for that enforcement.

    ``refs`` names the sibling caller-handle list for a ``many`` slot (``image_refs`` for
    ``reference_images``); see the inline comment below.

    Every media slot is optional and defaults to ``None`` (kept here rather than at each
    call site so the eight declarations stay comparable; the schema-consistency test pins
    this against the FastMCP wrapper signatures).
    """
    unknown = [a for a in accepts if a not in _WIRE_FORMS]
    if unknown:
        raise ValueError(f"unknown media wire form(s) {unknown}; known: {sorted(_WIRE_FORMS)}")
    spec: dict[str, Any] = {"role": role, "arity": arity, "accepts": list(accepts), "slot": slot}
    if refs is not None:
        # The sibling field holding one caller handle per item of this slot — the list
        # that gives `[[<handle>]]` in `prompt` its meaning. Named here rather than left to
        # a naming convention so a host can fill it from its own ids without guessing
        # which slot pairs with which list. A permissive fact like the others: it says
        # where handles may go, never that they must.
        spec["refs"] = refs
    return Field(
        default=None,
        description=_compose_media_description(slot, accepts, arity),
        json_schema_extra={MEDIA_ANNOTATION_KEY: spec},
    )


# ── Regions (user-drawn annotations on an input image) ──────────────────────
#
# A region carries "here, on that image" from a human's canvas into a model request.
# Three very different upstream dialects consume it — Seedream embeds `<bbox>` tags in
# the prompt text, Qwen's vision models do the same for reading, and 万相 2.7 图像 takes
# absolute pixels in its own `bbox_list` field — so the unified schema deliberately
# matches none of them: it is **normalised [0, 1] floats**, and each adapter converts
# once, at its own exit.
#
# Why normalised rather than pixels:
#
#   * A normalised box is the same number at every rendering scale, so a client that
#     drew it on a 900px-wide canvas of a 4000px image needs no multiplication — and
#     therefore cannot get that multiplication wrong. A wrong pixel box does not fail,
#     it silently edits the wrong part of the picture.
#   * If ``image_size`` is misreported, the coordinates are still right: probing the
#     real size repairs the request exactly. Under a pixel scheme the authoritative
#     data is itself wrong and nothing can recover it.
#   * Thumbnailing, transcoding, and client-side pre-compression leave it valid.
#
# Why floats rather than the [0, 999] integer grid one of the dialects speaks: routing
# every caller through that grid would tax every *other* dialect with Seedream's
# quantisation (a ±4px systematic error on a 4000px image, incurred purely to suit a
# model that may not even be the one selected), and it forces a "grid index → pixel"
# inclusive-last-cell rule into the shared layer. ``[0,1] → [0,w]`` needs no such rule —
# and 万相 2.7's pixel-native `bbox_list` is that same conversion at the image's own
# scale, which a grid-native schema would have had to un-quantise on the way out.
#
# **The model never writes these numbers.** They come from the user's canvas, through
# the host's own annotation registry, and reach the payload without any LLM
# transcription step. That is the whole point: an LLM copying coordinates is reliably
# wrong, and being wrong here costs a billed generation.

#: Stored/serialised precision for a normalised coordinate. Six decimals is finer than
#: one pixel on a 100,000px image, i.e. permanently below the resolution of any real
#: input, while keeping the value short enough to read in a payload dump.
COORD_DECIMALS = 6


class RegionSpec(BaseModel):
    """One region a user marked on one input image.

    Flat, with an explicit ``image_index``, rather than a per-image nested list. The
    nested shape (outer list positionally aligned with the image slot, empty ``[]``
    padding for un-annotated images) is a textbook LLM trap: given three images with a
    box on only the first, a model reliably emits a one-element list — and the
    consequence is not an error but *the box landing on the wrong image*. Padding is
    the adapter's job, not the caller's.
    """

    image_index: int = Field(
        description="0-based index into this call's image slot (`reference_images` for "
        "generate_image, `images` for understand_vision) identifying which image this "
        "region was drawn on.",
    )
    box: list[float] = Field(
        description="The region as `[x1, y1, x2, y2]`, **normalised to [0, 1]** of the "
        "image's own width and height — x first, origin top-left, x1<x2 and y1<y2. "
        "`[0, 0, 1, 1]` is the whole image. Never in pixels, and never a number you "
        "worked out yourself: a box must come from a region the user actually marked.",
    )
    image_size: Optional[list[int]] = Field(
        default=None,
        description="`[width, height]` in pixels of the **original** image this region "
        "was drawn on (not the size of the canvas it was displayed at). Pass it whenever "
        "you have it: models whose region field takes absolute pixels **require** it and "
        "reject the call without it, since a size can "
        "never be guessed — a wrong one silently edits a different rectangle. Models "
        "that carry coordinates in the prompt do not need it, so omitting it narrows "
        "which model can serve the request rather than failing outright.",
    )
    label: Optional[str] = Field(
        default=None,
        description="The region's visible name, exactly as the user sees it (e.g. "
        "'标记1'). Use it in `prompt` as a `[[标记1]]` placeholder to say *where in the "
        "sentence* this region belongs; the adapter substitutes the coordinates in "
        "place. Names are unique per image but may repeat across images — write "
        "`[[<image_ref>#标记1]]` when more than one image is in play.",
    )
    note: Optional[str] = Field(
        default=None,
        description="What the user said about this region. Passed to models that read "
        "regions rather than paint them; generation models never receive it, so it "
        "cannot leak into the picture.",
    )

    @field_validator("image_index")
    @classmethod
    def _validate_image_index(cls, v: int) -> int:
        if v < 0:
            raise LocalValueError(f"image_index={v} must be >= 0 (0-based index into the image slot)", "region_image_index_invalid")
        return v

    @field_validator("box")
    @classmethod
    def _validate_box(cls, v: list[float]) -> list[float]:
        # The numbers are never echoed and no arithmetic is suggested: a host that
        # produces coordinates itself keeps them out of its model's context, and a
        # refusal repeating them ("divide by the width") is an invitation to start
        # computing boxes by hand.
        if len(v) != 4:
            raise LocalValueError(f"box must have exactly 4 values [x1, y1, x2, y2], got {len(v)}", "region_box_invalid")
        if any(not (0.0 <= c <= 1.0) for c in v):
            raise LocalValueError(
                "box is out of range: every coordinate is a fraction in [0, 1] of the "
                "image's width (x) / height (y), never pixels.",
                "region_box_out_of_range",
            )
        x1, y1, x2, y2 = v
        if x1 >= x2 or y1 >= y2:
            raise LocalValueError(
                "box is empty or inverted: it must satisfy x1<x2 and y1<y2 "
                "(x first, origin top-left).",
                "region_box_empty",
            )
        return [round(c, COORD_DECIMALS) for c in v]

    @field_validator("image_size")
    @classmethod
    def _validate_image_size(cls, v: Optional[list[int]]) -> Optional[list[int]]:
        if v is None:
            return v
        if len(v) != 2 or any(c <= 0 for c in v):
            raise LocalValueError(f"image_size must be [width, height] with both > 0, got {v}", "region_image_size_invalid")
        return v


def _validate_regions(
    regions: Optional[list[RegionSpec]],
    images: Optional[list[str]],
    image_refs: Optional[list[str]],
    *,
    image_slot: str,
) -> None:
    """Check a request's regions against the image slot they point into.

    Everything here is structural and model-independent, so it belongs at the schema
    layer: no model can route around it and no adapter can repair it. Per-model limits
    (whether the model reads regions at all, how many boxes it takes per image) are the
    opposite shape and live in ``ModelAdapter.supports()``.
    """
    n_images = len(images or [])
    if regions:
        if n_images == 0:
            raise LocalValueError(
                f"regions were supplied but {image_slot} is empty — a region marks a "
                f"place *on an image*, so the annotated image must be passed in "
                f"{image_slot} as well.",
                "regions_without_image",
            )
        for r in regions:
            if r.image_index >= n_images:
                raise LocalValueError(
                    f"region image_index={r.image_index} is out of range: "
                    f"{image_slot} has {n_images} image(s), so valid indices are "
                    f"0..{n_images - 1}.",
                    "region_image_missing", image=r.image_index + 1, count=n_images,
                )
        # One image has one size. Two different sizes reported for the same index means
        # the caller crossed two images' metadata — which also means at least one set of
        # coordinates is attached to the wrong picture, so fail rather than pick one.
        sizes: dict[int, list[int]] = {}
        for r in regions:
            if r.image_size is None:
                continue
            seen = sizes.setdefault(r.image_index, r.image_size)
            if seen != r.image_size:
                raise LocalValueError(
                    f"regions on image_index={r.image_index} report different "
                    f"image_size values ({seen} vs {r.image_size}); one image has one "
                    f"size, so this means two images' metadata got crossed.",
                    "region_image_size_conflict", image=r.image_index + 1,
                )
    if image_refs is not None and len(image_refs) != n_images:
        raise LocalValueError(
            f"image_refs has {len(image_refs)} entry/entries but {image_slot} has "
            f"{n_images} — image_refs is one handle per image, in the same order, so "
            f"the two must be the same length (or omit image_refs entirely).",
            "refs_length_mismatch", slot=Term(image_slot),
        )


#: Characters a handle may not contain: ``#`` qualifies a region, and brackets would
#: let a handle close or open a placeholder of its own.
_HANDLE_FORBIDDEN = set("#[]")


def _usable_handles(pairs: list[tuple[Optional[list[str]], int]]) -> list[Optional[list[str]]]:
    """The handle lists a real (``validate_only=false``) call actually uses.

    The lenient half of the handle checks: nothing here refuses, but nothing is guessed
    either. A list whose length differs from its slot's is **dropped whole** (``None``):
    the pairing is positional, so once the lengths disagree no handle is known to name
    any particular item — cutting or padding would be a guess, and the likely cause (an
    item removed from the front of the slot) makes it a wrong one, naming the next
    material instead. Within a list of the right length, a handle that could not name
    exactly one item is blanked rather than resolved: one with surrounding space, ``#`` /
    ``[`` / ``]``, a reserved keyword, or one that appears more than once across all lists
    (which of the two did ``[[a]]`` mean?). A ``[[...]]`` that then names nothing is
    written as text by the prompt layer.

    The preflight is where a caller learns its handles are wrong; by the time the call
    is real, either a validated plan is being executed or a person edited it, and in
    both cases a refusal here only throws the request away.
    """
    from cfgpu_mcp.adapters import prompt_markup as markup

    fixed: list[Optional[list[str]]] = []
    for refs, n_items in pairs:
        if refs is None or len(refs) != n_items:
            fixed.append(None)
            continue
        fixed.append([
            h if isinstance(h, str) and h and h == h.strip() and not (_HANDLE_FORBIDDEN & set(h)) and not markup.is_reserved(h) else ""
            for h in refs
        ])
    counts = Counter(h for refs in fixed if refs for h in refs if h)
    return [None if refs is None else [h if counts[h] == 1 else "" for h in refs] for refs in fixed]


_FRAME_SLOTS = ("first_frame", "last_frame")


def frame_placeholder_message(token: str, frame: str) -> str:
    """Why ``[[<frame value>]]`` cannot resolve, and the two ways out."""
    return (
        f"prompt placeholder [[{token}]] names {frame}, and a frame cannot be named "
        f"with [[...]] — it is the video's literal "
        f"{'opening' if frame == 'first_frame' else 'closing'} picture, not a "
        f"reference. Either drop the placeholder and keep {frame}, or move the "
        f"image into reference_images and write in the prompt that [[<handle>]] — "
        f"that image's handle, its entry in image_refs — is the "
        f"{frame.replace('_', ' ')}. Nothing was sent."
    )


def _frames_beside_references(req: Any) -> dict[str, str]:
    """``{frame value: slot}`` when first/last frames ride beside ``reference_*`` media.

    That combination is a per-model parameter rule (``frames_vs_references_reason``),
    judged in ``supports()`` after routing. A handle mistake that only exists *because*
    of it — the frame named as ``[[...]]``, or listed in ``image_refs`` as if it were a
    reference image — disappears once the caller follows that refusal, so the strict
    check defers it (``_deferred_frame_refs``) and the conflict is reported first.
    """
    if not (req.reference_images or req.reference_videos or req.reference_audios):
        return {}
    return {getattr(req, slot): slot for slot in _FRAME_SLOTS if getattr(req, slot)}


def _fold_named_frames(req: Any) -> dict[str, Any]:
    """Move first/last frames the prompt names as ``[[...]]`` into ``reference_images``.

    A frame has no handle list — it is the literal opening/closing picture, not a
    reference the prompt casts — so ``[[<first_frame value>]]`` can never resolve. A
    caller who writes it *beside other reference media* is already using the reference
    route: it names the picture in the prompt ("首帧参考 [[m_1]]") exactly as route ③ of
    ``frames_vs_references_reason`` instructs, and only the slot is wrong (production,
    2026-10-27: MiniMax-H3 with first_frame + two portraits + two voice samples). As sent,
    the request fails on every model — the placeholder at the schema, the frame/reference
    conflict at most models' ``supports()`` — so the move is the one repair with a single
    reading, not a substitution. Applied on the preflight and the real call alike, and
    reported in ``corrected_args`` (via ``_schema_corrections``) so an approval card
    shows what runs.

    Folds only when **every** frame present is named, at least one other ``reference_*``
    item exists, no frame value already names a reference, and ``image_refs`` (if given)
    lines up either with the old ``reference_images`` or with frames + old references.
    Anything else is left alone, and the placeholder check explains it. Frames go first,
    first before last, so "the opening picture" is also the first image.

    A model that takes frames beside references natively (Kling, ``wan2.7-r2v``) loses
    the exact pin this way; it would have refused the unresolvable placeholder anyway.
    """
    from cfgpu_mcp.adapters import prompt_markup as markup

    frames = [(slot, getattr(req, slot)) for slot in _FRAME_SLOTS if getattr(req, slot)]
    if not frames or not req.prompt:
        return {}
    if not (req.reference_images or req.reference_videos or req.reference_audios):
        return {}
    try:
        tokens = {node.token for node in markup.parse(req.prompt) if isinstance(node, markup.Ref)}
    except markup.MarkupError:
        return {}
    values = [value for _, value in frames]
    if any(value not in tokens for value in values) or len(set(values)) != len(values):
        return {}
    if any(_HANDLE_FORBIDDEN & set(v) or v != v.strip() or markup.is_reserved(v) for v in values):
        return {}
    handles = {h for refs in (req.image_refs, req.video_refs, req.audio_refs) if refs for h in refs if h}
    old_images = list(req.reference_images or [])
    image_refs = req.image_refs
    if image_refs is None:
        new_refs = values + [""] * len(old_images)
    elif len(image_refs) == len(old_images) and not set(values) & handles:
        new_refs = values + list(image_refs)
    elif len(image_refs) == len(old_images) + len(values) and all(image_refs.count(v) == 1 for v in values):
        rest = [h for h in image_refs if h not in values]
        if set(values) & {h for refs in (req.video_refs, req.audio_refs) if refs for h in refs if h}:
            return {}
        new_refs = values + rest
    else:
        return {}

    corrections: dict[str, Any] = {slot: None for slot, _ in frames}
    corrections["reference_images"] = values + old_images
    corrections["image_refs"] = new_refs
    for key, value in corrections.items():
        setattr(req, key, value)
    return corrections


def _lenient_video_refs(req: Any) -> None:
    """``validate_only=false``: repair what :func:`_validate_video_refs` would refuse.

    The handle lists go through :func:`_usable_handles`, then every ``[[...]]`` in the
    prompt that names no usable handle — a typo, a name a person made up on an approval
    card, a ``[[handle#label]]`` this tool has no regions for — is written as its own
    text (``prompt_markup.degrade``), as is malformed markup and a shot that overlaps
    the previous one or runs past an explicit ``duration_seconds``. Everything that
    does resolve is left exactly as it was.
    """
    from cfgpu_mcp.adapters import prompt_markup as markup
    from cfgpu_mcp.adapters.dialect import REFS_FIELD, SLOT_KIND

    kinds = list(SLOT_KIND.items())
    fixed = _usable_handles([(getattr(req, REFS_FIELD[kind]), len(getattr(req, slot) or [])) for slot, kind in kinds])
    for (_, kind), refs in zip(kinds, fixed):
        if refs != getattr(req, REFS_FIELD[kind]):
            setattr(req, REFS_FIELD[kind], refs)
    handles = {h for refs in fixed if refs for h in refs if h}
    duration = getattr(req, "duration_seconds", None)
    limit = duration if isinstance(duration, int) and duration > 0 else None

    def keep(node: Any) -> bool:
        if isinstance(node, markup.Ref):
            return node.token in handles
        if isinstance(node, markup.Shot):
            return limit is None or node.end <= limit
        return True

    if req.prompt:
        degraded = markup.degrade(req.prompt, keep)
        if degraded != req.prompt:
            req.prompt = degraded


def _validate_video_refs(req: Any) -> None:
    """Check ``generate_video``'s three handle lists and every ``[[...]]`` in its prompt.

    Model-independent, so it lives at the schema layer where no routing can get around
    it: a handle list must pair with its slot item for item, a handle may name only one
    item across all three lists, and every placeholder must name one of them. A
    placeholder that resolves to nothing would reach the model as literal text — a
    request naming a material the model cannot see, billed anyway — so it is refused
    here, exactly as ``regions.render_prompt`` refuses one on the image tools.

    Whether the selected model can name a given kind at all, and whether it ignores an
    unnamed reference, are per-model facts and are checked in ``supports()``.

    Strict only for ``validate_only=true``. A real call repairs instead of refusing
    (:func:`_lenient_video_refs`): the preflight is where mistakes are reported, and a
    real call is either a validated plan or a person's edit of one.
    """
    if not req.validate_only:
        _lenient_video_refs(req)
        return
    from cfgpu_mcp.adapters import prompt_markup as markup
    from cfgpu_mcp.adapters.dialect import REFS_FIELD, SLOT_KIND

    frame_values = _frames_beside_references(req)
    deferred: list[str] = []
    unresolved: list[str] = []
    owner: dict[str, str] = {}
    for slot, kind in SLOT_KIND.items():
        refs_name = REFS_FIELD[kind]
        refs = getattr(req, refs_name)
        if refs is None:
            continue
        items = getattr(req, slot) or []
        extra = [h for h in refs if h in frame_values]
        if (
            slot == "reference_images"
            and extra
            and len(refs) == len(items) + len(extra)
            and len(set(extra)) == len(extra)
        ):
            # The frames were listed as if they were reference images: a consequence of
            # the frames/references conflict, reported after it (see above).
            deferred.extend(extra)
            refs = [h for h in refs if h not in frame_values]
        if len(refs) != len(items):
            raise LocalValueError(
                f"{refs_name} has {len(refs)} entry/entries but {slot} has {len(items)} — "
                f"{refs_name} is one handle per item, in the same order, so the two must be "
                f"the same length (use an empty string for an item you will not refer to, "
                f"or omit {refs_name} entirely).",
                "refs_length_mismatch", slot=Term(slot),
            )
        for i, handle in enumerate(refs):
            if not handle:
                continue
            if handle != handle.strip() or _HANDLE_FORBIDDEN & set(handle):
                raise LocalValueError(
                    f"{refs_name}[{i}] = {handle!r} is not a usable handle: no surrounding "
                    f"whitespace and none of '#', '[' or ']'.",
                    "ref_handle_invalid",
                )
            if markup.is_reserved(handle):
                raise LocalValueError(
                    f"{refs_name}[{i}] = {handle!r} is not a usable handle: "
                    f"{', '.join(sorted(markup.KEYWORDS))} are reserved prompt keywords "
                    f"([[shot ...]], [[say ...]], ...), so a handle may not be one of them or start "
                    f"with one followed by a space, colon or '='.",
                    "ref_handle_invalid",
                )
            if handle in owner:
                raise LocalValueError(
                    f"handle {handle!r} names both {owner[handle]} and {slot}[{i}]; a "
                    f"`[[{handle}]]` in prompt could then mean either, so each handle must "
                    f"name exactly one item.",
                    "ref_handle_duplicate",
                )
            owner[handle] = f"{slot}[{i}]"

    try:
        nodes = markup.parse(req.prompt or "")
    except markup.MarkupError as exc:
        raise LocalValueError(f"prompt markup is malformed: {exc} Nothing was sent.", "prompt_markup_malformed") from None
    # An explicit duration is the same on every model, so a shot past it is a
    # model-independent mistake; with the duration unset each model resolves its own and
    # supports() judges it per model.
    duration = getattr(req, "duration_seconds", None)
    if isinstance(duration, int) and duration > 0:
        for shot in markup.shots(nodes):
            if shot.end > duration:
                raise LocalValueError(
                    f"[[shot {markup.format_seconds(shot.start)}-{markup.format_seconds(shot.end)}]] "
                    f"ends after the video does (duration_seconds={duration}); keep every shot "
                    f"within the duration, or raise duration_seconds to fit them. Nothing was sent.",
                    "shot_past_duration", start=markup.format_seconds(shot.start), end=markup.format_seconds(shot.end), duration=duration,
                )
    for node in nodes:
        if not isinstance(node, markup.Ref):
            continue
        token = node.token
        if "#" in token:
            raise LocalValueError(
                f"prompt placeholder [[{token}]] names a region, but generate_video takes "
                f"no regions; refer to the whole material with [[<handle>]] and describe "
                f"the part you mean in words.",
                "placeholder_names_region",
            )
        if token in owner:
            continue
        if token in frame_values:
            if token not in deferred:
                deferred.append(token)
            continue
        frame = next((slot for slot in _FRAME_SLOTS if getattr(req, slot, None) == token), None)
        if frame:
            raise LocalValueError(frame_placeholder_message(token, frame), "placeholder_names_frame", slot=Term(frame))
        if token not in unresolved:
            unresolved.append(token)
    if unresolved:
        # Every unresolved placeholder at once, as ``regions.render_prompt`` does: one
        # per round trip makes the caller pay a turn for each.
        listed = ", ".join(f"[[{t}]]" for t in unresolved)
        subject = (
            f"prompt placeholder {listed} names no handle"
            if len(unresolved) == 1
            else f"prompt placeholders {listed} name no handle"
        )
        available = ", ".join(f"[[{h}]]" for h in owner)
        hint = (
            f"available here: {available}."
            if available
            else "this call has no image_refs / video_refs / audio_refs, so nothing can "
            "resolve; give each reference a handle in the list that pairs with its slot "
            "(same order, same length) and write [[<handle>]]."
        )
        raise LocalValueError(
            f"{subject} in image_refs / video_refs / audio_refs — {hint} A material a "
            f"placeholder names must also be passed in the reference_images / "
            f"reference_videos / reference_audios list for its kind: naming it in the "
            f"prompt alone does not pass it. An unresolved [[...]] would reach the model "
            f"as literal text, so nothing was sent.",
            "placeholder_unresolved", count=len(unresolved),
        )
    if deferred:
        req._deferred_frame_refs = deferred


def media_refs_field(slot: str, kind: str = "image") -> Any:
    """Declare the per-item caller-handle list for one media slot.

    One description for every slot and every tool, so how a handle is written cannot
    differ between them. It deliberately names no model's own way of writing a
    reference: the server renders `[[<handle>]]` into that form, and a form the caller
    can read is a form the caller will copy into the next model's prompt (I-DL5).
    """
    return Field(
        default=None,
        description=f"Optional: your own handle for each {kind} in `{slot}`, in the same "
        f"order and the same length. Its only job is to let `prompt` refer to that {kind} "
        f"by name — write `[[<handle>]]` and the server renders it in whatever form the "
        f"selected model reads. Use it instead of numbering {kind}s yourself ('the second "
        f"{kind}'): positions shift whenever a list is rebuilt or another model is chosen, "
        f"and a sentence that hard-codes one then points at the wrong material without "
        f"any error. Use an empty string for an item you will not refer to. A `[[...]]` "
        f"that matches no handle is an error on a `validate_only` run; on a real call it "
        f"is sent as plain text with the brackets removed, so the {kind} it meant is not "
        f"referenced at all — only ever write handles that exist. A handle names only an "
        f"item passed in `{slot}` in this call: writing `[[<handle>]]` in `prompt` does not "
        f"pass the {kind}. Passed through untouched "
        f"— never fetched, never sent upstream.",
    )


def image_refs_field(image_slot: str) -> Any:
    """``media_refs_field`` for an image slot, which is also the qualified half of a
    ``[[<handle>#<label>]]`` region placeholder."""
    field = media_refs_field(image_slot, "image")
    field.description += (
        " On image tools a handle is also the qualified half of a `[[<handle>#<label>]]` "
        "region placeholder."
    )
    return field


# ── Caption / label (artifact description and name) ─────────────────────────
#
# Like ``request_id``, ``caption`` and ``label`` are caller-supplied handles this server
# stores and echoes but never interprets — neither is part of any upstream request. They
# exist for hosts that keep their own asset ledger (DeerFlow/cf-dream registers every
# generated artifact as a *material* the user later refers to by a short id): without
# them the ledger entry is nameless and the host has to spend a second tool round trip
# naming it after the fact. Riding the generate call closes that gap, and riding the
# stored payload means the async ``generate → task_wait`` hop carries them for free — the
# host needs no state of its own to survive the two-phase case.
#
# **They are two fields because they answer to two different readers.** ``caption``
# describes the artifact *to a model* — it lands in a ledger the agent re-reads every
# turn to work out which material is which, so it wants to disambiguate ("角色阿雅 第一版,
# 侧脸"). ``label`` names the artifact *to a person* — the host shows it as the file name
# in the user's asset panel, so it wants to be short, stable, and free of anything a
# filesystem would reject. One field cannot be both: a caption long enough to
# disambiguate makes a terrible file name, and a file name short enough to display
# disambiguates nothing. They are also owned differently downstream — a host may let its
# agent rewrite the caption at will while the label stays the artifact's birth name — so
# merging them would mean an unrelated model call could rename a user's file.
#
# Over-long values are truncated, never rejected: neither has any effect on the generated
# media, so failing the call — and costing the caller a whole turn — over the length of a
# cosmetic string would be a bad trade.

CAPTION_MAX_CHARS = 200

# Shorter than a caption on purpose: this is a file name. Past ~100 characters it is
# unusable in any panel or filesystem the host might put it in, and the caller keeps the
# long-form description in ``caption`` anyway. Truncation here is plain — the host owns
# whatever sanitizing (illegal characters, extension preservation) its own storage needs,
# because only it knows those rules.
LABEL_MAX_CHARS = 100


def _truncate_caption(v: str | None) -> str | None:
    return v[:CAPTION_MAX_CHARS] if v else v


def _truncate_label(v: str | None) -> str | None:
    return v[:LABEL_MAX_CHARS] if v else v


CaptionStr = Annotated[Optional[str], AfterValidator(_truncate_caption)]
LabelStr = Annotated[Optional[str], AfterValidator(_truncate_label)]


def caption_field() -> Any:
    """Declare the artifact-description slot (kept in one place so the three copies can't drift)."""
    return Field(
        default=None,
        description="Optional short human-readable description of the artifact this call "
        "produces, e.g. '角色阿雅 第一版' or 'cover image v1'. Echoed back verbatim "
        "alongside the result — including on the eventual artifact returned by a later "
        "task_status/task_wait call — so a caller that keeps its own asset ledger can "
        "file this artifact under a description that tells it apart from its siblings, "
        "without a second call to name it afterwards. It is a label, not a second prompt: "
        "name the subject and the version, and do not restate the generation prompt. "
        "Distinct from `label`: this one may be longer and exists to disambiguate; "
        "`label` is the short display/file name. Never sent to the model "
        f"API and has no effect on the generated media. Truncated at {CAPTION_MAX_CHARS} "
        "characters; omitted from the response when not supplied.",
    )


def label_field() -> Any:
    """Declare the artifact-name slot (kept in one place so the three copies can't drift)."""
    return Field(
        default=None,
        description="Optional short display name for the artifact this call produces — "
        "the name a person sees, e.g. '阿雅侧脸.png' or 'cover_v1.png'. Supply one "
        "whenever you keep your own asset ledger: hosts use it as the artifact's file "
        "name, and without it the artifact shows up under an opaque generated key. "
        "Echoed back verbatim alongside the result, including on the eventual artifact "
        "returned by a later task_status/task_wait call. Keep it short and name-like — a "
        "few words, no sentence, no prompt text; put the longer disambiguating "
        "description in `caption` instead. Never sent to the model API and has no effect "
        f"on the generated media. Truncated at {LABEL_MAX_CHARS} characters; omitted from "
        "the response when not supplied.",
    )


# ── Enum spelling ───────────────────────────────────────────────────────────
#
# Every closed vocabulary below is a case-sensitive Literal, and callers reach them by
# copying from somewhere with its own conventions: image tiers are upper-case (``2K``)
# and video tiers lower-case (``480p``), while a model card may spell a tier either way
# (MiniMax H3's says ``480P``); a Chinese prompt writes ratios with a full-width colon
# (``16：9``). Such a value carries no ambiguity, only the wrong spelling, so rejecting it
# costs a round trip (or, behind a host's preflight, a failed approval card) to learn
# nothing. ``Folded`` maps it to the canonical member before validation; anything that
# matches no member still fails exactly as before, and the published enum is unchanged.
# Only for vocabularies where folding cannot merge two members — voice ids are
# deliberately not folded (some legitimately differ only by case or a trailing space).

def fold_choice(value: Any, choices: "tuple[str, ...] | frozenset[str]") -> Any:
    """``value`` spelled as its matching member of ``choices``, else ``value`` unchanged.

    Public for the service layer, whose Mode B / CLI callers bypass these schemas.
    """
    if not isinstance(value, str):
        return value
    folded = value.strip().casefold()
    for choice in choices:
        if choice.casefold() == folded:
            return choice
    return value


#: Separators written for "width:height" that mean nothing else in this position.
_RATIO_SEPARATORS = str.maketrans({"：": ":", "/": ":", "x": ":", "X": ":", "×": ":", "*": ":"})


def _fold_ratio(value: Any, choices: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        compact = "".join(value.split()).translate(_RATIO_SEPARATORS)
        if compact.count(":") == 1:
            value = compact
    return fold_choice(value, choices)


def Folded(*choices: str, ratio: bool = False) -> Any:
    """``Literal[choices]`` that first folds case, surrounding space (and, for ``ratio``,
    the separator) onto the canonical member."""
    fold = _fold_ratio if ratio else fold_choice
    return Annotated[Literal[choices], BeforeValidator(lambda v: fold(v, choices))]


_IMAGE_RESOLUTIONS = ("1K", "1.5K", "2K", "3K", "4K")
_VIDEO_RESOLUTIONS = ("480p", "720p", "768p", "1080p", "2k", "4k")
QualityTier = Folded("fast", "balanced", "best")
# Image-only tiers past "best". They name upstream quality levels only some models
# have (CF Image 2.5: quality=xhigh/max/auto), so a model must declare them in
# adapter.yaml ``quality_tiers`` — every other model refuses them rather than
# silently downgrading, the same policy as an unsupported resolution tier.
IMAGE_EXTRA_QUALITY_TIERS = ("xhigh", "max", "auto")
ImageQualityTier = Folded("fast", "balanced", "best", *IMAGE_EXTRA_QUALITY_TIERS)
AnalysisDepth = Folded("fast", "balanced", "thorough")
VoiceGender = Folded("male", "female", "neutral")
VoiceAge = Folded("child", "young", "middle_aged", "senior")


# ── Validate-only (preflight) ───────────────────────────────────────────────
#
# A caller that gates generation behind human approval has an ordering problem this
# server is the only party able to solve. Approval must come *before* the billed call,
# but the parameters are only checked *inside* it — so an approval card is shown for a
# request that per-model validation will reject seconds later. The user approves, it
# fails, and the next card is read with less trust. Retrying costs an LLM round trip;
# a wasted approval costs human attention, which is the scarcer resource.
#
# ``validate_only`` runs the request through the identical resolution path — the same
# Pydantic validators, the same router (so ``model="auto"`` resolves to a concrete
# model), the same ``ModelAdapter.supports()``, the same ``build_payload()`` — and
# returns just before the upstream POST. Nothing is created, nothing is billed, no task
# row is written.
#
# **Failures are the point, so they must be indistinguishable from the real ones.** The
# preflight raises the same ``CFGPUError`` the billed path would, with the same
# ``error_type`` / ``card_hint`` / adapter-specific translation, so a caller cannot end
# up in the state this exists to prevent: a preflight that passes what the real call
# rejects, or the reverse.
#
# Named ``validate_only`` and not ``dry_run`` deliberately: ``CFGPU_DRY_RUN`` already
# exists as a debug env var meaning "log the request **and still send it**". Reusing the
# word for the opposite behaviour would make a billing question ("did this send?")
# answerable only by reading which spelling was used.

# **The description below is read by a model, not by the integrator.** That distinction
# was learned the hard way: it used to end with "intended for hosts that confirm with a
# human before spending: validate first, show the approval, then call again without this
# flag" — orchestration advice addressed to the host. The party that actually reads it is
# the model choosing arguments, and a model that believes it is running the approval loop
# follows that advice: it sends ``validate_only=true`` "to check first", announces the
# preflight to the user, and then gets a real result back, because a host that preflights
# owns this flag and overrides whatever the model wrote (deer-flow ``PreflightMiddleware``,
# D2). The generation is real and billed; the user has just been told it was a dry run.
#
# So the description states **ownership**, and the orchestration recipe lives in
# ``CLIENT_GUIDE.md`` where its reader is the integrator. The wording stays conditional
# because this server has no way to know whether its caller preflights: a host that does
# not is still free to use the flag, and for it the description is equally true.

def validate_only_field() -> Any:
    """Declare the preflight switch (kept in one place so the four copies can't drift)."""
    return Field(
        default=False,
        description="When true, resolve the model, validate parameters, and build the "
        "upstream payload without sending it. No task is created, nothing is generated, "
        "and nothing is billed. Returns "
        "`{validated: true, model_used, task_type, cost_tier, speed_tier, "
        "payload}` where `model_used` is the concrete model (so `model=\"auto\"` reports "
        "what routing picked) and `payload` is the exact request the real call would "
        "send. This does not preview the output or guarantee upstream success.",
    )


# ── Input Models (single source of truth for all tool schemas) ─────────────

class GenerateImageInput(BaseModel):
    """Generate image from text prompt using CFGPU models."""

    prompt: str = Field(
        description="Text description of the image to generate. Required by the tool; "
        "pass an empty string for documented image-analysis modes such as Seedream 5.0 "
        "layer decomposition, which works from one input image. Text that must appear "
        "in the picture verbatim (a headline, a sign, a label) is written "
        "`[[text: words]]`; the server renders it in the form the selected model reads.",
    )
    model: str | list[str] = Field(
        default="auto",
        description="A single currently available model_id from list_model_profiles, "
        "a list of model_ids to restrict automatic selection to those candidates "
        "or 'auto' to choose from all available models",
    )
    aspect_ratio: Folded("1:1", "3:2", "2:3", "4:3", "3:4", "16:9", "9:16", "21:9", "9:21", "3:1", "1:3", "2:1", "1:2", ratio=True) = Field(
        default="1:1",
        description="Output aspect ratio. If `prompt` explicitly specifies the output aspect ratio, pass the same value here.",
    )
    resolution: Folded(*_IMAGE_RESOLUTIONS) = Field(
        default="2K",
        description="Output resolution tier. Each model supports a subset of these "
        "tiers; an unsupported explicit value is rejected. When model='auto', a chosen "
        "tier limits selection to compatible models. "
        "If `prompt` explicitly specifies the output resolution, pass the same value here.",
    )
    reference_images: Optional[list[str]] = media_field(
        slot="Reference images that guide the generation. Also the images that `regions` "
        "marks up, when the edit is positional.",
        role="image",
        arity="many",
        accepts=["https_url"],
        refs="image_refs",
    )
    regions: Optional[list[RegionSpec]] = media_field(
        slot="Regions of `reference_images` to edit, as boxes the user marked. Supply "
        "this only for a positional edit ('replace what is inside this box'); a "
        "whole-image edit ('make it watercolour') needs no regions. Accepted only by "
        "models whose profile lists `region_edit`; passing regions to a model without it "
        "is a hard error, never a "
        "silent whole-image edit. Write every region you pass here into `prompt` as a "
        "`[[label]]` placeholder, in the clause it belongs to — that is where the region "
        "is rendered into the sentence (as coordinates, or as a phrase like '图2中框选的"
        "区域' on models with a structured region field). Naming a mark in prose instead "
        "('erase what is in 标记3') hands the model a label it cannot resolve: the name "
        "reaches it as literal text it may paint into the picture, while the region "
        "itself arrives with no clause to anchor it. Substitution covers exactly the "
        "marks passed here, so `[[...]]` is a rendering site and not a way to mention: an "
        "area you are NOT editing takes no placeholder — and usually no mention at all, "
        "since a region edit already changes only what is marked and listing the "
        "untouched marks invites edits to them.",
        role="region",
        arity="many",
        accepts=["region_spec"],
    )
    image_refs: Optional[list[str]] = image_refs_field("reference_images")
    n: int = Field(
        default=1,
        description="How many images to generate. 1–15 globally; individual models can "
        "have a lower limit. Some image models treat 1–10 as an output ceiling; "
        "Seedream and Wan image-set models also treat it as a ceiling for a related group, so "
        "they may return fewer images. Models that return one image ignore n; "
        "list_model_profiles shows multi_image_group for the group models. On Seedream group models the input "
        "reference images plus generated images must total at most 15.",
    )

    @field_validator("n")
    @classmethod
    def _validate_n(cls, v: int) -> int:
        if not (1 <= v <= 15):
            raise LocalValueError(
                f"n={v} is out of range. Image group size must be between 1 and 15.",
                "n_out_of_range", value=v,
            )
        return v
    quality_tier: ImageQualityTier = Field(
        default="balanced",
        description="Output quality. fast / balanced / best work on every model (and steer "
        "model='auto'). xhigh / max (above best) and auto (the model decides) exist only "
        "on models whose list_model_profiles row includes them in quality_tiers "
        "(currently CF Image 2.5 Sunburst / Flare); other models reject them.",
    )
    watermark: bool = Field(
        default=False,
        description="Add an 'AI generated' watermark. Defaults to false and is sent "
        "explicitly when supported by the selected model; otherwise it is ignored.",
    )
    wait: bool = Field(
        default=True,
        description="Leave unset. The call waits for the task and returns the finished "
        "artifact; submitting without waiting does not make anything faster, it only "
        "costs you the result. (A few models are fixed-async and return a receipt "
        "regardless — collect those with task_status(request_id).)",
    )
    timeout: Optional[int] = Field(default=None, description="Max wait seconds, None=auto estimate")
    return_metadata: bool = Field(default=True, description="Include seed, model_used, usage in response")
    model_specific: Optional[dict] = Field(
        default=None,
        description="Model-specific parameters passed directly to API, e.g. {'tools': [{'type': 'web_search'}]}. "
        "Merged last, so it overrides typed fields like watermark. For Seedream 5.0 "
        "Pro/Flash and Seedream 5.5, this is a strict schema: ordinary image generation "
        "may set size to a documented WIDTHxHEIGHT value (for example '2048x1024'), while "
        "layer_decomposition=true accepts only size='auto', '1K', '1.5K', or '2K'.",
    )
    request_id: Optional[str] = Field(
        default=None,
        description="Optional caller-supplied correlation id, echoed back verbatim on "
        "the immediate response and on the eventual artifact/error returned by a later "
        "task_status/task_wait call. Use it to link an async result (whose tool_call id "
        "differs from this request's) back to this request. Unlike task_id it is known "
        "at call time and also works for synchronous models (which have no task_id). "
        "It also **becomes** this task's id: if this call never returns (timeout, "
        "connection drop, server restart), pass this same value to task_status to find "
        "out what happened to it — and never resubmit before doing so, because the "
        "generation may already have run and been charged for. Resending this call with "
        "the same request_id is safe: it returns the existing task instead of "
        "generating again. Omitted from the response when not supplied.",
    )
    caption: CaptionStr = caption_field()
    label: LabelStr = label_field()
    validate_only: bool = validate_only_field()

    @model_validator(mode="after")
    def _validate_regions_against_images(self) -> "GenerateImageInput":
        if not self.validate_only:  # a real call repairs its handles (see _usable_handles)
            (self.image_refs,) = _usable_handles([(self.image_refs, len(self.reference_images or []))])
        _validate_regions(
            self.regions, self.reference_images, self.image_refs,
            image_slot="reference_images",
        )
        return self


class GenerateVideoInput(BaseModel):
    """Generate video from text prompt, image, or multimodal references using CFGPU models."""

    prompt: str = Field(
        default="",
        description="Text description of the video. Required for text-to-video; optional "
        "for model-supported image, reference, or audio-driven workflows. Write it in "
        "plain language plus this one notation, which the server renders into whatever "
        "form the selected model reads: `[[<handle>]]` names a reference material (see "
        "image_refs / video_refs / audio_refs); `[[shot 0-3]]` starts a shot covering "
        "seconds 0–3 (decimals allowed; shots in time order, within the duration); "
        "`[[say S1: words]]` is a spoken line kept verbatim (speaker optional: "
        "`[[say: words]]`); `[[text: words]]` is text that must appear in the picture; "
        "`[[sound: …]]` / `[[music: …]]` describe ambient sound / background music. "
        "Do not write shot headers, timecodes, dialogue tags or material numbers in any "
        "model's own format — they differ per model and are generated for you.",
    )
    model: str | list[str] = Field(
        default="auto",
        description="A single currently available model_id from list_model_profiles, "
        "a list of model_ids to restrict automatic selection to those candidates "
        "or 'auto' to choose from all available models",
    )
    # All five slots accept `asset://<ASSET_ID>`: the Seedance / WAN request schema takes a
    # 素材 ID on `image_url.url`, `video_url.url` and `audio_url.url` alike (see
    # models/wan-2-0/card.md — only the image row spells the `asset://` scheme out, the
    # other two say 素材 ID). Media inputs are the whole reason the asset library exists,
    # so this is the tool where the handle is at home.
    first_frame: Optional[str] = media_field(
        slot="The image to use as the video's first frame (image-to-video). Some models "
        "refuse it beside reference_* media; there, keep the frame by putting the image in "
        "reference_images and naming it in the prompt as the first frame. A frame has no "
        "handle: if the prompt names it as [[<this value>]] beside other reference media, "
        "it is moved into reference_images for you and corrected_args says so.",
        role="image",
        arity="one",
        accepts=["https_url", "asset_url"],
    )
    last_frame: Optional[str] = media_field(
        slot="The image to use as the video's last frame; use together with first_frame. "
        "Beside reference_* media the same per-model rule and prompt route as first_frame "
        "apply.",
        role="image",
        arity="one",
        accepts=["https_url", "asset_url"],
    )
    reference_images: Optional[list[str]] = media_field(
        slot="Reference images that guide the generation. Model-specific counts and input "
        "combinations are validated by MCP before execution.",
        role="image",
        arity="many",
        accepts=["https_url", "asset_url"],
        refs="image_refs",
    )
    reference_videos: Optional[list[str]] = media_field(
        slot="Reference videos that guide the generation. Model-specific support and limits "
        "are validated by MCP before execution.",
        role="video",
        arity="many",
        accepts=["https_url", "asset_url"],
        refs="video_refs",
    )
    reference_audios: Optional[list[str]] = media_field(
        slot="Audio supplied to the generation. Models use it differently — as the "
        "soundtrack the picture follows, as a voice sample, or as material the prompt "
        "directs — so check inputs.reference_audios.role in list_model_profiles; only a "
        "'driving' role keeps the track as heard. Model-specific combinations and limits "
        "are validated by MCP before execution.",
        role="audio",
        arity="many",
        accepts=["https_url", "asset_url"],
        refs="audio_refs",
    )
    image_refs: Optional[list[str]] = media_refs_field("reference_images", "image")
    video_refs: Optional[list[str]] = media_refs_field("reference_videos", "video")
    audio_refs: Optional[list[str]] = media_refs_field("reference_audios", "audio")
    duration_seconds: Optional[int] = Field(
        default=None,
        description="Video duration in seconds. None uses the selected model's default "
        "and explicit values must be 2–30 or -1. Each model has its own range. -1 "
        "lets the model choose the length and is accepted only by the Seedance family; "
        "for every other model, write the number of seconds explicitly.",
    )

    @field_validator("duration_seconds")
    @classmethod
    def _validate_duration(cls, v: Optional[int]) -> Optional[int]:
        # 30 is the fleet-wide maximum (Doubao Seedance 2.5); narrower per-model
        # ceilings are enforced by each adapter's supports(), so model="auto" can
        # route around them instead of hard-failing here.
        if v is not None and v != -1 and not (2 <= v <= 30):
            raise LocalValueError(
                f"duration_seconds={v} is out of range. Use 2–30 seconds, or -1 for a "
                f"model-chosen duration where supported by the selected model.",
                "duration_out_of_schema_range", value=v,
            )
        return v
    negative_prompt: Optional[str] = Field(
        default=None,
        max_length=500,
        description="Content to exclude from the output. Supported by selected models; "
        "compatible video models send it in their input envelope.",
    )
    aspect_ratio: Folded(
        "16:9", "9:16", "1:1", "4:3", "3:4", "4:5", "5:4", "21:9", "9:21", "adaptive", ratio=True
    ) = Field(
        default="adaptive",
        description="'adaptive' automatically matches input image ratio. "
        "If `prompt` explicitly specifies the output aspect ratio, pass the same value here.",
    )
    resolution: Optional[Folded(*_VIDEO_RESOLUTIONS)] = Field(
        default=None,
        description="Video resolution. None (the default) uses the selected model's own "
        "default tier, so an omitted resolution never rules a model out of automatic "
        "selection — pass a value only when you actually need that tier. The tiers are a "
        "fleet-wide vocabulary and each model offers a subset. An unsupported explicit "
        "tier is rejected; with model='auto', a chosen tier limits selection to "
        "compatible models. If `prompt` explicitly specifies the output resolution, pass the same value here.",
    )
    with_audio: bool = Field(default=True, description="Generate audio synchronized with video")
    quality_tier: QualityTier = Field(default="balanced")
    watermark: bool = Field(
        default=False,
        description="Add a watermark. Defaults to false and is sent explicitly by models "
        "whose upstream API supports it; models with no watermark request field ignore it.",
    )
    prompt_extend: Optional[bool] = Field(
        default=None,
        description="Use an LLM to rewrite and expand the prompt before generation, on "
        "models that support it. Leave unset for the default: on, except off when the "
        "prompt uses [[...]] notation, since a rewrite would reword the shots, lines and "
        "material references you wrote. Set true or false to decide yourself.",
    )
    wait: bool = Field(
        default=True,
        description="Leave unset. The call waits for the task and returns the finished "
        "artifact; submitting without waiting does not make anything faster, it only "
        "costs you the result. (A few models are fixed-async and return a receipt "
        "regardless — collect those with task_status(request_id).)",
    )
    timeout: Optional[int] = Field(default=None, description="Max wait seconds, None=auto estimate")
    return_metadata: bool = Field(default=True, description="Include seed, model_used, usage in response")
    model_specific: Optional[dict] = Field(
        default=None,
        description="Model-specific parameters, e.g. {'tools': [{'type': 'web_search'}]}. "
        "Merged last, so it overrides typed fields like watermark.",
    )
    request_id: Optional[str] = Field(
        default=None,
        description="Optional caller-supplied correlation id, echoed back verbatim on "
        "the immediate response and on the eventual artifact/error returned by a later "
        "task_status/task_wait call. Use it to link an async result (whose tool_call id "
        "differs from this request's) back to this request. Unlike task_id it is known "
        "at call time and also works for synchronous models (which have no task_id). "
        "It also **becomes** this task's id: if this call never returns (timeout, "
        "connection drop, server restart), pass this same value to task_status to find "
        "out what happened to it — and never resubmit before doing so, because the "
        "generation may already have run and been charged for. Resending this call with "
        "the same request_id is safe: it returns the existing task instead of "
        "generating again. Omitted from the response when not supplied.",
    )
    caption: CaptionStr = caption_field()
    label: LabelStr = label_field()
    validate_only: bool = validate_only_field()

    #: Argument rewrites the schema itself applied (``_fold_named_frames``), in tool
    #: parameter names; ``validate_request`` merges them into ``corrected_args``.
    _schema_corrections: dict[str, Any] = PrivateAttr(default_factory=dict)
    #: Frame values the strict check found named as ``[[...]]`` or listed in
    #: ``image_refs`` beside reference media; ``validate_request`` reports them only
    #: after ``supports()``, so the frames/references conflict is what a caller sees first.
    _deferred_frame_refs: list[str] = PrivateAttr(default_factory=list)

    @model_validator(mode="after")
    def _validate_reference_handles(self) -> "GenerateVideoInput":
        folded = _fold_named_frames(self)
        if folded:
            self._schema_corrections = folded
        _validate_video_refs(self)
        return self


class GenerateAudioInput(BaseModel):
    """Generate speech audio from text (text-to-speech) using CFGPU voice models.

    Speaks only in a catalog voice from `list_voice_profiles`. It takes no audio sample
    and cannot clone a voice from a supplied clip. When the user supplies a clip as the
    voice, do not substitute a catalog voice and present it as theirs. For video, use
    `generate_video` with a model from `required_tasks=["voice_reference_video"]`; for
    audio alone, tell the user voice cloning is not available.
    """

    text: str = Field(description="Text to synthesize into speech")
    model: str | list[str] = Field(
        default="auto",
        description="A single currently available model_id from list_model_profiles, "
        "a list of model_ids to restrict automatic selection to those candidates "
        "or 'auto' to choose from all available voice models",
    )
    voice: Optional[str] = Field(
        default=None,
        description="Voice/speaker id supported by the selected model, copied verbatim from "
        "the `voice` field of list_voice_profiles. None uses that model's default voice. "
        "Must be a catalog voice id: a material id, URL or uploaded clip is not a voice.",
    )
    audio_format: Folded("mp3", "wav", "pcm", "flac", "ogg_opus") = Field(
        default="mp3",
        description="Output audio container/format. Leave it at mp3 unless the user "
        "explicitly asked for another format; support for the others varies by model.",
    )
    sample_rate: Optional[int] = Field(
        default=None,
        description="Output sample rate in Hz (e.g. 24000, 32000). None uses the model's default.",
    )
    bitrate: Optional[int] = Field(
        default=None,
        description="Output bitrate in bps, when supported by the selected model. None uses its default.",
    )
    speed: float = Field(default=1.0, description="Speech speed multiplier, when supported by the selected model")
    volume: float = Field(default=1.0, description="Speech volume multiplier, when supported by the selected model")
    pitch: int = Field(default=0, description="Speech pitch offset, when supported by the selected model")
    emotion: Optional[
        Folded(
            "happy",
            "sad",
            "angry",
            "fearful",
            "disgusted",
            "surprised",
            "calm",
            "fluent",
            "whisper",
        )
    ] = Field(
        default=None,
        description="Emotion control, when supported by the selected model: happy, sad, "
        "angry, fearful, disgusted, surprised, calm, fluent, or whisper. None lets the "
        "model infer emotion from text.",
    )
    quality_tier: QualityTier = Field(default="balanced")
    wait: bool = Field(
        default=True,
        description="Leave unset. The call waits for the task and returns the finished "
        "artifact; submitting without waiting does not make anything faster, it only "
        "costs you the result. (A few models are fixed-async and return a receipt "
        "regardless — collect those with task_status(request_id).)",
    )
    timeout: Optional[int] = Field(default=None, description="Max wait seconds, None=auto estimate")
    return_metadata: bool = Field(default=True, description="Include model_used, usage in response")
    model_specific: Optional[dict] = Field(
        default=None,
        description="Model-specific parameters passed directly to API. Merged last, so it "
        "overrides typed fields.",
    )
    request_id: Optional[str] = Field(
        default=None,
        description="Optional caller-supplied correlation id, echoed back verbatim on "
        "the immediate response and on the eventual artifact/error returned by a later "
        "task_status/task_wait call. Use it to link an async result (whose tool_call id "
        "differs from this request's) back to this request. Unlike task_id it is known "
        "at call time and also works for synchronous models (which have no task_id). "
        "It also **becomes** this task's id: if this call never returns (timeout, "
        "connection drop, server restart), pass this same value to task_status to find "
        "out what happened to it — and never resubmit before doing so, because the "
        "generation may already have run and been charged for. Resending this call with "
        "the same request_id is safe: it returns the existing task instead of "
        "generating again. Omitted from the response when not supplied.",
    )
    caption: CaptionStr = caption_field()
    label: LabelStr = label_field()
    validate_only: bool = validate_only_field()


class UnderstandVisionInput(BaseModel):
    """Understand and reason over images and video using CFGPU vision-language models.

    Covers image understanding, image reasoning, and video understanding: the model
    is given a natural-language instruction (``prompt``) plus optional image and/or
    video URLs, and returns a text answer (not a media file). Synchronous — the
    result is returned directly, there is no task_id to poll.
    """

    prompt: str = Field(
        description="Instruction or question about the supplied media, e.g. "
        "'描述这张图片' or '列出视频中关键事件的时间线'. Required even when media is "
        "attached; for pure text chat, supply just the prompt with no images/video.",
    )
    model: str | list[str] = Field(
        default="auto",
        description="A single currently available model_id from list_model_profiles, "
        "a list of model_ids to restrict automatic selection to those candidates, "
        "or 'auto' to choose from all vision-understanding models. Prefer 'auto' "
        "unless a specific model is required — an unknown id falls back to auto.",
    )
    analysis_depth: AnalysisDepth = Field(
        default="balanced",
        description="Routing preference when model='auto'. 'fast' favors lower latency, "
        "'balanced' is the default for ordinary visual analysis, and 'thorough' favors "
        "the configured detailed-analysis default. Explicit model selection takes precedence; "
        "media and capability requirements are always enforced.",
    )
    images: Optional[list[str]] = media_field(
        slot="Images to analyze (image understanding / reasoning). Multiple images are "
        "compared/reasoned over jointly. Images ONLY — a video must NOT go here; route it "
        "through the `video` parameter, since a video placed in `images` is misclassified "
        "as a still frame.",
        role="image",
        arity="many",
        accepts=["https_url"],
        refs="image_refs",
    )
    video: Optional[str] = media_field(
        slot="A single video to understand (long video supported). Use this for ANY video "
        "input — never put a video into `images`. Can be combined with images and text in "
        "one request.",
        role="video",
        arity="one",
        accepts=["https_url"],
    )
    regions: Optional[list[RegionSpec]] = media_field(
        slot="Regions of `images` the user marked, so you can ask about a specific place "
        "rather than the whole picture ('what material is [[标记3]]?'). Accepted only by "
        "models whose tasks include `region_understanding` — passing regions to a model "
        "without it is a hard error, never a silently whole-image answer. Reading a "
        "region and then describing it in words is also how you edit with a model that "
        "cannot take regions itself. Write every region you pass here into `prompt` as a "
        "`[[label]]` placeholder, in the clause that asks about it — that is where its "
        "coordinates are substituted in; a region no placeholder names is appended at the "
        "end instead, leaving the model to pair it with your sentences itself. "
        "Substitution covers exactly the marks passed here, so `[[...]]` is a rendering "
        "site and not a way to mention: to ask about a region, pass it.",
        role="region",
        arity="many",
        accepts=["region_spec"],
    )
    image_refs: Optional[list[str]] = image_refs_field("images")
    system_prompt: Optional[str] = Field(
        default=None,
        description="System message steering the model's behaviour. "
        "None uses a generic 'You are a helpful assistant.' default.",
    )
    max_tokens: Optional[int] = Field(
        default=None,
        description="Maximum number of output tokens. None uses the model's default.",
    )
    temperature: Optional[float] = Field(
        default=None,
        description="Sampling temperature. None uses the model's default.",
    )
    return_metadata: bool = Field(
        default=True,
        description="Include token usage in the response. The answer (message.content) "
        "and the model's reasoning (message.reasoning_content, for Thinking models) are "
        "always returned regardless.",
    )
    model_specific: Optional[dict] = Field(
        default=None,
        description="Model-specific parameters passed directly to the chat/completions API "
        "(e.g. {'top_p': 0.8}). Merged last, so it overrides typed fields.",
    )
    validate_only: bool = validate_only_field()

    @model_validator(mode="after")
    def _validate_regions_against_images(self) -> "UnderstandVisionInput":
        if not self.validate_only:  # a real call repairs its handles (see _usable_handles)
            (self.image_refs,) = _usable_handles([(self.image_refs, len(self.images or []))])
        _validate_regions(self.regions, self.images, self.image_refs, image_slot="images")
        return self


#: Shared by both task tools: they take the same handle and must describe it identically.
#:
#: It is spelled ``request_id`` rather than ``task_id`` because that is the value a caller
#: can actually be holding. ``request_id`` is known *before* the call goes out and is the
#: task row's key (``request-id-durability.md`` D1/I2), so it survives the one situation
#: these tools exist for — a ``generate_*`` whose response never arrived. A ``task_id``, by
#: contrast, only exists once the POST answered, which is exactly when a recovering caller
#: has nothing.
_TASK_HANDLE_DESCRIPTION = (
    "The `request_id` you passed to generate_image / generate_video / generate_audio. It "
    "is that task's key, so nothing else is needed to find it. This is the move to make "
    "when a generate_* call did not come back with a result — it timed out, the connection "
    "dropped, the server restarted: the generation may already have run and been charged "
    "for, so query it here instead of resubmitting. If you supplied no request_id, that "
    "call returned a `task_id` instead — pass that same value here."
)


class TaskStatusInput(BaseModel):
    """Query the status of an async generation task."""

    request_id: str = Field(description=_TASK_HANDLE_DESCRIPTION)


class TaskWaitInput(BaseModel):
    """Wait for an async generation task to complete and return the result."""

    request_id: str = Field(description=_TASK_HANDLE_DESCRIPTION)
    timeout: Optional[int] = Field(default=None, description="Max wait seconds, None=auto")


class ListModelsInput(BaseModel):
    """List every model with is_async, for operations and debugging. Each row is the same model profile list_model_profiles returns; choose models with list_model_profiles, which filters by task and adds parameter templates."""

    task_type: Optional[Folded("image", "video", "audio", "understand")] = Field(
        default=None,
        description="Filter by task type, None returns all models",
    )


MediaType = Folded("image", "video", "audio", "understand")
CapabilityMatch = Folded("all", "any")

# Keep this closed enum in sync with capabilities/media_tasks.yaml. The matching
# contract test deliberately fails if a new canonical task is not admitted to
# every agent-facing schema.
CanonicalTaskId = Literal[
    "text_to_video",
    "image_to_video",
    "first_last_frame",
    "reference_to_video",
    "framed_reference_video",
    "video_edit",
    "video_extend",
    "synced_audio_output",
    "audio_driven_video",
    "voice_reference_video",
    "text_to_image",
    "image_to_image",
    "multi_image_fusion",
    "multi_image_group",
    "region_edit",
    "layer_decomposition",
    "transparent_source_edit",
    "transparent_output",
    "text_to_speech",
    "expressive_speech",
    "pronunciation_control",
    "image_understanding",
    "video_understanding",
    "region_understanding",
]


class ListModelProfilesInput(BaseModel):
    """Find models by canonical capabilities and return agent-facing profiles only.

    Video models also list ``inputs``: the material slots they accept, item limits,
    and how they use a supplied audio track (``role``). Image models that accept
    quality_tier values beyond fast / balanced / best list them all in
    ``quality_tiers``; a model without that field takes fast / balanced / best only.
    """

    media_type: Optional[MediaType] = Field(
        default=None,
        description="Filter by media task type, None returns the complete profile catalog",
    )
    required_tasks: Optional[list[CanonicalTaskId]] = Field(
        default=None,
        min_length=1,
        description="Canonical capabilities the model must support, such as ['video_edit']. "
        "When set, matching models may include task_parameters: copy its call_template "
        "into the generation call, then add concrete media URLs and an optional creative "
        "prompt. This is required for feature modes such as layer_decomposition, whose "
        "API switch cannot be inferred from the task name.",
    )
    match: CapabilityMatch = Field(
        default="all",
        description="'all' requires every capability; 'any' returns models supporting at least one",
    )


class ListVoiceProfilesInput(BaseModel):
    """Find voices; copy result.voice to generate_audio.voice, never its display label."""

    model_ids: Optional[list[str]] = Field(
        default=None,
        min_length=1,
        description="Optional public audio model_ids to restrict compatible voices",
    )
    language: Optional[str] = Field(
        default=None,
        description="Language or dialect in any common spelling or code, such as '中文', "
        "'English', '英文', '粤语', or 'ja'. 'English' also covers American and British "
        "English voices. An unrecognised spelling is rejected with the accepted list",
    )
    gender: Optional[VoiceGender] = Field(
        default=None,
        description="Voice gender; 'neutral' is for non-human voices. Voices whose gender "
        "has not been catalogued are left out when this is set",
    )
    age: Optional[VoiceAge] = Field(
        default=None,
        description="Apparent age of the voice: 'child', 'young' (young adult), "
        "'middle_aged', or 'senior'",
    )
    query: Optional[str] = Field(
        default=None,
        description=(
            "Keyword intent matched against the voice name, handle, tags, description, "
            "accent, and language; "
            "separate terms with spaces to require each (for example, '温柔 知性'). "
            "A term that names a gender, such as '男声' or 'female', filters like `gender`. "
            "In each result, only 'voice' is valid for generate_audio.voice; 'label' is display-only"
        ),
    )
    limit: int = Field(default=20, ge=1, le=100, description="Maximum voices per page (1-100)")
    cursor: int = Field(default=0, ge=0, description="Offset returned as next_cursor by the previous page")


class GetModelCardInput(BaseModel):
    """Get detailed model information, parameters, and usage examples."""

    model_name: str = Field(description="A model_id from list_models")


TemplateKind = Folded("case", "style", "template")
TemplateMedia = Folded("image", "video", "audio")


class SearchTemplatesInput(BaseModel):
    """Search the shared library of official prompt templates, worked cases and style directions; returns cards, so call get_template for the full content. Records rewritten from one source share a card, whose related lists the other ids."""

    query: Optional[str] = Field(
        default=None,
        description="Keywords in any language, such as '产品详情页' or 'isometric city'. "
        "Words like 封面 / 模板 / poster only narrow; a record must match a subject word. "
        "If a specific subject finds nothing (a dish name, say), retry with its category "
        "(美食). Omit to browse the curated order",
    )
    kind: Optional[TemplateKind] = Field(
        default=None,
        description="'case' is a complete worked prompt, 'template' is a skeleton with "
        "[placeholders] to fill, 'style' is a visual direction with guidance and pitfalls",
    )
    media: Optional[TemplateMedia] = Field(default=None, description="Output media of the template")
    genres: Optional[list[str]] = Field(
        default=None,
        description="Category filter, any-of. An unknown value is rejected with the valid list",
    )
    scenes: Optional[list[str]] = Field(
        default=None, description="Usage-context filter, any-of, such as 'commerce' or 'education'"
    )
    styles: Optional[list[str]] = Field(
        default=None, description="Visual-style filter, any-of, such as 'realistic' or '3d'"
    )
    model: Optional[str] = Field(
        default=None,
        description="The model you plan to generate with; templates tested on it rank higher, "
        "and every template still works with any model",
    )
    limit: int = Field(default=10, ge=1, le=20, description="Cards per page (1-20)")
    cursor: int = Field(default=0, ge=0, description="Offset returned as next_cursor by the previous page")


class GetTemplateInput(BaseModel):
    """Get one template's full content by id; fill each [placeholder] with the user's specifics and keep the user's own decisions. Keep any [[shot …]] / [[say …]] / [[text: …]] / [[sound: …]] / [[music: …]] markers as they are (fill the [placeholder] inside them); generation renders them for the chosen model."""

    template_id: str = Field(description="The id of a search_templates result")
    version: Optional[int] = Field(
        default=None,
        ge=1,
        description="A specific version to reproduce earlier work; omit for the latest",
    )


# ── NormalizedResult ────────────────────────────────────────────────────────

@dataclass
class NormalizedResult:
    urls: list[str]
    expires_at: datetime | None        # URL 过期时间，通常 24h 后
    task_id: str | None                # 同步模型为 None
    model_used: str | None             # 实际使用的 model_name（对外公开标识）
    seed: int | None                   # 部分模型返回
    usage: dict[str, Any] | None       # 原始 API 返回的 usage 对象（计费结构因 API 而异）
    aspect_ratio: str | None = None    # 回传请求的 aspect_ratio（由 TaskManager 填充）
    # ── Vision-understanding (text-returning) fields ──
    # message: chat-completion assistant message, e.g.
    #   {"role": "assistant", "content": "...", "reasoning_content": "..."}.
    # Its presence is what marks a result as text-returning rather than media.
    response_id: str | None = None     # chat/completions 响应 id（chatcmpl-...）
    message: dict[str, Any] | None = None
    # ── Inline media (no downloadable URL) ──
    # Some providers return generated media inline instead of a URL (e.g. MiniMax
    # speech hands back a hex audio blob). Each descriptor carries base64 `data` +
    # `mime_type` (+ optional `filename`). This rides structuredContent (the split
    # pops it out of the LLM-facing content — see generate_audio's structured_keys),
    # so the raw blob never enters the model context; the consumer materialises it
    # into its own OSS object_key.
    inline_media: list[dict[str, Any]] | None = None
    # ── Per-item failures inside a partially successful response ──
    # A 组图 (group image) request returns one slot per image, and a slot may carry an
    # error instead of a url while the request as a whole returns HTTP 200. Without this
    # the caller gets a short url list and no reason — four asked for, two returned,
    # silence. It rides `content` rather than structuredContent because the remedy
    # belongs to the model: a moderation rejection means rewrite the prompt, an upstream
    # 500 means generation stopped there and a retry is worth making.
    partial_errors: list[dict[str, Any]] | None = None

    def to_dict(self, return_metadata: bool = False) -> dict[str, Any]:
        # Vision-understanding results carry a chat message rather than media urls —
        # emit the chat-completion-shaped envelope {id, model, message[, usage]}.
        if self.message is not None:
            out: dict[str, Any] = {
                "id": self.response_id,
                "model": self.model_used,
                "message": self.message,
            }
            if return_metadata:
                out["usage"] = self.usage
            return out

        base: dict[str, Any] = {
            "urls": self.urls,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
        }
        if self.inline_media:  # actual artifact payload — always surfaced, like urls
            base["inline_media"] = self.inline_media
        if self.partial_errors:  # why the artifact list is shorter than requested
            base["partial_errors"] = self.partial_errors
        if return_metadata:
            base.update({
                "task_id": self.task_id,
                "model_used": self.model_used,
                "aspect_ratio": self.aspect_ratio,
                "seed": self.seed,
                "usage": self.usage,
            })
        return base


# ── Artifact flagging ────────────────────────────────────────────────────────

#: ``status`` is a machine enum and nothing else. Only three of these can appear in a
#: tool result: a *failed* task leaves as an error dict (see ``_raise_if_failed``), so
#: ``"failed"`` is a member callers must never wait for.
TASK_STATUS_VALUES = ("succeeded", "running", "pending", "failed")

#: The human-readable half, which used to occupy ``status`` itself. It has a real job —
#: hosts that rewrite ``urls`` out of the LLM-facing content (DeerFlow's
#: MaterialsMiddleware) leave the model with no in-content evidence that generation
#: finished, and without this it keeps polling a task that is already done. But sharing
#: a key with the enum made ``status`` answer to two types at once: ``status ==
#: "succeeded"`` — the obvious test — was permanently false, while the only tests that
#: worked parsed English prose for control flow. So the sentence moved to ``note`` and
#: ``status`` got its key back.
_ARTIFACT_DONE_NOTE = "Success. URLs already generated; no further task_status/task_wait polling needed."
_ARTIFACT_PARTIAL_NOTE = (
    "Partial success. The URLs listed are already generated (no further "
    "task_status/task_wait polling needed), but some requested images failed — see "
    "partial_errors for which and why. Re-running is the only way to obtain them."
)


def pending_result(
    task_id: str,
    status: str,
    last_error: dict[str, Any] | None = None,
    *,
    created_at: float | None = None,
) -> dict[str, Any]:
    """The non-terminal envelope: a task exists, no artifact yet, no error.

    The single shape for "not done" across ``generate_*(wait=False)``,
    ``generate_*(wait=True)`` that ran out of budget, ``task_status`` and
    ``task_wait`` — so a caller distinguishes states by two booleans and one enum
    (``error`` -> ``artifact`` -> ``status``) rather than by which tool it called.

    ``task_id`` here is the **row** key, and it is the caller's handle only when that
    caller supplied no ``request_id``: ``stamp_echo`` drops it otherwise, since the two
    would be the same string under two names. Build the envelope with it regardless —
    this function does not know whether an echo is coming, and the rule lives in one
    place on purpose (see ``stamp_echo``'s ``row_id``).

    ``last_error`` is present only when we stopped watching for a reason (see
    ``TaskManager.wait``); its absence means polling was healthy and the job is
    simply not finished. It stays in ``content`` rather than ``structuredContent``
    because it is something the model must act on — fix a credential, stop polling,
    tell the user — not host-only bookkeeping like ``usage`` / ``payload``.

    ``elapsed_seconds`` — the task row's age — is the only fact a caller has about *how
    long* this has been going on, and it is here because its absence was being filled in
    by guesswork. A polling caller sees the same ``status: "pending"`` on its 1st and its
    40th call — the two are indistinguishable — so an LLM narrates a duration it cannot
    observe ("大概几分钟"). Nothing in this envelope ever licensed such a figure, and it is
    reliably an underestimate: queue depth and run time differ by an order of magnitude
    across the fleet, and no field here is an ETA. One measured number displaces the
    invented one. Derived from ``created_at`` (epoch
    seconds, written at insert), floored at 0 so clock skew between the writing and the
    reading process cannot surface a negative age, and omitted entirely when the caller
    has no timestamp to offer.
    """
    out: dict[str, Any] = {"task_id": task_id, "status": status}
    if created_at is not None:
        out["elapsed_seconds"] = int(max(0.0, time.time() - created_at))
    if last_error:
        out["last_error"] = last_error
    return out


def annotate_artifact(result: Any) -> Any:
    """Stamp ``"artifact": True`` on a tool result that carries generated media.

    A result is considered to hold an artifact when it contains a non-empty
    ``urls`` list — either at the top level (generate_* results) or nested under
    ``result`` (task_status / task_wait results) — or a non-empty ``inline_media``
    list (media returned inline without a URL, e.g. MiniMax speech). Error dicts and
    pending/no-wait results (which have neither) are left untouched.

    A terminal ``status`` hint is also stamped alongside the flag so the LLM can
    tell, from the content it actually sees, that generation already finished — the
    MaterialsMiddleware rewrites ``urls`` out of the content, and without this the
    model would otherwise keep polling task_status/task_wait on an already-done task.
    """
    if not isinstance(result, dict):
        return result
    if result.get("urls") or result.get("inline_media"):
        result["artifact"] = True
        result["status"] = "succeeded"
        # A bare "Success." over a group where half the images were blocked reads as the
        # summary and would be believed; the model needs the qualifier next to the count.
        # Note this stays a *note*, not a status: a partial group is still terminal, and
        # spelling it as a third status value invited exactly the re-poll it warns against.
        result["note"] = (
            _ARTIFACT_PARTIAL_NOTE if result.get("partial_errors") else _ARTIFACT_DONE_NOTE
        )
    else:
        nested = result.get("result")
        if isinstance(nested, dict) and (nested.get("urls") or nested.get("inline_media")):
            result["artifact"] = True
            result["status"] = "succeeded"
            result["note"] = _ARTIFACT_DONE_NOTE
    return result


def normalize_image_items_urls(result: dict[str, Any]) -> dict[str, Any]:
    """Use legacy layer ``image_items`` as a URL fallback, then hide it.

    Seedream layer decomposition now exposes only the compact, ordered ``urls`` list.
    Older task rows (and a few upstream response variants) may instead carry an empty
    ``urls`` plus detailed ``image_items``. Preserve the artifact in that case by
    extracting its URLs in z-order; regardless of whether the fallback was needed,
    remove the verbose implementation metadata before it reaches an agent.
    """
    items = result.get("image_items")
    if not result.get("urls") and isinstance(items, list):
        indexed_items = [
            (index, item)
            for index, item in enumerate(items)
            if isinstance(item, dict)
        ]
        indexed_items.sort(
            key=lambda pair: (
                pair[1]["z_index"]
                if isinstance(pair[1].get("z_index"), int)
                else pair[0]
            )
        )
        urls = [
            item["url"]
            for _, item in indexed_items
            if isinstance(item.get("url"), str) and item["url"]
        ]
        if urls:
            result["urls"] = urls
    result.pop("image_items", None)
    return result


def lean_result(result: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Build the ``return_metadata=False`` result: the artifact, without the metadata.

    What ``return_metadata`` suppresses is *metadata* (task_id / model_used /
    aspect_ratio / seed / usage) — never the artifact itself. ``urls`` and
    ``inline_media`` are the two shapes an artifact arrives in (see
    ``annotate_artifact``), so both survive here; dropping ``inline_media`` would make
    the lean shape return nothing at all for a model that has no URL to give (MiniMax
    speech hands back a hex blob — see ``MiniMaxSpeechAdapter``). ``payload`` is
    surfaced regardless, matching ``NormalizedResult.to_dict``'s split of artifact vs.
    metadata. Shared by all three generate services so the shape cannot drift per tool.
    """
    result = normalize_image_items_urls(result)
    lean: dict[str, Any] = {
        "urls": result.get("urls", []),
        "expires_at": result.get("expires_at"),
        "payload": payload,
    }
    if result.get("inline_media"):  # absent for URL-returning models — shape unchanged
        lean["inline_media"] = result["inline_media"]
    if result.get("partial_errors"):
        # Not metadata: it is the reason the artifact list is shorter than asked for, so
        # suppressing it here would make the lean shape the one that lies.
        lean["partial_errors"] = result["partial_errors"]
    return lean


# ── Caller-supplied echo fields (service-layer data contract) ───────────────

def stamp_echo(
    result: Any,
    *,
    request_id: str | None = None,
    caption: str | None = None,
    label: str | None = None,
    row_id: str | None = None,
) -> Any:
    """Echo the caller's own handles onto a result dict (in place), if set.

    All three fields are supplied on a ``generate_*`` call, stored, and handed back
    untouched; none is part of any upstream request:

    - ``request_id`` is a correlation handle. It lets the caller join a result back to
      the originating request across the async ``generate → task_wait/task_status`` hop
      (where the tool_call ids differ) and for synchronous models that have no
      ``task_id``.
    - ``caption`` describes the artifact for callers that keep their own asset ledger and
      would otherwise have to name the entry in a second call.
    - ``label`` names it — the short display/file name the same ledger shows to a person.

    Stamped by the **service layer** — not the MCP wrapper — so all three call modes
    (MCP, agent dispatcher, CLI) echo them. Omitted when falsy so callers that supply
    none see unchanged result shapes; ``setdefault`` never clobbers a value already
    present. Non-dict results (e.g. a ``CallToolResult``) pass through untouched.

    They diverge on **failures**: ``CFGPUError`` carries ``request_id`` (joining a
    failure back to its request is exactly what a correlation handle is for) but neither
    ``caption`` nor ``label`` — a failed call produced no artifact, so there is nothing
    to describe or name.

    ``row_id`` is not an echo field — it is the task row's key, and it is here because
    this function is the one place every caller-facing result passes through, which
    makes it the only place the **single-handle rule** can be enforced without four
    copies of it drifting apart:

    - **A ``request_id`` means there is no second handle.** It *is* the row key
      (``request-id-durability.md`` D1), so a sibling ``task_id`` carrying the same
      string is a duplicate that teaches a model to carry the other name around.
    - **Otherwise the handle is ``task_id``, and it is the row id.** Never the
      upstream's — that one is internal (I6). It has to be rewritten rather than merely
      trusted, because the success envelope is the stored ``NormalizedResult``, whose
      ``task_id`` is whatever ``adapter.parse_response`` read out of the provider's
      response. Left alone it hands the caller an id that queries nothing, and (2026-09-10,
      production) does it *halfway through a job* whose earlier hop returned the row key
      under the very same name.

    Only ever rewritten, never introduced: ``return_metadata=False`` deliberately drops
    the handle along with the rest of the metadata, and adding one back here would make
    ``row_id`` a way to defeat that from a different file.
    """
    if isinstance(result, dict):
        normalize_image_items_urls(result)
    if not isinstance(result, dict):
        return result
    if request_id:
        result.setdefault("request_id", request_id)
    if caption:
        result.setdefault("caption", caption)
    if label:
        result.setdefault("label", label)
    if request_id:
        result.pop("task_id", None)
    elif row_id and "task_id" in result:
        result["task_id"] = row_id
    return result


# ── Structured-content split (MCP tool layer only) ──────────────────────────

def reshape_vision_result(result: Any) -> Any:
    """Flatten a vision result's nested ``message`` for the MCP content shape.

    The vision service returns ``message`` as the chat ``{role, content,
    reasoning_content}`` object. For the MCP tool the answer text is hoisted to a
    top-level ``message`` field (next to ``model``) and the chain-of-thought is split
    out as a sibling ``reasoning_content`` so it can be routed to structuredContent.
    Error dicts and non-dict results pass through unchanged.
    """
    if not isinstance(result, dict) or result.get("error"):
        return result
    message = result.get("message")
    if isinstance(message, dict):
        result["message"] = message.get("content")
        result["reasoning_content"] = message.get("reasoning_content")
    return result


def split_structured(result: Any, *, structured_keys: tuple[str, ...]) -> Any:
    """Split a success result into lean LLM-facing content + client-facing structuredContent.

    ``langchain-mcp-adapters`` maps an MCP ``CallToolResult``'s text ``content`` to
    ``ToolMessage.content`` (which enters the LLM context) and its ``structuredContent``
    to ``ToolMessage.artifact`` (a side channel never shown to the LLM). This helper
    pops ``structured_keys`` (data the client renders but the model does not need —
    e.g. ``usage`` / ``payload`` / ``reasoning_content``) out of the content dict and
    into ``structuredContent``, keeping the LLM-facing payload small and avoiding the
    downstream truncation that previously collapsed the whole result into an opaque
    truncated string.

    ``-> dict`` tool annotations produce no ``outputSchema``, so FastMCP and the
    lowlevel server pass a returned ``CallToolResult`` through verbatim (no output
    validation). Non-dict results and error dicts (``error`` truthy) pass through
    unchanged so the model still sees the full failure reason.
    """
    if not isinstance(result, dict) or result.get("error"):
        return result
    structured = {k: result.pop(k) for k in structured_keys if k in result}
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False, indent=2))],
        structuredContent=structured or None,
        isError=False,
    )


# ── Tool Registry ────────────────────────────────────────────────────────────

_REGISTRY: list[tuple[str, type[BaseModel]]] = [
    ("generate_image",  GenerateImageInput),
    ("generate_video",  GenerateVideoInput),
    ("generate_audio",  GenerateAudioInput),
    ("understand_vision", UnderstandVisionInput),
    ("task_status",     TaskStatusInput),
    ("task_wait",       TaskWaitInput),
    ("list_models",     ListModelsInput),
    ("list_model_profiles", ListModelProfilesInput),
    ("list_voice_profiles", ListVoiceProfilesInput),
    ("get_model_card",  GetModelCardInput),
    ("search_templates", SearchTemplatesInput),
    ("get_template",    GetTemplateInput),
]

_TOOL_TASK_TYPE: dict[str, str] = {
    "generate_image": "image",
    "generate_video": "video",
    "generate_audio": "audio",
    "understand_vision": "understand",
}


def get_field_descriptions(tool_name: str) -> dict[str, str]:
    """Return {param_name: description} for a tool, sourced from its Pydantic model.

    Single source of truth for per-parameter docs. Consumers that build schemas from
    bare function signatures (e.g. the FastMCP wrappers, which carry no param docs) can
    inject these instead of duplicating the text.
    """
    for name, model in _REGISTRY:
        if name == tool_name:
            return {
                fname: field.description
                for fname, field in model.model_fields.items()
                if field.description
            }
    return {}


def get_media_slots(tool_name: str) -> dict[str, dict]:
    """Return ``{param_name: x-cfgpu-media spec}`` for a tool's material slots.

    The single source of truth for "which parameters of this tool carry media
    references". Hosts use it to re-describe those parameters in their own reference
    format and to locate exactly the values they must resolve before the call — instead
    of guessing by inspecting every string argument. Tools with no media slots return
    ``{}``. Specs are deep-copied so a consumer cannot mutate the class-level annotation.
    """
    for name, model in _REGISTRY:
        if name == tool_name:
            return {
                fname: copy.deepcopy(field.json_schema_extra[MEDIA_ANNOTATION_KEY])
                for fname, field in model.model_fields.items()
                if isinstance(field.json_schema_extra, dict)
                and MEDIA_ANNOTATION_KEY in field.json_schema_extra
            }
    return {}


_FILE_ROLES = ("image", "video", "audio")


def media_references(tool_name: str, req: BaseModel) -> list[dict]:
    """The materials a call was given, one entry per item, in slot order then item order.

    ``[{slot, index, kind, ref, id?}]`` — built from the validated request through the
    ``x-cfgpu-media`` inventory, so it reads the same way for every model instead of
    being dug out of each model's own ``payload`` shape. ``ref`` is the value exactly as
    it was passed (a host may join it back by string equality, so it is never
    normalised); ``kind`` is the slot's ``x-cfgpu-media`` role; ``id`` is that item's entry in the slot's sibling handle list, present
    only when non-empty. Only file slots are listed — a region is a box on an image,
    already reachable through its ``image_index``. Items are not de-duplicated, so
    ``index`` always lines up with the slot (for ``images``, the ordinal 图N is
    ``index + 1``).
    """
    out: list[dict] = []
    for slot, spec in get_media_slots(tool_name).items():
        if spec.get("role") not in _FILE_ROLES:
            continue
        value = getattr(req, slot, None)
        if not value:
            continue
        items = value if isinstance(value, list) else [value]
        handles = getattr(req, spec["refs"], None) if spec.get("refs") else None
        for i, url in enumerate(items):
            entry = {"slot": slot, "index": i, "kind": spec["role"], "ref": url}
            if handles and i < len(handles) and handles[i]:
                entry["id"] = handles[i]
            out.append(entry)
    return out


def apply_media_annotations(schema: dict, tool_name: str) -> dict:
    """Stamp each material slot's ``x-cfgpu-media`` annotation onto a built schema (in place).

    Needed only where the schema is built from a bare function signature — i.e. the
    FastMCP wrappers (Mode A), same reason ``get_field_descriptions`` has to be injected
    there. Every other exposure (Anthropic / OpenAI / LangGraph) builds from
    ``model_json_schema()``, which already carries ``json_schema_extra``, so those paths
    must not call this. Existing annotations are never overwritten. Returns ``schema``
    for chaining; a tool without media slots is a no-op.
    """
    props = schema.get("properties")
    if not isinstance(props, dict):
        return schema
    for fname, spec in get_media_slots(tool_name).items():
        prop = props.get(fname)
        if isinstance(prop, dict):
            prop.setdefault(MEDIA_ANNOTATION_KEY, spec)
    return schema


def _stamp_model_enum(prop: dict, model_ids: list[str]) -> None:
    """Constrain a ``model`` JSON-schema property to ``model_ids`` (in place).

    The field type is ``str | list[str]`` (default ``"auto"``), so Pydantic / FastMCP
    emit ``anyOf: [{type: string}, {type: array, items: {type: string}}]``. We stamp the
    string branch's ``enum`` with ``["auto", *model_ids]`` and the array branch's
    ``items.enum`` with just ``model_ids`` ("auto" is not a valid list element — the list
    form restricts auto-selection to named candidates). Falls back to a flat ``enum`` if
    the schema is ever a bare string.
    """
    branches = prop.get("anyOf")
    if isinstance(branches, list):
        for branch in branches:
            if branch.get("type") == "string":
                branch["enum"] = ["auto", *model_ids]
            elif branch.get("type") == "array":
                items = branch.get("items")
                if isinstance(items, dict):
                    items["enum"] = list(model_ids)
    elif prop.get("type") == "string":
        prop["enum"] = ["auto", *model_ids]


def apply_model_enum(schema: dict, tool_name: str) -> dict:
    """Pin a tool's ``model`` parameter to the registry's real model ids (in place).

    Shared by every LLM-facing schema exposure — MCP/FastMCP (Mode A) and the Anthropic /
    OpenAI / LangGraph builders (Mode B) — so no client can hallucinate a non-existent
    model_id (e.g. ``qwen-3-vl-plus``). Only the public ``model_name`` is advertised; the
    internal ``adapter_id`` / ``cfgpu_model_id`` are never exposed, though ``registry.get()``
    still resolves any of them, so existing callers keep working. The model list is
    registry-driven, hence the enum can only be stamped at schema-build time, not declared
    statically on the Pydantic model. Best-effort: a registry load failure leaves the schema
    unconstrained (validation + the understand-vision auto-fallback remain the backstops).
    Returns ``schema`` for chaining. Non-model tools (task_status, list_models, ...) are a
    no-op.
    """
    task_type = _TOOL_TASK_TYPE.get(tool_name)
    if task_type is None:
        return schema
    prop = schema.get("properties", {}).get("model")
    if not isinstance(prop, dict):
        return schema
    try:
        from cfgpu_mcp.config import get_registry

        model_ids = sorted({a.model_name for a in get_registry().list_all(task_type=task_type)})
    except Exception:  # pragma: no cover - defensive: never block schema build on config
        return schema
    if model_ids:
        _stamp_model_enum(prop, model_ids)
    return schema


def get_anthropic_tools(
    task_types: list[str] | None = None,
    tools: list[str] | None = None,
) -> list[dict]:
    """Return tool schemas in Anthropic API format.

    Args:
        task_types: ["image"], ["video"], or None for all
        tools: explicit allowlist of tool names, or None for all
    """
    result = []
    for name, model in _REGISTRY:
        if tools is not None and name not in tools:
            continue
        tool_type = _TOOL_TASK_TYPE.get(name)
        if task_types is not None and tool_type and tool_type not in task_types:
            continue
        schema = apply_model_enum(model.model_json_schema(), name)
        result.append({
            "name": name,
            "description": model.__doc__,
            "input_schema": schema,
        })
    return result
