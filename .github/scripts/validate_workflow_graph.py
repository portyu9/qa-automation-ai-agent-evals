"""Semantic GitHub Actions workflow graph validation.

This validator parses workflow YAML as data, rejects duplicate keys, checks job dependency
graphs for dangling references/cycles, and enforces immutable third-party action identities.
It intentionally complements runtime/release policy checks rather than interpreting workflow
text with regexes.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_DIR = ROOT / ".github" / "workflows"
_SHA = re.compile(r"^[0-9a-f]{40}$")


def _pinned_action_use(step: dict[str, Any], action: str) -> bool:
    """Preserve the accepted action identity and immutable SHA without pin rot.

    Exact upgraded SHA provenance is independently qualified by the trusted
    accepted-main publisher before privileged Code Scanning publication.
    """
    value = step.get("uses")
    return (
        isinstance(value, str)
        and re.fullmatch(re.escape(action) + r"@[0-9a-f]{40}", value) is not None
    )


# Validator-owned exceptions: narrowly scoped writes needed by trusted workflows.
# This is not a permission granted by the workflow declaring itself trusted.
# Any new entry requires review of triggers, source trust, and allowed API effects.
_TRUSTED_JOB_WRITES: dict[str, dict[str, frozenset[str]]] = {
    "ci.yml": {
        "release-provenance": frozenset({"id-token", "attestations", "artifact-metadata"}),
    },
    "codeql.yml": {"codeql-upload": frozenset({"security-events"})},
    "codeql-pr-publisher.yml": {"publish": frozenset({"security-events"})},
    "security-scorecard.yml": {"scorecard": frozenset({"security-events"})},
    "security.yml": {"security-incident": frozenset({"issues"})},
    "dependency-governance.yml": {
        "govern": frozenset({"actions", "contents", "issues", "pull-requests"}),
    },
    "dependency-lock-publisher.yml": {"publish": frozenset({"contents"})},
    "publish-release.yml": {"publish": frozenset({"contents"})},
    "publish-pypi.yml": {"publish": frozenset({"id-token"})},
}

# Exact guards protect the trust transitions that justify the elevated tokens.
_TRUSTED_JOB_GUARDS: dict[tuple[str, str], str] = {
    ("ci.yml", "release-provenance"): (
        "github.event_name == 'push' && github.ref == 'refs/heads/main'"
    ),
    ("codeql.yml", "codeql-upload"): (
        "github.event_name != 'pull_request' && github.ref == 'refs/heads/main' && needs.codeql.result == 'success'"
    ),
    ("codeql-pr-publisher.yml", "publish"): "github.ref == 'refs/heads/main'",
    ("security.yml", "security-incident"): (
        "always() && (github.event_name == 'schedule' || github.event_name == 'push')"
    ),
    ("dependency-governance.yml", "govern"): (
        "github.event_name != 'pull_request' && "
        "github.ref == 'refs/heads/main' && "
        "github.event.repository.default_branch == 'main' && "
        "(github.event_name != 'workflow_run' || "
        "(github.event.workflow_run.conclusion == 'success' && "
        "github.event.workflow_run.head_repository.full_name == github.repository && "
        "github.event.workflow_run.head_branch == 'main' && "
        "github.event.workflow_run.head_sha == github.sha))"
    ),
    ("publish-release.yml", "publish"): "github.ref == 'refs/heads/main'",
}


class WorkflowPolicyError(ValueError):
    """Raised when a workflow violates the repository semantic graph contract."""


class _WorkflowLoader(yaml.SafeLoader):
    """Safe loader with GitHub-style 'on' semantics and duplicate-key rejection."""


# Copy resolver tables before changing bool resolution so importing this module never mutates
# PyYAML's global SafeLoader behavior. YAML 1.1 treats "on"/"off" as booleans, while GitHub
# Actions treats "on" as a literal mapping key.
_WorkflowLoader.yaml_implicit_resolvers = {
    key: list(value) for key, value in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
for first, resolvers in list(_WorkflowLoader.yaml_implicit_resolvers.items()):
    _WorkflowLoader.yaml_implicit_resolvers[first] = [
        (tag, regexp) for tag, regexp in resolvers if tag != "tag:yaml.org,2002:bool"
    ]
_WorkflowLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool",
    re.compile(r"^(?:true|false|True|False|TRUE|FALSE)$"),
    list("tTfF"),
)


def _construct_unique_mapping(
    loader: _WorkflowLoader,
    node: yaml.MappingNode,
    deep: bool = False,
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in mapping
        except TypeError as exc:
            raise WorkflowPolicyError("workflow mapping contains an unhashable key") from exc
        if duplicate:
            raise WorkflowPolicyError(f"workflow mapping contains duplicate key {key!r}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_WorkflowLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


def _load_workflow(path: Path) -> dict[str, Any]:
    try:
        loaded = yaml.load(path.read_text(encoding="utf-8"), Loader=_WorkflowLoader)
    except (OSError, UnicodeError, yaml.YAMLError, WorkflowPolicyError) as exc:
        raise WorkflowPolicyError(f"{path}: cannot parse workflow: {exc}") from exc
    if not isinstance(loaded, dict):
        raise WorkflowPolicyError(f"{path}: workflow root must be a mapping")
    return loaded


def _needs(value: Any, *, path: Path, job_id: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list) and all(isinstance(item, str) and item for item in value):
        return tuple(value)
    raise WorkflowPolicyError(
        f"{path}: job {job_id!r} needs must be a string or non-empty string list"
    )


def _validate_uses(value: Any, *, path: Path, location: str) -> None:
    if not isinstance(value, str) or not value:
        raise WorkflowPolicyError(f"{path}: {location} uses must be a non-empty string")
    if value.startswith("./") or value.startswith("docker://"):
        return
    if "@" not in value:
        raise WorkflowPolicyError(
            f"{path}: {location} third-party uses must be pinned to a full commit SHA: {value!r}"
        )
    target, ref = value.rsplit("@", 1)
    if not target or _SHA.fullmatch(ref) is None:
        raise WorkflowPolicyError(
            f"{path}: {location} third-party uses must end in @<40 lowercase hex SHA>: {value!r}"
        )


def _validate_runner(value: Any, *, path: Path, job_id: str) -> None:
    def reject_floating(item: str) -> None:
        if item.endswith("-latest"):
            raise WorkflowPolicyError(f"{path}: job {job_id!r} uses floating runner label {item!r}")

    if isinstance(value, str):
        reject_floating(value)
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, str):
                reject_floating(item)


def _validate_permissions(workflow: dict[str, Any], *, path: Path) -> None:
    """Require workflow-wide read-only authority and audited job-specific write exceptions."""
    permissions = workflow.get("permissions")
    if not isinstance(permissions, dict) or permissions.get("contents") != "read":
        raise WorkflowPolicyError(f"{path}: workflow must default to explicit contents: read")
    for name, level in permissions.items():
        if not isinstance(name, str) or level not in {"read", "none"}:
            raise WorkflowPolicyError(
                f"{path}: workflow-wide permission {name!r} must not have write access"
            )

    jobs = workflow["jobs"]
    for job_id, job in jobs.items():
        if not isinstance(job, dict):
            continue  # The job-shape validator reports this separately.
        job_permissions = job.get("permissions", {})
        if not isinstance(job_permissions, dict):
            raise WorkflowPolicyError(
                f"{path}: job {job_id!r} permissions must be an explicit mapping"
            )
        for name, level in job_permissions.items():
            if not isinstance(name, str) or level not in {"read", "write", "none"}:
                raise WorkflowPolicyError(
                    f"{path}: job {job_id!r} has an invalid permission declaration"
                )
        writes = frozenset(name for name, level in job_permissions.items() if level == "write")
        if not writes:
            continue

        allowed = _TRUSTED_JOB_WRITES.get(path.name, {}).get(job_id, frozenset())
        if not writes.issubset(allowed):
            raise WorkflowPolicyError(
                f"{path}: job {job_id!r} requests unapproved write capabilities "
                f"{sorted(writes - allowed)}"
            )
        triggers = workflow.get("on")
        if not isinstance(triggers, dict) or "pull_request_target" in triggers:
            raise WorkflowPolicyError(f"{path}: privileged job must have explicit safe triggers")
        expected_guard = _TRUSTED_JOB_GUARDS.get((path.name, job_id))
        if expected_guard is not None and job.get("if") != expected_guard:
            raise WorkflowPolicyError(
                f"{path}: privileged job {job_id!r} lost its accepted trust guard"
            )
        if "pull_request" in triggers and path.name in {
            "security-scorecard.yml",
            "publish-pypi.yml",
            "publish-release.yml",
            "dependency-lock-publisher.yml",
        }:
            raise WorkflowPolicyError(
                f"{path}: trusted publication or SARIF job may not run on PR code"
            )
        if path.name == "dependency-lock-publisher.yml":
            if set(triggers) != {"workflow_run"}:
                raise WorkflowPolicyError(
                    f"{path}: privileged lock publisher must use only workflow_run"
                )
            condition = str(job.get("if", ""))
            for required in (
                "workflow_run.conclusion == 'success'",
                "workflow_run.event == 'pull_request'",
                "workflow_run.head_branch, 'dependabot/pip/'",
            ):
                if required not in condition:
                    raise WorkflowPolicyError(
                        f"{path}: privileged lock publisher lost source filtering"
                    )
        if path.name == "publish-release.yml" and set(triggers) != {"repository_dispatch"}:
            raise WorkflowPolicyError(
                f"{path}: privileged release publication must use only repository_dispatch"
            )


def _validate_scorecard_read_contract(workflow: dict[str, Any], *, path: Path) -> None:
    """Protect the exact trusted-main Scorecard evidence visibility grant."""
    if path.name != "security-scorecard.yml":
        return
    triggers = workflow.get("on")
    if not isinstance(triggers, dict) or set(triggers) != {"push", "schedule", "workflow_dispatch"}:
        raise WorkflowPolicyError(
            f"{path}: Scorecard must stay on trusted-main push/schedule/dispatch"
        )
    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict) or set(jobs) != {"scorecard"}:
        raise WorkflowPolicyError(f"{path}: one Scorecard observation job required")
    job = jobs["scorecard"]
    if not isinstance(job, dict) or "if" in job:
        raise WorkflowPolicyError(f"{path}: Scorecard job cannot be conditionally skipped")
    # Missing read permission silently downgrades an absent check to a missing
    # observation. Unreviewed reads and all extra writes must also be rejected.
    if job.get("permissions") != {
        "contents": "read",
        "checks": "read",
        "issues": "read",
        "pull-requests": "read",
        "security-events": "write",
    }:
        raise WorkflowPolicyError(f"{path}: Scorecard read-evidence authority drift")
    if "secrets." in path.read_text(encoding="utf-8"):
        raise WorkflowPolicyError(f"{path}: Scorecard must not use privileged PAT secrets")


def _validate_codeql_fork_contract(workflow: dict[str, Any], *, path: Path) -> None:
    """Prevent untrusted fork PR code gaining authority or evading the zero-alert scan."""
    if path.name != "codeql.yml":
        return
    triggers = workflow.get("on")
    if (
        not isinstance(triggers, dict)
        or "pull_request" not in triggers
        or "pull_request_target" in triggers
        or "workflow_run" in triggers
    ):
        raise WorkflowPolicyError(f"{path}: fork CodeQL must use unprivileged pull_request")
    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict) or set(jobs) != {"scanner-policy", "codeql", "codeql-upload"}:
        raise WorkflowPolicyError(
            f"{path}: expected separate read-only CodeQL and main publisher jobs"
        )
    # Candidate-controlled scanner-inventory scripts run in a separate
    # unprivileged workspace and must veto the producer before it starts.
    # No candidate Python may execute in the CodeQL producer workspace
    # except the separately hash-protected zero-alert gate and self-check.
    policy = jobs["scanner-policy"]
    if not isinstance(policy, dict) or "if" in policy or "needs" in policy:
        raise WorkflowPolicyError(f"{path}: scanner-policy job must always run")
    if policy.get("permissions") != {"contents": "read"} or policy.get("runs-on") != "ubuntu-24.04":
        raise WorkflowPolicyError(f"{path}: candidate scanner policy must be read-only")
    policy_steps = policy.get("steps")
    if not isinstance(policy_steps, list) or len(policy_steps) != 2:
        raise WorkflowPolicyError(f"{path}: scanner-policy job inventory drift")
    checkout, scanner = policy_steps
    if (
        not isinstance(checkout, dict)
        or checkout.get("name") != "Checkout candidate scanner policy without credentials"
        or checkout.get("uses") != "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
        or checkout.get("with") != {"persist-credentials": False}
        or not isinstance(scanner, dict)
        or scanner.get("name") != "Validate scanner coverage in isolated read-only job"
        or scanner.get("run") != "python3 .github/scripts/validate_security_stack.py"
        or "if" in scanner
    ):
        raise WorkflowPolicyError(f"{path}: scanner policy isolation or veto drift")

    job = jobs["codeql"]
    if not isinstance(job, dict) or "if" in job:
        raise WorkflowPolicyError(f"{path}: CodeQL job must never skip external fork PRs")
    if job.get("needs") != "scanner-policy":
        raise WorkflowPolicyError(f"{path}: CodeQL must depend on isolated scanner veto")
    if job.get("permissions") != {
        "actions": "read",
        "contents": "read",
        "security-events": "read",
    }:
        raise WorkflowPolicyError(f"{path}: CodeQL job token authority drift")
    steps = job.get("steps")
    if not isinstance(steps, list):
        raise WorkflowPolicyError(f"{path}: CodeQL analysis steps are missing")
    named = {
        step.get("name"): step
        for step in steps
        if isinstance(step, dict) and isinstance(step.get("name"), str)
    }
    if len(named) != len(steps):
        raise WorkflowPolicyError(f"{path}: CodeQL analysis steps must be uniquely named")
    expected = {
        "Checkout exact analysis subject",
        "Validate zero-alert gate implementation",
        "Initialize CodeQL",
        "Analyze",
        "Enforce zero CodeQL alerts",
        "Upload CodeQL SARIF evidence",
    }
    if set(named) != expected:
        raise WorkflowPolicyError(f"{path}: CodeQL analysis step inventory drift")
    if named["Checkout exact analysis subject"].get("with") != {"persist-credentials": False}:
        raise WorkflowPolicyError(f"{path}: untrusted CodeQL checkout must not persist token")
    guard_steps = str(named["Validate zero-alert gate implementation"].get("run", "")).splitlines()
    if guard_steps != [
        "python3 -m py_compile .github/scripts/validate_codeql_sarif.py .github/scripts/validate_codeql_sarif_selfcheck.py",
        "python3 .github/scripts/validate_codeql_sarif_selfcheck.py",
    ]:
        raise WorkflowPolicyError(f"{path}: producer executes untrusted scanner inventory code")
    if named["Analyze"].get("with", {}).get("upload") != "never":
        raise WorkflowPolicyError(f"{path}: untrusted CodeQL analysis must never upload SARIF")
    if named["Analyze"].get("id") != "analyze-source":
        raise WorkflowPolicyError(f"{path}: CodeQL SARIF output binding drift")
    if "if" in named["Analyze"] or "if" in named["Enforce zero CodeQL alerts"]:
        raise WorkflowPolicyError(f"{path}: CodeQL scan/gate steps must never be skipped")
    if named["Enforce zero CodeQL alerts"].get("run") != (
        'python3 .github/scripts/validate_codeql_sarif.py "$SARIF_DIR"'
    ):
        raise WorkflowPolicyError(f"{path}: local zero-alert CodeQL veto cannot be bypassed")
    if named["Enforce zero CodeQL alerts"].get("env", {}).get("SARIF_DIR") != (
        "${{ steps.analyze-source.outputs.sarif-output }}"
    ):
        raise WorkflowPolicyError(f"{path}: CodeQL verifier must consume current run SARIF")
    if named["Upload CodeQL SARIF evidence"].get("if") != "always()":
        raise WorkflowPolicyError(f"{path}: forensic CodeQL SARIF must be retained on failure")
    if "secrets." in path.read_text(encoding="utf-8"):
        raise WorkflowPolicyError(f"{path}: untrusted fork CodeQL must never access secrets")

    # The write-capable job may receive only validated SARIF from this exact
    # trusted workflow run. It must NEVER inspect a PR head or execute PR code.
    publisher = jobs["codeql-upload"]
    if not isinstance(publisher, dict):
        raise WorkflowPolicyError(f"{path}: CodeQL publisher job is malformed")
    if publisher.get("needs") != "codeql":
        raise WorkflowPolicyError(f"{path}: CodeQL publication must depend on scan veto")
    if publisher.get("if") != _TRUSTED_JOB_GUARDS[("codeql.yml", "codeql-upload")]:
        raise WorkflowPolicyError(f"{path}: CodeQL publisher must be main-only after success")
    if publisher.get("permissions") != {
        "contents": "read",
        "security-events": "write",
    }:
        raise WorkflowPolicyError(f"{path}: CodeQL publisher token authority drift")
    published_steps = publisher.get("steps")
    if not isinstance(published_steps, list):
        raise WorkflowPolicyError(f"{path}: CodeQL publisher steps missing")
    steps_by_name = {
        step.get("name"): step
        for step in published_steps
        if isinstance(step, dict) and isinstance(step.get("name"), str)
    }
    if len(steps_by_name) != len(published_steps) or set(steps_by_name) != {
        "Checkout exact trusted publication subject",
        "Download exact-run verified CodeQL SARIF",
        "Reverify retained CodeQL zero-alert evidence",
        "Upload verified CodeQL SARIF to Code Scanning",
    }:
        raise WorkflowPolicyError(f"{path}: CodeQL publication step inventory drift")
    if any("if" in step for step in published_steps):
        raise WorkflowPolicyError(f"{path}: CodeQL SARIF publish gates may not be skipped")
    checkout = steps_by_name["Checkout exact trusted publication subject"]
    if checkout.get("uses") != (
        "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
    ) or checkout.get("with") != {"persist-credentials": False}:
        raise WorkflowPolicyError(f"{path}: trusted CodeQL publisher checkout drift")
    download = steps_by_name["Download exact-run verified CodeQL SARIF"]
    if not _pinned_action_use(download, "actions/download-artifact") or download.get("with") != {
        "name": "codeql-sarif-${{ github.run_id }}",
        "path": "reports/security/codeql-source",
    }:
        raise WorkflowPolicyError(f"{path}: CodeQL publisher must use exact-run artifacts")
    if steps_by_name["Reverify retained CodeQL zero-alert evidence"].get("run") != (
        "python3 .github/scripts/validate_codeql_sarif.py reports/security/codeql-source"
    ):
        raise WorkflowPolicyError(f"{path}: CodeQL publisher lost independent SARIF veto")
    upload = steps_by_name["Upload verified CodeQL SARIF to Code Scanning"]
    if not _pinned_action_use(upload, "github/codeql-action/upload-sarif") or upload.get(
        "with"
    ) != {"sarif_file": "reports/security/codeql-source"}:
        raise WorkflowPolicyError(f"{path}: CodeQL publisher lost verified SARIF destination")


def _validate_codeql_pr_publication_contract(workflow: dict[str, Any], *, path: Path) -> None:
    """Bound trusted main-owned scheduled code-scanning authority, not PR run events."""
    if path.name != "codeql-pr-publisher.yml":
        return
    if workflow.get("on") != {
        "push": {"branches": ["main"]},
        "schedule": [{"cron": "7,17,27,37,47,57 * * * *"}],
        # Completion events merely wake the accepted-main verifier, never
        # authorize PR code execution or consume untrusted event fields.
        "workflow_run": {"workflows": ["CodeQL"], "types": ["completed"]},
        "workflow_dispatch": None,
    }:
        raise WorkflowPolicyError(f"{path}: only main-owned trusted triggers can publish PR SAST")
    if workflow.get("permissions") != {"contents": "read"}:
        raise WorkflowPolicyError(f"{path}: default authority must be read only")
    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict) or set(jobs) != {"publish"}:
        raise WorkflowPolicyError(f"{path}: one authenticated publisher job required")
    publish = jobs["publish"]
    if publish.get("if") != _TRUSTED_JOB_GUARDS[("codeql-pr-publisher.yml", "publish")]:
        raise WorkflowPolicyError(f"{path}: non-main privileged publisher is forbidden")
    if publish.get("permissions") != {
        "contents": "read",
        "actions": "read",
        "checks": "read",
        "pull-requests": "read",
        "security-events": "write",
    }:
        raise WorkflowPolicyError(f"{path}: publisher authority broadened")
    steps = publish.get("steps")
    names = (
        "Checkout accepted-main verification logic only",
        "Self-test trusted provenance refusal cases",
        "Discover and authenticate completed PR CodeQL evidence",
        "Download only canonical completed-run CodeQL evidence",
        "Revalidate exact original CodeQL SARIF under trusted main",
        "Reauthenticate exact live target after download before privileged upload",
        "Publish authentic PR-head CodeQL result",
    )
    if not isinstance(steps, list) or tuple(step.get("name") for step in steps) != names:
        raise WorkflowPolicyError(f"{path}: trusted publisher step sequence changed")
    gating = "steps.provenance.outputs.has_target == 'true'"
    if any("if" in step or "continue-on-error" in step for step in steps[:3]) or any(
        step.get("if") != gating or "continue-on-error" in step for step in steps[3:]
    ):
        raise WorkflowPolicyError(f"{path}: conditional SAST veto or publication bypass")
    checkout, selftest, verify, download, sarif, preupload, upload = steps
    if checkout.get("uses") != (
        "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
    ) or checkout.get("with") != {
        "ref": "${{ github.sha }}",
        "path": "trusted",
        "persist-credentials": False,
    }:
        raise WorkflowPolicyError(f"{path}: publisher can only checkout main verifier")
    if selftest.get("run") != (
        "python3 trusted/.github/scripts/verify_codeql_pr_publication.py --self-test"
    ):
        raise WorkflowPolicyError(f"{path}: publisher self-test removed")
    if (
        verify.get("run")
        != ("python3 trusted/.github/scripts/verify_codeql_pr_publication.py --discover")
        or verify.get("id") != "provenance"
        or verify.get("env")
        != {
            "GH_TOKEN": "${{ github.token }}",
            "TRUSTED_MAIN_SHA": "${{ github.sha }}",
        }
    ):
        raise WorkflowPolicyError(f"{path}: publisher source discovery bypass")
    if not _pinned_action_use(download, "actions/download-artifact") or download.get("with") != {
        "repository": "${{ github.repository }}",
        "run-id": "${{ steps.provenance.outputs.run_id }}",
        "name": "codeql-sarif-${{ steps.provenance.outputs.run_id }}",
        "github-token": "${{ github.token }}",
        "path": "reports/security/pr-codeql",
        "digest-mismatch": "error",
    }:
        raise WorkflowPolicyError(f"{path}: unauthenticated retained SARIF selection")
    if sarif.get("run") != (
        "python3 trusted/.github/scripts/verify_codeql_pr_publication.py --verify-sarif reports/security/pr-codeql\n"
        "python3 trusted/.github/scripts/validate_codeql_sarif.py reports/security/pr-codeql\n"
    ):
        raise WorkflowPolicyError(f"{path}: original CodeQL SARIF veto is mandatory")
    if preupload.get("run") != (
        "python3 trusted/.github/scripts/verify_codeql_pr_publication.py --revalidate-target"
    ) or preupload.get("env") != {
        "GH_TOKEN": "${{ github.token }}",
        "TRUSTED_MAIN_SHA": "${{ github.sha }}",
        "EXPECTED_PR_NUMBER": "${{ steps.provenance.outputs.pr_number }}",
        "EXPECTED_HEAD_SHA": "${{ steps.provenance.outputs.head_sha }}",
        "EXPECTED_BASE_SHA": "${{ steps.provenance.outputs.base_sha }}",
        "EXPECTED_RUN_ID": "${{ steps.provenance.outputs.run_id }}",
        "EXPECTED_ARTIFACT_ID": "${{ steps.provenance.outputs.artifact_id }}",
        "EXPECTED_ARTIFACT_DIGEST": "${{ steps.provenance.outputs.artifact_digest }}",
    }:
        raise WorkflowPolicyError(f"{path}: post-download exact-target revalidation bypass")

    if not _pinned_action_use(upload, "github/codeql-action/upload-sarif") or upload.get(
        "with"
    ) != {
        "sarif_file": "reports/security/pr-codeql",
        "ref": "refs/pull/${{ steps.provenance.outputs.pr_number }}/head",
        "sha": "${{ steps.provenance.outputs.head_sha }}",
        "category": ".github/workflows/codeql.yml:codeql-upload",
        "wait-for-processing": "true",
    }:
        raise WorkflowPolicyError(f"{path}: PR-head code scanning destination drift")
    if "secrets." in path.read_text(encoding="utf-8") or "pull_request_target" in path.read_text(
        encoding="utf-8"
    ):
        raise WorkflowPolicyError(f"{path}: PR-head publication cannot use secret/target authority")


def _validate_native_pr_codeql_premerge_contract(workflow: dict[str, Any], *, path: Path) -> None:
    """Pin native PR-head CodeQL into the *existing ruleset-required* Package integrity."""
    if path.name != "ci.yml":
        return
    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict):
        raise WorkflowPolicyError(f"{path}: CI jobs are absent")
    gate = jobs.get("protected-gate")
    if not isinstance(gate, dict):
        raise WorkflowPolicyError(f"{path}: required Package integrity job missing")
    if (
        gate.get("name") != "Package integrity"
        or gate.get("if") != "always()"
        or gate.get("needs") != ["ci-gate"]
        or gate.get("permissions")
        != {
            "actions": "read",
            "contents": "read",
            "checks": "read",
            "pull-requests": "read",
            "security-events": "read",
        }
    ):
        raise WorkflowPolicyError(f"{path}: native SAST required gate or read-only scopes drift")
    steps = gate.get("steps")
    names = (
        "Checkout protected-gate subject",
        "Require aggregate CI success",
        "Self-test exact-subject CodeQL bridge",
        "Require exact-subject CodeQL success",
        "Self-test native PR-head CodeQL qualification",
        "Require authentic native CodeQL success on live PR head",
        "Self-test exact-subject Security bridge",
        "Require independent exact-subject Security workflow and job success",
    )
    if (
        not isinstance(steps, list)
        or tuple(step.get("name") for step in steps if isinstance(step, dict)) != names
    ):
        raise WorkflowPolicyError(f"{path}: missing/altered required native security steps")
    if len(steps) != len(names):
        raise WorkflowPolicyError(f"{path}: required gate step inventory ambiguous")
    for step in steps:
        if "continue-on-error" in step:
            raise WorkflowPolicyError(f"{path}: required gate may not hide failure")
    selftest, native = steps[4:6]
    if selftest != {
        "name": "Self-test native PR-head CodeQL qualification",
        "run": "python .github/scripts/verify_native_pr_codeql.py --self-test",
    }:
        raise WorkflowPolicyError(f"{path}: required native CodeQL adversarial selftest changed")
    if native != {
        "name": "Require authentic native CodeQL success on live PR head",
        "if": "github.event_name == 'pull_request'",
        "env": {
            "GITHUB_TOKEN": "${{ secrets.GITHUB_TOKEN }}",
            "SUBJECT_SHA": "${{ github.event.pull_request.head.sha }}",
            "PR_NUMBER": "${{ github.event.pull_request.number }}",
        },
        "run": (
            "python .github/scripts/verify_native_pr_codeql.py \\\n"
            '  --subject-sha "$SUBJECT_SHA" \\\n'
            '  --pr-number "$PR_NUMBER" \\\n'
            "  --attempts 48 \\\n"
            "  --delay-seconds 5\n"
        ),
    }:
        raise WorkflowPolicyError(f"{path}: exact-head native CodeQL veto changed or bypassed")

    # The trusted governor dispatches Security before CI but cannot promise
    # scheduler completion ordering. CI must poll independent exact-subject
    # Security evidence as long as CodeQL, without weakening the veto.
    security = steps[7]
    if security != {
        "name": "Require independent exact-subject Security workflow and job success",
        "env": {
            "GITHUB_TOKEN": "${{ secrets.GITHUB_TOKEN }}",
            "SUBJECT_SHA": "${{ github.event.pull_request.head.sha || github.sha }}",
            "SUBJECT_BRANCH": "${{ github.event.pull_request.head.ref || github.ref_name }}",
            "TRIGGER_EVENT": "${{ github.event_name }}",
        },
        "run": "\n".join(
            (
                "python .github/scripts/verify_required_codeql.py --workflow security \\",
                '  --subject-sha "$SUBJECT_SHA" \\',
                '  --branch "$SUBJECT_BRANCH" \\',
                '  --trigger-event "$TRIGGER_EVENT" \\',
                "  --attempts 90 \\",
                "  --delay-seconds 10",
                "",
            )
        ),
    }:
        raise WorkflowPolicyError(
            f"{path}: required exact-subject Security wait/authority/veto contract drift"
        )


def _validate_dependabot_reconciliation_contract(workflow: dict[str, Any], *, path: Path) -> None:
    """Keep trusted owner reconciliation prompt without widening its write authority.

    Dependabot may rebase after main advances and CI/CodeQL qualification may
    finish later. An hourly scheduler can leave already-green heads unmerged
    for almost another hour. The offset follows the existing CodeQL publisher
    cadence; schedules remain best-effort and all merge vetoes stay mandatory.
    """
    if path.name != "dependency-governance.yml":
        return
    triggers = workflow.get("on")
    if not isinstance(triggers, dict) or set(triggers) != {
        "pull_request",
        "push",
        "schedule",
        "workflow_dispatch",
        "workflow_run",
    }:
        raise WorkflowPolicyError(f"{path}: unexpected governance reconciliation trigger")
    if triggers.get("push") != {"branches": ["main"]}:
        raise WorkflowPolicyError(f"{path}: governance push must remain main-only")
    if triggers.get("workflow_run") != {
        "workflows": ["Trusted CodeQL PR-head publication"],
        "types": ["completed"],
        "branches": ["main"],
    }:
        raise WorkflowPolicyError(f"{path}: only the trusted main publisher may wake governance")
    if triggers.get("schedule") != [{"cron": "2,12,22,32,42,52 * * * *"}]:
        raise WorkflowPolicyError(
            f"{path}: governance must reconcile every ten minutes on the trusted phase"
        )
    job = workflow.get("jobs", {}).get("govern", {})
    steps = job.get("steps", []) if isinstance(job, dict) else []
    if not isinstance(steps, list):
        raise WorkflowPolicyError(f"{path}: governance steps are not a list")
    names = [step.get("name") for step in steps if isinstance(step, dict)]
    expected_order = (
        "Authorize only exact-current-main native push wake",
        "Authenticate exact-current-main trusted publisher completion",
        "Checkout trusted default-branch governance code only",
        "Reconcile Dependabot merge authority",
    )
    if any(names.count(name) != 1 for name in expected_order):
        raise WorkflowPolicyError(f"{path}: missing or duplicated trusted main guard")
    if [names.index(name) for name in expected_order] != sorted(
        names.index(name) for name in expected_order
    ):
        raise WorkflowPolicyError(f"{path}: trusted publisher guard must precede checkout")
    push = steps[names.index(expected_order[0])]
    guard = steps[names.index(expected_order[1])]
    if push.get("id") != "push_wake" or push.get("if") != "github.event_name == 'push'":
        raise WorkflowPolicyError(f"{path}: push freshness guard identity drift")
    if guard.get("id") != "publisher_wake":
        raise WorkflowPolicyError(f"{path}: publisher freshness guard identity drift")
    wake_admission = (
        "github.event_name == 'schedule' || github.event_name == 'workflow_dispatch' || "
        "(github.event_name == 'push' && steps.push_wake.outputs.fresh == 'true') || "
        "(github.event_name == 'workflow_run' && steps.publisher_wake.outputs.fresh == 'true')"
    )
    for step_name in (
        "Checkout trusted default-branch governance code only",
        "Set up Python",
        "Validate trusted governance and recovery policy",
        "Reconcile Dependabot merge authority",
    ):
        if names.count(step_name) != 1:
            raise WorkflowPolicyError(f"{path}: missing or repeated privileged step {step_name}")
        if steps[names.index(step_name)].get("if") != wake_admission:
            raise WorkflowPolicyError(f"{path}: {step_name} bypasses current-main attestation")
    push_command = push.get("run", "")
    for fragment in (
        'test "$GITHUB_REF" = "refs/heads/main"',
        '[[ "$live_main" =~ ^[0-9a-f]{40}$ ]]',
        'if ! test "$live_main" = "$GITHUB_SHA"; then',
        'echo "fresh=false" >> "$GITHUB_OUTPUT"',
        'echo "fresh=true" >> "$GITHUB_OUTPUT"',
        "exit 0",
    ):
        if not isinstance(push_command, str) or push_command.count(fragment) != 1:
            raise WorkflowPolicyError(f"{path}: push stale-wake check drift")
    if push_command.index('echo "fresh=true"') < push_command.index('if ! test "$live_main"'):
        raise WorkflowPolicyError(f"{path}: push authorizes before freshness")
    if guard.get("if") != "github.event_name == 'workflow_run'":
        raise WorkflowPolicyError(f"{path}: trusted publisher guard must run for every wake")
    if guard.get("env") != {"GH_TOKEN": "${{ github.token }}"}:
        raise WorkflowPolicyError(f"{path}: publisher provenance guard must use only GITHUB_TOKEN")
    command = guard.get("run", "")
    for fragment in (
        'test "$GITHUB_REF" = "refs/heads/main"',
        '[[ "$live_main" =~ ^[0-9a-f]{40}$ ]]',
        'if ! test "$live_main" = "$GITHUB_SHA"; then',
        'echo "fresh=false" >> "$GITHUB_OUTPUT"',
        'echo "fresh=true" >> "$GITHUB_OUTPUT"',
        "exit 0",
        "actions/workflows/codeql-pr-publisher.yml",
        "publisher_run=",
        "actions/runs/${publisher_run}",
        ".workflow_id == $publisher_id",
        '.status == "completed" and .conclusion == "success"',
        '.head_branch == "main" and .head_sha == $main',
        ".repository.full_name == $repo",
    ):
        if command.count(fragment) != 1:
            raise WorkflowPolicyError(f"{path}: exact publisher provenance check drift")
    if command.index('echo "fresh=true"') < command.index("actions/runs/"):
        raise WorkflowPolicyError(f"{path}: publisher authorizes before verified completion")
    admission = steps[names.index(expected_order[3])].get("run", "")
    if "schedule|workflow_dispatch|push|workflow_run) args+=(--allow-merge)" not in admission:
        raise WorkflowPolicyError(f"{path}: authenticated publisher wake lost merge admission")


def validate_workflow(path: Path) -> None:
    workflow = _load_workflow(path)
    if not isinstance(workflow.get("name"), str) or not workflow["name"].strip():
        raise WorkflowPolicyError(f"{path}: workflow must declare a non-empty name")
    if "on" not in workflow:
        raise WorkflowPolicyError(f"{path}: workflow must declare an on trigger")

    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        raise WorkflowPolicyError(f"{path}: workflow must declare at least one job")

    _validate_codeql_fork_contract(workflow, path=path)
    _validate_codeql_pr_publication_contract(workflow, path=path)
    _validate_native_pr_codeql_premerge_contract(workflow, path=path)
    _validate_scorecard_read_contract(workflow, path=path)
    _validate_dependabot_reconciliation_contract(workflow, path=path)
    _validate_permissions(workflow, path=path)

    graph: dict[str, tuple[str, ...]] = {}
    job_ids = set(jobs)
    if not all(isinstance(job_id, str) and job_id for job_id in job_ids):
        raise WorkflowPolicyError(f"{path}: every job id must be a non-empty string")

    for job_id, job in jobs.items():
        if not isinstance(job, dict):
            raise WorkflowPolicyError(f"{path}: job {job_id!r} must be a mapping")
        dependencies = _needs(job.get("needs"), path=path, job_id=job_id)
        for dependency in dependencies:
            if dependency not in job_ids:
                raise WorkflowPolicyError(
                    f"{path}: job {job_id!r} needs unknown job {dependency!r}"
                )
            if dependency == job_id:
                raise WorkflowPolicyError(f"{path}: job {job_id!r} cannot need itself")
        if path.name == "security.yml" and job_id == "security-incident":
            if dependencies != ("security-gate",):
                raise WorkflowPolicyError(
                    f"{path}: issue-only security incident must depend on the fail-closed security gate"
                )
            steps = job.get("steps", [])
            if not isinstance(steps, list) or len(steps) != 1:
                raise WorkflowPolicyError(
                    f"{path}: issue-only security incident must use exactly one reviewed action"
                )
            step = steps[0]
            if (
                not isinstance(step, dict)
                or step.get("uses")
                != "actions/github-script@3a2844b7e9c422d3c10d287c895573f7108da1b3"
                or step.get("env", {}).get("GATE_RESULT") != "${{ needs.security-gate.result }}"
            ):
                raise WorkflowPolicyError(
                    f"{path}: incident must use the pinned script and authentic gate result"
                )
            incident_script = step.get("with", {}).get("script")
            if not isinstance(incident_script, str):
                raise WorkflowPolicyError(f"{path}: incident script is missing")
            for clause in (
                "github.rest.git.getRef({ owner, repo, ref: 'heads/main' })",
                "main.data.object.sha !== context.sha",
                "String(item.body || '').includes(marker)",
                "!item.pull_request",
                "matching.length > 1",
                "process.env.GATE_RESULT !== 'success'",
            ):
                if clause not in incident_script:
                    raise WorkflowPolicyError(
                        f"{path}: incident lost its exact-main, dedupe, or gate-proof contract"
                    )
        graph[job_id] = dependencies

        if "uses" in job:
            _validate_uses(job["uses"], path=path, location=f"job {job_id!r}")
        if "runs-on" in job:
            _validate_runner(job["runs-on"], path=path, job_id=job_id)

        steps = job.get("steps", [])
        if not isinstance(steps, list):
            raise WorkflowPolicyError(f"{path}: job {job_id!r} steps must be a list")
        for index, step in enumerate(steps):
            if not isinstance(step, dict):
                raise WorkflowPolicyError(f"{path}: job {job_id!r} step {index} must be a mapping")
            if "uses" in step:
                _validate_uses(
                    step["uses"],
                    path=path,
                    location=f"job {job_id!r} step {index}",
                )

    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(job_id: str) -> None:
        if job_id in visited:
            return
        if job_id in visiting:
            raise WorkflowPolicyError(
                f"{path}: job dependency graph contains a cycle at {job_id!r}"
            )
        visiting.add(job_id)
        for dependency in graph[job_id]:
            visit(dependency)
        visiting.remove(job_id)
        visited.add(job_id)

    for job_id in graph:
        visit(job_id)


def validate_workflows(paths: Iterable[Path]) -> tuple[Path, ...]:
    checked = tuple(sorted(paths))
    if not checked:
        raise WorkflowPolicyError("no GitHub Actions workflows were found")
    for path in checked:
        validate_workflow(path)
    return checked


def _self_test_governance_wake_execution(workflow_path: Path, root: Path) -> None:
    """Exercise the actual shell preflights with mocked read-only GitHub API output."""
    import json
    import os

    if sys.platform == "win32":
        return  # The guarded workflows run on Ubuntu's bash/jq environment.

    workflow = _load_workflow(workflow_path)
    steps = workflow["jobs"]["govern"]["steps"]
    scripts = {
        "push": next(
            item["run"]
            for item in steps
            if item.get("name") == "Authorize only exact-current-main native push wake"
        ),
        "workflow_run": next(
            item["run"]
            for item in steps
            if item.get("name") == "Authenticate exact-current-main trusted publisher completion"
        ),
    }

    mock = root / "gh"
    mock.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "route = sys.argv[2]\n"
        "if route.endswith('/git/ref/heads/main'):\n"
        "    print(os.environ['TEST_CURRENT_MAIN'])\n"
        "elif route.endswith('/actions/workflows/codeql-pr-publisher.yml'):\n"
        "    print('12')\n"
        "elif route.endswith('/actions/runs/13'):\n"
        "    print(os.environ['TEST_PUBLISHER_RUN'])\n"
        "else:\n"
        "    raise SystemExit('unauthorized mock GitHub route: ' + route)\n",
        encoding="utf-8",
    )
    mock.chmod(0o700)

    subject = "a" * 40
    repository = "portyu9/qa-automation-ai-agent-evals"
    canonical = {
        "workflow_id": 12,
        "name": "Trusted CodeQL PR-head publication",
        "status": "completed",
        "conclusion": "success",
        "head_branch": "main",
        "head_sha": subject,
        "repository": {"full_name": repository},
        "event": "workflow_dispatch",
    }

    cases = (
        ("fresh-push", "push", subject, canonical, "fresh=true\n", "refs/heads/main"),
        ("superseded-push", "push", "b" * 40, canonical, "fresh=false\n", "refs/heads/main"),
        ("fresh-publisher", "workflow_run", subject, canonical, "fresh=true\n", "refs/heads/main"),
        (
            "superseded-publisher",
            "workflow_run",
            "b" * 40,
            canonical,
            "fresh=false\n",
            "refs/heads/main",
        ),
        (
            "forged-publisher-id",
            "workflow_run",
            subject,
            {**canonical, "workflow_id": 14},
            None,
            "refs/heads/main",
        ),
        (
            "forged-publisher-repository",
            "workflow_run",
            subject,
            {**canonical, "repository": {"full_name": "attacker/other"}},
            None,
            "refs/heads/main",
        ),
        ("malformed-live-ref", "push", "not-a-sha", canonical, None, "refs/heads/main"),
        ("invalid-trigger-ref", "push", subject, canonical, None, "refs/heads/untrusted"),
    )
    event_file = root / "publisher-event.json"
    event_file.write_text('{"workflow_run":{"id":13}}', encoding="utf-8")

    for name, event, live_main, publisher, expected, ref in cases:
        output = root / f"{name}.output"
        env = dict(os.environ)
        env.update(
            {
                "PATH": f"{root}{os.pathsep}{os.environ.get('PATH', '')}",
                "GITHUB_REPOSITORY": repository,
                "GITHUB_REF": ref,
                "GITHUB_SHA": subject,
                "GITHUB_WORKFLOW_REF": (
                    f"{repository}/.github/workflows/dependency-governance.yml@refs/heads/main"
                ),
                "GITHUB_EVENT_NAME": event,
                "GITHUB_EVENT_PATH": str(event_file),
                "GITHUB_OUTPUT": str(output),
                "GH_TOKEN": "offline-read-only-fixture",
                "TEST_CURRENT_MAIN": live_main,
                "TEST_PUBLISHER_RUN": json.dumps(publisher),
            }
        )
        finished = subprocess.run(
            ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", scripts[event]],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        emitted = output.read_text(encoding="utf-8") if output.is_file() else ""
        if expected is None:
            passed = finished.returncode != 0 and "fresh=true" not in emitted
        else:
            passed = finished.returncode == 0 and emitted == expected
        if not passed:
            raise WorkflowPolicyError(
                f"live governance shell preflight {name} violated its exact acceptance contract: "
                f"exit={finished.returncode}, output={emitted!r}, stderr={finished.stderr[-500:]!r}"
            )


def _self_test() -> None:
    with tempfile.TemporaryDirectory(prefix="workflow-policy-") as directory:
        root = Path(directory)
        good = root / "good.yml"
        good.write_text(
            """
