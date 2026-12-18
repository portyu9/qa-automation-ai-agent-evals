#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import copy
import json
import os
import re
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = ROOT / ".github" / "dependency-governance.json"
API_ROOT = "https://api.github.com"
API_VERSION = "2022-11-28"
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
GET_SERVER_RETRY_STATUSES = frozenset({500, 502, 503, 504})
GET_SERVER_RETRY_ATTEMPTS = 3
GET_SERVER_RETRY_DELAY_SECONDS = 0.25
BOT_LOGIN = "dependabot[bot]"
BOT_USER_ID = 49699333
# Native protected branch-rule check-run integration identity, not user-controlled labels.
GITHUB_ACTIONS_APP_ID = 15368
BOT_EMAIL = "49699333+dependabot[bot]@users.noreply.github.com"
TRUSTED_COMMITTER_LOGIN = "web-flow"
TRUSTED_COMMITTER_NAME = "GitHub"
TRUSTED_COMMITTER_EMAIL = "noreply@github.com"
SIGNED_OFF_BY = "Signed-off-by: dependabot[bot] <support@github.com>"
ACTION_LINE = re.compile(
    r"^\s*(?:-\s+)?uses:\s+(?P<action>[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+)"
    r"@(?P<sha>[0-9a-f]{40})(?:\s+#\s+(?:v(?P<version>\d+(?:\.\d+){0,2})"
    r"|(?P<release>release/v1 \d{4}-\d{2}-\d{2})))?\s*$"
)
UPDATE_TYPE = re.compile(
    r"^\s*update-type:\s*(?P<kind>(?:version|security)-update:semver-(?:patch|minor|major))\s*$",
    re.MULTILINE,
)
SHA = re.compile(r"^[0-9a-f]{40}$")
POST_MERGE_WORKFLOW_EVENTS = {"push", "workflow_dispatch"}
POST_MERGE_REGISTRATION_ATTEMPTS = 15
POST_MERGE_REGISTRATION_DELAY_SECONDS = 2
DEPENDENCY_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*")
MAX_MANIFEST_BYTES = 256 * 1024
OWNER_REVIEW_MARKER = "<!-- dependency-governance:owner-review:"
OWNER_APPROVAL_MARKER = "<!-- dependency-governance:owner-approval:"
OWNER_REFRESH_MARKER = "<!-- dependency-governance:owner-refresh:"
OWNER_RECOVERY_MARKER = "<!-- dependency-governance:owner-recovery:"
# Security-control files acquired since the original Dependabot governance
# contract. These are not themselves bot-editable authority declarations.
# The existing reviewed action-pin-only workflow exception remains separate.
SAST_CONTROL_PATHS = (
    ".github/semantic-adr-policy.json",
    ".github/scripts/audit_live_repo_controls.py",
    ".github/scripts/validate_semantic_adr.py",
    ".github/scripts/validate_workflow_graph.py",
    ".github/scripts/verify_codeql_pr_publication.py",
    ".github/scripts/verify_native_pr_codeql.py",
    ".github/scripts/verify_required_codeql.py",
    ".github/workflows/codeql-pr-publisher.yml",
    ".github/workflows/security-scorecard.yml",
    ".github/workflows/security.yml",
)


class GovernanceError(RuntimeError):
    """Operational/configuration failure: the workflow must fail."""


class PolicyBlock(RuntimeError):
    """Expected fail-closed decision: leave the pull request open."""


class MainSuperseded(GovernanceError):
    """The exact trusted-main post-merge subject was displaced during recovery."""

    def __init__(self, expected_sha: str, observed_sha: str):
        self.expected_sha = require_sha(expected_sha, "superseded main expected SHA")
        self.observed_sha = require_sha(observed_sha, "superseded main observed SHA")
        if self.expected_sha == self.observed_sha:
            raise GovernanceError("superseded-main evidence must prove a different head")
        super().__init__(
            f"main advanced during post-merge qualification: "
            f"expected {self.expected_sha}, observed {self.observed_sha}"
        )


def unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(value for value in values if value))


def load_config(path: Path | None = None) -> dict[str, Any]:
    config_path = path or Path(os.environ.get("GOVERNANCE_CONFIG", DEFAULT_CONFIG))
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GovernanceError(f"unable to read governance config {config_path}: {exc}") from exc
    errors = validate_config(config)
    if errors:
        raise GovernanceError("invalid dependency governance config:\n- " + "\n- ".join(errors))
    return config


def validate_config(config: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if config.get("schemaVersion") != 1:
        errors.append("schemaVersion must equal 1")
    repository = config.get("repository")
    if not isinstance(repository, str) or repository.count("/") != 1:
        errors.append("repository must be owner/name")
    if config.get("baseBranch") != "main":
        errors.append("baseBranch must equal main")
    if config.get("mergeMethod") != "merge":
        errors.append("mergeMethod must equal merge")
    if config.get("automergeEnabled") is not True:
        errors.append("automergeEnabled must be true")
    if config.get("statusCommentMarker") != "<!-- dependency-governance:v1 -->":
        errors.append("statusCommentMarker must equal the v1 governance marker")
    pages = config.get("maxPaginationPages")
    if not isinstance(pages, int) or isinstance(pages, bool) or not (1 <= pages <= 20):
        errors.append("maxPaginationPages must be an integer from 1 to 20")
    if config.get("ownerApprovalRequired") is not True:
        errors.append("ownerApprovalRequired must remain true")
    if (
        not isinstance(config.get("ownerApprovalLogin"), str)
        or not config["ownerApprovalLogin"].strip()
    ):
        errors.append("ownerApprovalLogin must be non-empty")
    owner_id = config.get("ownerApprovalUserId")
    if not isinstance(owner_id, int) or isinstance(owner_id, bool) or owner_id <= 0:
        errors.append("ownerApprovalUserId must be a positive integer")
    escalation_minutes = config.get("nativeRefreshEscalationMinutes")
    if (
        not isinstance(escalation_minutes, int)
        or isinstance(escalation_minutes, bool)
        or not 30 <= escalation_minutes <= 1440
    ):
        errors.append("nativeRefreshEscalationMinutes must be an integer from 30 to 1440")
    if config.get("pipMode") != "exact-subject-green":
        errors.append("pipMode must equal exact-subject-green")
    if config.get("pipManifestPaths") != ["pyproject.toml"]:
        errors.append("pipManifestPaths must equal [pyproject.toml]")
    for key, maximum in (("maxChangedFiles", 100), ("maxPullRequestAgeDays", 90)):
        value = config.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or not (1 <= value <= maximum):
            errors.append(f"{key} must be an integer from 1 to {maximum}")
    labels = config.get("manualReviewLabels")
    if (
        not isinstance(labels, list)
        or not labels
        or not all(isinstance(x, str) and x.strip() for x in labels)
    ):
        errors.append("manualReviewLabels must be a non-empty string list")
    paths = config.get("manualReviewPaths")
    if (
        not isinstance(paths, list)
        or not paths
        or not all(isinstance(x, str) and x.strip() for x in paths)
    ):
        errors.append("manualReviewPaths must be a non-empty string list")
        paths = []
    critical = {
        ".github/dependabot.yml",
        ".github/dependency-governance.json",
        ".github/dependency-recovery.json",
        ".github/scripts/dependency_governance.py",
        ".github/scripts/dependency_governance_selfcheck.py",
        ".github/scripts/dependency_lock_publisher.py",
        ".github/scripts/dependency_lock_publisher_selfcheck.py",
        ".github/scripts/dependency_lock_provenance.py",
        ".github/workflows/dependency-lock-publisher.yml",
        ".github/workflows/dependency-locks.yml",
        ".github/scripts/dependency_recovery.py",
        ".github/scripts/dependency_recovery_selfcheck.py",
        ".github/scripts/validate_codeql_sarif.py",
        ".github/scripts/validate_codeql_sarif_selfcheck.py",
        ".github/scripts/validate_security_stack.py",
        ".github/workflows/dependency-governance.yml",
        ".github/workflows/codeql.yml",
    }
    critical.update(SAST_CONTROL_PATHS)
    for item in sorted(critical):
        if item not in paths:
            errors.append(f"{item} must require manual review")
    checks = config.get("requiredChecks")
    if checks != ["ci-gate", "CodeQL", "Package integrity"]:
        errors.append("requiredChecks must require ci-gate, CodeQL, and Package integrity")

    expected_workflows = [
        {
            "workflow": "security",
            "gate": "security-gate",
            "file": "security.yml",
        },
        {
            "workflow": "CodeQL",
            "gate": "CodeQL",
            "file": "codeql.yml",
        },
        {
            "workflow": "ci",
            "gate": "ci-gate",
            "file": "ci.yml",
            "subjectInput": "subject_sha",
        },
    ]
    if config.get("requiredWorkflows") != expected_workflows:
        errors.append(
            "requiredWorkflows must require ordered Security, CodeQL, and exact-subject CI main requalification"
        )
    allowed = config.get("allowedActionUpdateTypes")
    expected_allowed = {
        "version-update:semver-patch",
        "version-update:semver-minor",
        "version-update:semver-major",
        "security-update:semver-patch",
        "security-update:semver-minor",
        "security-update:semver-major",
    }
    if not isinstance(allowed, list) or set(allowed) != expected_allowed:
        errors.append(
            "allowedActionUpdateTypes must be exactly patch/minor/major version and security updates"
        )
    publish = config.get("publishTrustedStatus")
    if not isinstance(publish, bool):
        errors.append("publishTrustedStatus must be boolean")
    if publish and config.get("trustedStatusContext") != "Trusted PR Gate":
        errors.append("trustedStatusContext must equal Trusted PR Gate when publication is enabled")
    return unique(errors)


def _paginated_rows(payload: Any, path: str) -> list[dict[str, Any]]:
    """Extract one known GitHub collection without treating an empty collection as absent."""
    if isinstance(payload, dict):
        keys = [key for key in ("check_runs", "workflow_runs", "jobs") if key in payload]
        if len(keys) != 1:
            raise GovernanceError(f"unexpected paginated response for {path}")
        rows = payload[keys[0]]
    else:
        rows = payload
    if not isinstance(rows, list):
        raise GovernanceError(f"unexpected paginated response for {path}")
    if not all(isinstance(row, dict) for row in rows):
        raise GovernanceError(f"unexpected paginated response row for {path}")
    return rows


class GitHubApi:
    def __init__(self, token: str, repository: str) -> None:
        if not token:
            raise GovernanceError("GITHUB_TOKEN is required")
        if repository.count("/") != 1:
            raise GovernanceError("repository must be owner/name")
        self.token = token
        self.repository = repository
        self.root = f"{API_ROOT}/repos/{repository}"

    def _urlopen(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        token: str | None = None,
        max_bytes: int = MAX_RESPONSE_BYTES,
        api_version: str | None = None,
    ) -> bytes:
        if api_version is not None and (
            api_version != "2026-03-10"
            or re.fullmatch(r"/dependabot/updates(?:/[1-9][0-9]*)?", path) is None
        ):
            raise GovernanceError("native API version override is outside Dependabot updates")
        if path == f"{API_ROOT}/user":
            url = path
        elif path.startswith("/") and ".." not in path:
            url = f"{self.root}{path}"
        else:
            raise GovernanceError(
                "GitHub API path must be repository-local or the authenticated-user endpoint"
            )
        data = None if payload is None else json.dumps(payload, separators=(",", ":")).encode()
        request = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token or self.token}",
                "X-GitHub-Api-Version": api_version or API_VERSION,
                "User-Agent": "dependabot-governance",
                **({"Content-Type": "application/json"} if data is not None else {}),
            },
        )
        # Retry only idempotent, authenticated reads after transient GitHub
        # server responses. Never replay a write or a policy/auth failure.
        for attempt in range(GET_SERVER_RETRY_ATTEMPTS):
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    raw = response.read(max_bytes + 1)
                break
            except urllib.error.HTTPError as exc:
                detail = exc.read(4096).decode("utf-8", errors="replace")
                if (
                    method == "GET"
                    and exc.code in GET_SERVER_RETRY_STATUSES
                    and attempt + 1 < GET_SERVER_RETRY_ATTEMPTS
                ):
                    time.sleep(GET_SERVER_RETRY_DELAY_SECONDS * (attempt + 1))
                    continue
                raise GovernanceError(
                    f"GitHub API {method} {path} failed HTTP {exc.code}: {detail}"
                ) from exc
            except urllib.error.URLError as exc:
                raise GovernanceError(
                    f"GitHub API {method} {path} transport failure: {exc}"
                ) from exc
        if len(raw) > max_bytes:
            raise GovernanceError(f"GitHub API {method} {path} exceeded bounded response size")
        return raw

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        token: str | None = None,
        api_version: str | None = None,
    ) -> Any:
        options = {"api_version": api_version} if api_version is not None else {}
        raw = self._urlopen(method, path, payload, token=token, **options)
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise GovernanceError(f"GitHub API {method} {path} returned malformed JSON") from exc

    def raw(self, method: str, path: str, *, max_bytes: int = 4 * 1024 * 1024) -> bytes:
        return self._urlopen(method, path, max_bytes=max_bytes)

    def get(self, path: str) -> Any:
        return self.request("GET", path)

    def post(
        self, path: str, payload: dict[str, Any] | None = None, *, token: str | None = None
    ) -> Any:
        return self.request("POST", path, payload, token=token)

    def put(self, path: str, payload: dict[str, Any]) -> Any:
        return self.request("PUT", path, payload)

    def list_all(self, path: str, *, max_pages: int = 10) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        separator = "&" if "?" in path else "?"
        for page in range(1, max_pages + 1):
            payload = self.get(f"{path}{separator}per_page=100&page={page}")
            rows = _paginated_rows(payload, path)
            items.extend(row for row in rows if isinstance(row, dict))
            if len(rows) < 100:
                break
        else:
            raise GovernanceError(f"pagination limit reached for {path}")
        return items


def require_sha(value: Any, label: str) -> str:
    if not isinstance(value, str) or SHA.fullmatch(value) is None:
        raise PolicyBlock(f"{label} is not a canonical 40-character SHA")
    return value


def _labels(pr: dict[str, Any]) -> set[str]:
    return {
        str(row.get("name"))
        for row in pr.get("labels", [])
        if isinstance(row, dict) and isinstance(row.get("name"), str)
    }


def path_matches(path: str, protected: str) -> bool:
    protected = protected.rstrip("/")
    return path == protected or path.startswith(protected + "/")


def _parse_time(value: Any) -> datetime:
    if not isinstance(value, str) or not value:
        raise PolicyBlock("pull request creation time is missing")
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PolicyBlock("pull request creation time is invalid") from exc
    if dt.tzinfo is None:
        raise PolicyBlock("pull request creation time lacks timezone")
    return dt.astimezone(UTC)


