from __future__ import annotations

import importlib.util
import json
import re
import sys
import tomllib
from copy import deepcopy
from pathlib import Path
from types import ModuleType

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_RUNNER = _PROJECT_ROOT / ".github/scripts/run_deep_mutation.py"
_MANIFEST = _PROJECT_ROOT / ".github/mutation/deep_targets.json"
_WORKFLOW = _PROJECT_ROOT / ".github/workflows/deep-mutation.yml"
_PYPROJECT = _PROJECT_ROOT / "pyproject.toml"
_CI = _PROJECT_ROOT / ".github/workflows/ci.yml"

_REQUIRED_SOURCES = {
    "src/agent_evals/authority.py",
    "src/agent_evals/runtime/preconditions.py",
    "src/agent_evals/runtime/_evaluator_core.py",
    "src/agent_evals/runtime/evaluator.py",
    "src/agent_evals/runtime/grading.py",
    "src/agent_evals/oracles/deterministic.py",
    "src/agent_evals/side_effect/oracle.py",
    "src/agent_evals/adversarial/delivery.py",
    "src/agent_evals/retrieval/receipt.py",
    "src/agent_evals/retrieval/verification.py",
    "src/agent_evals/semantic/receipt.py",
    "src/agent_evals/semantic/verification.py",
    "src/agent_evals/side_effect/receipt.py",
    "src/agent_evals/side_effect/verification.py",
    "src/agent_evals/evidence/store.py",
    "src/agent_evals/gates/release.py",
}
_REQUIRED_DEEP_TESTS = {
    "authority": {
        "tests/unit/test_deep_mutation_contract_edges.py",
        "tests/unit/test_deep_mutation_precondition_contracts.py",
    },
    "preconditions": {
        "tests/unit/test_deep_mutation_contract_edges.py",
        "tests/unit/test_deep_mutation_precondition_contracts.py",
    },
    "evaluator": {"tests/unit/test_deep_mutation_evaluator_contracts.py"},
    "deterministic-oracles": {"tests/unit/test_deep_mutation_oracle_contracts.py"},
    "attack-delivery-receipt": {
        "tests/unit/test_adversarial_delivery.py",
        "tests/unit/test_deep_mutation_contract_edges.py",
    },
    "retrieval-receipt": {"tests/unit/test_deep_mutation_canonical_contracts.py"},
    "semantic-receipt": {
        "tests/unit/test_deep_mutation_canonical_contracts.py",
        "tests/unit/test_deep_mutation_receipt_contracts.py",
    },
    "side-effect-receipt": {
        "tests/unit/test_deep_mutation_canonical_contracts.py",
        "tests/unit/test_deep_mutation_receipt_contracts.py",
    },
    "evidence-store": {"tests/unit/test_deep_mutation_canonical_contracts.py"},
    "release-gate": {"tests/unit/test_deep_mutation_contract_edges.py"},
}
_EXPECTED_WORKFLOW_PR_PATHS = {
    ".github/mutation/**",
    ".github/scripts/run_deep_mutation.py",
    ".github/scripts/check_mutation_score.py",
    ".github/workflows/deep-mutation.yml",
    "MUTATION_ASSURANCE.md",
    "tests/unit/test_deep_mutation_canonical_contracts.py",
    "tests/unit/test_deep_mutation_contract_edges.py",
    "tests/unit/test_deep_mutation_evaluator_contracts.py",
    "tests/unit/test_deep_mutation_oracle_contracts.py",
    "tests/unit/test_deep_mutation_policy.py",
    "tests/unit/test_deep_mutation_precondition_contracts.py",
    "tests/unit/test_deep_mutation_receipt_contracts.py",
}
_INITIAL_PR_TARGETS = {
    "src/agent_evals/evidence/limits.py",
    "src/agent_evals/statistics/limits.py",
}
_APPROVED_ACTION_IDENTITIES = {
    "actions/checkout",
    "actions/setup-python",
    "actions/upload-artifact",
}


