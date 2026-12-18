from __future__ import annotations

import copy
import importlib
import importlib.util
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "late_native_codeql_governance", ROOT / ".github/scripts/dependency_governance.py"
)
assert SPEC is not None and SPEC.loader is not None
gov = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gov)
CONFIG = json.loads((ROOT / ".github/dependency-governance.json").read_text())
HEAD, BASE = "a" * 40, "b" * 40
WAIT_STEP = "Require authentic native CodeQL success on live PR head"
EXPIRED = (
    "BLOCKED: required native CodeQL qualification: native CodeQL BLOCKED after bounded wait: "
    "no genuine native PR-head CodeQL evidence yet"
)


@pytest.fixture
def evidence(monkeypatch: pytest.MonkeyPatch) -> tuple:
    monkeypatch.syspath_prepend(str(ROOT / ".github/scripts"))
    recovery = importlib.import_module("dependency_recovery")
    native = importlib.import_module("verify_native_pr_codeql")

    class Api:
        repository = CONFIG["repository"]

        def __init__(self) -> None:
            owner = {"login": CONFIG["ownerApprovalLogin"], "id": CONFIG["ownerApprovalUserId"]}
            self.pr = {
                "number": 17,
                "head": {"sha": HEAD, "ref": "dependabot/pip/fixture"},
                "base": {"sha": BASE},
            }
            self.run = {
                "id": 901,
                "name": "ci",
                "path": ".github/workflows/ci.yml",
                "head_sha": HEAD,
                "head_branch": "dependabot/pip/fixture",
                "head_repository": {"full_name": self.repository},
                "event": "pull_request",
                "status": "completed",
                "conclusion": "failure",
                "run_attempt": 1,
                "actor": owner,
                "triggering_actor": owner,
            }
            self.runs = [self.run]
            self.jobs = [
                {"id": 91, "name": "ci-gate", "status": "completed", "conclusion": "success"},
                {
                    "id": 92,
                    "name": "Package integrity",
                    "status": "completed",
                    "conclusion": "failure",
                    "steps": [
                        {
                            "name": WAIT_STEP,
                            "conclusion": "failure",
                            "started_at": "2026-12-18T12:00:00Z",
                            "completed_at": "2026-12-18T12:05:00Z",
                        }
                    ],
                },
            ]
            self.writes: list[str] = []
            self.drift = False

        def list_all(self, path: str, **kwargs: object) -> list:
            return self.jobs if "/jobs?" in path else self.runs

        def get(self, path: str) -> dict:
            if path == "/pulls/17":
                return copy.deepcopy(self.pr)
            assert path == "/actions/runs/901"
            return {**self.run, **({"run_attempt": 2} if self.drift else {})}

        def post(self, path: str) -> None:
            self.writes.append(path)

    api = Api()
    subject = {"number": 17, "headSha": HEAD, "baseSha": BASE}
    admission = MagicMock(return_value=subject)
    verify = MagicMock()
    log = MagicMock(return_value="2026-12-18T12:04:59.000Z " + EXPIRED)
    monkeypatch.setattr(gov, "assess", admission)
    monkeypatch.setattr(gov, "_verified_owner_token", lambda *_: "verified-owner")
    monkeypatch.setattr(native, "GitHubRead", lambda *_: object())
    monkeypatch.setattr(native, "verify_live", verify)
    monkeypatch.setattr(recovery, "_fetch_job_logs", log)
    monkeypatch.setattr(
        recovery, "load_recovery_config", lambda: {"enabled": True, "maxRunAttempts": 2}
    )
    return api, verify, admission, log, native


