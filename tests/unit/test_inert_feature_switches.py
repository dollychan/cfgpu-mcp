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