def validate_pr_identity(
    api: GitHubApi, pr: dict[str, Any], config: dict[str, Any]
) -> tuple[str, str, int]:
    number = pr.get("number")
    if not isinstance(number, int) or number < 1:
        raise PolicyBlock("invalid pull request number")
    user = pr.get("user") or {}
    if user.get("login") != BOT_LOGIN or user.get("id") != BOT_USER_ID:
        raise PolicyBlock("pull request is not the exact Dependabot identity")
    if pr.get("state") != "open" or pr.get("draft") is not False:
        raise PolicyBlock("pull request is not open and non-draft")
    if pr.get("mergeable") is not True:
        raise PolicyBlock("pull request is not currently and definitively mergeable")
    head = pr.get("head") or {}
    base = pr.get("base") or {}
    head_repo = head.get("repo") or {}
    base_repo = base.get("repo") or {}
    if (
        head_repo.get("full_name") != config["repository"]
        or base_repo.get("full_name") != config["repository"]
    ):
        raise PolicyBlock("Dependabot pull request must use repository-owned head and base")
    if base.get("ref") != config["baseBranch"]:
        raise PolicyBlock("pull request does not target main")
    head_sha = require_sha(head.get("sha"), "head SHA")
    base_sha = require_sha(base.get("sha"), "base SHA")
    live_branch = api.get(f"/branches/{urllib.parse.quote(config['baseBranch'], safe='')}")
    live_sha = require_sha(((live_branch or {}).get("commit") or {}).get("sha"), "live main SHA")
    if base_sha != live_sha:
        raise PolicyBlock("pull request base is stale; wait for Dependabot native rebase")
    if _labels(pr) & set(config["manualReviewLabels"]):
        raise PolicyBlock("pull request carries a manual-review blocker label")
    age_days = (datetime.now(UTC) - _parse_time(pr.get("created_at"))).total_seconds() / 86400
    if age_days < 0 or age_days > config["maxPullRequestAgeDays"]:
        raise PolicyBlock("pull request is outside the bounded automatic-merge age")
    return head_sha, base_sha, number


def validate_commits(api: GitHubApi, number: int, config: dict[str, Any]) -> None:
    commits = api.list_all(f"/pulls/{number}/commits", max_pages=2)
    if len(commits) not in {1, 2}:
        raise PolicyBlock(
            f"automatic governance requires canonical Dependabot or trusted publisher chain, found {len(commits)}"
        )
    # In the two-commit case, the first commit retains the canonical Dependabot
    # signature checks below; the second is separately proved against the
    # accepted-main trusted publisher contract and every exact lock blob.
    if len(commits) == 2 and (commits[1].get("sha") or "") == (commits[0].get("sha") or ""):
        raise PolicyBlock("publisher and Dependabot source cannot have identical SHA")
    row = commits[0]
    author = row.get("author") or {}
    committer = row.get("committer") or {}
    commit = row.get("commit") or {}
    raw_author = commit.get("author") or {}
    raw_committer = commit.get("committer") or {}
    verification = commit.get("verification") or {}
    message = commit.get("message")
    if author.get("login") != BOT_LOGIN or author.get("id") != BOT_USER_ID:
        raise PolicyBlock("commit author is not the exact Dependabot identity")
    if raw_author.get("email") != BOT_EMAIL:
        raise PolicyBlock("commit author email does not match canonical Dependabot identity")
    if committer.get("login") != TRUSTED_COMMITTER_LOGIN:
        raise PolicyBlock("commit committer is not GitHub web-flow")
    if (
        raw_committer.get("name") != TRUSTED_COMMITTER_NAME
        or raw_committer.get("email") != TRUSTED_COMMITTER_EMAIL
    ):
        raise PolicyBlock("commit committer metadata is not canonical GitHub metadata")
    if verification.get("verified") is not True or verification.get("reason") != "valid":
        raise PolicyBlock("Dependabot commit signature is not verified-valid")
    if not isinstance(message, str) or SIGNED_OFF_BY not in message:
        raise PolicyBlock("Dependabot Signed-off-by provenance is missing")
    update_types = UPDATE_TYPE.findall(message)
    if not update_types:
        raise PolicyBlock("Dependabot update-type metadata is missing")
    unexpected = sorted(set(update_types) - set(config["allowedActionUpdateTypes"]))
    if unexpected:
        raise PolicyBlock("update type requires manual review: " + ", ".join(unexpected))


def changed_files(api: GitHubApi, number: int, config: dict[str, Any]) -> list[dict[str, Any]]:
    files = api.list_all(f"/pulls/{number}/files", max_pages=2)
    if not files:
        raise PolicyBlock("pull request has no changed files")
    if len(files) > config["maxChangedFiles"]:
        raise PolicyBlock("pull request exceeds the automatic changed-file limit")
    for row in files:
        path = row.get("filename")
        if not isinstance(path, str) or not path:
            raise PolicyBlock("changed file path is invalid")
    return files


def require_unprotected_non_action_scope(
    files: list[dict[str, Any]], config: dict[str, Any]
) -> None:
    """Keep control-plane paths manual unless the whole diff proves exact action-pin semantics."""
    for row in files:
        path = str(row["filename"])
        for protected in config["manualReviewPaths"]:
            if path_matches(path, protected):
                raise PolicyBlock(f"control-plane path requires manual review: {path}")


def parse_action_change(
    line: str,
) -> tuple[str, str, tuple[int, ...] | str | None] | None:
    match = ACTION_LINE.fullmatch(line)
    if match is None:
        return None
    release = match.group("release")
    # This fixed major-channel annotation exists only on the isolated PyPI
    # publisher; otherwise require the existing vX.Y.Z or bare pin grammar.
    if release is not None and match.group("action") != "pypa/gh-action-pypi-publish":
        return None
    version = match.group("version")
    return (
        match.group("action"),
        match.group("sha"),
        tuple(int(part) for part in version.split(".")) if version is not None else release,
    )


def validate_action_semantics(files: list[dict[str, Any]]) -> None:
    for row in files:
        path = str(row["filename"])
        if not path.startswith(".github/workflows/") or not path.endswith((".yml", ".yaml")):
            raise PolicyBlock(f"non-workflow change requires manual review: {path}")
        if row.get("status") != "modified":
            raise PolicyBlock(f"workflow creation/deletion/rename requires manual review: {path}")
        patch = row.get("patch")
        if not isinstance(patch, str) or not patch:
            raise PolicyBlock(f"workflow patch is unavailable or too large: {path}")
        removed: list[tuple[str, str, tuple[int, ...] | str | None]] = []
        added: list[tuple[str, str, tuple[int, ...] | str | None]] = []
        for raw in patch.splitlines():
            if not raw or raw.startswith(("@@", " ", "\\")):
                continue
            if raw[0] not in {"+", "-"}:
                continue
            parsed = parse_action_change(raw[1:])
            if parsed is None:
                raise PolicyBlock(
                    f"non-action semantic change requires manual review in {path}: {raw[:160]}"
                )
            (added if raw[0] == "+" else removed).append(parsed)
        if not removed or len(removed) != len(added):
            raise PolicyBlock(f"workflow update must replace action pins one-for-one: {path}")
        if Counter(item[0] for item in removed) != Counter(item[0] for item in added):
            raise PolicyBlock(f"workflow update changes action identities: {path}")
        for action in sorted(set(item[0] for item in removed)):
            old = [item for item in removed if item[0] == action]
            new = [item for item in added if item[0] == action]
            old_versions = {item[2] for item in old}
            new_versions = {item[2] for item in new}
            old_shas = {item[1] for item in old}
            new_shas = {item[1] for item in new}
            if (
                len(old_versions) != 1
                or len(new_versions) != 1
                or len(old_shas) != 1
                or len(new_shas) != 1
            ):
                raise PolicyBlock(
                    f"ambiguous repeated action update requires manual review: {action}"
                )
            old_v = next(iter(old_versions))
            new_v = next(iter(new_versions))
            if (old_v is None) != (new_v is None):
                raise PolicyBlock(
                    f"action version annotations must be consistently present: {action}"
                )
            # Older pins can lack version annotations. A fixed PyPI release/v1
            # channel instead carries a release date, not a semver number:
            # preserve it byte-for-byte and only within the isolated workflow.
            if isinstance(old_v, str) or isinstance(new_v, str):
                if (
                    action != "pypa/gh-action-pypi-publish"
                    or path != ".github/workflows/publish-pypi.yml"
                    or not isinstance(old_v, str)
                    or not isinstance(new_v, str)
                    or old_v != new_v
                ):
                    raise PolicyBlock("native PyPI release/v1 annotation changed")
            elif (
                isinstance(old_v, tuple)
                and isinstance(new_v, tuple)
                and (new_v < old_v or (new_v == old_v and len(old_v) != 1))
            ):
                raise PolicyBlock(
                    f"action release must advance, except unchanged major-only pin: {action}"
                )
            if next(iter(old_shas)) == next(iter(new_shas)):
                raise PolicyBlock(f"action SHA did not change: {action}")


def _repo_text_at_sha(api: GitHubApi, path: str, sha: str) -> str:
    payload = api.get(
        f"/contents/{urllib.parse.quote(path, safe='/')}?ref={urllib.parse.quote(sha, safe='')}"
    )
    if not isinstance(payload, dict) or payload.get("type") != "file":
        raise PolicyBlock(f"unable to resolve repository file at exact subject: {path}")
    size = payload.get("size")
    encoded = payload.get("content")
    if (
        not isinstance(size, int)
        or isinstance(size, bool)
        or size < 1
        or size > MAX_MANIFEST_BYTES
        or payload.get("encoding") != "base64"
        or not isinstance(encoded, str)
    ):
        raise PolicyBlock(f"repository file exceeds bounded manifest contract: {path}")
    try:
        raw = base64.b64decode("".join(encoded.split()), validate=True)
        text = raw.decode("utf-8")
    except (ValueError, UnicodeDecodeError) as exc:
        raise PolicyBlock(f"repository file is not canonical UTF-8/base64: {path}") from exc
    if len(raw) != size or not text or "\x00" in text:
        raise PolicyBlock(f"repository file identity/size contract failed: {path}")
    return text