def test_current_independent_proof_allows_one_exact_wait_gate_rerun(evidence: tuple) -> None:
    api, verify, admission, _, _ = evidence
    assert gov._recover_late_native_codeql(api, api.pr, CONFIG)
    assert api.writes == ["/actions/jobs/92/rerun"]
    assert verify.call_count == 2
    assert admission.call_count == 2
    assert all(call.kwargs["require_checks"] is False for call in admission.call_args_list)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("run_attempt", 2),
        ("run_attempt", True),
        ("conclusion", "cancelled"),
        ("status", "in_progress"),
        ("head_sha", "c" * 40),
        ("path", "other"),
        ("head_repository", {"full_name": "attacker/fork"}),
        ("actor", {"login": "other", "id": 1}),
        ("triggering_actor", {"login": CONFIG["ownerApprovalLogin"], "id": 1}),
    ],
)
def test_wrong_run_identity_or_retry_cap_cannot_retry(
    evidence: tuple, field: str, value: object
) -> None:
    api, verify, _, _, _ = evidence
    api.run[field] = value
    assert not gov._recover_late_native_codeql(api, api.pr, CONFIG)
    assert not api.writes
    verify.assert_not_called()


def test_newer_run_cannot_borrow_an_older_failure(evidence: tuple) -> None:
    api, verify, _, _, _ = evidence
    api.runs.append({**api.run, "id": 902, "status": "in_progress", "conclusion": None})
    assert not gov._recover_late_native_codeql(api, api.pr, CONFIG)
    assert not api.writes
    verify.assert_not_called()


@pytest.mark.parametrize(
    "mutation", ["other-job", "other-step", "two-jobs", "two-steps", "pending"]
)
def test_tests_and_mixed_failures_cannot_retry(evidence: tuple, mutation: str) -> None:
    api, verify, _, _, _ = evidence
    failed = api.jobs[-1]
    if mutation == "other-job":
        failed["name"] = "Quality / Python 3.14"
    elif mutation == "other-step":
        failed["steps"][0]["name"] = "Run tests"
    elif mutation == "two-jobs":
        api.jobs[0]["conclusion"] = "failure"
    elif mutation == "two-steps":
        failed["steps"].append(dict(failed["steps"][0]))
    else:
        api.jobs[0]["status"] = "in_progress"
    assert not gov._recover_late_native_codeql(api, api.pr, CONFIG)
    assert not api.writes
    verify.assert_not_called()


@pytest.mark.parametrize(
    "logline",
    [
        "2026-12-18T12:04:59Z AssertionError",
        "2026-12-18T12:06:00Z " + EXPIRED,
        EXPIRED,
        "2026-12-18T12:04:59Z " + EXPIRED + "\n2026-12-18T12:04:59Z " + EXPIRED,
    ],
)
def test_exact_single_time_bounded_wait_failure_is_mandatory(evidence: tuple, logline: str) -> None:
    api, verify, _, logs, _ = evidence
    logs.return_value = logline
    assert not gov._recover_late_native_codeql(api, api.pr, CONFIG)
    assert not api.writes
    verify.assert_not_called()


def test_genuine_analysis_and_rebound_source_are_mandatory(evidence: tuple) -> None:
    api, verify, admission, _, native = evidence
    verify.side_effect = native.Blocked("no genuine current CodeQL analysis")
    assert not gov._recover_late_native_codeql(api, api.pr, CONFIG)
    assert not api.writes
    verify.side_effect = None
    admission.side_effect = [admission.return_value, {"headSha": "c" * 40}]
    with pytest.raises(gov.GovernanceError, match="source changed"):
        gov._recover_late_native_codeql(api, api.pr, CONFIG)
    assert not api.writes


def test_run_attempt_is_rechecked_before_mutation(evidence: tuple) -> None:
    api, _, _, _, _ = evidence
    api.drift = True
    with pytest.raises(gov.GovernanceError, match="attempt changed"):
        gov._recover_late_native_codeql(api, api.pr, CONFIG)
    assert not api.writes


def test_ordinary_provenance_refusal_cannot_authorize_retry(evidence: tuple) -> None:
    api, verify, admission, _, _ = evidence
    admission.side_effect = gov.PolicyBlock("invalid source")
    assert not gov._recover_late_native_codeql(api, api.pr, CONFIG)
    assert not api.writes
    verify.assert_not_called()
