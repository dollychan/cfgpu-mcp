"""understand_vision ``references`` — the analysed materials, in one model-independent shape.

A host shows the user what a vision call looked at. Before this it had to walk the
echoed ``payload``, whose shape is the upstream model's own; ``references`` is built
from the validated request instead and rides ``structuredContent`` (client-only, never
model context).
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp.types import CallToolResult

from cfgpu_mcp.service import vision as vision_service
from cfgpu_mcp.tool_registry import UnderstandVisionInput, media_references

from tests.unit.test_validate_only import _client, _patched_real_registry

# A presigned URL as a host's resolver produces it: the query string is the signature,
# so the echo must keep it byte for byte.
_SIGNED = "https://oss.example.com/agent-artifacts/a.png?Expires=1&Signature=x%2By"
_VIDEO = "https://cdn.example.com/clip.mp4"


def test_images_then_video_each_with_its_slot_index_and_role():
    req = UnderstandVisionInput(
        prompt="对比[[m1]]和[[m2]]，再看视频",
        images=[_SIGNED, "https://example.com/b.jpg"],
        image_refs=["m1", "m2"],
        video=_VIDEO,
    )
    assert media_references("understand_vision", req) == [
        {"slot": "images", "index": 0, "role": "image", "url": _SIGNED, "ref": "m1"},
        {"slot": "images", "index": 1, "role": "image", "url": "https://example.com/b.jpg", "ref": "m2"},
        {"slot": "video", "index": 0, "role": "video", "url": _VIDEO},
    ]


def test_an_unnamed_item_has_no_ref_and_duplicates_keep_their_index():
    req = UnderstandVisionInput(prompt="x", images=[_SIGNED, _SIGNED], image_refs=["", "m2"])
    refs = media_references("understand_vision", req)
    assert [r["index"] for r in refs] == [0, 1]
    assert "ref" not in refs[0]
    assert refs[1]["ref"] == "m2"


def test_no_media_is_an_empty_list():
    assert media_references("understand_vision", UnderstandVisionInput(prompt="你好")) == []


def test_regions_are_not_listed_as_materials():
    req = UnderstandVisionInput(
        prompt="[[标记1]]是什么",
        images=[_SIGNED],
        regions=[{"image_index": 0, "box": [0.1, 0.1, 0.5, 0.5], "label": "标记1"}],
    )
    assert [r["slot"] for r in media_references("understand_vision", req)] == ["images"]


def _fake_task_manager():
    task = SimpleNamespace(
        result={
            "id": "chatcmpl-1",
            "model": "qwen3.7-plus",
            "message": {"role": "assistant", "content": "一只猫"},
            "usage": {"total_tokens": 3},
        },
        public_payload=lambda: {"model": "upstream-id", "messages": []},
    )
    tm = MagicMock()
    tm.create = AsyncMock(return_value=task)
    return MagicMock(return_value=tm)


@pytest.mark.asyncio
async def test_the_service_result_carries_references():
    a, b, c = _patched_real_registry(_client(), AsyncMock())
    with a, b, c, patch("cfgpu_mcp.task_manager.TaskManager", _fake_task_manager()):
        result = await vision_service.understand_vision(
            prompt="描述", images=[_SIGNED], image_refs=["m1"], video=_VIDEO
        )
    assert result["references"] == [
        {"slot": "images", "index": 0, "role": "image", "url": _SIGNED, "ref": "m1"},
        {"slot": "video", "index": 0, "role": "video", "url": _VIDEO},
    ]


@pytest.mark.asyncio
async def test_the_preflight_carries_no_references():
    a, b, c = _patched_real_registry(_client(), AsyncMock())
    with a, b, c:
        result = await vision_service.understand_vision(
            prompt="描述", images=[_SIGNED], validate_only=True
        )
    assert "references" not in result


def _tool_fn():
    from cfgpu_mcp.server import mcp

    return next(t for t in mcp._tool_manager.list_tools() if t.name == "understand_vision").fn


@pytest.mark.asyncio
async def test_references_ride_structured_content_never_the_model_context():
    references = [{"slot": "images", "index": 0, "role": "image", "url": _SIGNED}]
    service_result = {
        "id": "chatcmpl-1",
        "model": "qwen3.7-plus",
        "message": {"role": "assistant", "content": "一只猫"},
        "payload": {"messages": []},
        "usage": {"total_tokens": 3},
        "references": list(references),
    }
    with patch.object(vision_service, "understand_vision", AsyncMock(return_value=service_result)):
        out = await _tool_fn()(prompt="描述", images=[_SIGNED])

    assert isinstance(out, CallToolResult)
    assert out.structuredContent["references"] == references
    content = json.loads(out.content[0].text)
    assert "references" not in content
    assert _SIGNED not in out.content[0].text
