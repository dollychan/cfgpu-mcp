"""Off-position feature switches a model has no feature for are dropped, not refused.

The case this exists for: an approval card lets a person change ``model`` after the
arguments were written for another one. ``model_specific`` then still carries, say,
``layer_decomposition: false`` / ``background: "opaque"`` from a Seedream 5.0 card, and
the new model — one without either feature — must not fail (or forward an unknown
field upstream) over a switch that asks it for nothing.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from cfgpu_mcp.adapters.base import drop_inert_feature_switches
from cfgpu_mcp.adapters.registry import AdapterRegistry
from cfgpu_mcp.router import ModelRouter
from cfgpu_mcp.task_manager import TaskManager, validate_request
from cfgpu_mcp.tool_registry import GenerateImageInput

MODELS_DIR = Path(__file__).parent.parent.parent / "src" / "cfgpu_mcp" / "models"

#: Neither layer_decomposition nor a transparent-background task.
PLAIN = "cf-banana-2"
#: Holds layer_decomposition and transparent_source_edit.
SEEDREAM_PRO = "doubao-seedream-5-0-pro"
#: Holds transparent_output; background is a real choice there.
GPT_25 = "cf-image-2.5-sunburst"

LEFTOVERS = {"layer_decomposition": False, "background": "opaque"}


@pytest.fixture(scope="module")
def registry() -> AdapterRegistry:
    reg = AdapterRegistry(MODELS_DIR)
    reg.load()
    return reg


def _adapter(registry: AdapterRegistry, name: str):
    adapter = registry.get(name)
    assert adapter is not None, name
    return adapter


def test_fixture_models_hold_the_tasks_the_tests_assume(registry):
    plain = set(_adapter(registry, PLAIN).tasks)
    assert not plain & {"layer_decomposition", "transparent_output", "transparent_source_edit"}
    assert "layer_decomposition" in _adapter(registry, SEEDREAM_PRO).tasks
    assert "transparent_output" in _adapter(registry, GPT_25).tasks


@pytest.mark.parametrize(
    "switches",
    [
        {"layer_decomposition": False},
        {"layer_decomposition": None},
        {"layer_decomposition": "off"},
        {"background": "opaque"},
        {"background": "auto"},
        {"background": "off"},
        {"background": "OFF"},
        LEFTOVERS,
    ],
)
def test_off_switches_are_dropped_on_a_model_without_the_feature(registry, switches):
    adapter = _adapter(registry, PLAIN)
    req = GenerateImageInput(prompt="x", model=PLAIN, model_specific={**switches, "seed": 7})

    cleaned = drop_inert_feature_switches(adapter, req)

    assert cleaned.model_specific == {"seed": 7}
    # The caller's request object is not mutated.
    assert req.model_specific == {**switches, "seed": 7}


def test_nothing_left_means_no_model_specific_at_all(registry):
    req = GenerateImageInput(prompt="x", model=PLAIN, model_specific=dict(LEFTOVERS))
    assert drop_inert_feature_switches(_adapter(registry, PLAIN), req).model_specific is None


def test_on_switches_are_never_dropped(registry):
    """An "on" value is a real request; dropping it would bill the wrong picture."""
    adapter = _adapter(registry, PLAIN)
    for switches in ({"layer_decomposition": True}, {"background": "transparent"}):
        req = GenerateImageInput(prompt="x", model=PLAIN, model_specific=switches)
        assert drop_inert_feature_switches(adapter, req) is req


def test_a_stray_zero_is_not_the_off_position_of_a_boolean(registry):
    req = GenerateImageInput(prompt="x", model=PLAIN, model_specific={"layer_decomposition": 0})
    assert drop_inert_feature_switches(_adapter(registry, PLAIN), req) is req


@pytest.mark.parametrize("name", [SEEDREAM_PRO, GPT_25])
def test_a_model_with_the_feature_keeps_the_switch(registry, name):
    """There ``background: "opaque"`` is a choice (CF Image 2.5 defaults to auto)."""
    req = GenerateImageInput(prompt="x", model=name, model_specific={"background": "opaque"})
    assert drop_inert_feature_switches(_adapter(registry, name), req) is req


def test_untouched_request_is_returned_as_is(registry):
    req = GenerateImageInput(prompt="x", model=PLAIN, model_specific={"seed": 7})
    assert drop_inert_feature_switches(_adapter(registry, PLAIN), req) is req
    bare = GenerateImageInput(prompt="x", model=PLAIN)
    assert drop_inert_feature_switches(_adapter(registry, PLAIN), bare) is bare


def test_preflight_payload_carries_no_leftover(registry):
    req = GenerateImageInput(prompt="x", model=PLAIN, model_specific=dict(LEFTOVERS))
    adapter = ModelRouter(registry).resolve(req, for_validation=True)

    result = validate_request(adapter, req)

    assert result["validated"] is True
    assert not set(LEFTOVERS) & set(result["payload"])


def test_explicit_model_resolves_with_leftovers(registry):
    req = GenerateImageInput(prompt="x", model=PLAIN, model_specific=dict(LEFTOVERS))
    assert ModelRouter(registry).resolve(req).model_name == PLAIN


def test_auto_routing_judges_each_candidate_without_its_leftovers(registry):
    req = GenerateImageInput(prompt="x", model=[PLAIN], model_specific=dict(LEFTOVERS))
    assert ModelRouter(registry).resolve(req).model_name == PLAIN


@pytest.mark.asyncio
async def test_billed_submission_sends_no_leftover(registry):
    """HIL resume does not preflight again, so the billed path must drop them itself."""
    adapter = _adapter(registry, PLAIN)
    sent: list[dict] = []
    real_build = adapter.build_payload

    class _Stop(Exception):
        pass

    def spy(req):
        payload = real_build(req)
        sent.append(payload)
        return payload

    repo = MagicMock()
    repo.insert_task = AsyncMock(side_effect=_Stop)
    req = GenerateImageInput(prompt="x", model=PLAIN, model_specific={**LEFTOVERS, "seed": 7})

    adapter.build_payload = spy
    try:
        with pytest.raises(_Stop):
            await TaskManager(MagicMock(), repo).create(adapter, req)
    finally:
        del adapter.build_payload

    assert sent and not set(LEFTOVERS) & set(sent[0])
    assert sent[0].get("seed") == 7


# ── The other half: an "on" switch on a model without the feature is refused ──────────
#
# Production 2026-11-30: cf-image-2 + model_specific.layer_decomposition=true passed the
# preflight, was approved and billed. Only the Seedream adapter ever looked at the switch;
# every other adapter forwards model_specific verbatim and the upstream ignored it.

#: Image models holding neither layer_decomposition nor a transparent-background task.
_NO_FEATURE_MODELS = ["cf-image-2", "cf-banana-2", "cf-banana-pro", "wan2.7-image", "doubao-seedream-4-0"]


@pytest.mark.parametrize("name", _NO_FEATURE_MODELS)
def test_layer_decomposition_on_is_refused_without_the_task(registry, name):
    adapter = _adapter(registry, name)
    assert "layer_decomposition" not in adapter.tasks
    req = GenerateImageInput(
        prompt="分解图层", model=name, reference_images=["https://x/a.png"],
        model_specific={"size": "auto", "layer_decomposition": True},
    )
    ok, reason = adapter.supports(req)
    assert ok is False
    assert "layer_decomposition" in reason
    # The person-facing message_i18n is rendered from this code, not from the agent text.
    assert reason.issue.code == "layer_decomposition_unsupported"


@pytest.mark.parametrize("name", _NO_FEATURE_MODELS)
def test_transparent_background_is_refused_without_the_task(registry, name):
    adapter = _adapter(registry, name)
    req = GenerateImageInput(prompt="x", model=name, model_specific={"background": "transparent"})
    ok, reason = adapter.supports(req)
    assert ok is False
    assert "background" in reason
    # The base check runs before any adapter's own transparent refusal, for every adapter.
    assert reason.issue.code == "transparent_background_unsupported"


def test_the_production_call_is_refused_by_the_preflight_and_by_resolve(registry):
    from cfgpu_mcp.errors import CFGPUError

    req = GenerateImageInput(
        prompt="分解图层", model="cf-image-2", reference_images=["https://x/a.png"],
        model_specific={"size": "auto", "layer_decomposition": True},
    )
    router = ModelRouter(registry)
    with pytest.raises(CFGPUError):
        validate_request(router.resolve(req, for_validation=True), req)
    with pytest.raises(CFGPUError):
        router.resolve(req)


def test_auto_routes_layer_decomposition_to_a_model_with_the_task(registry):
    req = GenerateImageInput(
        prompt="", model="auto", reference_images=["https://x/a.png"],
        model_specific={"layer_decomposition": True},
    )
    assert "layer_decomposition" in ModelRouter(registry).resolve(req).tasks


def test_a_model_with_the_task_still_accepts_the_on_switch(registry):
    adapter = _adapter(registry, SEEDREAM_PRO)
    req = GenerateImageInput(
        prompt="", model=SEEDREAM_PRO, reference_images=["https://x/a.png"],
        model_specific={"layer_decomposition": True},
    )
    assert adapter.supports(req) == (True, "")
