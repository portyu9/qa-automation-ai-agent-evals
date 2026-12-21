"""Validate native queued controllers without weakening legacy actionlint coverage."""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
HELPER = ".github/scripts/validate_controller_queues.py"
GROUPS = {
    "dependency-governance.yml": (
        "dependency-governance-${{ github.event_name == 'pull_request' && "
        "github.event.pull_request.head.ref || 'reconcile' }}"
    ),
    "codeql-pr-publisher.yml": "trusted-codeql-pr-publisher-main",
    "dependency-lock-publisher.yml": (
        "dependency-lock-publisher-${{ github.event.workflow_run.head_branch || github.run_id }}"
    ),
}
# actionlint 1.7.12 lacks this native GitHub key. Only its exact legacy-schema diagnostic
# is excluded; the parsed semantic policy below independently validates every occurrence.
LEGACY_DIAGNOSTIC = (
    '^unexpected key "queue" for "concurrency" section[.] '
    'expected one of "cancel-in-progress", "group"$'
)
LINT_COMMAND = '"$install_dir/actionlint" -color -ignore ' + "'" + LEGACY_DIAGNOSTIC + "'"
VALIDATION_COMMANDS = (f"python {HELPER} --self-test", f"python {HELPER}")
CONTROL_PATHS = (
    HELPER,
    ".github/workflows/ci.yml",
    *(f".github/workflows/{name}" for name in GROUPS),
)


