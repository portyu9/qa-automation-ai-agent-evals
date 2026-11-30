"""Authenticate a read-only PR CodeQL run before trusted SARIF publication.

Executed ONLY from accepted-main source in the trusted main-owned scheduled consumer.
This module neither executes nor imports any checked-out PR files.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

REPOSITORY = "portyu9/qa-automation-ai-agent-evals"
WORKFLOW_ID = 359681797
WORKFLOW_PATH = ".github/workflows/codeql.yml"
CODEQL_CATEGORY = ".github/workflows/codeql.yml:codeql-upload"
CODEQL_ANALYSIS_KEY = ".github/workflows/codeql-pr-publisher.yml:publish"
SHA = re.compile(r"^[0-9a-f]{40}$")
BRANCH = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
VENDOR_ACTIONS = frozenset(
    {
        "actions/upload-artifact",
        "actions/download-artifact",
        "actions/setup-python",
        "zizmorcore/zizmor-action",
        "pypa/gh-action-pypi-publish",
        "github/codeql-action/init",
        "github/codeql-action/analyze",
        "github/codeql-action/upload-sarif",
        "ossf/scorecard-action",
    }
)
VENDOR_PATH = re.compile(
    r"^/repos/(actions/(?:upload-artifact|download-artifact|setup-python)"
    r"|github/codeql-action|ossf/scorecard-action|zizmorcore/zizmor-action"
    r"|pypa/gh-action-pypi-publish)/"
    r"(?:git/ref/tags/v\d+(?:\.\d+){1,2}|git/tags/[0-9a-f]{40}|commits/[0-9a-f]{40})$"
)
_ACTION_CHANGE = re.compile(
    r"^\s*(?:-\s+)?uses:\s+(?P<action>[a-z0-9_.-]+/[a-z0-9_./-]+)"
    r"@(?P<sha>[0-9a-f]{40})(?:\s+#\s+(?:v(?P<version>\d+(?:\.\d+){0,2})"
    r"|(?P<release>release/v1 \d{4}-\d{2}-\d{2})))?\s*$"
)

SAFE_PRODUCER_FILES = (
    WORKFLOW_PATH,
    ".github/scripts/validate_codeql_sarif.py",
    ".github/scripts/validate_codeql_sarif_selfcheck.py",
    ".github/scripts/validate_security_stack.py",
)

# A single reviewed migration from candidate-executed scanner-policy code to
# an isolated, read-only policy job. The grant expires automatically once the
# accepted main producer file blobs change; it is not a generic owner bypass.
SCANNER_ISOLATION_MIGRATION = {
    "pr": 459,
    "branch": "fix/dependency-review-action-pin-contract-20261130",
    "author": "portyu9",
    "author_id": 35150859,
    "producer_blobs": {
        WORKFLOW_PATH: (
            "583cdf731ce8a86dbf1bc31a2f52686b21ae4ba1",
            "492dd00786d1ffe5612c1792cb4c37946a666396",
        ),
        ".github/scripts/validate_security_stack.py": (
            "f755168b966a9f5ded03351d7c2e09029fa72e6a",
            "cb38b60739fc9bfb3630a6387b13445fec7d1311",
        ),
    },
    "changed_files": {
        ".github/workflows/codeql.yml": "modified",
        ".github/scripts/validate_security_stack.py": "modified",
        ".github/scripts/validate_workflow_graph.py": "modified",
        "docs/adr/0092-pin-safe-dependency-review-action-upgrades.md": "added",
    },
    "auxiliary_blobs": {
        ".github/scripts/validate_workflow_graph.py": "6c4bdc69812173f349f88af0bb677e7861f69776",
        "docs/adr/0092-pin-safe-dependency-review-action-upgrades.md": "8aba6cdf2b81f0e6486868f873e8c02df2975200",
    },
}

CHECK_NAMES = (
    "Validate zero-alert gate implementation",
    "Initialize CodeQL",
    "Analyze",
    "Enforce zero CodeQL alerts",
    "Upload CodeQL SARIF evidence",
)


class Blocked(ValueError):
    """Required provenance is absent, contradictory or not independently verified."""


def require(ok: bool, reason: str) -> None:
    if not ok:
        raise Blocked(reason)


def obj(value: Any, label: str) -> dict[str, Any]:
    require(isinstance(value, dict), f"{label}: expected object")
    return value


def field(value: dict[str, Any], key: str, expected: Any, label: str) -> None:
    require(value.get(key) == expected, f"{label}: {key} is not the expected value")


def nested(data: Any, *keys: str) -> Any:
    for key in keys:
        data = obj(data, ".".join(keys)).get(key)
    return data


class GitHubRead:
    def __init__(self, token: str):
        require(bool(token), "read-only GitHub token missing")
        self.token = token

    def get(self, path: str) -> Any:
        require(
            path.startswith(f"/repos/{REPOSITORY}/") or VENDOR_PATH.fullmatch(path) is not None,
            "non-canonical GitHub API path",
        )
        req = urllib.request.Request(
            "https://api.github.com" + path,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "trusted-codeql-pr-evidence",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as response:
                require(response.status == 200, "GitHub read did not return 200")
                raw = response.read(8_000_001)
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as exc:
            raise Blocked(f"GitHub API provenance read failed: {type(exc).__name__}") from exc
        require(len(raw) <= 8_000_000, "GitHub response exceeded size limit")
        try:
            return json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise Blocked("GitHub read was not valid JSON") from exc


def _verified_vendor_pin(api: Any, action: str, version: str, sha: str) -> None:
    """Bind the immutable commit to an independently queried official upstream tag.

    The upstream tag can move later; exact Git SHA stays immutable. A valid GitHub
    commit signature is evidence of issuer verification, NOT software safety.
    """
    require(action in VENDOR_ACTIONS, "unapproved action identity in publisher")
    require(re.fullmatch(r"\d+(?:\.\d+){1,2}", version) is not None, "invalid tag version")
    require(SHA.fullmatch(sha) is not None, "invalid action pin SHA")
    owner_repo = "/".join(action.split("/")[:2])
    prefix = f"/repos/{owner_repo}"
    tag = obj(api.get(f"{prefix}/git/ref/tags/v{version}"), "official action tag ref")
    field(tag, "ref", f"refs/tags/v{version}", "official action tag")
    target = obj(tag.get("object"), "official action tag target")
    if target.get("type") == "tag":
        tag_obj = obj(api.get(f"{prefix}/git/tags/{target.get('sha')}"), "annotated action tag")
        field(tag_obj, "tag", f"v{version}", "annotated action tag")
        target = obj(tag_obj.get("object"), "dereferenced upstream action tag")
    require(
        target.get("type") == "commit" and target.get("sha") == sha,
        "upstream official release tag disagrees with proposed immutable SHA",
    )
    commit = obj(api.get(f"{prefix}/commits/{sha}"), "upstream action commit")
    field(commit, "sha", sha, "upstream action commit identity")
    verification = obj(nested(commit, "commit", "verification"), "upstream commit signature")
    require(
        verification.get("verified") is True and verification.get("reason") == "valid",
        "upstream tagged commit is not signature-verified",
    )


def _authorize_signed_bot_workflow_pins(api: Any, pr: dict[str, Any], head: str) -> None:
    """Main-owned proof for *every* file in a signed bot action-only PR.

    The candidate's own validators are not trusted to grant privileged SARIF
    authority. Source identity, update scope, issuer tags and signatures are
    read from the GitHub API by this accepted-main trusted publisher.
    """
    from dependency_governance import validate_action_semantics

    actor = obj(pr.get("user"), "PR author")
    require(
        actor.get("login") == "dependabot[bot]" and actor.get("id") == 49699333,
        "only canonical signed Dependabot PRs can change CodeQL producer action pins",
    )
    ref = nested(pr, "head", "ref")
    require(
        isinstance(ref, str) and ref.startswith("dependabot/github_actions/"),
        "unexpected bot branch or ecosystem",
    )
    commits = api.get(f"/repos/{REPOSITORY}/pulls/{pr['number']}/commits?per_page=100")
    require(
        isinstance(commits, list) and len(commits) == 1 and commits[0].get("sha") == head,
        "bot action update must contain one exact signed source commit",
    )
    commit = obj(api.get(f"/repos/{REPOSITORY}/commits/{head}"), "signed bot source commit")
    require(commit.get("sha") == head, "unbound bot commit")
    require(
        obj(commit.get("author"), "bot author").get("id") == 49699333,
        "source commit not attributed to Dependabot",
    )
    require(
        obj(commit.get("committer"), "bot committer").get("login") == "web-flow",
        "noncanonical signed Dependabot committer",
    )
    author = nested(commit, "commit", "author")
    require(
        author.get("email") == "49699333+dependabot[bot]@users.noreply.github.com",
        "bot author email not canonical",
    )
    require(
        nested(commit, "commit", "verification").get("verified") is True,
        "bot commit signature is not verified",
    )
    message = nested(commit, "commit", "message")
    require(
        isinstance(message, str)
        and "Signed-off-by: dependabot[bot] <support@github.com>" in message,
        "canonical Dependabot signed-off-by missing",
    )
    versions = {
        name: version
        for name, version in re.findall(
            r"(?m)^- dependency-name:\s*([^\n]+)\n\s*dependency-version:\s*"
            r"(\d+(?:\.\d+){1,2})\s*$",
            message,
        )
    }
    rows = api.get(f"/repos/{REPOSITORY}/pulls/{pr['number']}/files?per_page=100")
    require(isinstance(rows, list) and 0 < len(rows) < 100, "bot changed-file inventory incomplete")
    try:
        validate_action_semantics(rows)
    except Exception as exc:
        raise Blocked(f"bot workflow diff fails trusted action-only policy: {exc}") from exc
    upgrades: dict[str, tuple[str, str]] = {}
    for file in rows:
        for line in str(file.get("patch", "")).splitlines():
            if not line.startswith("+") or line.startswith("+++"):
                continue
            match = _ACTION_CHANGE.fullmatch(line[1:])
            require(match is not None, "bot action update contains non-action added line")
            action, sha = match["action"], match["sha"]
            require(action in VENDOR_ACTIONS, "unreviewed upstream action ecosystem")
            version = versions.get(action)
            require(version is not None, "signed bot update metadata omits action version")
            annotated = match["version"]
            release_annotation = match["release"]
            if release_annotation is not None:
                require(
                    action == "pypa/gh-action-pypi-publish"
                    and release_annotation.startswith("release/v1 ")
                    and version.startswith("1."),
                    "only native PyPI major-v1 release-channel annotations are allowed",
                )
            elif annotated is not None:
                require(
                    annotated == version
                    or ("." not in annotated and annotated == version.split(".")[0]),
                    "workflow action version conflicts with signed bot update metadata",
                )
            if action in upgrades:
                require(
                    upgrades[action] == (version, sha),
                    "same action has conflicting version/SHA in bot patch",
                )
            upgrades[action] = (version, sha)
    require(bool(upgrades), "bot action update has no checked upstream pins")
    for action, (version, sha) in upgrades.items():
        _verified_vendor_pin(api, action, version, sha)


def _authorize_exact_scanner_isolation_migration(
    api: Any, pr: dict[str, Any], producer_blobs: dict[str, tuple[str, str]]
) -> None:
    """Authorize only the independently reviewed immutable control-plane transition.

    This accepted-main code may authorize a change to the previously executable
    scanner-policy file only alongside the exact isolated CodeQL workflow blob.
    All regular source / native CodeQL / SARIF checks still run afterwards.
    No issuer identity or PR number alone can extend the grant to new bytes.
    """
    grant = SCANNER_ISOLATION_MIGRATION
    actor = obj(pr.get("user"), "scanner migration PR author")
    head = obj(pr.get("head"), "scanner migration PR head")
    require(
        pr.get("number") == grant["pr"]
        and pr.get("state") == "open"
        and pr.get("draft") is False
        and actor.get("login") == grant["author"]
        and actor.get("id") == grant["author_id"]
        and head.get("ref") == grant["branch"]
        and head.get("repo", {}).get("full_name") == REPOSITORY,
        "scanner isolation migration lacks exact canonical owner / PR provenance",
    )
    require(
        {key: producer_blobs[key] for key in grant["producer_blobs"]} == grant["producer_blobs"],
        "scanner isolation migration producer file preimage or replacement differs",
    )
    changed = api.get(f"/repos/{REPOSITORY}/pulls/{grant['pr']}/files?per_page=100")
    require(
        isinstance(changed, list)
        and len(changed) == len(grant["changed_files"])
        and all(isinstance(item, dict) for item in changed),
        "scanner isolation migration changed-file inventory is incomplete",
    )
    observed = {item.get("filename"): item.get("status") for item in changed}
    require(
        len(observed) == len(changed) and observed == grant["changed_files"],
        "scanner isolation migration contains an unreviewed path or status",
    )
    # Auxiliary policy tests and ADR must also be exactly the reviewed bytes.
    # A path-only allowlist could otherwise accept a malicious validation script.
    require(
        isinstance(head.get("sha"), str) and SHA.fullmatch(head["sha"]) is not None,
        "scanner migration live head SHA is malformed",
    )
    for filename, approved_sha in grant["auxiliary_blobs"].items():
        urlpath = urllib.parse.quote(filename, safe="/")
        source = api.get(f"/repos/{REPOSITORY}/contents/{urlpath}?ref={head['sha']}")
        require(
            obj(source, "reviewed auxiliary source blob").get("sha") == approved_sha,
            f"scanner migration auxiliary source no longer matches reviewed bytes: {filename}",
        )


def verify(api: Any, event: Any, *, trusted_main_sha: str | None = None) -> dict[str, str]:
    payload = obj(event, "workflow_run event")
    run_event = obj(payload.get("workflow_run"), "workflow_run payload")
    run_id = run_event.get("id")
    require(type(run_id) is int and run_id > 0, "invalid triggering run id")
    require(payload.get("action") == "completed", "unexpected workflow_run action")
    run = obj(api.get(f"/repos/{REPOSITORY}/actions/runs/{run_id}"), "canonical run")
    require(run.get("id") == run_id, "run identity mismatch")
    for key, value in (
        ("workflow_id", WORKFLOW_ID),
        ("path", WORKFLOW_PATH),
        ("name", "CodeQL"),
        ("event", "pull_request"),
        ("status", "completed"),
        ("conclusion", "success"),
        ("run_attempt", 1),
    ):
        field(run, key, value, "CodeQL run")
        field(run_event, key, value, "event run")
    head = run.get("head_sha")
    branch = run.get("head_branch")
    require(isinstance(head, str) and SHA.fullmatch(head) is not None, "invalid head SHA")
    require(isinstance(branch, str) and BRANCH.fullmatch(branch) is not None, "invalid head branch")
    require(
        ".." not in branch and not branch.startswith("/") and not branch.endswith("/"),
        "ambiguous head branch",
    )
    field(run_event, "head_sha", head, "event run")
    field(run_event, "head_branch", branch, "event run")
    require(
        nested(run, "head_repository", "full_name") == REPOSITORY,
        "fork PR is intentionally BLOCKED from trusted publication",
    )
    require(
        nested(run_event, "head_repository", "full_name") == REPOSITORY,
        "event run repository differs",
    )
    require(nested(run, "repository", "full_name") == REPOSITORY, "producer repository differs")

    main_ref = obj(api.get(f"/repos/{REPOSITORY}/git/ref/heads/main"), "main ref")
    main_sha = nested(main_ref, "object", "sha")
    require(
        isinstance(main_sha, str) and SHA.fullmatch(main_sha) is not None,
        "malformed accepted-main SHA",
    )
    require(main_ref.get("ref") == "refs/heads/main", "main ref identity drift")
    if trusted_main_sha is not None:
        require(
            isinstance(trusted_main_sha, str)
            and SHA.fullmatch(trusted_main_sha) is not None
            and main_sha == trusted_main_sha,
            "accepted main moved away from the workflow's pinned trusted source SHA",
        )
    matched = []
    for page in range(1, 4):
        candidates = api.get(
            f"/repos/{REPOSITORY}/pulls?state=open&base=main&per_page=100&page={page}"
        )
        require(isinstance(candidates, list) and len(candidates) <= 100, "malformed PR page")
        for pr in candidates:
            pr = obj(pr, "open PR")
            if nested(pr, "head", "sha") == head and nested(pr, "head", "ref") == branch:
                matched.append(pr)
        if len(candidates) < 100:
            break
    else:
        raise Blocked("open PR inventory exceeds bounded pagination")
    require(len(matched) == 1, "missing or ambiguous exact-head open PR")
    pr = matched[0]
    number = pr.get("number")
    require(type(number) is int and number > 0, "invalid PR number")
    field(pr, "state", "open", "PR")
    field(pr, "draft", False, "PR")
    require(nested(pr, "base", "ref") == "main", "non-main base")
    require(nested(pr, "base", "sha") == main_sha, "base moved after candidate scan")
    require(
        nested(pr, "head", "repo", "full_name") == REPOSITORY,
        "PR head repository is not the canonical trusted repository",
    )
    require(nested(pr, "base", "repo", "full_name") == REPOSITORY, "PR base repository differs")
    live = obj(api.get(f"/repos/{REPOSITORY}/pulls/{number}"), "exact PR detail")
    require(
        live.get("number") == number and nested(live, "head", "sha") == head,
        "PR moved during revalidation",
    )
    require(
        nested(live, "base", "sha") == main_sha and live.get("state") == "open",
        "PR/base changed after candidate discovery",
    )
    ref_branch = urllib.parse.quote(branch, safe="/")
    branch_ref = api.get(f"/repos/{REPOSITORY}/git/ref/heads/{ref_branch}")
    require(nested(branch_ref, "object", "sha") == head, "live PR branch moved")

    merge_ref = api.get(f"/repos/{REPOSITORY}/git/ref/pull/{number}/merge")
    merge_sha = nested(merge_ref, "object", "sha")
    require(
        merge_ref.get("ref") == f"refs/pull/{number}/merge"
        and isinstance(merge_sha, str)
        and SHA.fullmatch(merge_sha) is not None,
        "unverifiable PR merge ref",
    )
    head_commit = api.get(f"/repos/{REPOSITORY}/commits/{head}")
    merge_commit = api.get(f"/repos/{REPOSITORY}/commits/{merge_sha}")
    head_tree = nested(head_commit, "commit", "tree", "sha")
    merge_tree = nested(merge_commit, "commit", "tree", "sha")
    require(
        isinstance(head_tree, str) and SHA.fullmatch(head_tree) is not None,
        "malformed PR head source tree",
    )
    require(
        head_tree == merge_tree,
        "PR merge tree differs from head; cannot claim exact-source analysis",
    )
    # The current producer runs candidate-executable scripts before CodeQL.
    # Treat each executable SHA as trusted-main authority; do not grant a
    # candidate arbitrary control over the producer or its evidence.
    producer_blobs: dict[str, tuple[str, str]] = {}
    for path in SAFE_PRODUCER_FILES:
        urlpath = urllib.parse.quote(path, safe="/")
        trusted = api.get(f"/repos/{REPOSITORY}/contents/{urlpath}?ref={main_sha}")
        candidate = api.get(f"/repos/{REPOSITORY}/contents/{urlpath}?ref={head}")
        sha_trusted = obj(trusted, "trusted file").get("sha")
        sha_candidate = obj(candidate, "candidate file").get("sha")
        require(
            isinstance(sha_trusted, str) and SHA.fullmatch(sha_trusted) is not None,
            f"invalid accepted file identity: {path}",
        )
        require(
            isinstance(sha_candidate, str) and SHA.fullmatch(sha_candidate) is not None,
            f"invalid candidate producer identity: {path}",
        )
        producer_blobs[path] = (sha_trusted, sha_candidate)

    changed_producers = {
        path for path, (accepted, candidate) in producer_blobs.items() if accepted != candidate
    }
    if changed_producers == set(SCANNER_ISOLATION_MIGRATION["producer_blobs"]):
        _authorize_exact_scanner_isolation_migration(api, pr, producer_blobs)
    elif changed_producers == {WORKFLOW_PATH}:
        _authorize_signed_bot_workflow_pins(api, pr, head)
    else:
        require(
            not changed_producers,
            "PR alters CodeQL producer authority; publisher BLOCKED: "
            + ", ".join(sorted(changed_producers)),
        )

    jobs = api.get(f"/repos/{REPOSITORY}/actions/runs/{run_id}/jobs?per_page=100")
    jobs = obj(jobs, "CodeQL run jobs")
    require(
        type(jobs.get("total_count")) is int and jobs["total_count"] <= 100,
        "incomplete or oversized CodeQL jobs snapshot",
    )
    jobs_list = jobs.get("jobs")
    require(
        isinstance(jobs_list, list) and len(jobs_list) == jobs["total_count"],
        "CodeQL job list mismatch",
    )
    scanner_jobs = [j for j in jobs_list if isinstance(j, dict) and j.get("name") == "CodeQL"]
    require(len(scanner_jobs) == 1, "ambiguous CodeQL scanner job")
    scan = scanner_jobs[0]
    field(scan, "conclusion", "success", "CodeQL scanner job")
    field(scan, "status", "completed", "CodeQL scanner job")
    require(nested(scan, "head_sha") == head, "CodeQL scanner head not matched")
    steps = scan.get("steps")
    require(isinstance(steps, list), "CodeQL scan steps absent")
    for name in CHECK_NAMES:
        matched_steps = [st for st in steps if isinstance(st, dict) and st.get("name") == name]
        require(
            len(matched_steps) == 1 and matched_steps[0].get("conclusion") == "success",
            f"CodeQL required scan step absent or failed: {name}",
        )

    artifacts = api.get(f"/repos/{REPOSITORY}/actions/runs/{run_id}/artifacts?per_page=100")
    artifacts = obj(artifacts, "CodeQL artifact list")
    require(
        type(artifacts.get("total_count")) is int and 0 < artifacts["total_count"] <= 100,
        "incomplete CodeQL artifacts",
    )
    collection = artifacts.get("artifacts")
    require(
        isinstance(collection, list) and len(collection) == artifacts["total_count"],
        "invalid CodeQL artifacts inventory",
    )
    named = [
        a for a in collection if isinstance(a, dict) and a.get("name") == f"codeql-sarif-{run_id}"
    ]
    require(len(named) == 1, "exact-run CodeQL SARIF artifact is missing/ambiguous")
    artifact = named[0]
    require(artifact.get("expired") is False, "CodeQL SARIF artifact expired")
    require(
        nested(artifact, "workflow_run", "id") == run_id
        and nested(artifact, "workflow_run", "head_sha") == head,
        "CodeQL artifact source run/head differs",
    )
    require(
        isinstance(artifact.get("digest"), str)
        and DIGEST.fullmatch(artifact["digest"]) is not None,
        "CodeQL artifact lacks authenticated GitHub upload digest",
    )
    size = artifact.get("size_in_bytes")
    require(type(size) is int and 100 <= size <= 12_000_000, "CodeQL artifact outside size limits")
    require(
        type(artifact.get("id")) is int and artifact["id"] > 0, "invalid CodeQL artifact identifier"
    )
    return {
        "pr_number": str(number),
        "head_sha": head,
        "base_sha": main_sha,
        "run_id": str(run_id),
        "artifact_id": str(artifact["id"]),
        "artifact_digest": artifact["digest"],
    }


def revalidate_before_upload(api: Any, expected: dict[str, str], *, trusted_main_sha: str) -> None:
    """Recheck the *same* immutable PR/run/artifact after download, before upload.

    A protected main-owned publisher may have waited for the artifact while
    main, PR state, head or Code Scanning inventory changed. No previously
    trusted discovery result remains an authorization to publish indefinitely.
    """
    keys = {"pr_number", "head_sha", "base_sha", "run_id", "artifact_id", "artifact_digest"}
    require(isinstance(expected, dict) and set(expected) == keys, "incomplete publication target")
    require(
        isinstance(trusted_main_sha, str)
        and SHA.fullmatch(trusted_main_sha) is not None
        and expected["base_sha"] == trusted_main_sha,
        "publication target is not bound to this accepted main",
    )
    require(
        isinstance(expected["head_sha"], str)
        and SHA.fullmatch(expected["head_sha"]) is not None
        and isinstance(expected["artifact_digest"], str)
        and DIGEST.fullmatch(expected["artifact_digest"]) is not None,
        "publication target SHA or artifact digest malformed",
    )
    for key in ("pr_number", "run_id", "artifact_id"):
        value = expected[key]
        require(
            isinstance(value, str)
            and value.isascii()
            and value.isdecimal()
            and not value.startswith("0")
            and int(value) > 0,
            f"publication target {key} malformed",
        )
    run_id = expected["run_id"]
    canonical_run = obj(api.get(f"/repos/{REPOSITORY}/actions/runs/{run_id}"), "rechecked run")
    original = verify(
        api,
        {"action": "completed", "workflow_run": canonical_run},
        trusted_main_sha=trusted_main_sha,
    )
    require(original == expected, "publication target changed since authenticated discovery")

    # Another authorized upload may have completed during the artifact download.
    # Never overwrite it or spawn conflicting native Code Scanning identities.
    number = expected["pr_number"]
    head = expected["head_sha"]
    analyses = api.get(f"/repos/{REPOSITORY}/code-scanning/analyses?pr={number}&per_page=100")
    require(
        isinstance(analyses, list) and len(analyses) < 100,
        "preupload native analysis inventory is missing or truncated",
    )
    require(
        not any(
            isinstance(row, dict)
            and row.get("ref") == f"refs/pull/{number}/head"
            and row.get("commit_sha") == head
            and nested(row, "tool", "name") == "CodeQL"
            and row.get("analysis_key") == CODEQL_ANALYSIS_KEY
            and row.get("category") == CODEQL_CATEGORY
            for row in analyses
        ),
        "exact PR-head CodeQL analysis was published by a concurrent actor",
    )
    inventory = obj(
        api.get(f"/repos/{REPOSITORY}/commits/{head}/check-runs?per_page=100"),
        "preupload native check inventory",
    )
    count = inventory.get("total_count")
    checks = inventory.get("check_runs")
    require(
        type(count) is int
        and 0 <= count <= 100
        and isinstance(checks, list)
        and len(checks) == count,
        "preupload native check inventory incomplete",
    )
    require(
        not any(
            isinstance(check, dict)
            and check.get("name") == "CodeQL"
            and check.get("head_sha") == head
            and nested(check, "app", "slug") in {"github-advanced-security", "github-code-scanning"}
            for check in checks
        ),
        "native CodeQL check appeared after discovery; no duplicate upload permitted",
    )


def discover(api: Any, *, trusted_main_sha: str | None = None) -> dict[str, str] | None:
    """Re-read canonical completed PR runs; do not trust caller-supplied run IDs."""
    main_ref = obj(api.get(f"/repos/{REPOSITORY}/git/ref/heads/main"), "scheduled main ref")
    main_sha = nested(main_ref, "object", "sha")
    require(
        main_ref.get("ref") == "refs/heads/main"
        and isinstance(main_sha, str)
        and SHA.fullmatch(main_sha) is not None,
        "malformed current main ref",
    )
    if trusted_main_sha is not None:
        require(
            isinstance(trusted_main_sha, str)
            and SHA.fullmatch(trusted_main_sha) is not None
            and main_sha == trusted_main_sha,
            "current main no longer matches immutable scheduled-workflow source",
        )
    prs = api.get(f"/repos/{REPOSITORY}/pulls?state=open&base=main&per_page=100&page=1")
    require(isinstance(prs, list) and len(prs) < 100, "open PR listing incomplete")
    active = set()
    stale_bases = 0
    for pr in prs:
        pr = obj(pr, "candidate open PR")
        if nested(pr, "head", "repo", "full_name") != REPOSITORY:
            continue
        require(nested(pr, "base", "ref") == "main", "invalid candidate base branch")
        base_sha = nested(pr, "base", "sha")
        require(
            isinstance(base_sha, str) and SHA.fullmatch(base_sha) is not None,
            "malformed candidate base SHA",
        )
        if base_sha != main_sha:
            # A still-open Dependabot PR can lag newly merged main. Its old
            # CodeQL evidence is ineligible, but absence of a publishable
            # current-base subject is not a failure of trusted main CI.
            # Never publish a stale subject, reuse an earlier green run, or
            # treat a base move *during* verification as a harmless skip.
            stale_bases += 1
            continue
        active.add((nested(pr, "head", "sha"), nested(pr, "head", "ref")))
    if stale_bases:
        print(
            f"DEFERRED: {stale_bases} open PR(s) use a superseded base; "
            "native bot refresh and new exact-head CodeQL qualification are required",
            file=sys.stderr,
        )
    if not active:
        return None
    # A blocked newest run must shadow older successes for THAT head, but
    # cannot veto a distinct, independently authenticated green PR.
    seen_heads: set[tuple[str, str]] = set()
    blocked_heads: set[tuple[str, str]] = set()
    pending_heads: set[tuple[str, str]] = set()
    unregistered_heads: set[tuple[str, str]] = set()
    for page in range(1, 4):
        payload = obj(
            api.get(
                f"/repos/{REPOSITORY}/actions/workflows/{WORKFLOW_ID}/runs"
                f"?event=pull_request&per_page=100&page={page}"
            ),
            "canonical CodeQL run listing",
        )
        runs = payload.get("workflow_runs")
        require(isinstance(runs, list) and len(runs) <= 100, "CodeQL run page malformed")
        page_count = len(runs)
        if page == 3 and active != seen_heads:
            # An exact new PR head may have no registered source run while
            # 300 unrelated historical CodeQL runs fill the bounded feed.
            # The GitHub workflow-runs API supports a canonical head_sha
            # filter; do not treat a global lookback limit as final evidence.
            remaining = sorted(active - seen_heads)
            require(len(remaining) <= 20, "unbounded CodeQL exact-head fallback inventory")
            exact_runs: list[dict[str, Any]] = []
            for head, branch in remaining:
                require(
                    isinstance(head, str)
                    and SHA.fullmatch(head) is not None
                    and isinstance(branch, str)
                    and BRANCH.fullmatch(branch) is not None,
                    "noncanonical CodeQL PR subject identity",
                )
                targeted = obj(
                    api.get(
                        f"/repos/{REPOSITORY}/actions/workflows/{WORKFLOW_ID}/runs"
                        f"?event=pull_request&head_sha={head}&per_page=100&page=1"
                    ),
                    "exact-head CodeQL source run listing",
                )
                rows = targeted.get("workflow_runs")
                count = targeted.get("total_count")
                require(
                    type(count) is int
                    and 0 <= count <= 1000
                    and isinstance(rows, list)
                    and len(rows) <= 100
                    and count >= len(rows)
                    and all(isinstance(row, dict) and row.get("head_sha") == head for row in rows),
                    "malformed exact-head CodeQL source inventory",
                )
                candidates = [row for row in rows if row.get("head_branch") == branch]
                if candidates:
                    # GitHub returns the newest matching workflow run first.
                    exact_runs.append(candidates[0])
                else:
                    unregistered_heads.add((head, branch))
                    print(
                        "DEFERRED: latest live PR head has no registered canonical CodeQL "
                        "source run yet; no SARIF can be published",
                        file=sys.stderr,
                    )
            # Process the exact-head newest observations FIRST. Existing
            # seen-head identity prevents an old global result shadowing them.
            runs = [*exact_runs, *runs]
        for run in runs:
            run = obj(run, "CodeQL workflow run")
            subject = (run.get("head_sha"), run.get("head_branch"))
            if subject not in active or subject in seen_heads:
                continue
            # Runs are newest-first across all pages. Mark the head before
            # admission so an earlier green attempt never masks its bad latest.
            seen_heads.add(subject)
            require(
                run.get("workflow_id") == WORKFLOW_ID and run.get("event") == "pull_request",
                "canonical CodeQL producer workflow identity drift",
            )
            status = run.get("status")
            conclusion = run.get("conclusion")
            if status in {"queued", "in_progress", "waiting", "requested", "pending"}:
                require(
                    conclusion is None,
                    "incomplete CodeQL run advertises a terminal conclusion",
                )
                pending_heads.add(subject)
                print(
                    "DEFERRED: live PR's newest CodeQL run has not completed; "
                    "older runs for that head are ineligible and no SARIF can be published yet",
                    file=sys.stderr,
                )
                continue
            if status != "completed" or conclusion != "success":
                blocked_heads.add(subject)
                print(
                    "BLOCKED: live PR's newest CodeQL run is not completed-success; "
                    "older runs for that head are ineligible",
                    file=sys.stderr,
                )
                continue
            result = verify(
                api,
                {"action": "completed", "workflow_run": run},
                trusted_main_sha=trusted_main_sha,
            )
            head = result["head_sha"]
            # A successful native check can represent an unrelated tool or
            # a different CodeQL configuration. Only the *actual*, exact-head
            # analysis for the trusted active CodeQL category permits a skip.
            number = result["pr_number"]
            ref = f"refs/pull/{number}/head"
            # GitHub documents 'pr' for listing a PR's analyses. Uploads
            # may target refs/pull/N/head, but the list API's 'ref' filter
            # expects refs/pull/N/merge and can otherwise return no rows.
            analyses = api.get(
                f"/repos/{REPOSITORY}/code-scanning/analyses?pr={number}&per_page=100"
            )
            require(
                isinstance(analyses, list) and len(analyses) < 100,
                "bounded exact-PR Code Scanning analysis inventory missing",
            )
            matching = [
                a
                for a in analyses
                if isinstance(a, dict)
                and a.get("ref") == ref
                and a.get("commit_sha") == head
                and nested(a, "tool", "name") == "CodeQL"
                and a.get("analysis_key") == CODEQL_ANALYSIS_KEY
                and a.get("category") == CODEQL_CATEGORY
            ]
            require(len(matching) <= 1, "ambiguous active CodeQL analyses on exact PR head")
            # Query the authenticated app-owned check on every candidate,
            # including when the analysis inventory appears empty. A missing
            # active category with an existing native result is a contradictory
            # control-plane signal, NOT authorization to upload repeatedly.
            head_checks = obj(
                api.get(f"/repos/{REPOSITORY}/commits/{head}/check-runs?per_page=100"),
                "native head Code Scanning check-runs",
            )
            checks = head_checks.get("check_runs")
            count = head_checks.get("total_count")
            require(
                type(count) is int
                and 0 <= count <= 100
                and isinstance(checks, list)
                and len(checks) == count,
                "incomplete native Code Scanning check-run inventory",
            )
            native = [
                check
                for check in checks
                if isinstance(check, dict)
                and check.get("name") == "CodeQL"
                and check.get("head_sha") == head
                and nested(check, "app", "slug")
                in {"github-advanced-security", "github-code-scanning"}
            ]
            require(len(native) <= 1, "ambiguous native CodeQL checks on exact PR head")
            if matching:
                require(
                    matching[0].get("error") == "" and matching[0].get("warning") == "",
                    "published active CodeQL analysis contains failure/warning",
                )
                require(
                    len(native) == 1
                    and native[0].get("status") == "completed"
                    and native[0].get("conclusion") == "success",
                    "CodeQL analysis exists but native PR check is absent, neutral or failed",
                )
                continue
            require(
                not native,
                "native CodeQL check exists without an exact active-category analysis; "
                "BLOCKED pending Code Scanning inventory reconciliation, not reupload",
            )
            return result
        # All current heads have been classified. Never scan 300 unrelated
        # historical runs and falsely fail with "lookback exceeded" merely
        # because the relevant exact heads appeared on page one.
        if seen_heads == active or page_count < 100:
            if blocked_heads:
                raise Blocked(
                    f"{len(blocked_heads)} live PR head(s) have no completed-success newest "
                    "CodeQL run; no ineligible evidence was published"
                )
            if pending_heads:
                print(
                    f"DEFERRED: {len(pending_heads)} PR CodeQL head(s) still running; "
                    "no SARIF was published, and completed scans will trigger a new read",
                    file=sys.stderr,
                )
            return None
    if active - seen_heads and (active - seen_heads).issubset(unregistered_heads):
        if blocked_heads:
            raise Blocked(
                f"{len(blocked_heads)} live PR head(s) have a completed unsuccessful "
                "CodeQL scan; no ineligible evidence was published"
            )
        print(
            f"DEFERRED: {len(active - seen_heads)} exact PR head(s) have no registered "
            "CodeQL producer run yet; completed-run and scheduled wakes will recheck",
            file=sys.stderr,
        )
        return None
    raise Blocked("CodeQL run inventory inconsistent after exact-head fallback")


def verify_sarif(directory: Path) -> None:
    require(directory.is_dir() and not directory.is_symlink(), "SARIF directory missing")
    files = list(directory.rglob("*"))
    require(files and len(files) <= 16, "SARIF archive file budget violated")
    actual = [p for p in files if p.is_file()]
    require(
        len(actual) == len(files) == 2,
        "SARIF archive must include exactly two regular CodeQL language reports",
    )
    require(
        {p.relative_to(directory).as_posix() for p in actual} == {"actions.sarif", "python.sarif"},
        "CodeQL Actions or Python source analysis is missing/renamed",
    )
    for f in actual:
        require(not f.is_symlink() and f.suffix == ".sarif", "SARIF entry type invalid")
        require(100 <= f.stat().st_size <= 12_000_000, "SARIF byte limit violated")
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise Blocked("SARIF is not valid UTF-8 JSON") from exc
        require(
            isinstance(doc, dict) and doc.get("version") == "2.1.0", "SARIF schema version mismatch"
        )
        runs = doc.get("runs")
        require(
            isinstance(runs, list) and bool(runs) and len(runs) <= 8,
            "SARIF contains no bounded CodeQL run",
        )
        for run in runs:
            driver = nested(run, "tool", "driver")
            require(
                isinstance(driver, dict) and driver.get("name") == "CodeQL",
                "non-CodeQL SARIF cannot be published",
            )
            analysis = obj(run, "SARIF run")
            metadata = analysis.get("automationDetails")
            # GitHub's upload-sarif 'category' input cannot override SARIF's
            # own automationDetails.id. Reject an unexpected category rather
            # than silently creating another untracked analysis identity.
            require(
                metadata is None
                or (isinstance(metadata, dict) and metadata.get("id") == f"{CODEQL_CATEGORY}/"),
                "CodeQL original SARIF carries a conflicting analysis category",
            )
            results = analysis.get("results", [])
            require(
                isinstance(results, list) and len(results) == 0,
                "nonzero/malformed CodeQL findings are never published as green",
            )


def self_test() -> None:
    head = "a" * 40
    main = "b" * 40
    merge = "c" * 40
    tree = "d" * 40
    run_id = 101
    branch = "security/sast-real-identity"
    prnum = 6
    blob = "e" * 40
    event_run = dict(
        id=run_id,
        workflow_id=WORKFLOW_ID,
        path=WORKFLOW_PATH,
        name="CodeQL",
        event="pull_request",
        status="completed",
        conclusion="success",
        run_attempt=1,
        head_sha=head,
        head_branch=branch,
        head_repository={"full_name": REPOSITORY},
    )
    run = dict(event_run, repository={"full_name": REPOSITORY})
    pr = {
        "number": prnum,
        "state": "open",
        "draft": False,
        "head": {"sha": head, "ref": branch, "repo": {"full_name": REPOSITORY}},
        "base": {"ref": "main", "sha": main, "repo": {"full_name": REPOSITORY}},
    }
    step_names = CHECK_NAMES
    lookup = {
        f"/repos/{REPOSITORY}/actions/runs/{run_id}": run,
        f"/repos/{REPOSITORY}/git/ref/heads/main": {
            "ref": "refs/heads/main",
            "object": {"sha": main},
        },
        f"/repos/{REPOSITORY}/pulls?state=open&base=main&per_page=100&page=1": [pr],
        f"/repos/{REPOSITORY}/pulls/{prnum}": pr,
        f"/repos/{REPOSITORY}/git/ref/heads/{branch}": {"object": {"sha": head}},
        f"/repos/{REPOSITORY}/git/ref/pull/{prnum}/merge": {
            "ref": f"refs/pull/{prnum}/merge",
            "object": {"sha": merge},
        },
        f"/repos/{REPOSITORY}/commits/{head}": {"commit": {"tree": {"sha": tree}}},
        f"/repos/{REPOSITORY}/commits/{merge}": {"commit": {"tree": {"sha": tree}}},
        f"/repos/{REPOSITORY}/actions/runs/{run_id}/jobs?per_page=100": {
            "total_count": 1,
            "jobs": [
                {
                    "name": "CodeQL",
                    "head_sha": head,
                    "status": "completed",
                    "conclusion": "success",
                    "steps": [{"name": name, "conclusion": "success"} for name in step_names],
                }
            ],
        },
        f"/repos/{REPOSITORY}/actions/runs/{run_id}/artifacts?per_page=100": {
            "total_count": 1,
            "artifacts": [
                {
                    "name": f"codeql-sarif-{run_id}",
                    "id": 202,
                    "expired": False,
                    "size_in_bytes": 1000,
                    "digest": "sha256:" + "f" * 64,
                    "workflow_run": {"id": run_id, "head_sha": head},
                }
            ],
        },
    }
    for path in SAFE_PRODUCER_FILES:
        enc = urllib.parse.quote(path, safe="/")
        lookup[f"/repos/{REPOSITORY}/contents/{enc}?ref={main}"] = {"sha": blob}
        lookup[f"/repos/{REPOSITORY}/contents/{enc}?ref={head}"] = {"sha": blob}

    class Fake:
        def __init__(self, routes: dict[str, Any]):
            self.routes = routes

        def get(self, path: str) -> Any:
            require(path in self.routes, "unexpected test API request")
            return self.routes[path]

    # Main-owned upstream release check rejects a moved tag, unverifiable
    # signer and mismatched annotated tag even when the SHA is 40 hex.
    upstream = "/repos/actions/upload-artifact"
    upstream_sha = "1" * 40
    upstream_ref = f"{upstream}/git/ref/tags/v7.0.2"
    upstream_commit = f"{upstream}/commits/{upstream_sha}"
    vendor_routes = {
        upstream_ref: {
            "ref": "refs/tags/v7.0.2",
            "object": {"type": "commit", "sha": upstream_sha},
        },
        upstream_commit: {
            "sha": upstream_sha,
            "commit": {"verification": {"verified": True, "reason": "valid"}},
        },
    }
    _verified_vendor_pin(Fake(vendor_routes), "actions/upload-artifact", "7.0.2", upstream_sha)
    for altered in (
        {upstream_ref: {"ref": "refs/tags/v7.0.2", "object": {"type": "commit", "sha": "2" * 40}}},
        {
            upstream_commit: {
                "sha": upstream_sha,
                "commit": {"verification": {"verified": False, "reason": "unsigned"}},
            }
        },
    ):
        changed = {**vendor_routes, **altered}
        try:
            _verified_vendor_pin(Fake(changed), "actions/upload-artifact", "7.0.2", upstream_sha)
        except Blocked:
            pass
        else:
            raise AssertionError("unverified upstream action tag or signer accepted")

    # Canonical signed-bot workflow diff fixtures exercise the *actual*
    # trusted-main source scope guard, not just isolated upstream tag lookup.
    from copy import deepcopy

    bot_patch = (
        "@@ -1 +1 @@\n"
        "-        uses: actions/upload-artifact@" + "2" * 40 + " # v7.0.1\n"
        "+        uses: actions/upload-artifact@" + upstream_sha + " # v7.0.2\n"
    )
    bot_pr = {
        "number": 123,
        "user": {"login": "dependabot[bot]", "id": 49699333},
        "head": {"ref": "dependabot/github_actions/canonical"},
    }
    bot_commit = {
        "sha": head,
        "author": {"id": 49699333},
        "committer": {"login": "web-flow"},
        "commit": {
            "author": {"email": "49699333+dependabot[bot]@users.noreply.github.com"},
            "verification": {"verified": True, "reason": "valid"},
            "message": (
                "deps: update pinned action\n"
                "- dependency-name: actions/upload-artifact\n"
                "  dependency-version: 7.0.2\n"
                "  update-type: version-update:semver-patch\n"
                "Signed-off-by: dependabot[bot] <support@github.com>"
            ),
        },
    }
    bot_routes = {
        **vendor_routes,
        f"/repos/{REPOSITORY}/pulls/123/commits?per_page=100": [{"sha": head}],
        f"/repos/{REPOSITORY}/commits/{head}": bot_commit,
        f"/repos/{REPOSITORY}/pulls/123/files?per_page=100": [
            {"filename": ".github/workflows/codeql.yml", "status": "modified", "patch": bot_patch}
        ],
    }
    _authorize_signed_bot_workflow_pins(Fake(bot_routes), bot_pr, head)
    for label, mutate in (
        ("forged bot author", lambda routes, pr: pr["user"].update(id=123)),
        (
            "invalid signed source",
            lambda routes, pr: routes[f"/repos/{REPOSITORY}/commits/{head}"]["commit"][
                "verification"
            ].update(verified=False),
        ),
        (
            "unscoped workflow semantic edit",
            lambda routes, pr: routes[f"/repos/{REPOSITORY}/pulls/123/files?per_page=100"][
                0
            ].update(patch=bot_patch + "+        run: echo untrusted\n"),
        ),
        (
            "misclaimed dependency version",
            lambda routes, pr: routes[f"/repos/{REPOSITORY}/commits/{head}"]["commit"].update(
                message=bot_commit["commit"]["message"].replace("7.0.2", "7.0.3")
            ),
        ),
    ):
        mutated_routes, mutated_pr = deepcopy(bot_routes), deepcopy(bot_pr)
        mutate(mutated_routes, mutated_pr)
        try:
            _authorize_signed_bot_workflow_pins(Fake(mutated_routes), mutated_pr, head)
        except Blocked:
            pass
        else:
            raise AssertionError(f"main-owned signed action guard accepted {label}")

    # A canonical signed group can include a major-only label, a frozen
    # isolated PyPI release-channel comment and independently verified vendor
    # tags. The publisher must prove all three, never silently skip a changed
    # workflow merely because it is not the direct CodeQL producer.
    group = deepcopy(bot_routes)
    rows = group[f"/repos/{REPOSITORY}/pulls/123/files?per_page=100"]
    group_commit = group[f"/repos/{REPOSITORY}/commits/{head}"]["commit"]
    new_pins = (
        ("actions/setup-python", "7.1.0", "3" * 40, " # v7", " # v7"),
        ("zizmorcore/zizmor-action", "0.7.1", "4" * 40, " # v0.6.4", " # v0.7.1"),
        (
            "pypa/gh-action-pypi-publish",
            "1.14.3",
            "5" * 40,
            " # release/v1 2026-07-28",
            " # release/v1 2026-07-28",
        ),
    )
    for action, version, sha, old_label, new_label in new_pins:
        row_path = (
            ".github/workflows/publish-pypi.yml"
            if action == "pypa/gh-action-pypi-publish"
            else f".github/workflows/{action.split('/')[-1]}.yml"
        )
        rows.append(
            {
                "filename": row_path,
                "status": "modified",
                "patch": (
                    "@@ -1 +1 @@\n"
                    f"-        uses: {action}@{'6' * 40}{old_label}\n"
                    f"+        uses: {action}@{sha}{new_label}\n"
                ),
            }
        )
        group_commit["message"] = group_commit["message"].replace(
            "Signed-off-by: dependabot[bot] <support@github.com>",
            f"- dependency-name: {action}\n  dependency-version: {version}\n"
            "  update-type: version-update:semver-minor\n"
            "Signed-off-by: dependabot[bot] <support@github.com>",
        )
        vendor = "/".join(action.split("/")[:2])
        target_type = "tag" if action == "pypa/gh-action-pypi-publish" else "commit"
        target_sha = "7" * 40 if target_type == "tag" else sha
        group[f"/repos/{vendor}/git/ref/tags/v{version}"] = {
            "ref": f"refs/tags/v{version}",
            "object": {"type": target_type, "sha": target_sha},
        }
        if target_type == "tag":
            group[f"/repos/{vendor}/git/tags/{target_sha}"] = {
                "tag": f"v{version}",
                "object": {"type": "commit", "sha": sha},
            }
        group[f"/repos/{vendor}/commits/{sha}"] = {
            "sha": sha,
            "commit": {"verification": {"verified": True, "reason": "valid"}},
        }
    _authorize_signed_bot_workflow_pins(Fake(group), bot_pr, head)

    for label, mutate in (
        (
            "moved major vendor tag",
            lambda routes: routes["/repos/actions/setup-python/git/ref/tags/v7.1.0"][
                "object"
            ].update(sha="8" * 40),
        ),
        (
            "unsigned publisher commit",
            lambda routes: routes[f"/repos/pypa/gh-action-pypi-publish/commits/{'5' * 40}"][
                "commit"
            ]["verification"].update(verified=False),
        ),
        (
            "changed publisher release annotation",
            lambda routes: routes[f"/repos/{REPOSITORY}/pulls/123/files?per_page=100"][-1].update(
                patch=rows[-1]["patch"].replace(
                    "+        uses: pypa/gh-action-pypi-publish@"
                    + "5" * 40
                    + " # release/v1 2026-07-28",
                    "+        uses: pypa/gh-action-pypi-publish@"
                    + "5" * 40
                    + " # release/v1 2026-08-01",
                )
            ),
        ),
        (
            "falsified major label",
            lambda routes: routes[f"/repos/{REPOSITORY}/pulls/123/files?per_page=100"][1].update(
                patch=rows[1]["patch"].replace(
                    "+        uses: actions/setup-python@" + "3" * 40 + " # v7",
                    "+        uses: actions/setup-python@" + "3" * 40 + " # v6",
                )
            ),
        ),
        (
            "mismatched signed metadata",
            lambda routes: routes[f"/repos/{REPOSITORY}/commits/{head}"]["commit"].update(
                message=group_commit["message"].replace(
                    "dependency-version: 7.1.0", "dependency-version: 8.1.0"
                )
            ),
        ),
    ):
        modified = deepcopy(group)
        mutate(modified)
        try:
            _authorize_signed_bot_workflow_pins(Fake(modified), bot_pr, head)
        except Blocked:
            pass
        else:
            raise AssertionError(f"privileged vendor source accepted {label}")

    for bad_vendor in (
        "/repos/untrusted/evil/git/ref/tags/v1.2.3",
        "/repos/actions/setup-python/branches/main",
        "/repos/zizmorcore/zizmor-action/git/ref/tags/latest",
        "/repos/pypa/gh-action-pypi-publish/git/ref/tags/v1.14.3/extra",
    ):
        require(VENDOR_PATH.fullmatch(bad_vendor) is None, "unsafe external publisher API origin")

    # The only permitted control-plane bootstrap binds BOTH exact reviewed
    # producer blobs, exact owner/branch/PR and the complete changed-file set.
    migration = SCANNER_ISOLATION_MIGRATION
    fixture_pr = {
        "number": migration["pr"],
        "state": "open",
        "draft": False,
        "user": {"login": migration["author"], "id": migration["author_id"]},
        "head": {
            "ref": migration["branch"],
            "sha": head,
            "repo": {"full_name": REPOSITORY},
        },
    }
    file_url = f"/repos/{REPOSITORY}/pulls/{migration['pr']}/files?per_page=100"
    auxiliary_routes = {
        f"/repos/{REPOSITORY}/contents/{urllib.parse.quote(path, safe='/')}?ref={head}": {
            "sha": blob
        }
        for path, blob in migration["auxiliary_blobs"].items()
    }
    reviewed_files = [
        {"filename": filename, "status": status}
        for filename, status in migration["changed_files"].items()
    ]
    _authorize_exact_scanner_isolation_migration(
        Fake({file_url: reviewed_files, **auxiliary_routes}),
        fixture_pr,
        migration["producer_blobs"],
    )
    for label, altered_pr, altered_blobs, altered_files in (
        (
            "wrong PR number",
            {**fixture_pr, "number": 999},
            migration["producer_blobs"],
            reviewed_files,
        ),
        (
            "wrong owner id",
            {**fixture_pr, "user": {"login": migration["author"], "id": 0}},
            migration["producer_blobs"],
            reviewed_files,
        ),
        (
            "wrong branch",
            {**fixture_pr, "head": {"ref": "other", "repo": {"full_name": REPOSITORY}}},
            migration["producer_blobs"],
            reviewed_files,
        ),
        (
            "retired main preimage",
            fixture_pr,
            {
                **migration["producer_blobs"],
                WORKFLOW_PATH: ("0" * 40, migration["producer_blobs"][WORKFLOW_PATH][1]),
            },
            reviewed_files,
        ),
        (
            "changed workflow replacement",
            fixture_pr,
            {
                **migration["producer_blobs"],
                WORKFLOW_PATH: (migration["producer_blobs"][WORKFLOW_PATH][0], "1" * 40),
            },
            reviewed_files,
        ),
        (
            "changed scanner replacement",
            fixture_pr,
            {
                **migration["producer_blobs"],
                ".github/scripts/validate_security_stack.py": (
                    migration["producer_blobs"][".github/scripts/validate_security_stack.py"][0],
                    "2" * 40,
                ),
            },
            reviewed_files,
        ),
        (
            "extra source file",
            fixture_pr,
            migration["producer_blobs"],
            [
                *reviewed_files,
                {"filename": ".github/scripts/validate_codeql_sarif.py", "status": "modified"},
            ],
        ),
        ("missing ADR", fixture_pr, migration["producer_blobs"], reviewed_files[:-1]),
    ):
        try:
            _authorize_exact_scanner_isolation_migration(
                Fake({file_url: altered_files, **auxiliary_routes}), altered_pr, altered_blobs
            )
        except Blocked:
            pass
        else:
            raise AssertionError(f"scanner isolation bootstrap admitted: {label}")

    # Auxiliary changed-file identities are immutable, not merely path-scoped.
    for path in migration["auxiliary_blobs"]:
        key = f"/repos/{REPOSITORY}/contents/{urllib.parse.quote(path, safe='/')}?ref={head}"
        corrupted = {**auxiliary_routes, key: {"sha": "9" * 40}}
        try:
            _authorize_exact_scanner_isolation_migration(
                Fake({file_url: reviewed_files, **corrupted}),
                fixture_pr,
                migration["producer_blobs"],
            )
        except Blocked:
            pass
        else:
            raise AssertionError(
                f"scanner isolation bootstrap accepted changed auxiliary blob: {path}"
            )

    event = {"action": "completed", "workflow_run": event_run}
    require(verify(Fake(lookup), event)["head_sha"] == head, "valid exact-head evidence rejected")
    scanner_path = ".github/scripts/validate_security_stack.py"
    # The once-certified scanner migration has merged. The publisher may no
    # longer treat any historical source/PR/blob tuple as privileged authority.
    scanner_url = f"/repos/{REPOSITORY}/contents/{urllib.parse.quote(scanner_path, safe='/')}"
    scanner_head_ref = f"{scanner_url}?ref={head}"
    scanner_main_ref = f"{scanner_url}?ref={main}"
    # A formerly authorized migration blob must have *no* permanent
    # grandfathering privilege after accepted main evolves.
    old_scanner = deepcopy(lookup)
    old_scanner[scanner_main_ref] = {"sha": "2" * 40}
    old_scanner[scanner_head_ref] = {"sha": "89d1eabbb866b16a43497df8aebc4610df35bec8"}
    # Even the exact historical preimage/replacement blob pair from PR #418
    # must now be rejected. Successful merge retires that prior grant.
    retired_grant = deepcopy(lookup)
    retired_grant[scanner_main_ref] = {"sha": "89d1eabbb866b16a43497df8aebc4610df35bec8"}
    retired_grant[scanner_head_ref] = {"sha": "f755168b966a9f5ded03351d7c2e09029fa72e6a"}
    for label, routes in (
        ("formerly certified scanner source", old_scanner),
        ("retired exact PR418 scanner source grant", retired_grant),
        (
            "arbitrary candidate scanner source",
            {**lookup, scanner_head_ref: {"sha": "0" * 40}},
        ),
    ):
        try:
            verify(Fake(routes), event)
        except Blocked:
            pass
        else:
            raise AssertionError(f"accepted-main scanner source equality bypassed: {label}")

    def blocked(routes: dict[str, Any], e: Any, label: str) -> None:
        try:
            verify(Fake(routes), e)
        except Blocked:
            return
        raise AssertionError(f"tampering fixture passed: {label}")

    from copy import deepcopy

    for label, mutate in (
        (
            "fork",
            lambda d: d[f"/repos/{REPOSITORY}/actions/runs/{run_id}"]["head_repository"].update(
                full_name="attacker/fork"
            ),
        ),
        (
            "stale main",
            lambda d: d[f"/repos/{REPOSITORY}/pulls/{prnum}"]["base"].update(sha="9" * 40),
        ),
        (
            "different merge tree",
            lambda d: d[f"/repos/{REPOSITORY}/commits/{merge}"]["commit"]["tree"].update(
                sha="8" * 40
            ),
        ),
        (
            "failed scan",
            lambda d: d[f"/repos/{REPOSITORY}/actions/runs/{run_id}/jobs?per_page=100"]["jobs"][0][
                "steps"
            ][2].update(conclusion="failure"),
        ),
        (
            "modified producer",
            lambda d: d[
                f"/repos/{REPOSITORY}/contents/"
                f"{urllib.parse.quote(WORKFLOW_PATH, safe='/')}?ref={head}"
            ].update(sha="0" * 40),
        ),
        (
            "unbound artifact",
            lambda d: d[f"/repos/{REPOSITORY}/actions/runs/{run_id}/artifacts?per_page=100"][
                "artifacts"
            ][0]["workflow_run"].update(head_sha="9" * 40),
        ),
    ):
        mutated = deepcopy(lookup)
        mutate(mutated)
        blocked(mutated, event, label)
    discover_lookup = deepcopy(lookup)
    discover_lookup[
        f"/repos/{REPOSITORY}/actions/workflows/{WORKFLOW_ID}/runs?event=pull_request&per_page=100&page=1"
    ] = {
        "workflow_runs": [run],
    }
    analysis_path = f"/repos/{REPOSITORY}/code-scanning/analyses?pr={prnum}&per_page=100"
    discover_lookup[analysis_path] = []
    check_path = f"/repos/{REPOSITORY}/commits/{head}/check-runs?per_page=100"
    discover_lookup[check_path] = {"total_count": 0, "check_runs": []}
    require(
        discover(Fake(discover_lookup), trusted_main_sha=main)["head_sha"] == head,
        "trusted scheduler discovery rejected valid PR run",
    )

    # A brand-new authenticated PR head can be absent from the bounded
    # global 300-run feed even while older unrelated scans fill every page.
    # The canonical SHA-filtered fallback must find it without guessing
    # historical IDs or substituting an older completed run.
    saturated = deepcopy(discover_lookup)
    feed = f"/repos/{REPOSITORY}/actions/workflows/{WORKFLOW_ID}/runs"
    for page in (1, 2, 3):
        saturated[f"{feed}?event=pull_request&per_page=100&page={page}"] = {
            "workflow_runs": [
                dict(
                    run,
                    id=1000 + page * 100 + index,
                    head_sha="f" * 40,
                    head_branch="security/unrelated-history",
                )
                for index in range(100)
            ]
        }
    exact_path = f"{feed}?event=pull_request&head_sha={head}&per_page=100&page=1"
    saturated[exact_path] = {"total_count": 1, "workflow_runs": [run]}
    require(
        discover(Fake(saturated), trusted_main_sha=main)["head_sha"] == head,
        "bounded historical feed hid a valid exact-head signed CodeQL scan",
    )
    newest_pending = deepcopy(saturated)
    pending = dict(run, id=run_id + 1, status="in_progress", conclusion=None)
    newest_pending[exact_path]["workflow_runs"] = [pending, run]
    newest_pending[exact_path]["total_count"] = 2
    newest_pending[f"{feed}?event=pull_request&per_page=100&page=3"]["workflow_runs"][50] = run
    require(
        discover(Fake(newest_pending), trusted_main_sha=main) is None,
        "older global-success scan shadowed newer exact-head pending run",
    )
    not_registered = deepcopy(saturated)
    not_registered[exact_path] = {"total_count": 0, "workflow_runs": []}
    require(
        discover(Fake(not_registered), trusted_main_sha=main) is None,
        "missing yet-to-register exact-head CodeQL run was misclassified as final failure",
    )
    for label, invalid in (
        ("wrong SHA", {"total_count": 1, "workflow_runs": [dict(run, head_sha="f" * 40)]}),
        ("incomplete result count", {"total_count": 0, "workflow_runs": [run]}),
        ("untrusted shape", {"total_count": 1, "workflow_runs": ["malformed"]}),
        (
            "failed newest source",
            {"total_count": 1, "workflow_runs": [dict(run, conclusion="failure")]},
        ),
    ):
        corrupt = deepcopy(saturated)
        corrupt[exact_path] = invalid
        try:
            discover(Fake(corrupt), trusted_main_sha=main)
        except Blocked:
            pass
        else:
            raise AssertionError(f"exact-head fallback accepted {label}")

    # Preupload authority must be revalidated AFTER a download: stale results
    # and conflicting native publications cannot consume write authority.
    snapshot = verify(Fake(lookup), event, trusted_main_sha=main)
    revalidate_before_upload(Fake(discover_lookup), snapshot, trusted_main_sha=main)
    for label, mutate in (
        (
            "head moved during download",
            lambda d: d[f"/repos/{REPOSITORY}/pulls/{prnum}"]["head"].update(sha="9" * 40),
        ),
        (
            "PR closed during download",
            lambda d: d[f"/repos/{REPOSITORY}/pulls/{prnum}"].update(state="closed"),
        ),
        (
            "accepted main moved during download",
            lambda d: d[f"/repos/{REPOSITORY}/git/ref/heads/main"]["object"].update(sha="9" * 40),
        ),
        (
            "artifact digest changed during download",
            lambda d: d[f"/repos/{REPOSITORY}/actions/runs/{run_id}/artifacts?per_page=100"][
                "artifacts"
            ][0].update(digest="sha256:" + "0" * 64),
        ),
        (
            "native CodeQL check appeared concurrently",
            lambda d: d[check_path].update(
                total_count=1,
                check_runs=[
                    {
                        "name": "CodeQL",
                        "head_sha": head,
                        "app": {"slug": "github-advanced-security"},
                        "status": "completed",
                        "conclusion": "success",
                    }
                ],
            ),
        ),
        (
            "native analysis appeared concurrently",
            lambda d: d[analysis_path].append(
                {
                    "ref": f"refs/pull/{prnum}/head",
                    "commit_sha": head,
                    "tool": {"name": "CodeQL"},
                    "analysis_key": CODEQL_ANALYSIS_KEY,
                    "category": CODEQL_CATEGORY,
                }
            ),
        ),
        (
            "native check inventory truncated",
            lambda d: d[check_path].update(total_count=1),
        ),
    ):
        mutated = deepcopy(discover_lookup)
        mutate(mutated)
        try:
            revalidate_before_upload(Fake(mutated), snapshot, trusted_main_sha=main)
        except Blocked:
            pass
        else:
            raise AssertionError(f"preupload revalidation accepted: {label}")
    for bad in (
        dict(snapshot, artifact_digest="sha256:" + "0" * 64),
        dict(snapshot, artifact_id="777"),
        dict(snapshot, pr_number="0"),
        dict(snapshot, run_id="unknown"),
        dict(snapshot, head_sha="9" * 40),
        {key: val for key, val in snapshot.items() if key != "base_sha"},
        dict(snapshot, unrecognized="untrusted"),
    ):
        try:
            revalidate_before_upload(Fake(discover_lookup), bad, trusted_main_sha=main)
        except (Blocked, ValueError):
            pass
        else:
            raise AssertionError("preupload revalidation accepted a forged/incomplete snapshot")
    try:
        discover(Fake(discover_lookup), trusted_main_sha="0" * 40)
    except Blocked:
        pass
    else:
        raise AssertionError("stale workflow main SHA was trusted during publication")
    newer_main = deepcopy(discover_lookup)
    newer_main[f"/repos/{REPOSITORY}/git/ref/heads/main"]["object"]["sha"] = "9" * 40
    try:
        discover(Fake(newer_main), trusted_main_sha=main)
    except Blocked:
        pass
    else:
        raise AssertionError("newer accepted main did not block old trusted consumer")
    # A bad or still-running PR cannot starve a distinct verified PR.
    # No auth data or source files from the blocked peer are ever read.
    peer_blocked = deepcopy(discover_lookup)
    peer_pr = deepcopy(pr)
    peer_pr["number"] = prnum + 1
    peer_pr["head"]["sha"] = "1" * 40
    peer_pr["head"]["ref"] = "security/blocked-peer"
    prs_path = f"/repos/{REPOSITORY}/pulls?state=open&base=main&per_page=100&page=1"
    runs_path = (
        f"/repos/{REPOSITORY}/actions/workflows/{WORKFLOW_ID}/runs"
        "?event=pull_request&per_page=100&page=1"
    )
    peer_blocked[prs_path].append(peer_pr)
    peer_run = deepcopy(run)
    peer_run.update(
        id=102,
        head_sha="1" * 40,
        head_branch="security/blocked-peer",
        conclusion="failure",
    )
    peer_blocked[runs_path]["workflow_runs"] = [peer_run, run]
    require(
        discover(Fake(peer_blocked))["head_sha"] == head,
        "failed unrelated CodeQL scan starved valid exact-head publication",
    )
    peer_pending = deepcopy(peer_blocked)
    peer_pending[runs_path]["workflow_runs"][0].update(status="in_progress", conclusion=None)
    require(
        discover(Fake(peer_pending))["head_sha"] == head,
        "in-progress unrelated CodeQL scan starved valid exact-head publication",
    )
    # A stale-but-genuine PR requires a native bot refresh, not a failed
    # trusted-main publisher. No SARIF can be uploaded against its old base.
    stale = deepcopy(discover_lookup)
    stale[prs_path][0]["base"]["sha"] = "9" * 40
    require(
        discover(Fake(stale), trusted_main_sha=main) is None,
        "superseded-base PR incorrectly failed the trusted main publisher",
    )
    malformed_base = deepcopy(stale)
    malformed_base[prs_path][0]["base"]["sha"] = "not-a-sha"
    try:
        discover(Fake(malformed_base), trusted_main_sha=main)
    except Blocked:
        pass
    else:
        raise AssertionError("malformed candidate base was silently treated as stale")
    stale_peer = deepcopy(discover_lookup)
    superseded_pr = deepcopy(pr)
    superseded_pr["number"] = prnum + 1
    superseded_pr["head"]["sha"] = "9" * 40
    superseded_pr["head"]["ref"] = "dependabot/superseded"
    superseded_pr["base"]["sha"] = "8" * 40
    stale_peer[prs_path].append(superseded_pr)
    require(
        discover(Fake(stale_peer), trusted_main_sha=main)["head_sha"] == head,
        "stale peer prevented independent exact-base CodeQL publication",
    )
    moved_midflight = deepcopy(discover_lookup)
    # Separate the list snapshot from the detail snapshot: deepcopy
    # intentionally preserves shared test-object aliases.
    detail_path = f"/repos/{REPOSITORY}/pulls/{prnum}"
    moved_midflight[detail_path] = deepcopy(pr)
    moved_midflight[detail_path]["base"]["sha"] = "9" * 40
    try:
        discover(Fake(moved_midflight), trusted_main_sha=main)
    except Blocked:
        pass
    else:
        raise AssertionError("base movement after candidate admission bypassed revalidation")

    # A genuinely pending newest PR CodeQL run is not itself a failure
    # of the trusted main-owned publisher. It MUST shadow an older green
    # run, emit no publication target, and rely on the completed-run wake.
    for pending_state in ("queued", "in_progress", "waiting", "requested", "pending"):
        newest_pending = deepcopy(discover_lookup)
        pending_run = deepcopy(run)
        pending_run.update(id=102, status=pending_state, conclusion=None)
        newest_pending[runs_path]["workflow_runs"] = [pending_run, run]
        require(
            discover(Fake(newest_pending)) is None,
            f"unfinished {pending_state} scan was treated as publishable CodeQL evidence",
        )
        inconsistent = deepcopy(newest_pending)
        inconsistent[runs_path]["workflow_runs"][0]["conclusion"] = "success"
        try:
            discover(Fake(inconsistent))
        except Blocked:
            pass
        else:
            raise AssertionError(
                "pending CodeQL scan with a forged terminal conclusion was silently deferred"
            )

    newest_failed = deepcopy(discover_lookup)
    newer = deepcopy(run)
    newer["id"] = 102
    newer["conclusion"] = "failure"
    newest_failed[
        f"/repos/{REPOSITORY}/actions/workflows/{WORKFLOW_ID}/runs?event=pull_request&per_page=100&page=1"
    ]["workflow_runs"] = [newer, run]
    try:
        discover(Fake(newest_failed))
    except Blocked:
        pass
    else:
        raise AssertionError("older successful CodeQL run concealed latest failed run")
    already = deepcopy(discover_lookup)
    existing = {
        "tool": {"name": "CodeQL"},
        "ref": f"refs/pull/{prnum}/head",
        "commit_sha": head,
        "analysis_key": CODEQL_ANALYSIS_KEY,
        "category": CODEQL_CATEGORY,
        "error": "",
        "warning": "",
    }
    already[analysis_path] = [existing]
    already[check_path] = {
        "total_count": 1,
        "check_runs": [
            {
                "name": "CodeQL",
                "head_sha": head,
                "app": {"slug": "github-advanced-security"},
                "status": "completed",
                "conclusion": "success",
            }
        ],
    }
    require(discover(Fake(already)) is None, "already published successful CodeQL head not skipped")
    all_blocked = deepcopy(peer_blocked)
    all_blocked[analysis_path] = [existing]
    all_blocked[check_path] = deepcopy(already[check_path])
    try:
        discover(Fake(all_blocked))
    except Blocked:
        pass
    else:
        raise AssertionError("blocked peer was silently reported as no outstanding work")
    neutral = deepcopy(already)
    neutral[check_path]["check_runs"][0]["conclusion"] = "neutral"
    try:
        discover(Fake(neutral))
    except Blocked:
        pass
    else:
        raise AssertionError("neutral native CodeQL check falsely counted as success")
    omitted = deepcopy(already)
    omitted[check_path]["total_count"] = 0
    omitted[check_path]["check_runs"] = []
    try:
        discover(Fake(omitted))
    except Blocked:
        pass
    else:
        raise AssertionError("missing native CodeQL check falsely counted as success")
    # Category disagreement despite an existing native app check is a
    # contradictory signal. Never call the uploader again to bury it.
    # The API's analysis_key identifies the trusted main-only uploader,
    # not the unprivileged source CodeQL producer. Keep both identities pinned.
    wrong_publisher = deepcopy(already)
    wrong_publisher[analysis_path][0]["analysis_key"] = CODEQL_CATEGORY
    try:
        discover(Fake(wrong_publisher))
    except Blocked:
        pass
    else:
        raise AssertionError("source CodeQL job spoofed trusted publisher analysis_key")
    wrong_category = deepcopy(already)
    wrong_category[analysis_path][0]["category"] = f"{CODEQL_CATEGORY}/"
    try:
        discover(Fake(wrong_category))
    except Blocked:
        pass
    else:
        raise AssertionError("SARIF trailing slash spoofed exact published category")
    unrelated = deepcopy(already)
    unrelated[analysis_path][0]["analysis_key"] = "(default)"
    unrelated[analysis_path][0]["category"] = ""
    try:
        discover(Fake(unrelated))
    except Blocked:
        pass
    else:
        raise AssertionError("native CodeQL category conflict triggered a duplicate upload")
    missing_category = deepcopy(already)
    missing_category[analysis_path] = []
    try:
        discover(Fake(missing_category))
    except Blocked:
        pass
    else:
        raise AssertionError("missing active inventory with a native check triggered reupload")
    # A different tool's same-named check cannot impersonate native CodeQL.
    different_app = deepcopy(missing_category)
    different_app[check_path]["check_runs"][0]["app"]["slug"] = "github-actions"
    require(
        discover(Fake(different_app))["head_sha"] == head,
        "non-native CodeQL check falsely blocked authenticated initial publication",
    )
    neutral_without_category = deepcopy(missing_category)
    neutral_without_category[check_path]["check_runs"][0]["conclusion"] = "neutral"
    try:
        discover(Fake(neutral_without_category))
    except Blocked:
        pass
    else:
        raise AssertionError("native neutral with missing category triggered duplicate upload")
    invalid = deepcopy(already)
    invalid[analysis_path][0]["error"] = "integrity failure"
    try:
        discover(Fake(invalid))
    except Blocked:
        pass
    else:
        raise AssertionError("failed published CodeQL analysis concealed as a success")
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        sarif_file = root / "actions.sarif"
        python_sarif = root / "python.sarif"
        doc = {
            "version": "2.1.0",
            "runs": [
                {
                    "tool": {
                        "driver": {
                            "name": "CodeQL",
                            "semanticVersion": "2.20.0",
                            "informationUri": "https://github.com/github/codeql",
                            "rules": [],
                        }
                    },
                    "results": [],
                }
            ],
        }
        sarif_file.write_text(json.dumps(doc), encoding="utf-8")
        python_sarif.write_text(json.dumps(doc), encoding="utf-8")
        verify_sarif(root)
        python_sarif.unlink()
        try:
            verify_sarif(root)
        except Blocked:
            pass
        else:
            raise AssertionError("partial CodeQL language evidence was accepted")
        python_sarif.write_text(json.dumps(doc), encoding="utf-8")
        doc["runs"][0]["results"].append({"ruleId": "dangerous"})
        sarif_file.write_text(json.dumps(doc), encoding="utf-8")
        try:
            verify_sarif(root)
        except Blocked:
            pass
        else:
            raise AssertionError("alert-containing CodeQL SARIF accepted")
        doc["runs"][0]["results"] = []
        doc["runs"][0]["automationDetails"] = {"id": "attacker/other-scan/"}
        sarif_file.write_text(json.dumps(doc), encoding="utf-8")
        try:
            verify_sarif(root)
        except Blocked:
            pass
        else:
            raise AssertionError("SARIF with conflicting category accepted")
        doc["runs"][0]["automationDetails"] = {"id": f"{CODEQL_CATEGORY}/"}
        sarif_file.write_text(json.dumps(doc), encoding="utf-8")
        verify_sarif(root)
        python_sarif.rename(root / "unverified.sarif")
        try:
            verify_sarif(root)
        except Blocked:
            pass
        else:
            raise AssertionError("forged CodeQL language filename accepted")
    print("Trusted CodeQL PR publication provenance negative fixtures passed")


def main() -> int:
    ap = argparse.ArgumentParser()
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--discover", action="store_true")
    mode.add_argument("--revalidate-target", action="store_true")
    mode.add_argument("--verify-sarif", metavar="DIR", type=Path)
    mode.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    try:
        if args.self_test:
            self_test()
        elif args.verify_sarif is not None:
            verify_sarif(args.verify_sarif)
            print("CodeQL source run and zero-alert SARIF schema verified")
        elif args.revalidate_target:
            require(
                os.environ.get("GITHUB_REF") == "refs/heads/main",
                "privileged preupload check invoked outside accepted main",
            )
            expected = {
                "pr_number": os.environ["EXPECTED_PR_NUMBER"],
                "head_sha": os.environ["EXPECTED_HEAD_SHA"],
                "base_sha": os.environ["EXPECTED_BASE_SHA"],
                "run_id": os.environ["EXPECTED_RUN_ID"],
                "artifact_id": os.environ["EXPECTED_ARTIFACT_ID"],
                "artifact_digest": os.environ["EXPECTED_ARTIFACT_DIGEST"],
            }
            revalidate_before_upload(
                GitHubRead(os.environ["GH_TOKEN"]),
                expected,
                trusted_main_sha=os.environ["TRUSTED_MAIN_SHA"],
            )
            print("Exact PR head, accepted main, verified artifact and native state revalidated")
        else:
            require(
                os.environ.get("GITHUB_REF") == "refs/heads/main",
                "privileged publisher invoked outside accepted main",
            )
            value = discover(
                GitHubRead(os.environ["GH_TOKEN"]),
                trusted_main_sha=os.environ["TRUSTED_MAIN_SHA"],
            )
            with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as f:
                f.write(f"has_target={'true' if value else 'false'}\n")
                if value:
                    for key, val in value.items():
                        f.write(f"{key}={val}\n")
            if value:
                print("Authenticated same-repo CodeQL scan and exact PR head", value["pr_number"])
            else:
                print("No eligible PR-head SAST scan; no report fabricated")
    except (Blocked, ValueError, KeyError, OSError) as exc:
        print(f"BLOCKED: trusted CodeQL PR publication: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