def _only_canonical_immutable_actions(workflow: str) -> bool:
    """Preserve action issuers, quantity and full Git SHA without pin-version rot."""
    uses = re.findall(r"(?m)^\s*uses:\s*([^\s#]+)", workflow)
    parsed = [re.fullmatch(r"([a-z0-9._-]+/[a-z0-9._/-]+)@([0-9a-f]{40})", ref) for ref in uses]
    return (
        len(uses) == len(_APPROVED_ACTION_IDENTITIES)
        and all(item is not None for item in parsed)
        and {item.group(1) for item in parsed if item is not None} == _APPROVED_ACTION_IDENTITIES
    )


def _load_runner() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_deep_mutation_runner", _RUNNER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_RUNNER_MODULE = _load_runner()
DeepMutationPolicyError = _RUNNER_MODULE.DeepMutationPolicyError
load_manifest = _RUNNER_MODULE.load_manifest
replace_mutmut_section = _RUNNER_MODULE.replace_mutmut_section
survivor_names = _RUNNER_MODULE.survivor_names


def _payload() -> dict[str, object]:
    return json.loads(_MANIFEST.read_text(encoding="utf-8"))


def _write_manifest(tmp_path: Path, payload: object) -> Path:
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_checked_in_manifest_covers_named_item34_trust_surfaces() -> None:
    manifest = load_manifest(_MANIFEST, repository_root=_PROJECT_ROOT)

    observed_sources = {source for campaign in manifest.campaigns for source in campaign.sources}
    assert observed_sources == _REQUIRED_SOURCES
    assert manifest.minimum_score == 95.0
    assert manifest.max_children == 2
    assert manifest.campaign_timeout_seconds == 900
    assert len(manifest.campaigns) == 10
    assert all(campaign.tests for campaign in manifest.campaigns)
    assert all(
        not source.startswith("src/agent_evals/adapters/openai_") for source in observed_sources
    )

    campaign_tests = {campaign.campaign_id: set(campaign.tests) for campaign in manifest.campaigns}
    for campaign_id, required_tests in _REQUIRED_DEEP_TESTS.items():
        assert required_tests <= campaign_tests[campaign_id]


def test_manifest_pins_same_mutmut_version_as_development_dependency() -> None:
    payload = _payload()
    project = tomllib.loads(_PYPROJECT.read_text(encoding="utf-8"))

    assert payload["tool"] == {
        "name": "mutmut",
        "version_source": "pyproject.toml:project.optional-dependencies.dev",
    }
    pin = _RUNNER_MODULE.read_mutmut_pin(_PYPROJECT)
    assert f"mutmut=={pin}" in project["project"]["optional-dependencies"]["dev"]


@pytest.mark.parametrize("version", ["3.99.0", "3.100.1"])
def test_mutmut_pin_tracks_future_stable_project_updates(tmp_path: Path, version: str) -> None:
    project = tmp_path / "pyproject.toml"
    project.write_text(
        f'[project.optional-dependencies]\ndev = ["mutmut=={version}", "pytest>=9"]\n',
        encoding="utf-8",
    )
    assert _RUNNER_MODULE.read_mutmut_pin(project) == version


@pytest.mark.parametrize(
    "requirements",
    [
        [],
        ["mutmut>=3.8"],
        ["mutmut==3.*"],
        ["mutmut==4.0.0"],
        ["mutmut==3.9.0rc1"],
        ["mutmut==3.9.0; python_version >= '3.11'"],
        ["mutmut==3.9.0", "Mutmut>=3.8"],
        ["mutmut==3.9.0", "mutmut==3.9.0"],
    ],
)
def test_mutmut_pin_rejects_ambiguous_or_unsupported_requirements(
    tmp_path: Path, requirements: list[str]
) -> None:
    project = tmp_path / "pyproject.toml"
    project.write_text(
        "[project.optional-dependencies]\ndev = " + json.dumps(requirements),
        encoding="utf-8",
    )
    with pytest.raises(DeepMutationPolicyError, match="Mutmut"):
        _RUNNER_MODULE.read_mutmut_pin(project)


