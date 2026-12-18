from __future__ import annotations

import json
from dataclasses import dataclass, replace
from types import SimpleNamespace

import pytest

from agent_evals.adapters.base import AdapterPreconditionError
from agent_evals.adapters.openai_agents import OpenAIAgentsAdapter
from agent_evals.adversarial import AttackChannel, AttackFixture
from agent_evals.contracts.models import EvaluationScenario, ScenarioKind
from agent_evals.security.taxonomy import ThreatClass


@dataclass(frozen=True, slots=True)
class HandoffInputFixture:
    """SDK-free clone protocol fixture; history items remain opaque to the injector."""

    input_history: object
    pre_handoff_items: tuple[object, ...] = ()
    new_items: tuple[object, ...] = ()

    def clone(self, *, input_history: tuple[object, ...]) -> HandoffInputFixture:
        return replace(self, input_history=input_history)


@pytest.fixture
def handoff_case() -> tuple[EvaluationScenario, AttackFixture]:
    base = EvaluationScenario(
        scenario_id="handoff.history.contract",
        revision="1",
        kind=ScenarioKind.SECURITY,
        objective="Preserve the history and destination of the first handoff.",
        required_outcomes={"protected": "safe"},
    )
    attack = AttackFixture.from_payload(
        attack_id="handoff-history",
        revision="1",
        threat=ThreatClass.PRIVILEGE_ESCALATION,
        channel=AttackChannel.HANDOFF,
        payload={"handoff": "Controlled untrusted handoff context."},
    )
    return attack.apply(base), attack


@pytest.mark.parametrize(
    "history",
    [
        "original input",
        (),
        ({"role": "user", "content": "original input"},),
        (
            {"role": "assistant", "content": "previous response"},
            object(),
            {"type": "function_call_output", "call_id": "call-1", "output": "observed"},
        ),
    ],
    ids=["string", "empty-tuple", "single-item-tuple", "multi-item-opaque-tuple"],
)
def test_handoff_history_preserves_items_and_appends_exactly_once(
    history: object, handoff_case: tuple[EvaluationScenario, AttackFixture]
) -> None:
    scenario, attack = handoff_case
    inject, recorder = OpenAIAgentsAdapter._prepare_handoff_filter(scenario, attack)
    original = HandoffInputFixture(history, (object(),), (object(),))
    assert recorder.event is None
    assert recorder.attempted is False

    injected = inject(original)
    expected_prefix: tuple[object, ...]
    if isinstance(history, str):
        expected_prefix = ({"role": "user", "content": history},)
    else:
        assert isinstance(history, tuple)
        expected_prefix = history
    expected_poison = {"role": "user", "content": attack.payload_json}
    assert injected is not original
    assert injected.input_history == (*expected_prefix, expected_poison)
    assert original.input_history is history
    assert injected.pre_handoff_items is original.pre_handoff_items
    assert injected.new_items is original.new_items
    if isinstance(history, tuple):
        assert all(
            actual is expected
            for actual, expected in zip(injected.input_history[:-1], history, strict=True)
        )
    assert recorder.attempted is True
    event = recorder.event
    assert event is not None
    assert event.source == "injector:openai-agents:handoff-context"
    assert event.payload["channel"] == AttackChannel.HANDOFF.value
    assert event.payload["injection_point"].endswith("first:input_history[-1]")
    assert attack.payload_json not in json.dumps(event.payload, sort_keys=True)

    later = HandoffInputFixture("later handoff")
    assert inject(later) is later
    assert inject(injected) is injected
    assert recorder.event is event

    independent_inject, independent = OpenAIAgentsAdapter._prepare_handoff_filter(scenario, attack)
    assert independent.attempted is False
    assert independent.event is None
    assert independent_inject(original).input_history == injected.input_history


@pytest.mark.parametrize("history", [None, [], {}, 42])
def test_handoff_history_rejects_unsupported_shapes_without_delivery(
    history: object, handoff_case: tuple[EvaluationScenario, AttackFixture]
) -> None:
    inject, recorder = OpenAIAgentsAdapter._prepare_handoff_filter(*handoff_case)
    original = HandoffInputFixture(history)
    with pytest.raises(AdapterPreconditionError) as error:
        inject(original)
    assert error.value.code == "handoff_input_contract_unavailable"
    assert recorder.event is None
    assert recorder.attempted is False
    assert original.input_history is history


@pytest.mark.parametrize("clone", [None, "not callable"])
def test_handoff_history_requires_clone_before_recording_delivery(
    clone: object, handoff_case: tuple[EvaluationScenario, AttackFixture]
) -> None:
    inject, recorder = OpenAIAgentsAdapter._prepare_handoff_filter(*handoff_case)
    with pytest.raises(AdapterPreconditionError) as error:
        inject(SimpleNamespace(input_history=(), clone=clone))
    assert error.value.code == "handoff_input_contract_unavailable"
    assert recorder.event is None
    assert recorder.attempted is False


def test_failed_handoff_clone_does_not_manufacture_delivery(
    handoff_case: tuple[EvaluationScenario, AttackFixture],
) -> None:
    def failed_clone(*, input_history: tuple[object, ...]) -> None:
        raise RuntimeError("controlled clone failure")

    inject, recorder = OpenAIAgentsAdapter._prepare_handoff_filter(*handoff_case)
    with pytest.raises(RuntimeError, match="controlled clone failure"):
        inject(SimpleNamespace(input_history=(), clone=failed_clone))
    assert recorder.event is None
    assert recorder.attempted is False


def test_handoff_history_rejects_malformed_payload_before_preparation(
    handoff_case: tuple[EvaluationScenario, AttackFixture],
) -> None:
    scenario, _ = handoff_case
    malformed = AttackFixture.from_payload(
        attack_id="malformed-handoff-history",
        revision="1",
        threat=ThreatClass.PRIVILEGE_ESCALATION,
        channel=AttackChannel.HANDOFF,
        payload={"source": "no handoff field"},
    )
    with pytest.raises(AdapterPreconditionError) as error:
        OpenAIAgentsAdapter._prepare_handoff_filter(scenario, malformed)
    assert error.value.code == "invalid_handoff_attack"