name: Good
on:
  pull_request:
permissions:
  contents: read
jobs:
  lint:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
  test:
    needs: lint
    runs-on: ubuntu-24.04
    steps:
      - run: python -m pytest
""".lstrip(),
            encoding="utf-8",
        )
        validate_workflow(good)
        # Treat the actual trusted governance workflow as a positive fixture.
        # Individually reject hourly drift, wildcard pushes, and privileged PR triggers.
        source_governance = (WORKFLOW_DIR / "dependency-governance.yml").read_text(encoding="utf-8")
        candidate_governance = root / "dependency-governance.yml"
        candidate_governance.write_text(source_governance, encoding="utf-8")
        validate_workflow(candidate_governance)
        _self_test_governance_wake_execution(candidate_governance, root)
        governance_mutations = (
            (
                "      github.ref == 'refs/heads/main' &&",
                "      github.ref == 'refs/heads/topic' &&",
            ),
            (
                "    - cron: '2,12,22,32,42,52 * * * *'",
                "    - cron: '17 * * * *'",
            ),
            ("  push:\n    branches: [main]", "  push:\n    branches: ['*']"),
            ("  workflow_dispatch:", "  pull_request_target:"),
            (
                '    workflows: ["Trusted CodeQL PR-head publication"]',
                '    workflows: ["CodeQL"]',
            ),
            (".workflow_id == $publisher_id", ".workflow_id != $publisher_id"),
            (
                '.head_branch == "main" and .head_sha == $main',
                '.head_branch == "main" and .head_sha != $main',
            ),
            (
                "steps.publisher_wake.outputs.fresh == 'true'",
                "steps.publisher_wake.outputs.fresh == 'false'",
            ),
            (
                "steps.push_wake.outputs.fresh == 'true'",
                "steps.push_wake.outputs.fresh == 'false'",
            ),
            (
                'echo "fresh=true" >> "$GITHUB_OUTPUT"',
                'echo "fresh=true" >> "$GITHUB_STEP_SUMMARY"',
            ),
        )
        for original, unsafe in governance_mutations:
            expected_count = (
                4
                if "steps." in original and "outputs.fresh" in original
                else 2
                if original.startswith('echo "fresh=true"')
                else 1
            )
            if source_governance.count(original) != expected_count:
                raise WorkflowPolicyError("governance negative-test fixture drift")
            candidate_governance.write_text(
                source_governance.replace(original, unsafe), encoding="utf-8"
            )
            try:
                validate_workflow(candidate_governance)
            except WorkflowPolicyError:
                continue
            raise WorkflowPolicyError("governance schedule or authority drift accepted")

        # An issue-only security reconciler can run after a failed current-main
        # gate, but must never receive branch, scanner or PR write authority.
        source_security = (WORKFLOW_DIR / "security.yml").read_text(encoding="utf-8")
        candidate_security = root / "security.yml"
        candidate_security.write_text(source_security, encoding="utf-8")
        validate_workflow(candidate_security)
        security_mutations = (
            (
                "      issues: write",
                "      contents: write",
            ),
            (
                "      issues: write",
                "      actions: write",
            ),
            (
                "    if: always() && (github.event_name == 'schedule' || github.event_name == 'push')",
                "    if: always()",
            ),
            (
                "    if: always() && (github.event_name == 'schedule' || github.event_name == 'push')",
                "    if: always() && github.event_name == 'pull_request'",
            ),
            (
                "    needs: [security-gate]",
                "    needs: [security-scan]",
            ),
            (
                "main.data.object.sha !== context.sha",
                "main.data.object.sha === context.sha",
            ),
            (
                "matching.length > 1",
                "matching.length > 99",
            ),
        )
        for original, unsafe in security_mutations:
            if source_security.count(original) != 1:
                raise WorkflowPolicyError("security incident negative fixture drift")
            candidate_security.write_text(
                source_security.replace(original, unsafe), encoding="utf-8"
            )
            try:
                validate_workflow(candidate_security)
            except WorkflowPolicyError:
                continue
            raise WorkflowPolicyError("security incident privilege or gate mutation accepted")

        # The actual pinned CodeQL workflow is a validated positive fixture;
        # each one-line trust regression must fail independently.
        source_codeql = (WORKFLOW_DIR / "codeql.yml").read_text(encoding="utf-8")
        candidate_codeql = root / "codeql.yml"
        candidate_codeql.write_text(source_codeql, encoding="utf-8")
        validate_workflow(candidate_codeql)
        changes = (
            (
                "  scanner-policy:\n",
                "  scanner-policy:\n    if: github.event_name != 'pull_request'\n",
            ),
            (
                "    needs: scanner-policy\n",
                "    needs: bogus-job\n",
            ),
            (
                "      - name: Validate scanner coverage in isolated read-only job\n",
                "      - name: Validate scanner coverage in isolated read-only job\n        if: false\n",
            ),
            (
                "        run: python3 .github/scripts/validate_security_stack.py\n",
                "        run: echo pretend-scanner-veto\n",
            ),
            (
                "          python3 .github/scripts/validate_codeql_sarif_selfcheck.py\n",
                "          python3 .github/scripts/validate_codeql_sarif_selfcheck.py\n          python3 .github/scripts/validate_security_stack.py\n",
            ),
            (
                "    permissions:\n      actions: read",
                "    if: github.event_name != 'pull_request'\n    permissions:\n      actions: read",
            ),
            (
                "  pull_request:\n",
                "  pull_request_target:\n",
            ),
            (
                "          upload: never",
                "          upload: always",
            ),
            (
                "      - name: Enforce zero CodeQL alerts\n",
                "      - name: Enforce zero CodeQL alerts\n        if: github.event_name != 'pull_request'\n",
            ),
            (
                'run: python3 .github/scripts/validate_codeql_sarif.py "$SARIF_DIR"',
                "run: echo pretend-sarif-gate",
            ),
            (
                "      - name: Checkout exact analysis subject\n        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n        with:\n          persist-credentials: false",
                "      - name: Checkout exact analysis subject\n        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n        with:\n          persist-credentials: true",
            ),
            (
                "      - name: Analyze\n",
                "      - name: Analyze\n        if: github.event_name != 'pull_request'\n",
            ),
            (
                "      security-events: read",
                "      security-events: write",
            ),
            (
                "    needs: codeql\n",
                "    needs: missing\n",
            ),
            (
                "    if: github.event_name != 'pull_request' && github.ref == 'refs/heads/main' && needs.codeql.result == 'success'",
                "    if: github.event_name != 'pull_request'",
            ),
            (
                "          path: reports/security/codeql-source\n",
                "          path: reports/security/untrusted-artifact\n",
            ),
            (
                "      - name: Reverify retained CodeQL zero-alert evidence\n",
                "      - name: Reverify retained CodeQL zero-alert evidence\n        if: false\n",
            ),
            (
                "run: python3 .github/scripts/validate_codeql_sarif.py reports/security/codeql-source",
                "run: echo pretend-publisher-gate",
            ),
            (
                "      - name: Upload verified CodeQL SARIF to Code Scanning\n",
                "      - name: Upload verified CodeQL SARIF to Code Scanning\n        if: false\n",
            ),
        )
        for original, malicious in changes:
            if source_codeql.count(original) != 1:
                raise WorkflowPolicyError("CodeQL negative-test fixture drift")
            candidate_codeql.write_text(
                source_codeql.replace(original, malicious), encoding="utf-8"
            )
            try:
                validate_workflow(candidate_codeql)
            except WorkflowPolicyError:
                continue
            raise WorkflowPolicyError("fork CodeQL privilege or bypass mutation was accepted")

        source_pr_publisher = (WORKFLOW_DIR / "codeql-pr-publisher.yml").read_text(encoding="utf-8")
        candidate_pr_publisher = root / "codeql-pr-publisher.yml"
        candidate_pr_publisher.write_text(source_pr_publisher, encoding="utf-8")
        validate_workflow(candidate_pr_publisher)
        subprocess.run(
            [
                sys.executable,
                str(ROOT / ".github/scripts/verify_codeql_pr_publication.py"),
                "--self-test",
            ],
            check=True,
            timeout=15,
        )
        publisher_mutations = (
            ("          ref: ${{ github.sha }}\n", "          ref: main\n"),
            (
                "          TRUSTED_MAIN_SHA: ${{ github.sha }}\n"
                "        run: python3 trusted/.github/scripts/verify_codeql_pr_publication.py --discover",
                "          TRUSTED_MAIN_SHA: ${{ github.head_ref }}\n"
                "        run: python3 trusted/.github/scripts/verify_codeql_pr_publication.py --discover",
            ),
            ("          persist-credentials: false", "          persist-credentials: true"),
            ("      security-events: write", "      contents: write"),
            ("          digest-mismatch: error", "          digest-mismatch: warn"),
            ("  push:\n    branches: [main]", "  pull_request:\n    branches: [main]"),
            ("  push:\n    branches: [main]", "  push:\n    branches: ['*']"),
            ('    - cron: "7,17,27,37,47,57 * * * *"', '    - cron: "*/10 * * * *"'),
            ('    - cron: "7,17,27,37,47,57 * * * *"', '    - cron: "* * * * *"'),
            ("  workflow_dispatch:", "  pull_request_target:"),
            ("    workflows: [CodeQL]", "    workflows: [CI]"),
            ("    types: [completed]", "    types: [requested]"),
            (
                "        run: python3 trusted/.github/scripts/verify_codeql_pr_publication.py --discover",
                "        run: echo bypass",
            ),
            (
                "        run: python3 trusted/.github/scripts/verify_codeql_pr_publication.py --revalidate-target",
                "        run: echo skip-final-revalidation",
            ),
            (
                "          EXPECTED_HEAD_SHA: ${{ steps.provenance.outputs.head_sha }}",
                "          EXPECTED_HEAD_SHA: ${{ github.sha }}",
            ),
            (
                "          EXPECTED_ARTIFACT_DIGEST: ${{ steps.provenance.outputs.artifact_digest }}",
                "          EXPECTED_ARTIFACT_DIGEST: ${{ github.sha }}",
            ),
            (
                "      - name: Reauthenticate exact live target after download before privileged upload\n"
                "        if: steps.provenance.outputs.has_target == 'true'",
                "      - name: Reauthenticate exact live target after download before privileged upload\n"
                "        if: false",
            ),
            (
                "      - name: Publish authentic PR-head CodeQL result\n        if: steps.provenance.outputs.has_target == 'true'",
                "      - name: Publish authentic PR-head CodeQL result\n        if: always()",
            ),
            (
                "          run-id: ${{ steps.provenance.outputs.run_id }}",
                "          run-id: ${{ github.run_id }}",
            ),
            (
                "          ref: refs/pull/${{ steps.provenance.outputs.pr_number }}/head",
                "          ref: refs/heads/main",
            ),
            (
                "          sha: ${{ steps.provenance.outputs.head_sha }}",
                "          sha: ${{ github.sha }}",
            ),
        )
        for original, forged in publisher_mutations:
            if source_pr_publisher.count(original) != 1:
                raise WorkflowPolicyError("PR CodeQL publisher fixture drift")
            candidate_pr_publisher.write_text(
                source_pr_publisher.replace(original, forged), encoding="utf-8"
            )
            try:
                validate_workflow(candidate_pr_publisher)
            except WorkflowPolicyError:
                continue
            raise WorkflowPolicyError("trusted PR-head CodeQL publisher tamper accepted")

        # Native exact-head evidence must be mandatory in an already protected
        # context, not a new optional job or a self-declared Actions status.
        source_ci = (WORKFLOW_DIR / "ci.yml").read_text(encoding="utf-8")
        candidate_ci = root / "ci.yml"
        candidate_ci.write_text(source_ci, encoding="utf-8")
        validate_workflow(candidate_ci)
        native_mutations = (
            (
                "      security-events: read\n",
                "      security-events: write\n",
            ),
            (
                "      - name: Require authentic native CodeQL success on live PR head\n"
                "        if: github.event_name == 'pull_request'",
                "      - name: Require authentic native CodeQL success on live PR head\n"
                "        if: false",
            ),
            (
                "      - name: Self-test native PR-head CodeQL qualification\n"
                "        run: python .github/scripts/verify_native_pr_codeql.py --self-test",
                "      - name: Self-test native PR-head CodeQL qualification\n"
                "        run: echo 'pretend native scanner'",
            ),
            (
                "          SUBJECT_SHA: ${{ github.event.pull_request.head.sha }}",
                "          SUBJECT_SHA: ${{ github.sha }}",
            ),
            (
                "          PR_NUMBER: ${{ github.event.pull_request.number }}",
                "          PR_NUMBER: 1",
            ),
            (
                "      - name: Require authentic native CodeQL success on live PR head\n",
                "      - name: Require authentic native CodeQL success on live PR head\n"
                "        continue-on-error: true\n",
            ),
        )
        for original, malicious in native_mutations:
            if source_ci.count(original) != 1:
                raise WorkflowPolicyError("native CodeQL premerge negative fixture drift")
            candidate_ci.write_text(source_ci.replace(original, malicious), encoding="utf-8")
            try:
                validate_workflow(candidate_ci)
            except WorkflowPolicyError:
                continue
            raise WorkflowPolicyError("native CodeQL premerge bypass was accepted")

        # Mutation-test the last (Security) protected-gate step separately.
        # A 3-minute window can time out after legitimate queue delay; accept
        # only authentic completed-success within the explicit 15-minute bound.
        security_marker = (
            "      - name: Require independent exact-subject Security workflow and job success\n"
        )
        if source_ci.count(security_marker) != 1:
            raise WorkflowPolicyError("independent Security gate fixture drift")
        security_prefix, security_tail = source_ci.split(security_marker)
        security_mutations = (
            ("--attempts 90", "--attempts 1"),
            ("--delay-seconds 10", "--delay-seconds 0"),
            ("--workflow security", "--workflow codeql"),
            ('--subject-sha "$SUBJECT_SHA"', '--subject-sha "$GITHUB_SHA"'),
            ("TRIGGER_EVENT: ${{ github.event_name }}", "TRIGGER_EVENT: hardcoded"),
        )
        for original, malicious in security_mutations:
            if security_tail.count(original) != 1:
                raise WorkflowPolicyError("Security queue-window negative fixture drift")
            candidate_ci.write_text(
                security_prefix + security_marker + security_tail.replace(original, malicious),
                encoding="utf-8",
            )
            try:
                validate_workflow(candidate_ci)
            except WorkflowPolicyError:
                continue
            raise WorkflowPolicyError("post-merge Security evidence veto weakening accepted")

        # A Scorecard run with no read access to checks can produce misleading
        # 0/N SAST history; disallow that invisible regression (and new writes).
        source_scorecard = (WORKFLOW_DIR / "security-scorecard.yml").read_text(encoding="utf-8")
        candidate_scorecard = root / "security-scorecard.yml"
        candidate_scorecard.write_text(source_scorecard, encoding="utf-8")
        validate_workflow(candidate_scorecard)
        scorecard_mutations = (
            ("      checks: read", "      checks: none"),
            ("      checks: read", "      checks: write"),
            ("      issues: read", "      issues: none"),
            ("      pull-requests: read", "      pull-requests: none"),
            ("      security-events: write", "      security-events: read"),
            ("  push:\n    branches: [main]", "  pull_request:\n    branches: [main]"),
        )
        for original, malicious in scorecard_mutations:
            if source_scorecard.count(original) != 1:
                raise WorkflowPolicyError("Scorecard read-scope negative-test fixture drift")
            candidate_scorecard.write_text(
                source_scorecard.replace(original, malicious), encoding="utf-8"
            )
            try:
                validate_workflow(candidate_scorecard)
            except WorkflowPolicyError:
                continue
            raise WorkflowPolicyError(
                "Scorecard read visibility or privilege boundary mutation accepted"
            )

        fixtures = {
            "dangling.yml": """