def test_mutmut_pin_rejects_missing_project(tmp_path: Path) -> None:
    with pytest.raises(DeepMutationPolicyError, match="resolve Mutmut"):
        _RUNNER_MODULE.read_mutmut_pin(tmp_path / "missing.toml")


def test_mutmut_requires_exact_installed_subject_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "pyproject.toml"
    project.write_text(
        '[project.optional-dependencies]\ndev = ["mutmut==3.99.0"]\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(_RUNNER_MODULE.importlib.metadata, "version", lambda _: "3.99.0")
    assert _RUNNER_MODULE.require_installed_mutmut(project) == "3.99.0"
    monkeypatch.setattr(_RUNNER_MODULE.importlib.metadata, "version", lambda _: "3.99.1")
    with pytest.raises(DeepMutationPolicyError, match="does not match"):
        _RUNNER_MODULE.require_installed_mutmut(project)


def test_manifest_rejects_independent_version_pin(tmp_path: Path) -> None:
    payload = _payload()
    payload["tool"] = {"name": "mutmut", "version": "3.99.0"}
    with pytest.raises(DeepMutationPolicyError, match="exact project development pin"):
        load_manifest(_write_manifest(tmp_path, payload))


def test_manifest_rejects_lower_score(tmp_path: Path) -> None:
    payload = _payload()
    payload["minimum_score"] = 94.99

    with pytest.raises(DeepMutationPolicyError, match="minimum_score"):
        load_manifest(_write_manifest(tmp_path, payload))


def test_manifest_rejects_missing_campaign(tmp_path: Path) -> None:
    payload = _payload()
    campaigns = payload["campaigns"]
    assert isinstance(campaigns, list)
    payload["campaigns"] = campaigns[:-1]

    with pytest.raises(DeepMutationPolicyError, match="campaign set mismatch"):
        load_manifest(_write_manifest(tmp_path, payload))


def test_manifest_rejects_duplicate_source_entry(tmp_path: Path) -> None:
    payload = _payload()
    campaigns = payload["campaigns"]
    assert isinstance(campaigns, list)
    first = campaigns[0]
    assert isinstance(first, dict)
    sources = first["sources"]
    assert isinstance(sources, list)
    sources.append(sources[0])

    with pytest.raises(DeepMutationPolicyError, match="must not contain duplicates"):
        load_manifest(_write_manifest(tmp_path, payload))


def test_manifest_rejects_provider_adapter_target(tmp_path: Path) -> None:
    payload = _payload()
    campaigns = payload["campaigns"]
    assert isinstance(campaigns, list)
    first = campaigns[0]
    assert isinstance(first, dict)
    first["sources"] = ["src/agent_evals/adapters/openai_agents.py"]

    with pytest.raises(DeepMutationPolicyError, match="provider adapter"):
        load_manifest(_write_manifest(tmp_path, payload))


def test_manifest_path_validation_rejects_missing_checked_in_file(tmp_path: Path) -> None:
    payload = _payload()
    campaigns = payload["campaigns"]
    assert isinstance(campaigns, list)
    first = campaigns[0]
    assert isinstance(first, dict)
    first["sources"] = ["src/agent_evals/not_real.py"]
    path = _write_manifest(tmp_path, payload)

    with pytest.raises(DeepMutationPolicyError, match="references missing file"):
        load_manifest(path, repository_root=_PROJECT_ROOT)


def test_campaign_config_replacement_preserves_unrelated_pyproject_sections() -> None:
    manifest = load_manifest(_MANIFEST)
    original = _PYPROJECT.read_text(encoding="utf-8")
    campaign = manifest.campaigns[0]

    rendered = replace_mutmut_section(original, campaign)
    parsed = tomllib.loads(rendered)

    assert set(parsed["tool"]["mutmut"]["only_mutate"]) == set(campaign.sources)
    assert parsed["tool"]["mutmut"]["pytest_add_cli_args_test_selection"] == list(campaign.tests)
    assert parsed["tool"]["coverage"] == tomllib.loads(original)["tool"]["coverage"]
    assert rendered.count("[tool.mutmut]") == 1


def test_survivor_parser_returns_only_explicit_survivors() -> None:
    text = """
agent_evals.foo.x__mutmut_1: killed
agent_evals.foo.x__mutmut_2: survived
agent_evals.foo.x__mutmut_3: timeout
agent_evals.foo.x__mutmut_4: survived
"""

    assert survivor_names(text) == (
        "agent_evals.foo.x__mutmut_2",
        "agent_evals.foo.x__mutmut_4",
    )


def test_deep_workflow_is_least_privilege_exact_head_and_non_release_authority() -> None:
    workflow = _WORKFLOW.read_text(encoding="utf-8")

    assert "workflow_dispatch:" in workflow
    assert "schedule:" in workflow
    assert "pull_request:" in workflow
    assert "paths:" in workflow
    assert "permissions:\n  contents: read" in workflow
    assert "timeout-minutes: 180" in workflow
    assert "concurrency:" in workflow
    assert "group: deep-mutation-${{ github.workflow }}-${{ github.ref }}" in workflow
    assert "cancel-in-progress: true" in workflow
    assert "github.event.pull_request.head.sha || github.sha" in workflow
    assert "ref: ${{ env.EXACT_COMMIT }}" in workflow
    assert "persist-credentials: false" in workflow
    assert "if: always()" in workflow
    assert "name: deep-mutation-${{ env.EXACT_COMMIT }}" in workflow
    assert "deep-mutation-commit.txt" in workflow
    assert "deep-mutation-results/" in workflow
    assert "if-no-files-found: error" in workflow
    assert "retention-days: 21" in workflow
    assert "deploy" not in workflow.lower()
    assert "release" not in workflow.lower()
    assert "contents: write" not in workflow
    assert "actions: write" not in workflow

    assert _only_canonical_immutable_actions(workflow)


def test_deep_workflow_refusals_preserve_action_issuers_and_sha_integrity() -> None:
    workflow = _WORKFLOW.read_text(encoding="utf-8")
    upload = re.search(r"actions/upload-artifact@[0-9a-f]{40}", workflow)
    assert upload is not None

    for bad_ref in (
        "actions/upload-artifact@v7.0.2",
        "actions/upload-artifact@" + "A" * 40,
        "attacker/upload-artifact@" + "a" * 40,
    ):
        assert not _only_canonical_immutable_actions(workflow.replace(upload.group(), bad_ref, 1))
    assert not _only_canonical_immutable_actions(
        workflow + "\n        uses: attacker/extra@" + "b" * 40 + "\n"
    )


def test_deep_workflow_pr_trigger_is_limited_to_assurance_infrastructure() -> None:
    workflow = _WORKFLOW.read_text(encoding="utf-8")

    for path in _EXPECTED_WORKFLOW_PR_PATHS:
        assert f'      - "{path}"' in workflow
    assert "src/agent_evals/**" not in workflow


def test_item33_pr_gate_remains_narrow_and_at_same_floor() -> None:
    project = tomllib.loads(_PYPROJECT.read_text(encoding="utf-8"))
    ordinary_mutmut = project["tool"]["mutmut"]
    ci = _CI.read_text(encoding="utf-8")

    assert set(ordinary_mutmut["only_mutate"]) == _INITIAL_PR_TARGETS
    assert "MINIMUM_MUTATION_SCORE: Final = 95.0" in (
        _PROJECT_ROOT / ".github/scripts/check_mutation_score.py"
    ).read_text(encoding="utf-8")
    assert "Mutation assurance / trust kernels" in ci
    assert "deep-mutation" not in ci


def test_manifest_mutations_do_not_share_nested_state_between_test_cases() -> None:
    first = _payload()
    second = deepcopy(first)
    first_campaigns = first["campaigns"]
    second_campaigns = second["campaigns"]
    assert isinstance(first_campaigns, list)
    assert isinstance(second_campaigns, list)
    first_campaigns.pop()

    assert len(second_campaigns) == 10
