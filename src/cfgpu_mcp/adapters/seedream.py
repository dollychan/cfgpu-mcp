from __future__ import annotations

import re
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from cfgpu_mcp.adapters.base import (
    ModelAdapter,
    _default_expires_at,
    register_python_adapter,
)
from cfgpu_mcp.adapters.regions import is_real_call, render_prompt
from cfgpu_mcp.tool_registry import GenerateImageInput, NormalizedResult

if TYPE_CHECKING:
    from cfgpu_mcp.tool_registry import GenerateVideoInput

# ── size ────────────────────────────────────────────────────────────────────
#
# The API takes `size` two ways and they cannot be mixed: an exact `WxH` pixel pair, or
# a tier name ("2K") whose geometry the model then infers from the prompt. Our unified
# schema always has an explicit `aspect_ratio`, and only pixels honour it, so image
# generation emits pixels. Seedream 5.0 Pro / Flash layer decomposition is the
# documented exception: it rejects explicit `WIDTHxHEIGHT` and accepts only a preset
# or `auto`.
#
# The tables are per-family, not shared. That is not redundancy: Seedream 5.0 Pro and
# the Lite/4.x line publish *different* pixel values for the same tier and ratio (2K
# 16:9 is 2816x1584 on Pro, 2848x1600 on Lite), and Pro's total-pixel ceiling is under a
# quarter of the others'. One shared table means one of the two families silently gets
# the other's geometry.
#
# Each family's real constraint is a total-pixel range, and the tier sets below are
# simply the presets that fall inside it:
#
#   Pro        [921600, 4624220]     → 1K / 1.5K / 2K   (3K and 4K exceed the ceiling)
#   Lite, 4.5  [3686400, 16777216]   → 2K / 3K / 4K     (1K is under the floor)
#   4.0        [921600, 16777216]    → 1K / 2K / 3K / 4K
#   Flash      [921600, 4624220]     → 1K / 1.5K / 2K (same output range as Pro)
#   5.5        [921600, 8294400]     → 1K / 1.5K / 2K (Pro's tier tables; only an
#                                      explicit model_specific.size reaches the
#                                      higher ceiling)

_RATIOS = ("1:1", "4:3", "3:4", "16:9", "9:16", "3:2", "2:3", "21:9")


def _table(tier: str, sizes: tuple[str, ...]) -> dict[tuple[str, str], str]:
    return {(tier, ratio): size for ratio, size in zip(_RATIOS, sizes)}


# Lite / 4.5 / 4.0 share one published table for 2K, 3K and 4K.
_SIZE_MAP: dict[tuple[str, str], str] = {
    **_table("2K", ("2048x2048", "2304x1728", "1728x2304", "2848x1600",
                    "1600x2848", "2496x1664", "1664x2496", "3136x1344")),
    **_table("3K", ("3072x3072", "3456x2592", "2592x3456", "4096x2304",
                    "2304x4096", "3744x2496", "2496x3744", "4704x2016")),
    **_table("4K", ("4096x4096", "4704x3520", "3520x4704", "5504x3040",
                    "3040x5504", "4992x3328", "3328x4992", "6240x2656")),
}

# 4.0 additionally reaches down to 1K (its pixel floor is 921600, where 1K 16:9 lands
# exactly). Its 1K geometry differs from Pro's for the wide ratios.
_SIZE_MAP_4_0: dict[tuple[str, str], str] = {
    **_SIZE_MAP,
    **_table("1K", ("1024x1024", "1152x864", "864x1152", "1280x720",
                    "720x1280", "1248x832", "832x1248", "1512x648")),
}