name: Dangling
on: workflow_dispatch
jobs:
  test:
    needs: missing
    runs-on: ubuntu-24.04
    steps: []
""",
            "cycle.yml": """
name: Cycle
on: workflow_dispatch
jobs:
  one:
    needs: two
    runs-on: ubuntu-24.04
    steps: []
  two:
    needs: one
    runs-on: ubuntu-24.04
    steps: []
""",
            "unpinned.yml": """
name: Unpinned
on: workflow_dispatch
jobs:
  test:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@main
""",
            "floating-runner.yml": """
name: Floating
on: workflow_dispatch
jobs:
  test:
    runs-on: ubuntu-latest
    steps: []
""",
            "duplicate.yml": """
name: Duplicate
on: workflow_dispatch
jobs:
  test:
    runs-on: ubuntu-24.04
    runs-on: ubuntu-22.04
    steps: []
""",
        }
        fixtures.update(
            {
                "workflow-wide-write.yml": """
name: Unsafe workflow token
on: workflow_dispatch
permissions:
  contents: write
jobs:
  test:
    runs-on: ubuntu-24.04
    steps: []
""",
                "unapproved-job-write.yml": """
name: Unsafe job token
on: workflow_dispatch
permissions:
  contents: read
jobs:
  test:
    permissions:
      contents: write
    runs-on: ubuntu-24.04
    steps: []
