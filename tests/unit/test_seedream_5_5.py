"""Seedream 5.5 — Pro's single-image surface plus native RGBA output and wider layers.

Built from the shipped adapter.yaml (not a fixture) so the declaration and the
SeedreamAdapter branches are checked together.
"""

from pathlib import Path

import pytest

from cfgpu_mcp.adapters.registry import AdapterRegistry
from cfgpu_mcp.adapters.seedream import SeedreamAdapter
from cfgpu_mcp.tool_registry import GenerateImageInput

MODELS_DIR = Path(__file__).parent.parent.parent / "src" / "cfgpu_mcp" / "models"
NAME = "doubao-seedream-5-5"
REF = "https://example.com/a.png"


@pytest.fixture(scope="module")
def adapter() -> SeedreamAdapter:
    registry = AdapterRegistry(MODELS_DIR)
    registry.load()
    return registry.get(NAME)


def _req(**kwargs) -> GenerateImageInput:
    kwargs.setdefault("prompt", "一只橘猫")
    return GenerateImageInput(model=NAME, **kwargs)


def test_identity_and_declaration(adapter):
    assert isinstance(adapter, SeedreamAdapter)
    assert adapter.cfgpu_model_id == "Doubao-Seedream-5.5"
    assert adapter.is_async is False
    assert set(adapter.tasks) == {
        "text_to_image", "image_to_image", "multi_image_fusion",
        "layer_decomposition", "transparent_source_edit", "transparent_output",
    }
    assert "region_edit" not in adapter.tasks
    assert adapter.auto_priority == 0


def test_payload_uses_pro_pixel_table_and_no_group_fields(adapter):
    payload = adapter.build_payload(_req(resolution="2K", aspect_ratio="16:9", n=4))
    assert payload["model"] == "Doubao-Seedream-5.5"
    assert payload["size"] == "2816x1584"
    assert "sequential_image_generation" not in payload
    assert "sequential_image_generation_options" not in payload


@pytest.mark.parametrize("resolution,ok", [("1K", True), ("1.5K", True), ("2K", True), ("3K", False), ("4K", False)])
def test_tiers(adapter, resolution, ok):
    assert adapter.supports(_req(resolution=resolution))[0] is ok


def test_regions_are_refused(adapter):
    req = _req(reference_images=[REF], regions=[{"image_index": 0, "box": [0.1, 0.1, 0.5, 0.5]}])
    ok, _ = adapter.supports(req)
    assert not ok


@pytest.mark.parametrize("refs", [None, [REF], [REF] * 10])
def test_transparent_output_from_text_or_up_to_ten_references(adapter, refs):
    req = _req(reference_images=refs, model_specific={"background": "transparent"})
    assert adapter.supports(req) == (True, "")
    assert adapter.build_payload(req)["background"] == "transparent"


def test_transparent_with_jpeg_is_refused(adapter):
    req = _req(model_specific={"background": "transparent", "output_format": "jpeg"})
    ok, reason = adapter.supports(req)
    assert not ok and "PNG" in reason


def test_background_auto_is_accepted(adapter):
    assert adapter.supports(_req(model_specific={"background": "auto"}))[0]


def test_layer_decomposition_with_options(adapter):
    req = _req(
        prompt="",
        reference_images=[REF],
        model_specific={
            "layer_decomposition": True,
            "size": "auto",
            "layer_decomposition_options": {"max_images": 50, "text_recognition": True},
        },
    )
    assert adapter.supports(req) == (True, "")
    payload = adapter.build_payload(req)
    assert payload["size"] == "auto"
    assert payload["layer_decomposition_options"] == {"max_images": 50, "text_recognition": True}


@pytest.mark.parametrize(
    "model_specific,message",
    [
        ({"layer_decomposition": True, "background": "opaque"}, "background"),
        ({"layer_decomposition_options": {"max_images": 10}}, "layer_decomposition=true"),
        ({"layer_decomposition": True, "layer_decomposition_options": {"max_images": 1}}, "max_images"),
        ({"layer_decomposition": True, "layer_decomposition_options": {"max_images": 101}}, "max_images"),
        ({"layer_decomposition": True, "layer_decomposition_options": {"ocr": True}}, "ocr"),
        ({"optimize_prompt_options": {"mode": "fast"}}, "standard"),
        ({"stream": True}, "stream"),
        ({"safety_identifier": "x" * 65}, "safety_identifier"),
    ],
)
def test_strict_model_specific(adapter, model_specific, message):
    refs = [REF] if model_specific.get("layer_decomposition") else None
    ok, reason = adapter.supports(_req(reference_images=refs, model_specific=model_specific))
    assert not ok
    assert message in reason


@pytest.mark.parametrize("size,ok", [("2880x2880", True), ("3840x2160", True), ("2881x2880", False), ("512x512", False)])
def test_explicit_size_uses_the_5_5_ceiling(adapter, size, ok):
    assert adapter.supports(_req(model_specific={"size": size}))[0] is ok


def test_pro_keeps_its_own_lower_ceiling_and_rejects_background_auto():
    registry = AdapterRegistry(MODELS_DIR)
    registry.load()
    pro = registry.get("doubao-seedream-5-0-pro")
    assert not pro.supports(GenerateImageInput(prompt="x", model_specific={"size": "2880x2880"}))[0]
    assert not pro.supports(GenerateImageInput(prompt="x", model_specific={"background": "auto"}))[0]
    # Pro's transparent mode is still the one-source edit.
    assert not pro.supports(GenerateImageInput(prompt="x", model_specific={"background": "transparent"}))[0]