# Pro's own three tables. All three tiers are published as pixels, and Pro's values
# differ from every other family's at both tiers they share a name on (1K 16:9 is
# 1424x800 here, 1280x720 on 4.0; 2K 16:9 is 2816x1584 here, 2848x1600 on Lite).
#
# Note what emitting pixels at 1K/1.5K costs: Pro's price steps at 1K ((0,1K] vs
# (1K,∞]) and 1.5K is documented as billed at the 1K rate — an equivalence that can
# only hold if the *tier name* is what billing reads, since 1.5K's pixel count (e.g.
# 2048x1152 = 2,359,296) sits well inside the upper band. Sending pixels therefore
# buys an exact aspect ratio at the risk of the higher rate at 1.5K. That is the
# deliberate choice: `aspect_ratio` is a schema-level promise, and a tier name leaves
# it to the model to infer from the prompt.
_SIZE_MAP_PRO: dict[tuple[str, str], str] = {
    **_table("1K", ("1024x1024", "1152x864", "864x1152", "1424x800",
                    "800x1424", "1248x832", "832x1248", "1568x672")),
    **_table("1.5K", ("1536x1536", "1792x1344", "1344x1792", "2048x1152",
                      "1152x2048", "1872x1248", "1248x1872", "2352x1008")),
    **_table("2K", ("2048x2048", "2368x1776", "1776x2368", "2816x1584",
                    "1584x2816", "2496x1664", "1664x2496", "3136x1344")),
}

_TIER_TABLE: dict[str, dict[tuple[str, str], str]] = {
    "pro": _SIZE_MAP_PRO,
    "4-0": _SIZE_MAP_4_0,
    "lite": _SIZE_MAP,
}

_ALLOWED_TIERS: dict[str, tuple[str, ...]] = {
    "pro": ("1K", "1.5K", "2K"),
    "4-0": ("1K", "2K", "3K", "4K"),
    "lite": ("2K", "3K", "4K"),
}

#: Ordering used to pick a fallback tier — the highest supported tier at or below what
#: was asked for, so a correction never silently *upgrades* a caller into a bigger,
#: pricier image than they requested.
_TIER_RANK = {"1K": 0, "1.5K": 1, "2K": 2, "3K": 3, "4K": 4}

#: 组图 (sequential image generation) is the declared canonical task, not inferred from the
#: adapter_id. Pro is the only family member without it today, but "not pro" is the wrong
#: question to ask: a future variant that also lacks it would silently be sent
#: ``sequential_image_generation: auto`` and generate — and bill for — images nobody
#: asked for.
_GROUP_TASK = "multi_image_group"

#: 输入的参考图数量 + 最终生成的图片数量 ≤ 15, for the models that do 组图 at all.
_GROUP_TOTAL_CAP = 15


class _PromptOptimizeOptions(BaseModel):
    """Prompt optimisation, accepted by Pro / Flash / 5.5's model_specific schema."""

    model_config = ConfigDict(extra="forbid", strict=True)

    mode: Literal["standard", "fast"]


class _Seedream5ModelSpecific(BaseModel):
    """Strict upstream controls shared by Seedream 5.0 Pro and Flash.

    ``model_specific`` is intentionally free-form for the older Seedream variants.
    Pro / Flash have a documented, closed control surface, so silently accepting an
    unknown key there turns a preflight into false reassurance about a billed call.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    response_format: Literal["url", "b64_json"] | None = None
    output_format: Literal["png", "jpeg"] | None = None
    background: Literal["opaque", "transparent"] | None = None
    layer_decomposition: bool | None = None
    # `resolution` is the portable MCP control. `size` is deliberately retained as a
    # strictly checked escape hatch for the upstream-only `auto` mode and explicit
    # pixel dimensions documented by Seedream 5.0.
    size: str | None = None
    optimize_prompt_options: _PromptOptimizeOptions | None = None
    # Documented for Pro / Flash / 5.5 alike: an end-user id (hashed), at most 64 chars.
    safety_identifier: Annotated[str, StringConstraints(max_length=64)] | None = None


class _LayerDecompositionOptions(BaseModel):
    """Seedream 5.5's layer_decomposition_options (effective only with layer_decomposition)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    # Total images including the base. Upstream pre-deducts IPM by this value.
    max_images: Annotated[int, Field(ge=2, le=100)] | None = None
    text_recognition: bool | None = None