def _canonical_dependency_name(raw: str, *, context: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise PolicyBlock(f"{context} contains an invalid dependency declaration")
    lowered = raw.lower()
    if any(token in lowered for token in ("@", ";", "://", "git+", "file:", "../", "./")):
        raise PolicyBlock(f"{context} introduces URL/VCS/path/marker authority: {raw}")
    match = DEPENDENCY_NAME.match(raw.strip())
    if match is None:
        raise PolicyBlock(f"{context} contains an unparseable dependency declaration: {raw}")
    remainder = raw.strip()[match.end() :].lstrip()
    if remainder.startswith("["):
        close = remainder.find("]")
        if close <= 1:
            raise PolicyBlock(f"{context} contains malformed dependency extras: {raw}")
        remainder = remainder[close + 1 :].lstrip()
    if remainder and remainder[0] not in "<>=!~":
        raise PolicyBlock(f"{context} contains unsupported dependency syntax: {raw}")
    return re.sub(r"[-_.]+", "-", match.group(0)).lower()


def _dependency_map(values: Any, *, context: str) -> dict[str, str]:
    if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
        raise PolicyBlock(f"{context} must be a string list")
    result: dict[str, str] = {}
    for raw in values:
        name = _canonical_dependency_name(raw, context=context)
        if name in result:
            raise PolicyBlock(f"{context} contains duplicate dependency identity: {name}")
        result[name] = raw
    return result


def _validate_same_dependency_identities(before: Any, after: Any, *, context: str) -> bool:
    old = _dependency_map(before, context=context)
    new = _dependency_map(after, context=context)
    if set(old) != set(new):
        raise PolicyBlock(
            f"{context} dependency identities changed; add/remove/rename requires review"
        )
    return old != new


def validate_pyproject_dependency_semantics(before_text: str, after_text: str) -> None:
    try:
        before = tomllib.loads(before_text)
        after = tomllib.loads(after_text)
    except tomllib.TOMLDecodeError as exc:
        raise PolicyBlock(f"pyproject.toml is not valid TOML: {exc}") from exc
    if not isinstance(before, dict) or not isinstance(after, dict):
        raise PolicyBlock("pyproject.toml root must be a table")

    before_control = copy.deepcopy(before)
    after_control = copy.deepcopy(after)
    changed = False

    for original, control, label in (
        (before, before_control, "before"),
        (after, after_control, "after"),
    ):
        project = original.get("project")
        build = original.get("build-system")
        control_project = control.get("project")
        control_build = control.get("build-system")
        if not all(
            isinstance(item, dict) for item in (project, build, control_project, control_build)
        ):
            raise PolicyBlock(f"{label} pyproject lacks project/build-system tables")
        control_project["dependencies"] = []
        optional = project.get("optional-dependencies", {})
        control_optional = control_project.get("optional-dependencies", {})
        if not isinstance(optional, dict) or not isinstance(control_optional, dict):
            raise PolicyBlock(f"{label} optional-dependencies must be a table")
        control_project["optional-dependencies"] = {key: [] for key in sorted(optional)}
        control_build["requires"] = []

    if before_control != after_control:
        raise PolicyBlock("pyproject change includes non-dependency semantic authority")

    before_project = before["project"]
    after_project = after["project"]
    changed |= _validate_same_dependency_identities(
        before_project.get("dependencies", []),
        after_project.get("dependencies", []),
        context="project.dependencies",
    )

    before_optional = before_project.get("optional-dependencies", {})
    after_optional = after_project.get("optional-dependencies", {})
    if set(before_optional) != set(after_optional):
        raise PolicyBlock("optional dependency group identities changed")
    for group in sorted(before_optional):
        changed |= _validate_same_dependency_identities(
            before_optional[group],
            after_optional[group],
            context=f"project.optional-dependencies.{group}",
        )

    changed |= _validate_same_dependency_identities(
        before["build-system"].get("requires", []),
        after["build-system"].get("requires", []),
        context="build-system.requires",
    )
    if not changed:
        raise PolicyBlock("pyproject dependency update contains no dependency-spec change")


def validate_pip_semantics(
    api: GitHubApi,
    files: list[dict[str, Any]],
    base_sha: str,
    head_sha: str,
    config: dict[str, Any],
) -> None:
    allowed = set(config["pipManifestPaths"])
    paths = {str(row["filename"]) for row in files}
    if paths != allowed:
        raise PolicyBlock(f"pip update must change exactly {sorted(allowed)}; got {sorted(paths)}")
    for row in files:
        if row.get("status") != "modified":
            raise PolicyBlock("pip manifest must be modified in place")
    path = config["pipManifestPaths"][0]
    before = _repo_text_at_sha(api, path, base_sha)
    after = _repo_text_at_sha(api, path, head_sha)
    validate_pyproject_dependency_semantics(before, after)


def validate_change_semantics(
    api: GitHubApi,
    files: list[dict[str, Any]],
    base_sha: str,
    head_sha: str,
    config: dict[str, Any],
    pull: dict[str, Any] | None = None,
) -> str:
    paths = [str(row["filename"]) for row in files]
    if paths and all(
        path.startswith(".github/workflows/") and path.endswith((".yml", ".yaml")) for path in paths
    ):
        # Match the accepted k6 governance boundary: a canonical Dependabot action-only
        # workflow diff is itself the reviewed semantic scope, even when the workflow is
        # otherwise control-plane protected. Any non-action edit fails inside the strict
        # one-for-one immutable action-pin validator below.
        validate_action_semantics(files)
        return "github-actions"
    # This single narrowly scoped protected-path exception is not authority
    # to edit control-plane code. It proves the signed original one-file bot
    # commit and a separate, verified GitHub Actions publisher child against
    # both accepted lock policy validators, before considering green checks.
    from dependency_lock_publisher import expected_paths

    published_paths = {item[0] for item in expected_paths().values()}
    names = set(paths)
    if (
        config["pipMode"] == "exact-subject-green"
        and "pyproject.toml" in names
        and len(names) > 1
        and names.issubset({"pyproject.toml", *published_paths})
    ):
        if pull is None:
            raise PolicyBlock("trusted lock publisher chain requires bound PR context")
        from dependency_lock_provenance import validate_published_pip_chain

        commits = api.list_all(f"/pulls/{pull['number']}/commits", max_pages=2)
        validate_published_pip_chain(api, pull, commits, files, base_sha, head_sha, config)
        return "pip"
    require_unprotected_non_action_scope(files, config)
    if config["pipMode"] == "exact-subject-green" and set(paths) == set(config["pipManifestPaths"]):
        validate_pip_semantics(api, files, base_sha, head_sha, config)
        return "pip"
    raise PolicyBlock("mixed or unsupported dependency change set requires manual review")


def verify_merge_subject(
    api: GitHubApi, pr: dict[str, Any], number: int, head_sha: str, base_sha: str
) -> str:
    merge_sha = require_sha(pr.get("merge_commit_sha"), "prospective merge SHA")
    ref = api.get(f"/git/ref/pull/{number}/merge")
    if (ref or {}).get("ref") != f"refs/pull/{number}/merge":
        raise PolicyBlock("pull request merge ref identity is invalid")
    observed = require_sha(((ref or {}).get("object") or {}).get("sha"), "merge ref SHA")
    if observed != merge_sha:
        raise PolicyBlock("prospective merge ref changed")
    commit = api.get(f"/git/commits/{merge_sha}")
    parents = (commit or {}).get("parents")
    if not isinstance(parents, list) or len(parents) != 2:
        raise PolicyBlock("prospective merge commit must have exactly two parents")
    parent_shas = [require_sha((parent or {}).get("sha"), "merge parent SHA") for parent in parents]
    if parent_shas != [base_sha, head_sha]:
        raise PolicyBlock("prospective merge parents are not exact current base/head")
    return merge_sha


def latest_checks(api: GitHubApi, head_sha: str) -> dict[str, dict[str, Any]]:
    rows = api.list_all(f"/commits/{head_sha}/check-runs?filter=latest", max_pages=4)
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        name = row.get("name")
        if not isinstance(name, str) or not name:
            continue
        # The real GitHub Code Scanning service publishes a native check also
        # named CodeQL. It cannot replace the distinct required Actions check.
        # Ignore ONLY the observed, verified GitHub Advanced Security app ID,
        # exact head and slug; arbitrary newer same-name apps still veto.
        app = row.get("app")
        if (
            name == "CodeQL"
            and isinstance(app, dict)
            and app.get("id") == 57789
            and app.get("slug") == "github-advanced-security"
            and row.get("head_sha") == head_sha
        ):
            continue
        stamp = row.get("completed_at") or row.get("started_at") or ""
        prior = latest.get(name)
        prior_stamp = (prior or {}).get("completed_at") or (prior or {}).get("started_at") or ""
        if prior is None or stamp >= prior_stamp:
            latest[name] = row
    return latest


def require_green_checks(api: GitHubApi, head_sha: str, config: dict[str, Any]) -> None:
    checks = latest_checks(api, head_sha)
    for name in config["requiredChecks"]:
        row = checks.get(name)
        if row is None:
            raise PolicyBlock(f"required check has not registered: {name}")
        # A same-named SUCCESS from another integration is not a protected
        # GitHub Actions check. Bind owner approval to the actual PR head.
        app = row.get("app")
        if (
            not isinstance(app, dict)
            or app.get("id") != GITHUB_ACTIONS_APP_ID
            or app.get("slug") != "github-actions"
            or row.get("head_sha") != head_sha
        ):
            raise PolicyBlock(
                f"required check is not authenticated GitHub Actions evidence: {name}"
            )
        if row.get("status") != "completed" or row.get("conclusion") != "success":
            raise PolicyBlock(
                f"required check is not green: {name} status={row.get('status')} conclusion={row.get('conclusion')}"
            )


def assess(
    api: GitHubApi, pr: dict[str, Any], config: dict[str, Any], *, require_checks: bool
) -> dict[str, Any]:
    head_sha, base_sha, number = validate_pr_identity(api, pr, config)
    validate_commits(api, number, config)
    files = changed_files(api, number, config)
    ecosystem = validate_change_semantics(api, files, base_sha, head_sha, config, pr)
    merge_sha = verify_merge_subject(api, pr, number, head_sha, base_sha)
    if require_checks:
        require_green_checks(api, head_sha, config)
    return {
        "number": number,
        "headSha": head_sha,
        "baseSha": base_sha,
        "mergeSha": merge_sha,
        "ecosystem": ecosystem,
        "files": [str(row["filename"]) for row in files],
    }


def open_dependabot_prs(api: GitHubApi) -> list[dict[str, Any]]:
    rows = api.list_all("/pulls?state=open&sort=created&direction=asc", max_pages=4)
    return [
        row
        for row in rows
        if (row.get("user") or {}).get("login") == BOT_LOGIN
        and (row.get("user") or {}).get("id") == BOT_USER_ID
    ]


def _post_trusted_status(api: GitHubApi, subject: dict[str, Any], config: dict[str, Any]) -> None:
    if not config["publishTrustedStatus"]:
        return
    token = os.environ.get("TRUSTED_STATUS_TOKEN", "")
    if not token:
        raise GovernanceError("TRUSTED_STATUS_TOKEN is required for the dedicated Trusted PR Gate")
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    if not run_id.isdigit() or int(run_id) < 1:
        raise GovernanceError("GITHUB_RUN_ID is invalid")
    fresh = api.get(f"/pulls/{subject['number']}")
    rebound = assess(api, fresh, config, require_checks=True)
    if rebound != subject:
        raise PolicyBlock("pull request changed before trusted status publication")
    response = api.post(
        f"/statuses/{subject['headSha']}",
        {
            "state": "success",
            "context": config["trustedStatusContext"],
            "description": "Dependabot exact-subject governance passed",
            "target_url": f"https://github.com/{config['repository']}/actions/runs/{run_id}",
        },
        token=token,
    )
    if not isinstance(response, dict) or response.get("state") != "success":
        raise GovernanceError("dedicated Trusted PR Gate status publication was not acknowledged")


def _post_merge_workflow_candidates(
    rows: list[dict[str, Any]],
    subject_sha: str,
    expected: dict[str, Any],
    config: dict[str, Any],
) -> list[dict[str, Any]]:
    subject_sha = require_sha(subject_sha, "post-merge workflow subject SHA")
    workflow = str(expected["workflow"])
    expected_path = f".github/workflows/{expected['file']}"
    candidates: list[dict[str, Any]] = []
    for row in rows:
        if (
            row.get("name") != workflow
            or row.get("path") != expected_path
            or row.get("head_branch") != config["baseBranch"]
            or row.get("head_sha") != subject_sha
            or row.get("event") not in POST_MERGE_WORKFLOW_EVENTS
        ):
            continue
        attempt = row.get("run_attempt")
        if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
            raise GovernanceError(f"exact-subject {workflow} run has invalid run_attempt")
        run_id = row.get("id")
        if not isinstance(run_id, int) or isinstance(run_id, bool) or run_id < 1:
            raise GovernanceError(f"exact-subject {workflow} run has invalid run id")
        status = row.get("status")
        conclusion = row.get("conclusion")
        # GitHub may register a newly dispatched workflow as pending, requested
        # or waiting before it enters queued/in_progress. These are authentic
        # *registration* states, never successful qualification evidence.
        # A false terminal conclusion, including contradictory non-null state
        # in a pending run, must still fail closed.
        if status not in {
            "pending",
            "requested",
            "waiting",
            "queued",
            "in_progress",
            "completed",
        }:
            raise GovernanceError(f"exact-subject {workflow} run has invalid status: {status}")
        if status == "completed":
            if conclusion != "success":
                raise GovernanceError(
                    f"exact-subject {workflow} run completed non-successfully: {conclusion}"
                )
        elif conclusion is not None:
            raise GovernanceError(
                f"exact-subject {workflow} run has nonterminal status "
                f"{status} with unexpected conclusion: {conclusion}"
            )
        candidates.append(row)
    return candidates


def _select_post_merge_workflow_run(
    rows: list[dict[str, Any]],
    subject_sha: str,
    expected: dict[str, Any],
    config: dict[str, Any],
) -> dict[str, Any] | None:
    candidates = _post_merge_workflow_candidates(rows, subject_sha, expected, config)
    if len(candidates) > 1:
        run_ids = sorted(int(row["id"]) for row in candidates)
        raise GovernanceError(
            f"ambiguous exact-subject {expected['workflow']} evidence for {subject_sha}: "
            f"run ids {run_ids}"
        )
    return candidates[0] if candidates else None


def _live_main_sha(api: GitHubApi, config: dict[str, Any]) -> str:
    branch = urllib.parse.quote(config["baseBranch"], safe="")
    payload = api.get(f"/branches/{branch}")
    return require_sha(((payload or {}).get("commit") or {}).get("sha"), "live main SHA")


def _post_merge_runs(api: GitHubApi, subject_sha: str) -> list[dict[str, Any]]:
    encoded_sha = urllib.parse.quote(
        require_sha(subject_sha, "post-merge workflow subject SHA"), safe=""
    )
    return api.list_all(f"/actions/runs?head_sha={encoded_sha}", max_pages=2)


def _verify_actual_merge_commit(
    api: GitHubApi, result: dict[str, Any], subject: dict[str, Any], config: dict[str, Any]
) -> str:
    merge_sha = require_sha(result.get("sha"), "actual merge SHA")
    commit = api.get(f"/git/commits/{merge_sha}")
    parents = (commit or {}).get("parents")
    if not isinstance(parents, list) or len(parents) != 2:
        raise GovernanceError("actual governed merge commit must have exactly two parents")
    observed = [
        require_sha((parent or {}).get("sha"), "actual merge parent SHA") for parent in parents
    ]
    expected = [subject["baseSha"], subject["headSha"]]
    if observed != expected:
        raise GovernanceError(
            f"actual governed merge parents changed: expected {expected}, got {observed}"
        )
    live_sha = _live_main_sha(api, config)
    if live_sha != merge_sha:
        raise GovernanceError(
            f"main advanced before post-merge requalification: expected {merge_sha}, got {live_sha}"
        )
    return merge_sha


def _ensure_post_merge_workflow(
    api: GitHubApi,
    subject_sha: str,
    expected: dict[str, Any],
    config: dict[str, Any],
) -> dict[str, Any]:
    subject_sha = require_sha(subject_sha, "post-merge workflow subject SHA")
    workflow = str(expected["workflow"])
    live_sha = _live_main_sha(api, config)
    if live_sha != subject_sha:
        raise MainSuperseded(subject_sha, live_sha)

    existing = _select_post_merge_workflow_run(
        _post_merge_runs(api, subject_sha), subject_sha, expected, config
    )
    if existing is not None:
        return existing

    payload: dict[str, Any] = {"ref": config["baseBranch"]}
    subject_input = expected.get("subjectInput")
    if subject_input is not None:
        payload["inputs"] = {str(subject_input): subject_sha}
    workflow_file = urllib.parse.quote(str(expected["file"]), safe="")
    api.post(f"/actions/workflows/{workflow_file}/dispatches", payload)

    for attempt in range(POST_MERGE_REGISTRATION_ATTEMPTS):
        run = _select_post_merge_workflow_run(
            _post_merge_runs(api, subject_sha), subject_sha, expected, config
        )
        if run is not None:
            if run.get("event") != "workflow_dispatch":
                raise GovernanceError(
                    f"post-merge {workflow} appeared through an unexpected event "
                    "after explicit dispatch"
                )
            return run
        if attempt + 1 < POST_MERGE_REGISTRATION_ATTEMPTS:
            time.sleep(POST_MERGE_REGISTRATION_DELAY_SECONDS)
    raise GovernanceError(
        f"explicit {workflow} dispatch did not register for exact current main {subject_sha}"
    )


def _ensure_post_merge_qualification(
    api: GitHubApi, subject_sha: str, config: dict[str, Any]
) -> list[dict[str, Any]]:
    evidence: list[dict[str, Any]] = []
    for expected in config["requiredWorkflows"]:
        live_sha = _live_main_sha(api, config)
        if live_sha != subject_sha:
            raise MainSuperseded(subject_sha, live_sha)
        run = _ensure_post_merge_workflow(api, subject_sha, expected, config)
        evidence.append(
            {
                "workflow": str(expected["workflow"]),
                "gate": str(expected["gate"]),
                "runId": int(run["id"]),
                "runAttempt": int(run["run_attempt"]),
                "event": str(run["event"]),
                "status": str(run["status"]),
            }
        )
    return evidence


def _repair_current_main_bot_qualification(
    api: GitHubApi, config: dict[str, Any]
) -> list[dict[str, Any]]:
    """Compensate if a prior bot merge committed but workflow registration crashed.

    Only the uniquely identified accepted-main Dependabot merge can trigger
    repair. The repair dispatches standard trusted-main verification workflows,
    never approves a PR or manufactures a successful check.
    """
    main_sha = _live_main_sha(api, config)
    # Accepted main's most recently merged PR must remain on the first page
    # when a merge is the live main tip; limit the reconciliation read.
    rows = api.get("/pulls?state=closed&sort=updated&direction=desc&per_page=25&page=1")
    if (
        not isinstance(rows, list)
        or len(rows) > 25
        or not all(isinstance(row, dict) for row in rows)
    ):
        raise GovernanceError("incomplete current-main merged PR inventory")
    matched = [row for row in rows if row.get("merge_commit_sha") == main_sha]
    if len(matched) > 1:
        raise GovernanceError("ambiguous PR identity for accepted main merge")
    if not matched:
        return []
    pr = matched[0]
    if (pr.get("user") or {}).get("login") != BOT_LOGIN or (pr.get("user") or {}).get(
        "id"
    ) != BOT_USER_ID:
        return []
    if (
        pr.get("state") != "closed"
        or not isinstance(pr.get("merged_at"), str)
        or (pr.get("base") or {}).get("ref") != config["baseBranch"]
        or ((pr.get("head") or {}).get("repo") or {}).get("full_name") != config["repository"]
        or ((pr.get("base") or {}).get("repo") or {}).get("full_name") != config["repository"]
    ):
        raise GovernanceError("accepted bot merge lacks canonical PR identity")
    commit = api.get(f"/git/commits/{main_sha}")
    parents = (commit or {}).get("parents")
    if not isinstance(parents, list) or len(parents) != 2:
        raise GovernanceError("accepted bot merge must have exactly two parents")
    parent_shas = [
        require_sha((parent or {}).get("sha"), "accepted bot merge parent") for parent in parents
    ]
    if parent_shas != [
        require_sha((pr.get("base") or {}).get("sha"), "bot merge PR base"),
        require_sha((pr.get("head") or {}).get("sha"), "bot merge PR head"),
    ]:
        raise GovernanceError("accepted main bot merge parents differ from canonical PR")
    # Repeat the exact-main lease for EACH dispatched workflow. Existing red
    # results stay blocking; missing ones are registered for real execution.
    # A separate trusted PR can merge during this read-only reconciliation.
    # In that case our old subject is explicitly superseded, not an error
    # about its security state: no previous run is made green or reused.
    try:
        return _ensure_post_merge_qualification(api, main_sha, config)
    except MainSuperseded as exc:
        if exc.expected_sha != main_sha:
            raise GovernanceError("post-merge recovery observed wrong lease subject") from exc
        live_sha = _live_main_sha(api, config)
        if live_sha == main_sha:
            raise GovernanceError(
                "post-merge recovery claimed a main transition that is not observable"
            ) from exc
        print(
            json.dumps(
                {
                    "decision": "deferred-superseded-main",
                    "subjectSha": main_sha,
                    "liveMainSha": live_sha,
                    "note": "new main push must independently qualify under its own SHA",
                },
                sort_keys=True,
            )
        )
        return []


def _merge(api: GitHubApi, subject: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    fresh = api.get(f"/pulls/{subject['number']}")
    rebound = assess(api, fresh, config, require_checks=True)
    if rebound != subject:
        raise PolicyBlock("pull request changed before merge")
    if config["ownerApprovalRequired"] and not _has_exact_owner_approval(
        api, int(subject["number"]), subject["headSha"], config
    ):
        raise PolicyBlock("exact-head owner approval is required immediately before merge")
    result = api.put(
        f"/pulls/{subject['number']}/merge",
        {"sha": subject["headSha"], "merge_method": config["mergeMethod"]},
    )
    if not isinstance(result, dict) or result.get("merged") is not True:
        message = result.get("message") if isinstance(result, dict) else result
        raise GovernanceError(f"GitHub declined governed merge: {message}")
    merge_sha = _verify_actual_merge_commit(api, result, subject, config)
    runs = _ensure_post_merge_qualification(api, merge_sha, config)
    evidence: dict[str, Any] = {"mergeSha": merge_sha, "postMergeRuns": runs}
    for run in runs:
        if run["workflow"] == "security":
            evidence.update(
                {
                    "securityRunId": run["runId"],
                    "securityRunAttempt": run["runAttempt"],
                    "securityEvent": run["event"],
                    "securityStatus": run["status"],
                }
            )
        elif run["workflow"] == "ci":
            evidence.update(
                {
                    "ciRunId": run["runId"],
                    "ciRunAttempt": run["runAttempt"],
                    "ciEvent": run["event"],
                    "ciStatus": run["status"],
                }
            )
        elif run["workflow"] == "CodeQL":
            evidence.update(
                {
                    "codeqlRunId": run["runId"],
                    "codeqlRunAttempt": run["runAttempt"],
                    "codeqlEvent": run["event"],
                    "codeqlStatus": run["status"],
                }
            )
    return evidence


def _verified_owner_token(api: GitHubApi, config: dict[str, Any]) -> str:
    token = os.environ.get("DEPENDABOT_OWNER_TOKEN", "")
    if not token:
        raise GovernanceError(
            "DEPENDABOT_OWNER_TOKEN is required for owner-authenticated Dependabot refresh, review, and approval"
        )
    identity = api.request("GET", f"{API_ROOT}/user", token=token)
    if not isinstance(identity, dict):
        raise GovernanceError("owner token identity response is invalid")
    if (
        identity.get("login") != config["ownerApprovalLogin"]
        or identity.get("id") != config["ownerApprovalUserId"]
    ):
        raise GovernanceError(
            "DEPENDABOT_OWNER_TOKEN does not authenticate the configured repository owner identity"
        )
    return token


def verify_scheduled_owner_readiness(
    api: GitHubApi, config: dict[str, Any], event_name: str
) -> dict[str, Any]:
    """An empty scheduled bot queue must not mask an expired owner credential."""
    if event_name != "schedule":
        return {"checked": False}
    _verified_owner_token(api, config)
    return {"checked": True, "identity": "verified"}


def _next_native_refresh_action(
    comments: list[dict[str, Any]],
    head_sha: str,
    main_sha: str,
    config: dict[str, Any],
    *,
    now: datetime,
) -> str | None:
    """At most one owner-authorized command per exact signed head and accepted main.

    An untrusted commenter cannot trigger escalation. The second request is
    finite and only asks Dependabot itself to issue a fresh, signed branch;
    neither this controller nor an owner token ever edits the bot branch.
    """
    markers = {
        "rebase": f"{OWNER_REFRESH_MARKER}{head_sha}:{main_sha}:rebase -->",
        "recreate": f"{OWNER_RECOVERY_MARKER}{head_sha}:{main_sha}:recreate -->",
    }
    owned: dict[str, list[dict[str, Any]]] = {"rebase": [], "recreate": []}
    for row in comments:
        if not isinstance(row, dict):
            raise GovernanceError("Dependabot owner command evidence is malformed")
        actor = row.get("user") or {}
        if (
            not isinstance(actor, dict)
            or actor.get("login") != config["ownerApprovalLogin"]
            or actor.get("id") != config["ownerApprovalUserId"]
        ):
            continue
        body = row.get("body")
        if not isinstance(body, str):
            continue
        for action, marker in markers.items():
            if marker in body:
                # An App-attributed comment may display the owner login/ID
                # without being a native owner-token Dependabot command.
                # Such a comment must not consume the finite refresh budget.
                if "performed_via_github_app" not in row:
                    raise GovernanceError("native Dependabot command origin is missing")
                if row["performed_via_github_app"] is not None:
                    continue
                if not body.startswith(f"@dependabot {action}\n\n"):
                    raise PolicyBlock("owner Dependabot marker is not an actual native command")
                owned[action].append(row)
    if any(len(items) > 1 for items in owned.values()):
        raise GovernanceError("duplicate owner commands for the same exact bot head and main")
    if not owned["rebase"]:
        if owned["recreate"]:
            raise PolicyBlock("native recreate lacks a prior authenticated rebase request")
        return "rebase"
    try:
        issued = _parse_time(owned["rebase"][0].get("created_at"))
    except PolicyBlock as exc:
        raise PolicyBlock("owner Dependabot rebase evidence lacks an authentic timestamp") from exc
    if issued > now:
        raise PolicyBlock("owner Dependabot rebase timestamp is in the future")
    threshold = config["nativeRefreshEscalationMinutes"] * 60
    if owned["recreate"]:
        try:
            recovered = _parse_time(owned["recreate"][0].get("created_at"))
        except PolicyBlock as exc:
            raise PolicyBlock(
                "owner native recreate evidence lacks an authentic timestamp"
            ) from exc
        if recovered > now or (recovered - issued).total_seconds() < threshold:
            raise PolicyBlock("owner native recreate does not follow the bounded rebase interval")
        return None
    return "recreate" if (now - issued).total_seconds() >= threshold else None


def _native_pip_update_selector(config: dict[str, Any]) -> dict[str, str]:
    paths = config.get("pipManifestPaths")
    if not isinstance(paths, list) or not paths:
        raise GovernanceError("native pip update requires accepted manifest paths")
    directories: set[str] = set()
    for path in paths:
        if (
            not isinstance(path, str)
            or path.startswith("/")
            or "\\" in path
            or any(part in {"", ".", ".."} for part in path.split("/"))
        ):
            raise GovernanceError("native pip manifest path is not canonical")
        parent = str(PurePosixPath(path).parent)
        directories.add("/" if parent == "." else "/" + parent)
    if len(directories) != 1:
        raise GovernanceError("native pip update requires one unambiguous manifest directory")
    return {
        "package_ecosystem": "pip",
        "directory": directories.pop(),
        "target_branch": config["baseBranch"],
    }


def _native_directory_identity(value: Any) -> str | None:
    """Canonicalize harmless dot separators, never traversal or alternate roots."""
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or value.startswith("//")
        or "\\" in value
        or "\x00" in value
        or ".." in value.split("/")
    ):
        return None
    return str(PurePosixPath(value))


def _native_job_diagnostic(job: Any) -> str:
    """Bounded structural evidence only; never log credentials or raw API errors."""
    if not isinstance(job, dict):
        return json.dumps({"responseType": type(job).__name__}, sort_keys=True)
    summary: dict[str, Any] = {}
    for field in ("job_id", "update_config_id", "status", "package_ecosystem", "target_branch"):
        value = job.get(field)
        summary[field] = (
            value[:160]
            if isinstance(value, str)
            else (value if type(value) in {int, bool, type(None)} else type(value).__name__)
        )
    directories = job.get("directories")
    summary["directories"] = (
        [str(item)[:160] for item in directories[:8]]
        if isinstance(directories, list)
        else type(directories).__name__
    )
    for field in ("errors", "pull_requests"):
        value = job.get(field)
        summary[field] = {
            "type": type(value).__name__,
            "count": len(value) if isinstance(value, list) else None,
        }
    return json.dumps(summary, sort_keys=True)


def _request_native_pip_update(
    api: GitHubApi,
    pr: dict[str, Any],
    config: dict[str, Any],
    *,
    live_sha: str,
    observed_at: datetime | None = None,
) -> bool:
    """Observe native job identity without rewriting, generating locks or approving."""
    number = pr["number"]
    head_sha = require_sha((pr.get("head") or {}).get("sha"), "native pip head")
    base_sha = require_sha((pr.get("base") or {}).get("sha"), "native pip original base")
    require_sha(live_sha, "native pip accepted main")
    now = observed_at if observed_at is not None else datetime.now(UTC)
    if now.tzinfo is None:
        raise GovernanceError("native pip observation clock must be timezone-aware")
    selector = _native_pip_update_selector(config)
    owner_token = _verified_owner_token(api, config)

    def current_subject() -> None:
        current = api.get(f"/pulls/{number}")
        if (
            current.get("number") != number
            or current.get("state") != "open"
            or current.get("draft") is not False
            or (current.get("user") or {}).get("login") != BOT_LOGIN
            or (current.get("user") or {}).get("id") != BOT_USER_ID
            or (current.get("head") or {}).get("sha") != head_sha
            or (current.get("base") or {}).get("sha") != base_sha
            or (current.get("base") or {}).get("ref") != config["baseBranch"]
            or ((current.get("head") or {}).get("repo") or {}).get("full_name") != api.repository
            or ((current.get("base") or {}).get("repo") or {}).get("full_name") != api.repository
            or _labels(current) & set(config["manualReviewLabels"])
            or _live_main_sha(api, config) != live_sha
        ):
            raise GovernanceError("native pip source or accepted main changed before publication")
        validate_commits(api, number, config)
        files = changed_files(api, number, config)
        validate_change_semantics(api, files, base_sha, head_sha, config, current)

    def authentic(item: dict[str, Any]) -> bool:
        actor = item.get("user") or {}
        return (
            actor.get("login") == config["ownerApprovalLogin"]
            and actor.get("id") == config["ownerApprovalUserId"]
            and "performed_via_github_app" in item
            and item["performed_via_github_app"] is None
        )

    marker = f"<!-- dependency-governance:native-pip-update:v1:{head_sha} -->"
    note = "Native job transport only; replacement source requires all signature, lock, CI, security and owner gates."

    def render(record: dict[str, Any]) -> str:
        return marker + "\n" + json.dumps(record, sort_keys=True) + "\n" + note

    current_subject()
    comments = api.list_all(f"/issues/{number}/comments", max_pages=config["maxPaginationPages"])
    matches = [
        row
        for row in comments
        if authentic(row) and marker in str(row.get("body") or "").splitlines()
    ]
    if len(matches) > 1:
        raise GovernanceError("duplicate authenticated native pip job receipts")
    fresh = not matches
    if fresh:
        record = {
            "schemaVersion": 1,
            "head": head_sha,
            "acceptedMain": live_sha,
            "request": selector,
            "state": "intent",
            "jobId": None,
        }
        current_subject()
        receipt = api.post(
            f"/issues/{number}/comments", {"body": render(record)}, token=owner_token
        )
        if not isinstance(receipt, dict) or not authentic(receipt):
            raise GovernanceError("native pip intent owner identity is invalid")
    else:
        receipt = matches[0]
        parts = str(receipt.get("body") or "").splitlines()
        if len(parts) != 3 or parts[0] != marker or parts[2] != note:
            raise GovernanceError("native pip job receipt is malformed")
        try:
            record = json.loads(parts[1])
        except (ValueError, TypeError) as exc:
            raise GovernanceError("native pip job receipt is invalid JSON") from exc
        if (
            not isinstance(record, dict)
            or set(record) != {"schemaVersion", "head", "acceptedMain", "request", "state", "jobId"}
            or type(record.get("schemaVersion")) is not int
            or record["schemaVersion"] != 1
            or record.get("head") != head_sha
            or record.get("request") != selector
            or not isinstance(record.get("acceptedMain"), str)
            or SHA.fullmatch(record["acceptedMain"]) is None
            or record.get("state") not in {"intent", "submitted"}
        ):
            raise GovernanceError("native pip job receipt subject is invalid")
    if type(receipt.get("id")) is not int or receipt["id"] < 1:
        raise GovernanceError("native pip receipt ID is invalid")

    def age() -> timedelta:
        try:
            issued = _parse_time(receipt.get("created_at"))
        except PolicyBlock as exc:
            raise GovernanceError("native pip receipt timestamp is invalid") from exc
        if issued > now:
            raise GovernanceError("native pip receipt timestamp is in the future")
        return now - issued

    def validate_job(job: Any) -> dict[str, Any]:
        if (
            not isinstance(job, dict)
            or type(job.get("job_id")) is not int
            or job["job_id"] < 1
            or type(job.get("update_config_id")) is not int
            or job["update_config_id"] < 1
            or job.get("package_ecosystem") != selector["package_ecosystem"]
            or not isinstance(job.get("directories"), list)
            or len(job["directories"]) != 1
            or _native_directory_identity(job["directories"][0]) != selector["directory"]
            or job.get("target_branch") != selector["target_branch"]
            or job.get("multi_ecosystem_group") is not None
            or job.get("status")
            not in {"queued", "running", "in_progress", "completed", "failed", "cancelled"}
            or not isinstance(job.get("errors"), list)
            or not isinstance(job.get("pull_requests"), list)
            or any(type(item) is not int or item < 1 for item in job["pull_requests"])
        ):
            raise GovernanceError(
                "native pip job identity or selector is invalid: " + _native_job_diagnostic(job)
            )
        return job

    if record["state"] == "intent":
        if record["jobId"] is not None:
            raise GovernanceError("native pip intent unexpectedly contains a job")
        # GitHub coalesces jobs started within one minute; leave network headroom
        # and never replay a later ambiguous mutation after a partial write.
        if not fresh and age() >= timedelta(seconds=30):
            raise GovernanceError("native pip publication uncertain outside coalescing window")
        current_subject()
        response = api.request(
            "POST",
            "/dependabot/updates",
            selector,
            token=owner_token,
            api_version="2026-03-10",
        )
        print("NATIVE_PIP_JOB_RESPONSE " + _native_job_diagnostic(response))
        job_id = response.get("job_id") if isinstance(response, dict) else None
        if type(job_id) is not int or job_id < 1:
            raise GovernanceError(
                "native pip job identity or selector is invalid: "
                + _native_job_diagnostic(response)
            )
        # Persist the observation handle before validating all response fields.
        # A refused selector still grants only GET observation, never a second POST.
        record = {**record, "state": "submitted", "jobId": job_id}
        api.request(
            "PATCH",
            f"/issues/comments/{receipt['id']}",
            {"body": render(record)},
            token=owner_token,
        )
        job = validate_job(response)
    else:
        job_id = record["jobId"]
        if type(job_id) is not int or job_id < 1:
            raise GovernanceError("native pip receipt job ID is invalid")
        job = validate_job(
            api.request(
                "GET",
                f"/dependabot/updates/{job_id}",
                token=owner_token,
                api_version="2026-03-10",
            )
        )
        if job["job_id"] != job_id:
            raise GovernanceError("native pip monitor returned another job")
    print(
        json.dumps(
            {
                "decision": "native-pip-update-observed",
                "pr": number,
                "head": head_sha,
                "jobId": job["job_id"],
                "status": job["status"],
                "request": selector,
                "pullRequests": job["pull_requests"],
            },
            sort_keys=True,
        )
    )
    if job["errors"] or job["status"] in {"failed", "cancelled"}:
        raise GovernanceError("native pip update job failed; no write replay or merge authorized")
    if job["status"] == "completed":
        current = api.get(f"/pulls/{number}")
        if current.get("state") == "open" and (current.get("head") or {}).get("sha") == head_sha:
            raise GovernanceError("native pip update completed without refreshing the stale source")
    elif not fresh and age() >= timedelta(minutes=config["nativeRefreshEscalationMinutes"]):
        raise GovernanceError("native pip job exceeded its bounded observation lease")
    return True


def _request_stale_dependabot_refresh(
    api: GitHubApi, pr: dict[str, Any], config: dict[str, Any]
) -> bool:
    number = pr.get("number")
    user = pr.get("user") or {}
    head = pr.get("head") or {}
    base = pr.get("base") or {}
    if (
        not isinstance(number, int)
        or number < 1
        or user.get("login") != BOT_LOGIN
        or user.get("id") != BOT_USER_ID
        or pr.get("state") != "open"
        or pr.get("draft") is not False
        or (head.get("repo") or {}).get("full_name") != config["repository"]
        or (base.get("repo") or {}).get("full_name") != config["repository"]
        or base.get("ref") != config["baseBranch"]
    ):
        return False
    head_sha = require_sha(head.get("sha"), "head SHA")
    base_sha = require_sha(base.get("sha"), "base SHA")
    live_sha = _live_main_sha(api, config)
    if base_sha == live_sha:
        return False
    if _labels(pr) & set(config["manualReviewLabels"]):
        raise PolicyBlock("stale Dependabot pull request carries a manual-review blocker label")
    age_days = (datetime.now(UTC) - _parse_time(pr.get("created_at"))).total_seconds() / 86400
    if age_days < 0 or age_days > config["maxPullRequestAgeDays"]:
        raise PolicyBlock(
            "stale Dependabot pull request is outside the bounded automatic-merge age"
        )
    validate_commits(api, number, config)
    files = changed_files(api, number, config)
    validate_change_semantics(api, files, base_sha, head_sha, config, pr)
    fresh = api.get(f"/pulls/{number}")
    if require_sha(((fresh or {}).get("head") or {}).get("sha"), "fresh head SHA") != head_sha:
        raise PolicyBlock("Dependabot head changed before owner-authenticated refresh")
    if require_sha(((fresh or {}).get("base") or {}).get("sha"), "fresh base SHA") != base_sha:
        raise PolicyBlock("Dependabot base changed before owner-authenticated refresh")
    if _live_main_sha(api, config) != live_sha:
        raise PolicyBlock("main changed before owner-authenticated refresh; retry reconciliation")

    if str(head.get("ref") or "").startswith("dependabot/pip/"):
        return _request_native_pip_update(api, fresh, config, live_sha=live_sha)

    owner_token = _verified_owner_token(api, config)
    comments = api.list_all(f"/issues/{number}/comments", max_pages=config["maxPaginationPages"])
    action = _next_native_refresh_action(
        comments, head_sha, live_sha, config, now=datetime.now(UTC)
    )
    if action is not None:
        # Re-establish exact leases immediately before issuing either
        # native-only command; a stale candidate must never be promoted.
        latest = api.get(f"/pulls/{number}")
        if (
            require_sha(((latest or {}).get("head") or {}).get("sha"), "latest head SHA")
            != head_sha
        ):
            raise PolicyBlock("Dependabot head moved before native recovery command")
        if (
            require_sha(((latest or {}).get("base") or {}).get("sha"), "latest base SHA")
            != base_sha
        ):
            raise PolicyBlock("Dependabot base moved before native recovery command")
        if _live_main_sha(api, config) != live_sha:
            raise PolicyBlock("accepted main moved before native recovery command")
        marker_prefix = OWNER_REFRESH_MARKER if action == "rebase" else OWNER_RECOVERY_MARKER
        marker = f"{marker_prefix}{head_sha}:{live_sha}:{action} -->"
        api.post(
            f"/issues/{number}/comments",
            {
                "body": (
                    f"@dependabot {action}\n\n"
                    f"{marker}\n"
                    "Owner-authenticated, exact-head Dependabot recovery request. "
                    "Only Dependabot may recreate its native signed release commit; "
                    "no bot branch rewrite, check waiver, approval or merge is authorized."
                )
            },
            token=owner_token,
        )
    return True


def _owner_review_decision(
    reviews: list[dict[str, Any]], head_sha: str, config: dict[str, Any]
) -> str:
    """Return latest submitted owner decision, never merely ANY historical approval.

    GitHub permits multiple review submissions for a single exact PR head. A later
    CHANGES_REQUESTED or DISMISSED review must not be silently overwritten by
    owner-token automation. This is an owner-account authority check, NOT proof of
    independent human review: owner-token and owner-person share an identity.
    """
    require_sha(head_sha, "owner review head SHA")
    owner_id = config["ownerApprovalUserId"]
    owner_login = config["ownerApprovalLogin"]
    decisions: list[tuple[datetime, int, str, str]] = []
    seen_ids: set[int] = set()
    for review in reviews:
        if not isinstance(review, dict):
            raise GovernanceError("owner review collection contains a malformed entry")
        user = review.get("user")
        if not isinstance(user, dict):
            continue  # Deleted or unknown accounts cannot authenticate as owner.
        login, reviewer_id = user.get("login"), user.get("id")
        if login != owner_login and reviewer_id != owner_id:
            continue
        if login != owner_login or reviewer_id != owner_id:
            raise GovernanceError("owner review has mismatched login and numeric identity")
        state = review.get("state")
        if state in {"PENDING", "COMMENTED"}:
            continue  # Neither is a submitted approval or changes-request veto.
        if state not in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            raise GovernanceError(f"unsupported owner review decision state: {state!r}")
        review_id = review.get("id")
        if not isinstance(review_id, int) or isinstance(review_id, bool) or review_id <= 0:
            raise GovernanceError("owner review decision has invalid review id")
        if review_id in seen_ids:
            raise GovernanceError("owner review history contains duplicate review id")
        seen_ids.add(review_id)
        reviewed_sha = review.get("commit_id")
        if not isinstance(reviewed_sha, str) or SHA.fullmatch(reviewed_sha) is None:
            raise GovernanceError("owner review decision has invalid commit identity")
        try:
            submitted = _parse_time(review.get("submitted_at"))
        except PolicyBlock as exc:
            raise GovernanceError("owner review decision lacks a valid submission time") from exc
        decisions.append((submitted, review_id, state, reviewed_sha))
    if not decisions:
        return "none"
    _, _, state, reviewed_sha = max(decisions)
    if state in {"CHANGES_REQUESTED", "DISMISSED"}:
        return "veto"
    if state == "APPROVED" and reviewed_sha == head_sha:
        return "approved"
    # A stale-head approval must not silently clear a prior owner's explicit
    # request for changes. A NEW exact-head approval is needed to clear it.
    if any(entry[2] in {"CHANGES_REQUESTED", "DISMISSED"} for entry in decisions):
        return "veto"
    return "none"  # No valid approval for the current exact head.


def _owner_review_status(api: GitHubApi, number: int, head_sha: str, config: dict[str, Any]) -> str:
    reviews = api.list_all(f"/pulls/{number}/reviews", max_pages=config["maxPaginationPages"])
    return _owner_review_decision(reviews, head_sha, config)


def _has_exact_owner_approval(
    api: GitHubApi, number: int, head_sha: str, config: dict[str, Any]
) -> bool:
    return _owner_review_status(api, number, head_sha, config) == "approved"


def _ensure_owner_review_and_approval(
    api: GitHubApi, subject: dict[str, Any], config: dict[str, Any]
) -> None:
    number = int(subject["number"])
    head_sha = str(subject["headSha"])
    # Honor a submitted owner's explicit veto BEFORE acquiring the owner token
    # or posting even an informational bot-authored owner comment.
    if _owner_review_status(api, number, head_sha, config) == "veto":
        raise PolicyBlock("latest owner review vetoes automated approval and merge")
    owner_token = _verified_owner_token(api, config)

    comment_marker = f"{OWNER_REVIEW_MARKER}{head_sha} -->"
    comments = api.list_all(f"/issues/{number}/comments", max_pages=config["maxPaginationPages"])
    owner_comments = [
        row
        for row in comments
        if comment_marker in str(row.get("body") or "")
        and (row.get("user") or {}).get("login") == config["ownerApprovalLogin"]
        and (row.get("user") or {}).get("id") == config["ownerApprovalUserId"]
    ]
    if len(owner_comments) > 1:
        raise GovernanceError(f"PR #{number} has duplicate exact-head owner review comments")
    if not owner_comments:
        api.post(
            f"/issues/{number}/comments",
            {
                "body": (
                    f"{comment_marker}\n"
                    "## Owner-authenticated Dependabot review\n\n"
                    f"- Exact head: `{head_sha}`\n"
                    "- Canonical Dependabot provenance: **pass**\n"
                    "- Governed dependency semantics: **pass**\n"
                    "- Exact-head CI and zero-alert CodeQL qualification: **pass**\n"
                    "- Action: approve this exact head, then revalidate it immediately before merge.\n"
                )
            },
            token=owner_token,
        )

    # Re-read after posting the owner review comment: a fresh human owner
    # CHANGES_REQUESTED or dismissal must not be auto-overwritten as APPROVED.
    decision = _owner_review_status(api, number, head_sha, config)
    if decision == "veto":
        raise PolicyBlock("latest owner review vetoes automated approval and merge")
    if decision != "approved":
        api.post(
            f"/pulls/{number}/reviews",
            {
                "event": "APPROVE",
                "commit_id": head_sha,
                "body": (
                    f"{OWNER_APPROVAL_MARKER}{head_sha} -->\n"
                    "Owner-authenticated automated approval for this exact Dependabot head after "
                    "canonical provenance, governed semantic scope, and all required exact-head "
                    "qualification gates passed. Repository rules remain authoritative."
                ),
            },
            token=owner_token,
        )
    if not _has_exact_owner_approval(api, number, head_sha, config):
        raise GovernanceError(f"PR #{number} does not have the required exact-head owner approval")


def _recover_late_native_codeql(api: GitHubApi, pr: dict[str, Any], config: dict[str, Any]) -> bool:
    """Rerun only an expired proof-wait after independently verifying proof now exists."""
    from dependency_recovery import _fetch_job_logs, extract_step_log_window, load_recovery_config
    from verify_native_pr_codeql import Blocked, GitHubRead, verify_live

    head_sha = require_sha((pr.get("head") or {}).get("sha"), "late-proof head")
    number = pr["number"]
    query = urllib.parse.urlencode({"event": "pull_request", "head_sha": head_sha})
    runs = api.list_all(f"/actions/runs?{query}", max_pages=3)
    candidates = [
        row
        for row in runs
        if row.get("name") == "ci"
        and row.get("path") == ".github/workflows/ci.yml"
        and row.get("event") == "pull_request"
        and row.get("head_sha") == head_sha
        and type(row.get("id")) is int
        and row["id"] > 0
    ]
    if not candidates:
        return False
    run = max(candidates, key=lambda row: row["id"])
    recovery = load_recovery_config()
    attempt = run.get("run_attempt")
    if (
        not recovery["enabled"]
        or type(attempt) is not int
        or not 1 <= attempt < recovery["maxRunAttempts"]
        or run.get("status") != "completed"
        or run.get("conclusion") != "failure"
        or run.get("head_branch") != (pr.get("head") or {}).get("ref")
        or (run.get("head_repository") or {}).get("full_name") != api.repository
    ):
        return False
    permitted = {
        (BOT_LOGIN, BOT_USER_ID),
        (config["ownerApprovalLogin"], config["ownerApprovalUserId"]),
    }
    for field in ("actor", "triggering_actor"):
        actor = run.get(field) or {}
        if (actor.get("login"), actor.get("id")) not in permitted:
            return False
    try:
        subject = assess(api, pr, config, require_checks=False)
    except PolicyBlock:
        return False
    jobs = api.list_all(f"/actions/runs/{run['id']}/jobs?filter=latest", max_pages=3)
    if any(row.get("status") != "completed" for row in jobs):
        return False
    failed = [row for row in jobs if row.get("conclusion") == "failure"]
    if (
        len(failed) != 1
        or failed[0].get("name") != "Package integrity"
        or any(
            row.get("conclusion") not in {"success", "skipped", "neutral", "failure"}
            for row in jobs
        )
    ):
        return False
    job = failed[0]
    steps = [row for row in job.get("steps") or [] if row.get("conclusion") == "failure"]
    if (
        len(steps) != 1
        or steps[0].get("name") != "Require authentic native CodeQL success on live PR head"
        or type(job.get("id")) is not int
        or job["id"] < 1
    ):
        return False
    window = extract_step_log_window(_fetch_job_logs(api, job["id"]), steps[0])
    expected = (
        "BLOCKED: required native CodeQL qualification: native CodeQL BLOCKED after bounded wait: "
        "no genuine native PR-head CodeQL evidence yet"
    )
    if window is None or sum(line.endswith(expected) for line in window.splitlines()) != 1:
        return False
    owner_token = _verified_owner_token(api, config)
    reader = GitHubRead(api.repository, owner_token)
    try:
        verify_live(reader, repository=api.repository, pr_number=number, head_sha=head_sha)
    except Blocked:
        return False
    # Rebind source semantics/current-main and the canonical latest run before
    # the one safe mutation. No failed test/security result becomes eligible.
    rebound = assess(api, api.get(f"/pulls/{number}"), config, require_checks=False)
    if rebound != subject:
        raise GovernanceError("source changed before late native CodeQL recovery")
    live_run = api.get(f"/actions/runs/{run['id']}")
    if any(
        live_run.get(key) != run.get(key)
        for key in (
            "id",
            "head_sha",
            "head_branch",
            "path",
            "event",
            "run_attempt",
            "status",
            "conclusion",
        )
    ):
        raise GovernanceError("workflow attempt changed before late native CodeQL recovery")
    verify_live(reader, repository=api.repository, pr_number=number, head_sha=head_sha)
    api.post(f"/actions/jobs/{job['id']}/rerun")
    print(
        json.dumps(
            {
                "pr": number,
                "head": head_sha,
                "jobId": job["id"],
                "decision": "late-native-codeql-package-gate-rerun",
                "runId": run["id"],
                "priorAttempt": attempt,
            },
            sort_keys=True,
        )
    )
    return True


def reconcile(config: dict[str, Any], *, allow_merge: bool) -> int:
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    if repository != config["repository"]:
        raise GovernanceError(f"workflow repository {repository!r} does not match bound config")
    api = GitHubApi(os.environ.get("GITHUB_TOKEN", ""), repository)
    owner_readiness = verify_scheduled_owner_readiness(
        api, config, os.environ.get("GITHUB_EVENT_NAME", "")
    )
    if owner_readiness["checked"]:
        print(json.dumps({"decision": "owner-readiness", **owner_readiness}, sort_keys=True))
    eligible = 0
    for summary in open_dependabot_prs(api):
        number = summary.get("number")
        try:
            pr = api.get(f"/pulls/{number}")
            if _request_stale_dependabot_refresh(api, pr, config):
                print(json.dumps({"pr": number, "decision": "refresh-requested"}, sort_keys=True))
                continue
            try:
                subject = assess(api, pr, config, require_checks=True)
            except PolicyBlock as blocked:
                if "Package integrity" in str(blocked) and _recover_late_native_codeql(
                    api, pr, config
                ):
                    continue
                raise
            eligible += 1
            print(json.dumps({"pr": number, "decision": "eligible", **subject}, sort_keys=True))
            if config["ownerApprovalRequired"]:
                _ensure_owner_review_and_approval(api, subject, config)
                rebound = assess(api, api.get(f"/pulls/{number}"), config, require_checks=True)
                if rebound != subject:
                    raise PolicyBlock("pull request changed after owner-authenticated review")
                if not _has_exact_owner_approval(api, int(number), subject["headSha"], config):
                    raise PolicyBlock("exact-head owner approval is absent after revalidation")
            if allow_merge and config["automergeEnabled"]:
                _post_trusted_status(api, subject, config)
                merge_evidence = _merge(api, subject, config)
                print(
                    json.dumps(
                        {
                            "pr": number,
                            "decision": "merged",
                            "headSha": subject["headSha"],
                            **merge_evidence,
                        },
                        sort_keys=True,
                    )
                )
        except PolicyBlock as exc:
            print(
                json.dumps(
                    {"pr": number, "decision": "blocked", "reason": str(exc)}, sort_keys=True
                )
            )
    if allow_merge and config["automergeEnabled"]:
        recovered = _repair_current_main_bot_qualification(api, config)
        if recovered:
            print(
                json.dumps(
                    {"decision": "reconciled-post-merge", "workflows": recovered},
                    sort_keys=True,
                )
            )
    return eligible


def selftest(config: dict[str, Any]) -> None:
    errors = validate_config(config)
    if errors:
        raise GovernanceError("config self-test failed: " + "; ".join(errors))

    import io
    from unittest.mock import patch

    # Real GitHubApi calls, with deterministic upstream failures: retries must
    # be safe, bounded and incapable of replaying owner approval or merge.
    api = GitHubApi("fixture-github-token", config["repository"])

    # The exact same authoritative authenticated-user check must happen on an
    # idle scheduled run before open_dependabot_prs can return an empty list.
    with (
        patch.dict(os.environ, {"DEPENDABOT_OWNER_TOKEN": "fixture-owner-token"}),
        patch.object(
            api,
            "request",
            return_value={
                "login": config["ownerApprovalLogin"],
                "id": config["ownerApprovalUserId"],
            },
        ) as owner_probe,
    ):
        readiness = verify_scheduled_owner_readiness(api, config, "schedule")
        if readiness != {"checked": True, "identity": "verified"}:
            raise GovernanceError("valid scheduled owner credential was not accepted")
        owner_probe.assert_called_once_with("GET", f"{API_ROOT}/user", token="fixture-owner-token")

    with patch.dict(os.environ, {"DEPENDABOT_OWNER_TOKEN": ""}):
        try:
            verify_scheduled_owner_readiness(api, config, "schedule")
        except GovernanceError as exc:
            if "DEPENDABOT_OWNER_TOKEN is required" not in str(exc):
                raise
        else:
            raise GovernanceError("absent scheduled owner token was accepted")

    with (
        patch.dict(os.environ, {"DEPENDABOT_OWNER_TOKEN": "fixture-owner-token"}),
        patch.object(
            api,
            "request",
            return_value={
                "login": config["ownerApprovalLogin"],
                "id": config["ownerApprovalUserId"] + 1,
            },
        ),
    ):
        try:
            verify_scheduled_owner_readiness(api, config, "schedule")
        except GovernanceError as exc:
            if "configured repository owner identity" not in str(exc):
                raise
        else:
            raise GovernanceError("foreign scheduled owner credential was accepted")

    with (
        patch.dict(os.environ, {"DEPENDABOT_OWNER_TOKEN": "fixture-owner-token"}),
        patch.object(api, "request", side_effect=GovernanceError("expired PAT")),
    ):
        try:
            verify_scheduled_owner_readiness(api, config, "schedule")
        except GovernanceError as exc:
            if "expired PAT" not in str(exc):
                raise
        else:
            raise GovernanceError("expired scheduled owner credential was accepted")

    with patch.object(api, "request", side_effect=AssertionError("unexpected owner probe")):
        for event_name in ("push", "pull_request", "workflow_run", "workflow_dispatch"):
            if verify_scheduled_owner_readiness(api, config, event_name) != {"checked": False}:
                raise GovernanceError("non-scheduled event acquired owner readiness check")

    def github_error(status: int) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(
            f"{API_ROOT}/user",
            status,
            "fixture",
            {},
            io.BytesIO(b"upstream GitHub fixture"),
        )

    for status in (500, 502, 503, 504):
        with (
            patch(
                __name__ + ".urllib.request.urlopen",
                side_effect=[github_error(status), io.BytesIO(b'{"login":"owner"}')],
            ) as urlopen,
            patch(__name__ + ".time.sleep") as sleep,
        ):
            identity = api.request("GET", f"{API_ROOT}/user", token="fixture-owner-token")
            if identity != {"login": "owner"} or urlopen.call_count != 2:
                raise GovernanceError("transient authenticated GET did not recover")
            if sleep.call_count != 1 or sleep.call_args.args[0] != 0.25:
                raise GovernanceError("transient authenticated GET backoff changed")
            for call in urlopen.call_args_list:
                request = call.args[0]
                if request.get_method() != "GET":
                    raise GovernanceError("transient GET replay used another HTTP method")
                if request.get_header("Authorization") != "Bearer fixture-owner-token":
                    raise GovernanceError("transient GET lost exact authenticated identity")

    with (
        patch(
            __name__ + ".urllib.request.urlopen",
            side_effect=[github_error(500) for _ in range(3)],
        ) as urlopen,
        patch(__name__ + ".time.sleep") as sleep,
    ):
        try:
            api.get("/pulls/17")
        except GovernanceError as exc:
            if "failed HTTP 500" not in str(exc):
                raise
        else:
            raise GovernanceError("exhausted authenticated GET was accepted")
        if urlopen.call_count != 3:
            raise GovernanceError("transient GET exceeded bounded retry limit")
        if [call.args[0] for call in sleep.call_args_list] != [0.25, 0.5]:
            raise GovernanceError("transient GET retry delays exceeded safe bound")

    for status in (400, 401, 403, 404, 409, 422, 429):
        with (
            patch(
                __name__ + ".urllib.request.urlopen", side_effect=github_error(status)
            ) as urlopen,
            patch(__name__ + ".time.sleep") as sleep,
        ):
            try:
                api.get("/pulls/17")
            except GovernanceError as exc:
                if f"failed HTTP {status}" not in str(exc):
                    raise
            else:
                raise GovernanceError(f"non-retryable HTTP {status} passed")
            if urlopen.call_count != 1:
                raise GovernanceError(f"non-retryable HTTP {status} was retried")
            sleep.assert_not_called()

    for method in ("POST", "PATCH", "PUT"):
        with (
            patch(__name__ + ".urllib.request.urlopen", side_effect=github_error(500)) as urlopen,
            patch(__name__ + ".time.sleep") as sleep,
        ):
            try:
                api.request(method, "/pulls/17", {"event": "APPROVE"})
            except GovernanceError:
                pass
            else:
                raise GovernanceError(f"{method} upstream HTTP 500 was accepted")
            if urlopen.call_count != 1 or urlopen.call_args.args[0].get_method() != method:
                raise GovernanceError(f"{method} mutation was replayed")
            sleep.assert_not_called()

    with (
        patch(__name__ + ".urllib.request.urlopen", return_value=io.BytesIO(b"9" * 9)) as urlopen,
        patch(__name__ + ".time.sleep") as sleep,
    ):
        try:
            api.raw("GET", "/pulls/17", max_bytes=8)
        except GovernanceError as exc:
            if "exceeded bounded response size" not in str(exc):
                raise
        else:
            raise GovernanceError("oversized authenticated response was accepted")
        if urlopen.call_count != 1:
            raise GovernanceError("oversized response was retried")
        sleep.assert_not_called()

    # Native bot recovery is bounded, repeat-safe and authenticated by the
    # exact owner login AND immutable numeric identity; no bot branch mutation.
    stamp = datetime(2026, 10, 27, 17, 0, tzinfo=UTC)
    signed = "a" * 40
    accepted = "b" * 40
    verified_owner = {
        "login": config["ownerApprovalLogin"],
        "id": config["ownerApprovalUserId"],
    }
    rebase_marker = f"{OWNER_REFRESH_MARKER}{signed}:{accepted}:rebase -->"
    recreate_marker = f"{OWNER_RECOVERY_MARKER}{signed}:{accepted}:recreate -->"
    # Parameterize the native-recovery boundary fixtures by the accepted
    # policy, not a previous delay. This exercises the precise last
    # pre-escalation minute and earliest safe escalation for any valid policy.
    threshold = config["nativeRefreshEscalationMinutes"]
    rebase_at = stamp - timedelta(minutes=min(15, threshold - 1))
    overdue_at = stamp - timedelta(minutes=threshold + 1)
    recovery_at = overdue_at + timedelta(minutes=threshold)

    def iso(moment: datetime) -> str:
        return moment.isoformat().replace("+00:00", "Z")

    rebase = {
        "user": verified_owner,
        "body": "@dependabot rebase\n\n" + rebase_marker,
        "performed_via_github_app": None,
        "created_at": iso(rebase_at),
    }
    overdue = dict(rebase, created_at=iso(overdue_at))
    recovery = {
        "user": verified_owner,
        "body": "@dependabot recreate\n\n" + recreate_marker,
        "performed_via_github_app": None,
        "created_at": iso(recovery_at),
    }

    connector_recovery = dict(
        recovery,
        performed_via_github_app={"id": 17, "slug": "chatgpt-codex-connector"},
    )
    connector_rebase = dict(
        overdue,
        performed_via_github_app={"id": 17, "slug": "chatgpt-codex-connector"},
    )

    def next_step(rows: list[dict[str, Any]]) -> str | None:
        return _next_native_refresh_action(rows, signed, accepted, config, now=stamp)

    for rows, expected in (
        ([], "rebase"),
        ([rebase], None),
        ([overdue], "recreate"),
        ([overdue, recovery], None),
        ([overdue, connector_recovery], "recreate"),
        ([connector_rebase], "rebase"),
        ([dict(overdue, user={"login": "not-owner", "id": 9})], "rebase"),
        ([dict(overdue, user={"login": verified_owner["login"], "id": 9})], "rebase"),
        ([dict(overdue, user={"login": "not-owner", "id": verified_owner["id"]})], "rebase"),
        ([dict(overdue, body=rebase_marker.replace(signed, "c" * 40))], "rebase"),
        ([dict(overdue, body=rebase_marker.replace(accepted, "d" * 40))], "rebase"),
    ):
        if next_step(rows) != expected:
            raise GovernanceError("native Dependabot escalation state machine violated")

    for bad_rows in (
        [overdue, dict(overdue)],
        [overdue, recovery, dict(recovery)],
    ):
        try:
            next_step(bad_rows)
        except GovernanceError:
            pass
        else:
            raise GovernanceError("duplicate owner-native recovery command was accepted")
    for bad_rows in (
        [dict(rebase, created_at=iso(stamp + timedelta(minutes=1)))],
        [dict(rebase, created_at="invalid")],
        [dict(rebase, created_at=None)],
        [dict(overdue, body="quoted " + rebase_marker)],
        [recovery],
        [overdue, dict(recovery, created_at=iso(recovery_at - timedelta(minutes=1)))],
        [overdue, dict(recovery, created_at=iso(stamp + timedelta(minutes=1)))],
    ):
        try:
            next_step(bad_rows)
        except PolicyBlock:
            pass
        else:
            raise GovernanceError("unverifiable native refresh timestamp permitted recovery")
    for originless in (overdue, recovery):
        missing = dict(originless)
        del missing["performed_via_github_app"]
        try:
            next_step([missing])
        except GovernanceError:
            pass
        else:
            raise GovernanceError("originless owner-native command was accepted")
    for mutated in (
        dict(overdue, performed_via_github_app={"slug": "unexpected-app"}),
        dict(recovery, performed_via_github_app="malformed-app"),
    ):
        expected = "rebase" if "rebase" in mutated["body"] else "recreate"
        parent = [] if expected == "rebase" else [overdue]
        if next_step([*parent, mutated]) != expected:
            raise GovernanceError("App-attributed owner comment consumed native recovery")

    for invalid_delay in (0, 29, 1441, True, "120"):
        changed = dict(config, nativeRefreshEscalationMinutes=invalid_delay)
        if not validate_config(changed):
            raise GovernanceError("unbounded or malformed Dependabot escalation delay accepted")

    # Regression proof: each newly accepted SAST/governance authority path
    # is pinned by the validator and manual-review scope, even if edited
    # alongside an otherwise legitimate signed Dependabot update.
    for protected_path in SAST_CONTROL_PATHS:
        if protected_path not in config["manualReviewPaths"]:
            raise GovernanceError(f"trusted control path not protected: {protected_path}")
        mutation = copy.deepcopy(config)
        mutation["manualReviewPaths"].remove(protected_path)
        if not validate_config(mutation):
            raise GovernanceError(f"config accepted removed trust path: {protected_path}")
        if not protected_path.startswith(".github/workflows/"):
            try:
                require_unprotected_non_action_scope([{"filename": protected_path}], config)
            except PolicyBlock:
                pass
            else:
                raise GovernanceError(
                    f"non-workflow security control accepted for bot merge: {protected_path}"
                )

    # The controller must never generate an owner approval from just ci-gate:
    # Package integrity is the final independent CodeQL+Security protected veto.
    without_final_gate = copy.deepcopy(config)
    without_final_gate["requiredChecks"].remove("Package integrity")
    if not validate_config(without_final_gate):
        raise GovernanceError("config accepted Dependabot owner approval before final gate")

    signed_head = "1" * 40
    app = {"id": GITHUB_ACTIONS_APP_ID, "slug": "github-actions"}
    mandatory = [
        {
            "name": name,
            "app": app,
            "head_sha": signed_head,
            "status": "completed",
            "conclusion": "success",
            "completed_at": "2026-10-14T15:00:00Z",
        }
        for name in config["requiredChecks"]
    ]

    class _ChecksApi:
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            self.rows = rows

        def list_all(self, path: str, *, max_pages: int) -> list[dict[str, Any]]:
            if path != f"/commits/{signed_head}/check-runs?filter=latest" or max_pages != 4:
                raise GovernanceError("check identity fixture used unexpected API endpoint")
            return self.rows

    require_green_checks(_ChecksApi(mandatory), signed_head, config)  # type: ignore[arg-type]
    native_codeql = dict(
        mandatory[1],
        app={"id": 57789, "slug": "github-advanced-security"},
        completed_at="2026-10-14T15:05:00Z",
    )
    require_green_checks(_ChecksApi([*mandatory, native_codeql]), signed_head, config)  # type: ignore[arg-type]

    def reject_check_history(rows: list[dict[str, Any]], context: str) -> None:
        try:
            require_green_checks(_ChecksApi(rows), signed_head, config)  # type: ignore[arg-type]
        except PolicyBlock:
            return
        raise GovernanceError(f"controller accepted invalid required check evidence: {context}")

    reject_check_history(mandatory[:-1], "missing final Package integrity")
    for mutation, replacement in (
        ("pending", {"status": "in_progress", "conclusion": None}),
        ("failed", {"status": "completed", "conclusion": "failure"}),
        ("skipped", {"status": "completed", "conclusion": "skipped"}),
        ("other GitHub App", {"app": {"id": 1, "slug": "other-app"}}),
        ("missing app", {"app": None}),
        ("wrong native app slug", {"app": {"id": GITHUB_ACTIONS_APP_ID, "slug": "other"}}),
        ("wrong head", {"head_sha": "2" * 40}),
    ):
        mutated = [dict(check) for check in mandatory]
        mutated[-1].update(replacement)
        reject_check_history(mutated, mutation)
    rogue = dict(
        mandatory[-1],
        app={"id": 12345, "slug": "other-app"},
        completed_at="2026-10-14T15:05:00Z",
    )
    reject_check_history([*mandatory, rogue], "newer same-name foreign check-run")
    reject_check_history(
        [*mandatory, dict(native_codeql, app={"id": 12345, "slug": "github-advanced-security"})],
        "spoofed native CodeQL app identity",
    )
    # The exact mandatory checks must be native GitHub Actions even when the
    # untrusted check is CodeQL or the aggregate CI gate, not only Package integrity.
    for i, name in enumerate(config["requiredChecks"][:-1]):
        mutated = [dict(check) for check in mandatory]
        mutated[i]["app"] = {"id": 12345, "slug": "other-app"}
        reject_check_history(mutated, f"foreign {name} check-run")

    # Pure, adversarial current-head review authority checks. The most recent
    # owner decision is binding irrespective of REST pagination/order; an
    # autonomous owner-token approval must NEVER erase an explicit owner veto.
    head = "1" * 40
    old = "2" * 40
    owner = {
        "login": config["ownerApprovalLogin"],
        "id": config["ownerApprovalUserId"],
    }
    first = {
        "id": 101,
        "user": owner,
        "state": "APPROVED",
        "commit_id": head,
        "submitted_at": "2026-10-14T15:00:00Z",
    }
    veto = dict(first, id=102, state="CHANGES_REQUESTED", submitted_at="2026-10-14T15:01:00Z")
    dismissed = dict(first, id=103, state="DISMISSED", submitted_at="2026-10-14T15:02:00Z")
    reapproved = dict(first, id=104, submitted_at="2026-10-14T15:03:00Z")
    checks = (
        ([], "none"),
        ([first], "approved"),
        ([first, veto], "veto"),
        ([veto, first], "veto"),
        ([first, dismissed], "veto"),
        ([first, veto, reapproved], "approved"),
        ([dict(first, commit_id=old)], "none"),
        ([first, dict(reapproved, commit_id=old)], "none"),
        ([veto, dict(reapproved, commit_id=old)], "veto"),
        ([first, dict(veto, id=105, submitted_at=first["submitted_at"])], "veto"),
        ([first, dict(veto, state="COMMENTED")], "approved"),
        ([first, dict(veto, state="PENDING", submitted_at=None)], "approved"),
        ([dict(first, user={"login": "unrelated", "id": 424242})], "none"),
    )
    for history, expected in checks:
        outcome = _owner_review_decision(history, head, config)
        if outcome != expected:
            raise GovernanceError(
                f"owner review authority self-test mismatch: {expected} != {outcome}"
            )
    for forged in (
        dict(first, user={"login": owner["login"], "id": 424242}),
        dict(first, user={"login": "forged", "id": owner["id"]}),
        dict(first, id=0),
        dict(first, id=True),
        dict(first, commit_id="malformed"),
        dict(first, submitted_at="invalid"),
        dict(first, state="mystery"),
    ):
        try:
            _owner_review_decision([forged], head, config)
        except GovernanceError:
            pass
        else:
            raise GovernanceError("owner review authority accepted forged decision")
    try:
        _owner_review_decision([first, dict(first)], head, config)
    except GovernanceError:
        pass
    else:
        raise GovernanceError("owner review authority accepted duplicate decision identity")

    class _VetoApi:
        def list_all(self, path: str, *, max_pages: int) -> list[dict[str, Any]]:
            if path != "/pulls/7/reviews" or max_pages != config["maxPaginationPages"]:
                raise GovernanceError("veto fixture consulted unexpected API endpoint")
            return [first, veto]

        def post(self, *args: Any, **kwargs: Any) -> None:
            raise GovernanceError("explicit veto fixture was auto-overridden")

    try:
        _ensure_owner_review_and_approval(
            _VetoApi(),
            {"number": 7, "headSha": head},
            config,  # type: ignore[arg-type]
        )
    except PolicyBlock as exc:
        if "veto" not in str(exc):
            raise GovernanceError("owner veto returned wrong policy outcome") from exc
    else:
        raise GovernanceError("owner changes-requested veto was not enforced")

    for key, bad in (
        ("ownerApprovalRequired", False),
        ("ownerApprovalLogin", ""),
        ("ownerApprovalUserId", 0),
    ):
        broken = copy.deepcopy(config)
        broken[key] = bad
        if not validate_config(broken):
            raise GovernanceError(f"config validator accepted unsafe owner identity setting: {key}")
    workflow_text = (ROOT / ".github" / "workflows" / "dependency-governance.yml").read_text(
        encoding="utf-8"
    )
    # Every newly designated trusted control path must trigger the read-only
    # governance PR self-check (independent of the always-required CI checks).
    for protected_path in SAST_CONTROL_PATHS:
        trigger = f"- '{protected_path}'"
        if workflow_text.count(trigger) != 1:
            raise GovernanceError(
                f"dependency governance PR self-test trigger missing/ambiguous: {protected_path}"
            )
    owner_secret = "DEPENDABOT_OWNER_TOKEN: ${{ secrets.DEPENDABOT_OWNER_TOKEN }}"
    if workflow_text.count(owner_secret) != 1:
        raise GovernanceError("owner token must be wired exactly once in dependency governance")
    reconcile_anchor = "Reconcile Dependabot merge authority"
    if reconcile_anchor not in workflow_text:
        raise GovernanceError("dependency governance reconcile step is missing")
    reconcile_index = workflow_text.index(reconcile_anchor)
    if (
        owner_secret in workflow_text[:reconcile_index]
        or owner_secret not in workflow_text[reconcile_index:]
    ):
        raise GovernanceError("owner token must be scoped only to the reconciliation step")
    if workflow_text.count("cron: '2,12,22,32,42,52 * * * *'") != 1:
        raise GovernanceError("ten-minute trusted dependency reconciliation phase is missing")
    if "issues: write" not in workflow_text:
        raise GovernanceError("dependency reconciliation requires issue-comment authority")
    good = "      - uses: actions/checkout@" + "a" * 40 + " # v7.0.1"
    good_named_step = "        uses: actions/checkout@" + "a" * 40 + " # v7.0.1"
    bad_tag = "      - uses: actions/checkout@v7 # v7.0.1"
    if parse_action_change(good) is None:
        raise GovernanceError("immutable action-line parser rejected canonical pinned action")
    if parse_action_change(good_named_step) is None:
        raise GovernanceError("immutable action-line parser rejected canonical named-step action")
    if parse_action_change(bad_tag) is not None:
        raise GovernanceError("immutable action-line parser accepted mutable tag")
    synthetic = [
        {
            "filename": ".github/workflows/ci.yml",
            "status": "modified",
            "patch": "@@ -1 +1 @@\n-      - uses: actions/checkout@" + "a" * 40 + " # v7.0.0\n"
            "+      - uses: actions/checkout@" + "b" * 40 + " # v7.0.1\n",
        }
    ]
    validate_action_semantics(synthetic)
    major_only = [
        {
            "filename": ".github/workflows/deep-fuzz.yml",
            "status": "modified",
            "patch": (
                "@@ -1 +1 @@\n"
                "-        uses: actions/setup-python@" + "a" * 40 + " # v7\n"
                "+        uses: actions/setup-python@" + "b" * 40 + " # v7\n"
            ),
        }
    ]
    validate_action_semantics(major_only)
    for mutated_patch in (
        major_only[0]["patch"].replace(
            "+        uses: actions/setup-python@" + "b" * 40,
            "+        uses: actions/setup-python@" + "a" * 40,
        ),
        major_only[0]["patch"].replace(
            "+        uses: actions/setup-python@" + "b" * 40,
            "+        uses: malicious/setup-python@" + "b" * 40,
        ),
        major_only[0]["patch"].replace(
            "+        uses: actions/setup-python@" + "b" * 40 + " # v7",
            "+        uses: actions/setup-python@" + "b" * 40 + " # v6",
        ),
        major_only[0]["patch"] + "+        run: echo bypass\n",
        synthetic[0]["patch"].replace("# v7.0.1", "# v7.0.0"),
    ):
        try:
            validate_action_semantics([dict(major_only[0], patch=mutated_patch)])
        except PolicyBlock:
            pass
        else:
            raise GovernanceError("same-major signed bot update accepted unsafe mutation")

    pypi_release = [
        {
            "filename": ".github/workflows/publish-pypi.yml",
            "status": "modified",
            "patch": (
                "@@ -1 +1 @@\n"
                "-        uses: pypa/gh-action-pypi-publish@"
                + "a"
                * 40
                + " # release/v1 2026-07-28\n"
                "+        uses: pypa/gh-action-pypi-publish@"
                + "b" * 40
                + " # release/v1 2026-07-28\n"
            ),
        }
    ]
    validate_action_semantics(pypi_release)
    if (
        parse_action_change(
            "        uses: other/malicious@" + "a" * 40 + " # release/v1 2026-07-28"
        )
        is not None
    ):
        raise GovernanceError("unrelated action acquired PyPI annotation authority")
    bad_pypi = (
        pypi_release[0]["patch"].replace(
            "+        uses: pypa/gh-action-pypi-publish@" + "b" * 40 + " # release/v1 2026-07-28",
            "+        uses: pypa/gh-action-pypi-publish@" + "b" * 40 + " # release/v1 2026-08-01",
        ),
        pypi_release[0]["patch"].replace(" # release/v1 2026-07-28\n", "\n", 1),
    )
    for changed in bad_pypi:
        try:
            validate_action_semantics([dict(pypi_release[0], patch=changed)])
        except PolicyBlock:
            pass
        else:
            raise GovernanceError("unreviewed PyPI release annotation mutation passed")
    try:
        validate_action_semantics([dict(pypi_release[0], filename=".github/workflows/ci.yml")])
    except PolicyBlock:
        pass
    else:
        raise GovernanceError("PyPI release annotation was accepted in non-PyPI CI")

    sha_only = [
        {
            "filename": ".github/workflows/deep-fuzz.yml",
            "status": "modified",
            "patch": "@@ -1 +1 @@\n-        uses: actions/upload-artifact@" + "a" * 40 + "\n"
            "+        uses: actions/upload-artifact@" + "b" * 40 + "\n",
        }
    ]
    validate_action_semantics(sha_only)
    mixed_annotations = copy.deepcopy(sha_only)
    mixed_annotations[0]["patch"] = mixed_annotations[0]["patch"].replace(
        "@" + "b" * 40 + "\n", "@" + "b" * 40 + " # v7.0.2\n"
    )
    try:
        validate_action_semantics(mixed_annotations)
    except PolicyBlock:
        pass
    else:
        raise GovernanceError("mismatched action version annotation admitted")
    protected_action = [
        {
            "filename": ".github/workflows/codeql.yml",
            "status": "modified",
            "patch": "@@ -1 +1 @@\n-        uses: github/codeql-action/init@"
            + "a" * 40
            + " # v4.38.0\n+        uses: github/codeql-action/init@"
            + "b" * 40
            + " # v4.38.1\n",
        }
    ]
    if (
        validate_change_semantics(
            None,
            protected_action,
            "1" * 40,
            "2" * 40,
            config,  # type: ignore[arg-type]
        )
        != "github-actions"
    ):
        raise GovernanceError("protected workflow action-only update was not classified autonomous")
    try:
        validate_change_semantics(
            None,  # type: ignore[arg-type]
            [
                {
                    "filename": ".github/workflows/codeql.yml",
                    "status": "modified",
                    "patch": "@@ -1 +1 @@\n-run: echo old\n+run: echo new\n",
                }
            ],
            "1" * 40,
            "2" * 40,
            config,
        )
    except PolicyBlock:
        pass
    else:
        raise GovernanceError("protected workflow accepted a non-action semantic mutation")
    try:
        validate_change_semantics(
            None,  # type: ignore[arg-type]
            [
                {
                    "filename": ".github/dependency-governance.json",
                    "status": "modified",
                    "patch": '@@ -1 +1 @@\n-{}\n+{"unsafe": true}\n',
                }
            ],
            "1" * 40,
            "2" * 40,
            config,
        )
    except PolicyBlock as exc:
        if "control-plane path requires manual review" not in str(exc):
            raise GovernanceError(
                "protected non-action path lost its manual-review boundary"
            ) from exc
    else:
        raise GovernanceError("protected non-action path became autonomous")
    try:
        validate_action_semantics(
            [
                {
                    "filename": ".github/workflows/ci.yml",
                    "status": "modified",
                    "patch": "@@ -1 +1 @@\n-run: echo old\n+run: echo new\n",
                }
            ]
        )
    except PolicyBlock:
        pass
    else:
        raise GovernanceError("semantic validator accepted non-action workflow mutation")
    validate_action_semantics(
        [
            {
                "filename": ".github/workflows/ci.yml",
                "status": "modified",
                "patch": "@@ -1 +1 @@\n-      - uses: actions/checkout@" + "a" * 40 + " # v7.0.1\n"
                "+      - uses: actions/checkout@" + "b" * 40 + " # v8.0.0\n",
            }
        ]
    )

    base_manifest = """[build-system]
requires = ["hatchling==1.32.0"]
build-backend = "hatchling.build"
[project]
name = "example"
version = "1.0.0"
dependencies = ["alpha>=1,<2"]
[project.optional-dependencies]
dev = ["beta==2.0.0"]
"""
    major_manifest = base_manifest.replace("alpha>=1,<2", "alpha>=2,<3")
    validate_pyproject_dependency_semantics(base_manifest, major_manifest)
    for unsafe in (
        base_manifest.replace('version = "1.0.0"', 'version = "2.0.0"'),
        base_manifest.replace('["alpha>=1,<2"]', '["alpha>=1,<2", "gamma>=1"]'),
        base_manifest.replace("alpha>=1,<2", "alpha @ https://example.invalid/pkg.whl"),
        base_manifest.replace("alpha>=1,<2", 'alpha>=1,<2; python_version >= "3.12"'),
    ):
        try:
            validate_pyproject_dependency_semantics(base_manifest, unsafe)
        except PolicyBlock:
            pass
        else:
            raise GovernanceError("pip semantic validator accepted authority expansion")
    empty_runs = {"total_count": 0, "workflow_runs": []}
    if _paginated_rows(empty_runs, "/actions/runs?head_sha=fixture") != []:
        raise GovernanceError("empty workflow_runs collection did not normalize to an empty list")
    for malformed_collection in (
        {"total_count": 0},
        {"workflow_runs": None},
        {"workflow_runs": [], "jobs": []},
        {"workflow_runs": [None]},
    ):
        try:
            _paginated_rows(malformed_collection, "/actions/runs?head_sha=fixture")
        except GovernanceError:
            pass
        else:
            raise GovernanceError(
                "paginated collection parser accepted a missing, ambiguous, or malformed collection"
            )

    for mutation in (
        "drop-security",
        "drop-codeql",
        "drop-ci",
        "remove-subject-input",
        "rename-security",
        "rename-codeql",
        "reorder-ci-before-security",
    ):
        broken = copy.deepcopy(config)
        workflows = broken["requiredWorkflows"]
        if mutation == "drop-security":
            workflows.pop(0)
        elif mutation == "drop-codeql":
            workflows.pop(1)
        elif mutation == "drop-ci":
            workflows.pop(2)
        elif mutation == "remove-subject-input":
            workflows[2].pop("subjectInput", None)
        elif mutation == "rename-security":
            workflows[0]["workflow"] = "NotSecurity"
        elif mutation == "rename-codeql":
            workflows[1]["workflow"] = "NotCodeQL"
        else:
            workflows[0], workflows[2] = workflows[2], workflows[0]
        if not validate_config(broken):
            raise GovernanceError(
                f"config validator accepted unsafe post-merge workflow mutation: {mutation}"
            )

    # GITHUB_TOKEN merges do not trigger a push Security workflow. The
    # exact-main trusted controller must explicitly start Security *before*
    # it starts CI, whose Package integrity job independently requires that
    # Security run and both real scanner jobs.
    security_text = (ROOT / ".github/workflows/security.yml").read_text(encoding="utf-8")
    if (
        "  workflow_dispatch:" not in security_text
        or "    name: security-gate" not in security_text
    ):
        raise GovernanceError("post-merge Security manual-dispatch and gate contract missing")

    exact_sha = "1" * 40
    security_expected, codeql_expected, ci_expected = config["requiredWorkflows"]
    canonical_ci = {
        "id": 101,
        "name": ci_expected["workflow"],
        "path": f".github/workflows/{ci_expected['file']}",
        "head_branch": config["baseBranch"],
        "head_sha": exact_sha,
        "event": "workflow_dispatch",
        "run_attempt": 1,
        "status": "queued",
        "conclusion": None,
    }
    if (
        _select_post_merge_workflow_run([canonical_ci], exact_sha, ci_expected, config)
        != canonical_ci
    ):
        raise GovernanceError("post-merge CI selector rejected canonical exact-subject dispatch")

    canonical_codeql = {
        "id": 201,
        "name": codeql_expected["workflow"],
        "path": f".github/workflows/{codeql_expected['file']}",
        "head_branch": config["baseBranch"],
        "head_sha": exact_sha,
        "event": "workflow_dispatch",
        "run_attempt": 1,
        "status": "in_progress",
        "conclusion": None,
    }
    if (
        _select_post_merge_workflow_run([canonical_codeql], exact_sha, codeql_expected, config)
        != canonical_codeql
    ):
        raise GovernanceError(
            "post-merge CodeQL selector rejected canonical exact-subject dispatch"
        )

    # GitHub observed an authentic freshly dispatched CodeQL run with
    # status='pending' after PR #437 merged, and the old selector raised
    # after main advanced, leaving exact-main CI undispatched.
    for expected in (security_expected, codeql_expected, ci_expected):
        for transient in ("pending", "requested", "waiting", "queued", "in_progress"):
            receipt = {
                **canonical_ci,
                "name": expected["workflow"],
                "path": f".github/workflows/{expected['file']}",
                "status": transient,
                "conclusion": None,
            }
            if _select_post_merge_workflow_run([receipt], exact_sha, expected, config) != receipt:
                raise GovernanceError(
                    f"post-merge {expected['workflow']} rejected authentic {transient} "
                    "registration without a conclusion"
                )
            for contradiction in ("success", "failure", "cancelled"):
                try:
                    _select_post_merge_workflow_run(
                        [dict(receipt, conclusion=contradiction)],
                        exact_sha,
                        expected,
                        config,
                    )
                except GovernanceError:
                    pass
                else:
                    raise GovernanceError(
                        f"post-merge {expected['workflow']} trusted nonterminal "
                        f"{transient} with forged {contradiction} conclusion"
                    )
        for malformed in ("unknown", "", None, "ready"):
            try:
                _select_post_merge_workflow_run(
                    [
                        dict(
                            canonical_ci,
                            name=expected["workflow"],
                            path=f".github/workflows/{expected['file']}",
                            status=malformed,
                        )
                    ],
                    exact_sha,
                    expected,
                    config,
                )
            except GovernanceError:
                pass
            else:
                raise GovernanceError("post-merge selector accepted unsupported workflow state")

    canonical_security = {
        "id": 301,
        "name": security_expected["workflow"],
        "path": f".github/workflows/{security_expected['file']}",
        "head_branch": config["baseBranch"],
        "head_sha": exact_sha,
        "event": "workflow_dispatch",
        "run_attempt": 1,
        "status": "queued",
        "conclusion": None,
    }
    if (
        _select_post_merge_workflow_run([canonical_security], exact_sha, security_expected, config)
        != canonical_security
    ):
        raise GovernanceError("post-merge Security selector rejected canonical exact-subject run")
    for wrong in (
        dict(canonical_security, head_sha="2" * 40),
        dict(canonical_security, path=".github/workflows/not-security.yml"),
        dict(canonical_security, event="schedule"),
        dict(canonical_security, head_branch="untrusted-branch"),
    ):
        if _select_post_merge_workflow_run([wrong], exact_sha, security_expected, config):
            raise GovernanceError("post-merge Security selector accepted unrelated evidence")
    for terminal in ("failure", "cancelled", "timed_out", "skipped"):
        try:
            _select_post_merge_workflow_run(
                [dict(canonical_security, status="completed", conclusion=terminal)],
                exact_sha,
                security_expected,
                config,
            )
        except GovernanceError:
            pass
        else:
            raise GovernanceError(f"post-merge Security accepted terminal {terminal}")
    try:
        _select_post_merge_workflow_run(
            [canonical_security, dict(canonical_security, id=302)],
            exact_sha,
            security_expected,
            config,
        )
    except GovernanceError:
        pass
    else:
        raise GovernanceError("post-merge Security accepted ambiguous duplicate runs")

    # The production qualification loop is the *dispatch ordering authority*.
    observed_dispatches: list[str] = []

    def _record_dispatch(
        _api: Any, subject: str, expected: dict[str, Any], _config: dict[str, Any]
    ) -> dict[str, Any]:
        if subject != exact_sha:
            raise GovernanceError("self-test changed post-merge subject")
        observed_dispatches.append(expected["workflow"])
        return {
            **canonical_security,
            "id": len(observed_dispatches),
            "name": expected["workflow"],
            "path": f".github/workflows/{expected['file']}",
            # Reproduce the real post-merge failure: CodeQL is registered but
            # still "pending" when the controller must dispatch CI next.
            "status": "pending" if expected["workflow"] == "CodeQL" else "queued",
        }

    with (
        patch(__name__ + "._live_main_sha", return_value=exact_sha),
        patch(__name__ + "._ensure_post_merge_workflow", side_effect=_record_dispatch),
    ):
        receipts = _ensure_post_merge_qualification(None, exact_sha, config)  # type: ignore[arg-type]
    if observed_dispatches != ["security", "CodeQL", "ci"]:
        raise GovernanceError("post-merge qualification reordered or omitted Security")
    if [r["gate"] for r in receipts] != ["security-gate", "CodeQL", "ci-gate"]:
        raise GovernanceError("post-merge receipt inventory lost independent Security gate")
    if [r["status"] for r in receipts] != ["queued", "pending", "queued"]:
        raise GovernanceError("post-merge workflow registration lost pending-state evidence")

    # If a bot merge succeeded but the previous privileged controller died
    # before dispatching CI, a later trusted-main run must recover missing
    # workflow registration. The recovery never touches an unaccepted PR.
    recovered_sha = exact_sha
    bot_base = "a" * 40
    bot_head = "b" * 40
    canonical_bot = {
        "number": 123,
        "merge_commit_sha": recovered_sha,
        "state": "closed",
        "merged_at": "2026-11-09T17:52:46Z",
        "user": {"login": BOT_LOGIN, "id": BOT_USER_ID},
        "head": {"sha": bot_head, "repo": {"full_name": config["repository"]}},
        "base": {
            "ref": config["baseBranch"],
            "sha": bot_base,
            "repo": {"full_name": config["repository"]},
        },
    }
    pr_inventory = "/pulls?state=closed&sort=updated&direction=desc&per_page=25&page=1"
    recovered_routes = {
        f"/branches/{config['baseBranch']}": {"commit": {"sha": recovered_sha}},
        pr_inventory: [canonical_bot],
        f"/git/commits/{recovered_sha}": {"parents": [{"sha": bot_base}, {"sha": bot_head}]},
    }

    class _PostMergeRecoveryApi:
        def __init__(self, routes: dict[str, Any]) -> None:
            self.routes = routes

        def get(self, path: str) -> Any:
            if path not in self.routes:
                raise GovernanceError(f"unexpected post-merge recovery API read: {path}")
            return self.routes[path]

    with patch(__name__ + "._ensure_post_merge_qualification", return_value=receipts) as qualify:
        if (
            _repair_current_main_bot_qualification(_PostMergeRecoveryApi(recovered_routes), config)
            != receipts
        ):
            raise GovernanceError("accepted bot merge did not repair lost CI registration")
        qualify.assert_called_once()
        if qualify.call_args.args[1] != recovered_sha:
            raise GovernanceError("recovery qualified the wrong accepted-main SHA")

    # Regression: another protected PR can merge while the trusted repair
    # process is still registering a previous bot merge's real workflows.
    # The controller must never dispatch another job for the displaced SHA
    # or report stale CI/CodeQL/Security evidence as current.
    superseding_sha = "f" * 40
    observed_dispatches.clear()
    with (
        patch(__name__ + "._live_main_sha", side_effect=[exact_sha, superseding_sha]),
        patch(__name__ + "._ensure_post_merge_workflow", side_effect=_record_dispatch) as dispatch,
    ):
        try:
            _ensure_post_merge_qualification(None, exact_sha, config)  # type: ignore[arg-type]
        except MainSuperseded as exc:
            if exc.expected_sha != exact_sha or exc.observed_sha != superseding_sha:
                raise GovernanceError("main transition exception lost exact SHA evidence") from exc
        else:
            raise GovernanceError("main moved mid-repair but stale dispatch was accepted")
        if dispatch.call_count != 1 or observed_dispatches != ["security"]:
            raise GovernanceError("superseded main allowed further stale workflow dispatch")

    class _ChangingMainRecoveryApi(_PostMergeRecoveryApi):
        def __init__(self, routes: dict[str, Any], replacement_sha: str) -> None:
            super().__init__(routes)
            self.replacement_sha = replacement_sha
            self.main_reads = 0

        def get(self, path: str) -> Any:
            if path == f"/branches/{config['baseBranch']}":
                self.main_reads += 1
                if self.main_reads > 1:
                    return {"commit": {"sha": self.replacement_sha}}
            return super().get(path)

    with patch(
        __name__ + "._ensure_post_merge_qualification",
        side_effect=MainSuperseded(recovered_sha, superseding_sha),
    ) as qualify:
        if _repair_current_main_bot_qualification(
            _ChangingMainRecoveryApi(recovered_routes, superseding_sha), config
        ):
            raise GovernanceError("superseded repair forged old-main qualification receipts")
        qualify.assert_called_once()
    for label, raised, routes in (
        (
            "main did not actually move",
            MainSuperseded(recovered_sha, superseding_sha),
            _PostMergeRecoveryApi(recovered_routes),
        ),
        (
            "exception refers to wrong base",
            MainSuperseded("2" * 40, superseding_sha),
            _ChangingMainRecoveryApi(recovered_routes, superseding_sha),
        ),
        (
            "independent actual governance failure",
            GovernanceError("upstream post-merge dispatch was refused"),
            _ChangingMainRecoveryApi(recovered_routes, superseding_sha),
        ),
    ):
        with patch(__name__ + "._ensure_post_merge_qualification", side_effect=raised):
            try:
                _repair_current_main_bot_qualification(routes, config)
            except GovernanceError:
                pass
            else:
                raise GovernanceError(f"superseded repair ignored {label}")

    for mutation in ("human", "not-main-merge", "no-pr"):
        routes = copy.deepcopy(recovered_routes)
        if mutation == "human":
            routes[pr_inventory][0]["user"]["login"] = "human"
        elif mutation == "not-main-merge":
            routes[pr_inventory][0]["merge_commit_sha"] = "c" * 40
        else:
            routes[pr_inventory] = []
        with patch(__name__ + "._ensure_post_merge_qualification") as qualify:
            if _repair_current_main_bot_qualification(_PostMergeRecoveryApi(routes), config):
                raise GovernanceError("non-bot or absent merge scheduled privileged repair")
            qualify.assert_not_called()

    for mutation in (
        "wrong-parent",
        "wrong-repo",
        "wrong-ref",
        "unmerged",
        "duplicated",
        "invalid-inventory",
        "invalid-parents",
    ):
        routes = copy.deepcopy(recovered_routes)
        row = routes[pr_inventory][0]
        if mutation == "wrong-parent":
            routes[f"/git/commits/{recovered_sha}"]["parents"][1]["sha"] = "d" * 40
        elif mutation == "wrong-repo":
            row["head"]["repo"]["full_name"] = "untrusted/repository"
        elif mutation == "wrong-ref":
            row["base"]["ref"] = "untrusted"
        elif mutation == "unmerged":
            row["merged_at"] = None
        elif mutation == "duplicated":
            routes[pr_inventory].append(copy.deepcopy(row))
        elif mutation == "invalid-inventory":
            routes[pr_inventory] = {"forged": "list"}
        else:
            routes[f"/git/commits/{recovered_sha}"]["parents"] = []
        with patch(__name__ + "._ensure_post_merge_qualification") as qualify:
            try:
                _repair_current_main_bot_qualification(_PostMergeRecoveryApi(routes), config)
            except GovernanceError:
                pass
            else:
                raise GovernanceError(f"post-merge repair accepted forged/malformed {mutation}")
            qualify.assert_not_called()

    for row in (
        dict(canonical_ci, head_sha="2" * 40),
        dict(canonical_ci, path=".github/workflows/not-ci.yml"),
        dict(canonical_ci, event="schedule"),
        dict(canonical_ci, head_branch="not-main"),
    ):
        if _select_post_merge_workflow_run([row], exact_sha, ci_expected, config) is not None:
            raise GovernanceError("post-merge workflow selector accepted mismatched evidence")

    for terminal in ("failure", "cancelled", "timed_out"):
        try:
            _select_post_merge_workflow_run(
                [dict(canonical_codeql, status="completed", conclusion=terminal)],
                exact_sha,
                codeql_expected,
                config,
            )
        except GovernanceError:
            pass
        else:
            raise GovernanceError(
                f"post-merge CodeQL selector accepted terminal non-success: {terminal}"
            )

    try:
        _select_post_merge_workflow_run(
            [canonical_ci, dict(canonical_ci, id=102)],
            exact_sha,
            ci_expected,
            config,
        )
    except GovernanceError:
        pass
    else:
        raise GovernanceError("post-merge CI selector accepted ambiguous duplicate runs")

    completed_codeql = dict(canonical_codeql, status="completed", conclusion="success")
    if (
        _select_post_merge_workflow_run([completed_codeql], exact_sha, codeql_expected, config)
        != completed_codeql
    ):
        raise GovernanceError(
            "post-merge CodeQL selector rejected successful exact-subject evidence"
        )

    print("dependency-governance self-test: ok")


def main() -> None:
    parser = argparse.ArgumentParser(description="Fail-closed Dependabot governance")
    parser.add_argument("--validate-config", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--reconcile", action="store_true")
    parser.add_argument("--allow-merge", action="store_true")
    args = parser.parse_args()
    config = load_config()
    if args.validate_config:
        print("dependency-governance config: valid")
    if args.self_test:
        selftest(config)
    if args.reconcile:
        reconcile(config, allow_merge=args.allow_merge)
    if not (args.validate_config or args.self_test or args.reconcile):
        parser.error("choose --validate-config, --self-test, or --reconcile")


if __name__ == "__main__":
    main()
