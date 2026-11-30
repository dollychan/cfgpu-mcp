"""Local parameter errors: the agent's message stays as it was, a person gets ``message_i18n``.

A refusal raised before anything is sent carries a ``code`` + params at its raise site
(``local_errors``) and is rendered from the catalog — problem only, nothing addressed
to the agent. These tests pin that split on every route such an error leaves by:
``supports()`` through the router and the preflight, schema validators, pydantic's own
errors, and FastMCP's argument validation before the tool body runs.
"""
from __future__ import annotations

import json
import re
import string

import pytest
from pydantic import ValidationError

from cfgpu_mcp import server
from cfgpu_mcp.errors import CFGPUError, tool_error_result
from cfgpu_mcp.local_errors import (
    CATALOG,
    PYDANTIC_CATALOG,
    TERMS,
    Issue,
    Reason,
    Term,
    humanize,
    humanize_validation_error,
)
from cfgpu_mcp.tool_registry import GenerateImageInput, GenerateVideoInput

#: Wording that only makes sense to the agent; a person-facing text must not carry it.
_AGENT_MECHANICS = re.compile(
    r"image_refs|video_refs|audio_refs|corrected_args|\[\[|句柄|handle|validate_only|"
    r"duration_seconds|model_specific|请改用|换用|switch to|Nothing was sent|本次请求未发送"
)


def _fields(template: str) -> set[str]:
    return {name for _, name, _, _ in string.Formatter().parse(template) if name}


@pytest.mark.parametrize("code", sorted(CATALOG))
def test_catalog_entries_are_bilingual_with_matching_placeholders(code):
    zh, en = CATALOG[code]
    assert zh and en
    assert _fields(zh) == _fields(en), code


@pytest.mark.parametrize("code", sorted({**CATALOG, **PYDANTIC_CATALOG}))
def test_catalog_carries_no_agent_mechanics(code):
    zh, en = {**CATALOG, **PYDANTIC_CATALOG}[code]
    assert not _AGENT_MECHANICS.search(zh), zh
    assert not _AGENT_MECHANICS.search(en), en


def test_terms_are_bilingual():
    for key, (zh, en) in TERMS.items():
        assert zh and en, key


def test_reason_is_still_the_agent_text():
    reason = Reason("m does not support resolution 2k", "resolution_unsupported", model="m", value="2k", allowed=["720p"])
    assert reason == "m does not support resolution 2k"
    assert f"x {reason}" == "x m does not support resolution 2k"
    assert humanize([reason.issue]) == {
        "zh": "模型 m 不支持分辨率 2k，可选：720p。",
        "en": "Model m does not support resolution 2k. Supported: 720p.",
    }


def test_nested_issue_renders_in_the_same_locale():
    inner = Issue("n_too_large", {"model": "m", "max": 10, "value": 12})
    out = humanize([Issue("no_model_fits", {"reason": inner})])
    assert out["zh"].endswith("模型 m 单次最多生成 10 张图片，当前请求 12 张。")
    assert out["en"].endswith("Model m generates at most 10 images per request; 12 were requested.")


def test_cfgpu_error_picks_up_the_issue_of_a_reason():
    reason = Reason("agent text", "prompt_required")
    err = CFGPUError("invalid_params", reason)
    assert err.issues == [reason.issue]
    assert CFGPUError("invalid_params", "plain").issues is None


def test_local_error_keeps_agent_text_in_content_and_puts_problem_on_the_side():
    reason = Reason("m accepts at most 4 reference_images (got 6); use image_refs …", "input_too_many",
                    model="m", slot=Term("reference_images"), max=4, value=6)
    err = CFGPUError("invalid_params", reason, model_id="m", card_hint=False)
    wire = tool_error_result(err)
    content = json.loads(wire.content[0].text)
    assert content["message"] == str(reason)
    assert "message_i18n" not in content
    assert wire.structuredContent == {"message_i18n": {
        "zh": "模型 m 最多接受 4 个参考图片，当前为 6 个。",
        "en": "Model m accepts at most 4 reference images; got 6.",
    }}
    assert wire.isError is False