class _Seedream55ModelSpecific(_Seedream5ModelSpecific):
    """Seedream 5.5 adds background=auto (its default) and layer_decomposition_options."""

    background: Literal["auto", "opaque", "transparent"] | None = None
    layer_decomposition_options: _LayerDecompositionOptions | None = None


_SEEDREAM_5_5 = "doubao-seedream-5-5"

_STRICT_SEEDREAM_5_ADAPTERS = frozenset({
    "doubao-seedream-5-0-pro",
    "doubao-seedream-5-0-flash",
    _SEEDREAM_5_5,
})

#: Models whose prompt optimisation has no `fast` mode.
_STANDARD_OPTIMIZE_ONLY = frozenset({"doubao-seedream-5-0-flash", _SEEDREAM_5_5})

_SEEDREAM_5_SIZE_PRESETS = frozenset({"1K", "1.5K", "2K"})
_SEEDREAM_5_LAYER_SIZES = _SEEDREAM_5_SIZE_PRESETS | {"auto"}
_SEEDREAM_5_EXPLICIT_SIZE = re.compile(r"^([1-9][0-9]*)x([1-9][0-9]*)$")
_SEEDREAM_5_MIN_PIXELS = 1280 * 720
_SEEDREAM_5_MAX_PIXELS = int(2048 * 2048 * 1.1025)
#: 5.5's explicit-pixel ceiling, 2880x2880 (16:9 reaches 3840x2160). Its tier presets
#: are still Pro's 1K / 1.5K / 2K tables.
_SEEDREAM_5_5_MAX_PIXELS = 2880 * 2880
_SEEDREAM_5_MIN_RATIO = 1 / 16
_SEEDREAM_5_MAX_RATIO = 16


def _transparent_output_route() -> str:
    """Where a new transparent image (from text or an opaque picture) is made instead.

    Names the task, not models: the caller finds the current ones by filtering on it,
    so the advice holds as models are added, disabled or retired.
    """
    return (
        "to generate a new transparent-background image, use a model whose tasks "
        "include transparent_output"
    )