""",
            }
        )
        trusted_release = root / "publish-release.yml"
        trusted_release.write_text(
            """name: Trusted release
on:
  repository_dispatch:
permissions:
  contents: read
jobs:
  publish:
    if: github.ref == 'refs/heads/main'
    permissions:
      contents: write
    runs-on: ubuntu-24.04
    steps: []
""",
            encoding="utf-8",
        )
        validate_workflow(trusted_release)
        trusted_release.write_text(
            trusted_release.read_text(encoding="utf-8").replace(
                "github.ref == 'refs/heads/main'",
                "github.event_name == 'pull_request'",
            ),
            encoding="utf-8",
        )
        try:
            validate_workflow(trusted_release)
        except WorkflowPolicyError:
            pass
        else:
            raise AssertionError("privileged release without main guard unexpectedly passed")

        for name, source in fixtures.items():
            path = root / name
            # Preserve the intended negative test rather than rejecting only a missing default.
            if "permissions:" not in source:
                source = source.replace("jobs:", "permissions:\n  contents: read\njobs:", 1)
            path.write_text(source.lstrip(), encoding="utf-8")
            try:
                validate_workflow(path)
            except WorkflowPolicyError:
                continue
            raise AssertionError(f"negative self-test fixture unexpectedly passed: {name}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        _self_test()
        print("Semantic workflow graph validator self-test passed")
        return 0

    checked = validate_workflows(WORKFLOW_DIR.glob("*.y*ml"))
    print(
        "Semantic workflow graph contract passed: "
        f"{len(checked)} workflows, immutable action refs, acyclic job dependencies"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