class QueuePolicyError(ValueError):
    """Queued work or its independent lint boundary has changed unexpectedly."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise QueuePolicyError(message)


class QueueLoader(yaml.SafeLoader):
    """Use GitHub boolean semantics and reject duplicate mapping keys."""


QueueLoader.yaml_implicit_resolvers = {
    key: [(tag, rule) for tag, rule in value if tag != "tag:yaml.org,2002:bool"]
    for key, value in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
QueueLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool", re.compile(r"^(?:true|false|True|False|TRUE|FALSE)$"), list("tTfF")
)


def unique_mapping(loader: QueueLoader, node: yaml.MappingNode) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node)
        require(type(key) is str, "workflow mapping keys must be strings")
        require(key not in result, f"duplicate workflow mapping key: {key}")
        result[key] = loader.construct_object(value_node)
    return result


QueueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, unique_mapping)


def load(text: str) -> dict[str, Any]:
    try:
        result = yaml.load(text, Loader=QueueLoader)
    except (yaml.YAMLError, RecursionError) as exc:
        raise QueuePolicyError("workflow YAML cannot be safely parsed") from exc
    require(type(result) is dict, "workflow root must be a mapping")
    return result


def validate_queue(name: str, document: dict[str, Any]) -> None:
    expected_group = GROUPS.get(name)
    if expected_group is not None:
        actual = document.get("concurrency")
        require(type(actual) is dict, f"{name}: root controller mutex is required")
        require(
            set(actual) == {"group", "cancel-in-progress", "queue"},
            f"{name}: controller mutex keys differ from the reviewed policy",
        )
        require(actual["group"] == expected_group, f"{name}: controller group changed")
        require(actual["cancel-in-progress"] is False, f"{name}: cancellation is forbidden")
        require(actual["queue"] == "max", f"{name}: pending work must be retained")

    def visit(value: Any, path: tuple[str, ...], active: frozenset[int]) -> None:
        if not isinstance(value, (dict, list)):
            return
        require(id(value) not in active, "recursive YAML aliases are forbidden")
        nested = active | {id(value)}
        items = value.items() if isinstance(value, dict) else enumerate(value)
        for key, child in items:
            location = (*path, str(key))
            if key == "queue":
                require(
                    expected_group is not None and location == ("concurrency", "queue"),
                    f"{name}: queue key is outside its reviewed controller policy",
                )
            visit(child, location, nested)

    visit(document, (), frozenset())


def validate_lint_boundary(ci: dict[str, Any]) -> None:
    jobs = ci.get("jobs", {})
    require(type(jobs) is dict, "CI jobs must be a mapping")
    policy = jobs.get("policy", {})
    security = jobs.get("actions-security", {})
    require(type(policy) is dict and type(security) is dict, "required CI jobs are missing")
    for job in (policy, security):
        require("if" not in job and "continue-on-error" not in job, "CI policy jobs cannot skip")
    require(security.get("needs") == "policy", "actionlint must depend on successful queue policy")
    steps = policy.get("steps", [])
    require(type(steps) is list, "policy steps must be a list")
    for command in VALIDATION_COMMANDS:
        matches = [step for step in steps if isinstance(step, dict) and step.get("run") == command]
        require(len(matches) == 1, "queue policy and adversarial tests must execute exactly once")
        require(
            "if" not in matches[0] and "continue-on-error" not in matches[0],
            "queue validation cannot be skipped or allowed to fail",
        )
    security_steps = security.get("steps", [])
    require(type(security_steps) is list, "Actions security steps must be a list")
    matches = [
        step
        for step in security_steps
        if isinstance(step, dict) and step.get("name") == "Install hash-verified actionlint"
    ]
    require(len(matches) == 1, "exact hash-verified actionlint step is required")
    step = matches[0]
    require(
        "if" not in step and "continue-on-error" not in step,
        "actionlint cannot skip or fail open",
    )
    command = step.get("run", "")
    require(type(command) is str, "actionlint script must be text")
    lines = [line.strip() for line in command.splitlines()]
    require(
        lines and lines[0] == "set -euo pipefail",
        "actionlint must retain strict shell failure",
    )
    calls = [line for line in lines if line.startswith('"$install_dir/actionlint"')]
    require(
        calls == ['"$install_dir/actionlint" -version', LINT_COMMAND],
        "actionlint must scan full source with only the exact reviewed legacy diagnostic exclusion",
    )
    require(
        "set +e" not in command and "||" not in command,
        "actionlint errors cannot be swallowed",
    )
    for job in jobs.values():
        if not isinstance(job, dict):
            continue
        for other in job.get("steps", []):
            if not isinstance(other, dict):
                continue
            for line in str(other.get("run", "")).splitlines():
                if "-ignore" in line:
                    require(
                        other is step and line.strip() == LINT_COMMAND,
                        "no other lint diagnostic exclusion is authorized",
                    )


def validate_protection(policy: Any, governance: dict[str, Any]) -> None:
    require(type(policy) is dict, "governance policy must be an object")
    protected = policy.get("manualReviewPaths", [])
    events = governance.get("on", {})
    require(type(events) is dict, "governance events must be a mapping")
    pull_request = events.get("pull_request", {})
    require(type(pull_request) is dict, "governance PR trigger must be a mapping")
    watched = pull_request.get("paths", [])
    for value in (protected, watched):
        require(type(value) is list, "protected and watched paths must be explicit lists")
        require(all(type(path) is str for path in value), "control paths must be strings")
        require(len(set(value)) == len(value), "duplicate control paths are not reviewed")
    for path in CONTROL_PATHS:
        require(
            path in protected and path in watched,
            f"queue control source is not protected/watched: {path}",
        )


def validate_repository(root: Path) -> None:
    directory = root / ".github" / "workflows"
    require(not directory.is_symlink(), "workflow directory cannot be aliased")
    paths = sorted((*directory.glob("*.yml"), *directory.glob("*.yaml")))
    require(bool(paths), "workflow inventory is empty")
    documents: dict[str, dict[str, Any]] = {}
    for path in paths:
        require(path.is_file() and not path.is_symlink(), "workflow source cannot be aliased")
        require(path.name not in documents, "workflow identity is duplicated")
        document = load(path.read_text(encoding="utf-8"))
        validate_queue(path.name, document)
        documents[path.name] = document
    require(set(GROUPS).issubset(documents), "a reviewed controller is missing")
    require("ci.yml" in documents, "required CI workflow is missing")
    validate_lint_boundary(documents["ci.yml"])
    policy_path = root / ".github" / "dependency-governance.json"
    require(not policy_path.is_symlink(), "governance policy cannot be aliased")
    policy = json.loads(policy_path.read_text(encoding="utf-8"))
    validate_protection(policy, documents["dependency-governance.yml"])


class QueueTests(unittest.TestCase):
    def test_exact_policies_and_boolean_semantics(self) -> None:
        for name, group in GROUPS.items():
            document = {
                "on": {"push": {}},
                "concurrency": {"group": group, "cancel-in-progress": False, "queue": "max"},
            }
            validate_queue(name, load(yaml.safe_dump(document)))
        validate_queue(
            "ordinary.yml",
            load("on: push\nconcurrency:\n  group: read-only\n  cancel-in-progress: true\n"),
        )

    def test_each_controller_rejects_authority_and_retention_drift(self) -> None:
        for name, group in GROUPS.items():
            good = {"group": group, "cancel-in-progress": False, "queue": "max"}
            for key, replacement in (
                ("group", group + "-parallel"),
                ("cancel-in-progress", True),
                ("cancel-in-progress", 0),
                ("cancel-in-progress", "false"),
                ("queue", "single"),
                ("queue", 100),
            ):
                bad = {**good, key: replacement}
                with (
                    self.subTest(workflow=name, key=key, replacement=replacement),
                    self.assertRaises(QueuePolicyError),
                ):
                    validate_queue(name, {"concurrency": bad})
            for key in good:
                bad = {k: v for k, v in good.items() if k != key}
                with self.subTest(workflow=name, omitted=key), self.assertRaises(QueuePolicyError):
                    validate_queue(name, {"concurrency": bad})
            with self.assertRaises(QueuePolicyError):
                validate_queue(name, {"concurrency": {**good, "hidden": "max"}})

    def test_duplicate_hidden_nested_and_recursive_keys_fail_closed(self) -> None:
        for text in (
            "concurrency: {}\nconcurrency: {}\n",
            "concurrency:\n  queue: max\n  'queue': single\n",
            "queue: max\n",
            "jobs:\n  bypass:\n    concurrency:\n      queue: max\n",
            "payload: &cycle\n  nested: *cycle\n",
        ):
            with self.subTest(text=text), self.assertRaises(QueuePolicyError):
                validate_queue("ordinary.yml", load(text))
        name = "codeql-pr-publisher.yml"
        prefix = (
            "concurrency: &policy\n  group: trusted-codeql-pr-publisher-main\n"
            "  cancel-in-progress: false\n  queue: max\n"
        )
        with self.assertRaises(QueuePolicyError):
            validate_queue(name, load(prefix + "shadow: *policy\n"))
        with self.assertRaises(QueuePolicyError):
            validate_queue(name, load(prefix.replace("queue: max", "'queue': single")))

    @staticmethod
    def ci_fixture() -> dict[str, Any]:
        return {
            "jobs": {
                "policy": {"steps": [{"run": command} for command in VALIDATION_COMMANDS]},
                "actions-security": {
                    "needs": "policy",
                    "steps": [
                        {
                            "name": "Install hash-verified actionlint",
                            "run": (
                                'set -euo pipefail\n"$install_dir/actionlint" -version\n'
                                + LINT_COMMAND
                                + "\n"
                            ),
                        }
                    ],
                },
            }
        }

    def test_exact_legacy_diagnostic_keeps_other_lint_errors(self) -> None:
        validate_lint_boundary(self.ci_fixture())
        literal = (
            'unexpected key "queue" for "concurrency" section. '
            'expected one of "cancel-in-progress", "group"'
        )
        self.assertIsNotNone(re.fullmatch(LEGACY_DIAGNOSTIC, literal))
        for changed in (
            literal + " extra",
            literal.replace('"queue"', '"other"'),
            literal.replace('"concurrency"', '"permissions"'),
            "unexpected key queue",
            "invalid value max",
        ):
            self.assertIsNone(re.fullmatch(LEGACY_DIAGNOSTIC, changed))

    def test_lint_coverage_and_prerequisite_mutations_are_rejected(self) -> None:
        good = self.ci_fixture()
        variants = []
        for before, after in (
            (LEGACY_DIAGNOSTIC, ".*"),
            (LINT_COMMAND, LINT_COMMAND + " || true"),
            ("set -euo pipefail", "set +e"),
            (LINT_COMMAND, '"$install_dir/actionlint" -color'),
        ):
            bad = copy.deepcopy(good)
            step = bad["jobs"]["actions-security"]["steps"][0]
            step["run"] = step["run"].replace(before, after)
            variants.append(bad)
        for job, key, value in (
            ("policy", "if", "false"),
            ("actions-security", "continue-on-error", True),
            ("actions-security", "needs", []),
        ):
            bad = copy.deepcopy(good)
            bad["jobs"][job][key] = value
            variants.append(bad)
        bad = copy.deepcopy(good)
        bad["jobs"]["policy"]["steps"].pop()
        variants.append(bad)
        bad = copy.deepcopy(good)
        bad["jobs"]["policy"]["steps"][0]["if"] = "false"
        variants.append(bad)
        bad = copy.deepcopy(good)
        bad["jobs"]["actions-security"]["steps"].append({"run": "actionlint -ignore .*"})
        variants.append(bad)
        for index, bad in enumerate(variants):
            with self.subTest(index=index), self.assertRaises(QueuePolicyError):
                validate_lint_boundary(bad)

    def test_repository_execution_and_protection_fail_closed(self) -> None:
        policy = {"manualReviewPaths": list(CONTROL_PATHS)}
        trigger = {"on": {"pull_request": {"paths": list(CONTROL_PATHS)}}}
        validate_protection(policy, trigger)
        for bad in ({}, [], {"manualReviewPaths": HELPER}, {"manualReviewPaths": [HELPER, HELPER]}):
            with self.subTest(policy=bad), self.assertRaises(QueuePolicyError):
                validate_protection(bad, trigger)
        for value in (HELPER, [HELPER], [*CONTROL_PATHS, 0], [*CONTROL_PATHS, HELPER]):
            bad_trigger = {"on": {"pull_request": {"paths": value}}}
            with self.subTest(paths=value), self.assertRaises(QueuePolicyError):
                validate_protection(policy, bad_trigger)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            workflows = root / ".github" / "workflows"
            workflows.mkdir(parents=True)
            for name, group in GROUPS.items():
                document = {
                    **trigger,
                    "concurrency": {"group": group, "cancel-in-progress": False, "queue": "max"},
                }
                (workflows / name).write_text(yaml.safe_dump(document), encoding="utf-8")
            (workflows / "ci.yml").write_text(yaml.safe_dump(self.ci_fixture()), encoding="utf-8")
            policy_path = root / ".github" / "dependency-governance.json"
            policy_path.write_text(json.dumps(policy), encoding="utf-8")
            validate_repository(root)
            policy_path.write_text(json.dumps({"manualReviewPaths": []}), encoding="utf-8")
            with self.assertRaises(QueuePolicyError):
                validate_repository(root)
            policy_path.write_text(json.dumps(policy), encoding="utf-8")
            (workflows / "codeql-pr-publisher.yml").unlink()
            with self.assertRaises(QueuePolicyError):
                validate_repository(root)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(QueueTests)
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        return 0 if result.wasSuccessful() else 1
    try:
        validate_repository(ROOT)
    except (OSError, ValueError, RecursionError) as exc:
        print(f"controller queue policy failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    print("Controller queues and the exact legacy actionlint compatibility boundary passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