def test_issue_beats_the_upstream_tables():
    # A local message that happens to look like an upstream reason is still ours.
    err = CFGPUError("invalid_params", "Invalid video_url.", issues=[Issue("prompt_required")])
    assert tool_error_result(err).structuredContent["message_i18n"]["en"].startswith("A prompt is required")


def test_schema_validator_error_is_humanized_from_its_issue():
    with pytest.raises(ValidationError) as info:
        GenerateImageInput(prompt="x", n=20)
    assert humanize_validation_error(info.value) == {
        "zh": "图片数量须在 1–15 之间，当前为 20。",
        "en": "The number of images must be 1–15; got 20.",
    }


def test_pydantic_builtin_errors_are_humanized_by_type():
    with pytest.raises(ValidationError) as info:
        GenerateVideoInput(prompt="x", aspect_ratio="banana")
    out = humanize_validation_error(info.value)
    assert out["zh"].startswith("宽高比的取值无效，可选：")
    assert "'" not in out["zh"] and " or " not in out["zh"]
    assert out["en"].startswith("Invalid value for aspect ratio. Expected: ")


def test_every_validation_error_is_humanized_one_line_each():
    with pytest.raises(ValidationError) as info:
        GenerateImageInput(prompt="x", n=20, reference_images=["https://e/a.png"],
                           regions=[{"image_index": 3, "box": [0, 0, 1, 1]}])
    out = humanize_validation_error(info.value)
    assert out["zh"].count("\n") == len(info.value.errors()) - 1


@pytest.mark.asyncio
async def test_argument_validation_before_the_tool_body_has_the_error_shape():
    """FastMCP validates arguments against the signature before the body runs; that used
    to surface as protocol-level ``isError`` text with no ``error_type`` and nothing to
    show a person. It now has the same envelope as any other parameter error."""
    wire = await server.mcp.call_tool("understand_vision", {"images": ["https://e/a.png"]})
    assert wire.isError is False
    content = json.loads(wire.content[0].text)
    assert content["error"] is True and content["error_type"] == "invalid_params"
    assert content["retryable"] is False
    assert wire.structuredContent == {"message_i18n": {"zh": "缺少必填项：提示词。", "en": "Missing required parameter: prompt."}}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,args,zh", [
    ("generate_video", {"prompt": "x", "model": "doubao-seedance-2-0", "duration_seconds": 20},
     "模型 doubao-seedance-2-0 支持的视频时长为 4–15 秒，当前为 20 秒。"),
    ("generate_image", {"prompt": "x", "model": "gpt-image-2", "n": 12},
     "模型 cf-image-2 单次最多生成 10 张图片，当前请求 12 张。"),
    ("generate_image", {"prompt": "x", "model": "no-such-model"},
     "模型 no-such-model 不存在或当前不可用。"),
    ("generate_image", {"prompt": "x", "model": "cf-banana-2", "reference_images": ["https://e/a.png"],
                        "regions": [{"image_index": 0, "box": [0, 0, 0.5, 0.5]}]},
     "模型 cf-banana-2 不支持按标注区域编辑图片。"),
    ("generate_video", {"prompt": "x [[a]]"},
     "提示词中有 1 处素材引用找不到对应的素材。"),
])
async def test_preflight_refusals_reach_a_person_without_agent_advice(tool, args, zh):
    # Preflight only: these must never be sent.
    wire = await server.mcp.call_tool(tool, {**args, "validate_only": True})
    content = json.loads(wire.content[0].text)
    assert content["error"] is True and content["error_type"] == "invalid_params"
    human = wire.structuredContent["message_i18n"]
    assert human["zh"] == zh
    assert human["en"]
    assert human["zh"] != content["message"]
    assert not _AGENT_MECHANICS.search(human["zh"]) and not _AGENT_MECHANICS.search(human["en"])


def test_uncoded_supports_refusal_falls_back_to_a_generic_person_text():
    from cfgpu_mcp.local_errors import refusal_issue

    out = humanize([refusal_issue("free-form adapter text", "m")])
    assert out == {"zh": "模型 m 不支持当前的参数组合。", "en": "Model m does not support this combination of parameters."}