@register_python_adapter
class SeedreamAdapter(ModelAdapter):
    """Python Adapter for Doubao Seedream (synchronous image models).

    Base for doubao-seedream-5-0-lite; also reused (via the `extends` chain) by the
    4.0/4.5 variants, doubao-seedream-5-0-pro, doubao-seedream-5-0-flash and
    doubao-seedream-5-5. The
    families differ in three ways that
    matter here — supported resolution tiers, the pixel table behind each tier, and
    whether 组图 (n>1) exists at all — so nearly every method branches on ``_family``.
    """

    adapter_id = "doubao-seedream-5-0-lite"

    @property
    def _family(self) -> str:
        if self.adapter_id in _STRICT_SEEDREAM_5_ADAPTERS:
            return "pro"
        if self.adapter_id == "doubao-seedream-4-0":
            return "4-0"
        return "lite"

    def _resolve_size(self, resolution: str, aspect_ratio: str) -> str:
        table = _TIER_TABLE[self._family]
        # Same-tier square is the only safe fallback: dropping to another tier would
        # change the price band without saying so.
        return table.get((resolution, aspect_ratio)) or table.get((resolution, "1:1"), "2048x2048")

    def _model_specific_error(self, req: "GenerateImageInput") -> str | None:
        """Return a stable, preflight-safe error for Seedream 5.0 private controls."""
        if self.adapter_id not in _STRICT_SEEDREAM_5_ADAPTERS:
            return None
        schema = (
            _Seedream55ModelSpecific if self.adapter_id == _SEEDREAM_5_5
            else _Seedream5ModelSpecific
        )
        try:
            parsed = schema.model_validate(req.model_specific or {})
        except ValidationError as exc:
            details = "; ".join(
                f"model_specific.{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
                for error in exc.errors()
            )
            return f"{self.model_name} has invalid model-specific parameters: {details}"
        if (
            self.adapter_id in _STANDARD_OPTIMIZE_ONLY
            and parsed.optimize_prompt_options is not None
            and parsed.optimize_prompt_options.mode != "standard"
        ):
            return (
                f"{self.model_name} only supports "
                "model_specific.optimize_prompt_options.mode='standard'"
            )
        if parsed.layer_decomposition and parsed.background is not None:
            # Upstream: 图层拆分场景不支持传入 background，传入将报错 — any value.
            return (
                f"{self.model_name} layer_decomposition does not accept "
                "model_specific.background; drop the key (layers are always "
                "transparent PNG)"
            )
        if (
            getattr(parsed, "layer_decomposition_options", None) is not None
            and not parsed.layer_decomposition
        ):
            # Upstream ignores it outside layer mode; an option that reads as a
            # request but does nothing is refused rather than forwarded.
            return (
                f"{self.model_name} model_specific.layer_decomposition_options only "
                "applies with model_specific.layer_decomposition=true"
            )
        if parsed.size is not None:
            if parsed.layer_decomposition:
                if parsed.size not in _SEEDREAM_5_LAYER_SIZES:
                    return (
                        f"{self.model_name} layer_decomposition only supports "
                        "model_specific.size='auto', '1K', '1.5K', or '2K'; "
                        "explicit WIDTHxHEIGHT is not supported"
                    )
            elif parsed.size not in _SEEDREAM_5_SIZE_PRESETS:
                match = _SEEDREAM_5_EXPLICIT_SIZE.fullmatch(parsed.size)
                if match is None:
                    return (
                        f"{self.model_name} model_specific.size must be a supported "
                        "preset ('1K', '1.5K', '2K') or WIDTHxHEIGHT"
                    )
                width, height = (int(value) for value in match.groups())
                pixels = width * height
                ratio = width / height
                max_pixels = (
                    _SEEDREAM_5_5_MAX_PIXELS if self.adapter_id == _SEEDREAM_5_5
                    else _SEEDREAM_5_MAX_PIXELS
                )
                if not (_SEEDREAM_5_MIN_PIXELS <= pixels <= max_pixels):
                    return (
                        f"{self.model_name} explicit model_specific.size must contain "
                        f"{_SEEDREAM_5_MIN_PIXELS}-{max_pixels} pixels"
                    )
                if not (_SEEDREAM_5_MIN_RATIO <= ratio <= _SEEDREAM_5_MAX_RATIO):
                    return (
                        f"{self.model_name} explicit model_specific.size must have a "
                        "width/height ratio between 1/16 and 16"
                    )
        return None

    def validation_corrections(
        self, req: "GenerateImageInput | GenerateVideoInput"
    ) -> dict[str, Any]:
        assert isinstance(req, GenerateImageInput)
        family = self._family
        allowed = _ALLOWED_TIERS[family]
        corrected: dict[str, Any] = super().validation_corrections(req)   # aspect_ratio

        resolution = req.resolution
        if resolution not in allowed:
            at_or_below = [t for t in allowed if _TIER_RANK[t] <= _TIER_RANK[resolution]]
            resolution = (
                max(at_or_below, key=_TIER_RANK.__getitem__)
                if at_or_below
                else min(allowed, key=_TIER_RANK.__getitem__)
            )
            corrected["resolution"] = resolution
        return corrected

    def supports(self, req: "GenerateImageInput | GenerateVideoInput") -> tuple[bool, str]:
        ok, reason = super().supports(req)
        if not ok:
            return False, reason
        assert isinstance(req, GenerateImageInput)
        model_specific_error = self._model_specific_error(req)
        if model_specific_error:
            return False, model_specific_error
        layer_decomposition = (req.model_specific or {}).get("layer_decomposition") is True
        if not req.prompt.strip() and not layer_decomposition:
            return False, f"{self.model_name} requires a non-empty prompt"

        family = self._family
        # Checked here, not only in validation_corrections, so the *billed* path rejects
        # what the preflight would have corrected. Without it the two disagree in the
        # worst direction: validate_only reports `corrected_args: {resolution: 2K}` while
        # a caller that ignores it sends 5504x3040 to a model whose ceiling is 4624220
        # pixels and gets an opaque upstream 400. It also lets model="auto" route a 4K
        # request away from Pro instead of failing.
        allowed = _ALLOWED_TIERS[family]
        if req.resolution not in allowed:
            return False, (
                f"{self.model_name} does not support resolution {req.resolution} "
                f"(supported: {', '.join(allowed)})"
            )

        # The reference ceiling (Pro 10, the rest 14) is adapter.yaml inputs, checked by the base.
        reference_count = len(req.reference_images or [])

        if layer_decomposition:
            if "layer_decomposition" not in self.tasks:
                return False, f"{self.model_name} does not support layer_decomposition"
            if reference_count != 1:
                return False, (
                    f"{self.model_name} layer_decomposition requires exactly one "
                    "reference_images item"
                )

        # No refusal for n>1 on a model without 组图: `n` is a ceiling, and on such a
        # model it is ignored — build_payload() sends no group field and one image comes
        # back (the n schema description promises exactly that).

        # Whether a source URL actually has an alpha channel cannot be established
        # locally; enforce the deterministic portions and let upstream inspect it.
        if (
            (req.model_specific or {}).get("background") == "transparent"
            and "transparent_output" in self.tasks
        ):
            # Native RGBA output (5.5): from text alone or from references that need no
            # alpha; the reference ceiling is the inputs declaration. Only the format
            # conflict is local.
            if (req.model_specific or {}).get("output_format") == "jpeg":
                return False, "transparent background requires PNG output, not jpeg"
        elif (req.model_specific or {}).get("background") == "transparent":
            # Here background=transparent means transparent_source_edit: keep the alpha
            # of a source that already has one. A caller who wanted a new transparent
            # image is on the wrong model, so both refusals name where that is done.
            if "transparent_source_edit" not in self.tasks:
                return False, (
                    f"{self.model_name} does not support transparent backgrounds; "
                    f"{_transparent_output_route()}"
                )
            if reference_count != 1:
                return False, (
                    f"{self.model_name} transparent background edits exactly one "
                    "reference_images item that already has a transparent background; "
                    f"{_transparent_output_route()}"
                )
            if (req.model_specific or {}).get("output_format") == "jpeg":
                return False, "transparent background requires PNG output, not jpeg"

        does_groups = _GROUP_TASK in self.tasks
        if does_groups and reference_count + req.n > _GROUP_TOTAL_CAP:
            return False, (
                f"{self.model_name} requires reference_images count + n <= "
                f"{_GROUP_TOTAL_CAP} (got {reference_count} + {req.n})"
            )
        # Region editing and 组图 are mutually exclusive in shape: a group is several
        # independent images, while a region names a place on the one image being
        # edited. Only Pro takes regions and Pro has no 组图, so this is unreachable
        # today — it exists so a future group-capable region model cannot pass silently.
        if does_groups and req.regions and req.n > 1:
            return False, (
                f"{self.model_name}: regions (区域编辑) cannot be combined with n>1 "
                f"(组图) — a group is several independent images, a region marks one "
                f"place on the image being edited. Call once per image."
            )
        return True, ""

    def build_payload(self, req: "GenerateImageInput | GenerateVideoInput") -> dict:
        assert isinstance(req, GenerateImageInput)

        # TaskManager always calls supports() first, but build_payload is intentionally
        # safe for direct callers too.  Otherwise a unit test or future integration
        # could bypass the preflight schema and forward a typo to a billed endpoint.
        model_specific_error = self._model_specific_error(req)
        if model_specific_error:
            raise ValueError(model_specific_error)

        # supports() is the gate, but build_payload is also reachable directly (tests,
        # and any future caller). A region that reached a model without the region_edit task
        # must stop here rather than be quietly dropped into an ordinary whole-image
        # edit that generates a picture and bills for it.
        if req.regions and "region_edit" not in self.tasks:
            raise ValueError(
                f"{self.model_name} does not support region editing (regions=), and "
                f"regions are never silently ignored."
            )

        prompt = req.prompt
        if req.regions:
            # Coordinates go into the prompt text — this family has no structured box
            # field. Names and notes are deliberately withheld (include_names=False):
            # this model paints what it reads, and "标记1" in the prompt is a string it
            # may render into the picture.
            prompt = render_prompt(
                prompt, req.regions, req.image_refs, include_names=False,
                lenient=is_real_call(req),
            )

        layer_decomposition = (req.model_specific or {}).get("layer_decomposition") is True
        payload: dict = {
            "model": self.cfgpu_model_id,   # Only place cfgpu_model_id is used
            "prompt": prompt,
            # Pro / Flash layer decomposition rejects explicit `WIDTHxHEIGHT`; its
            # API instead accepts one of the preset tiers. A caller can select the
            # documented default with model_specific.size='auto'.
            "size": (
                req.resolution
                if layer_decomposition and self.adapter_id in _STRICT_SEEDREAM_5_ADAPTERS
                else self._resolve_size(req.resolution, req.aspect_ratio)
            ),
            "response_format": "url",
            "watermark": req.watermark,
        }
        if req.reference_images:
            # Single ref → string; multiple → array
            payload["image"] = (
                req.reference_images[0]
                if len(req.reference_images) == 1
                else req.reference_images
            )
        if req.n and req.n > 1 and _GROUP_TASK in self.tasks:
            # 组图. Note "auto" does not mean "give me exactly n": the model decides both
            # *whether* to return a group and how many images it contains, and max_images
            # only caps it — so n is a ceiling, and fewer is a normal outcome, not a
            # failure. There is no upstream setting that forces an exact count.
            # The field is omitted entirely at n=1 because `disabled` is already the
            # upstream default, and Pro rejects the key even when set to `disabled`.
            payload["sequential_image_generation"] = "auto"
            payload["sequential_image_generation_options"] = {"max_images": req.n}
        if req.model_specific:
            payload.update(req.model_specific)
        return payload

    def parse_response(self, resp: dict) -> NormalizedResult:
        # Synchronous: response contains results directly
        data = resp.get("data") or []
        urls = [item["url"] for item in data if "url" in item]
        # A few compatible response envelopes carry layer entries separately. The
        # public result stays compact, but must not discard those artifacts merely
        # because their top-level data list is empty.
        if not urls and isinstance(resp.get("image_items"), list):
            image_items = [
                item for item in resp["image_items"] if isinstance(item, dict)
            ]
            image_items.sort(
                key=lambda item: item["z_index"]
                if isinstance(item.get("z_index"), int)
                else 0
            )
            urls = [
                item["url"] for item in image_items
                if isinstance(item.get("url"), str) and item["url"]
            ]
        # In a 组图 response each slot may carry its own error instead of a url, and the
        # request as a whole still returns HTTP 200. Reporting only the urls would hand
        # back two images for a request that asked for four with nothing saying why —
        # and the two causes need opposite responses from the caller: a moderation
        # rejection means rewrite the prompt (the remaining slots were still attempted),
        # while an upstream 500 means generation *stopped there* and the rest were never
        # attempted at all, so retrying is worthwhile. Neither is inferable from a short
        # url list.
        partial_errors = [
            {
                "index": i,
                "code": (item.get("error") or {}).get("code"),
                "message": (item.get("error") or {}).get("message"),
            }
            for i, item in enumerate(data)
            if item.get("error")
        ]
        return NormalizedResult(
            urls=urls,
            expires_at=_default_expires_at(),
            task_id=None,          # Synchronous model has no task_id
            model_used=resp.get("model"),
            seed=None,
            usage=resp.get("usage"),
            partial_errors=partial_errors or None,
        )
