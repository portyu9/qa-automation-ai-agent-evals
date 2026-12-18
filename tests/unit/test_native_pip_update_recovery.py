from __future__ import annotations

import copy
import importlib.util
import io
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "native_pip_governance_tests", ROOT / ".github/scripts/dependency_governance.py"
)
assert SPEC is not None and SPEC.loader is not None
gov = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gov)
CONFIG = json.loads((ROOT / ".github/dependency-governance.json").read_text())
NOW = datetime(2026, 12, 18, 20, tzinfo=UTC)
HEAD, OLD, MAIN = "a" * 40, "b" * 40, "c" * 40


class FixtureApi:
    repository = CONFIG["repository"]

    def __init__(self) -> None:
        self.pr = {
            "number": 17,
            "state": "open",
            "draft": False,
            "labels": [],
            "user": {"login": gov.BOT_LOGIN, "id": gov.BOT_USER_ID},
            "head": {
                "sha": HEAD,
                "ref": "dependabot/pip/fixture",
                "repo": {"full_name": self.repository},
            },
            "base": {"sha": OLD, "ref": "main", "repo": {"full_name": self.repository}},
        }
        self.main = MAIN
        self.owner = {
            "login": CONFIG["ownerApprovalLogin"],
            "id": CONFIG["ownerApprovalUserId"],
        }
        self.comments: list[dict] = []
        self.calls: list[tuple] = []
        self.fail_post = False
        self.job = {
            "job_id": 901,
            "update_config_id": 42,
            "status": "queued",
            "package_ecosystem": "pip",
            "directories": ["/"],
            "target_branch": "main",
            "multi_ecosystem_group": None,
            "errors": [],
            "pull_requests": [],
        }

    def get(self, path: str) -> dict:
        if path == "/pulls/17":
            return copy.deepcopy(self.pr)
        if path == "/branches/main":
            return {"commit": {"sha": self.main}}
        raise AssertionError(path)

    def list_all(self, path: str, **kwargs: object) -> list[dict]:
        assert path == "/issues/17/comments"
        return self.comments

    def post(self, path: str, payload: dict, *, token: str) -> dict:
        return self.request("POST", path, payload, token=token)

    def request(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        *,
        token: str | None = None,
        api_version: str | None = None,
    ) -> dict:
        self.calls.append((method, path, payload, token, api_version))
        assert token == "fixture-owner"
        if path == "https://api.github.com/user":
            return self.owner
        if path == "/issues/17/comments":
            assert payload is not None
            item = {
                "id": len(self.comments) + 1,
                "body": payload["body"],
                "user": dict(self.owner),
                "performed_via_github_app": None,
                "created_at": NOW.isoformat(),
            }
            self.comments.append(item)
            return item
        if path.startswith("/issues/comments/"):
            assert method == "PATCH" and payload is not None
            item = next(x for x in self.comments if x["id"] == int(path.rsplit("/", 1)[1]))
            item["body"] = payload["body"]
            return item
        assert path in {"/dependabot/updates", "/dependabot/updates/901"}
        assert api_version == "2026-03-10"
        if method == "POST" and self.fail_post:
            raise gov.GovernanceError("ambiguous native update POST")
        return copy.deepcopy(self.job)


def invoke(api: FixtureApi, *, now: datetime = NOW, pr: dict | None = None) -> bool:
    with (
        patch.dict(os.environ, {"DEPENDABOT_OWNER_TOKEN": "fixture-owner"}),
        patch.object(gov, "validate_commits"),
        patch.object(gov, "changed_files", return_value=[{"filename": "pyproject.toml"}]),
        patch.object(gov, "validate_change_semantics"),
    ):
        return gov._request_native_pip_update(
            api, pr or copy.deepcopy(api.pr), CONFIG, live_sha=MAIN, observed_at=now
        )


def update_writes(api: FixtureApi) -> list[tuple]:
    return [call for call in api.calls if call[:2] == ("POST", "/dependabot/updates")]


def test_native_pip_submits_once_and_monitors_canonical_job() -> None:
    api = FixtureApi()
    assert invoke(api)
    assert len(update_writes(api)) == 1
    assert update_writes(api)[0][2] == {
        "package_ecosystem": "pip",
        "directory": "/",
        "target_branch": "main",
    }
    assert len(api.comments) == 1
    assert json.loads(api.comments[0]["body"].splitlines()[1])["jobId"] == 901
    assert invoke(api, now=NOW + timedelta(minutes=1))
    assert len(update_writes(api)) == 1
    assert any(call[:2] == ("GET", "/dependabot/updates/901") for call in api.calls)
    api.job.update(status="completed", pull_requests=[17])
    api.pr["head"]["sha"] = "d" * 40
    original = copy.deepcopy(api.pr)
    original["head"]["sha"] = HEAD
    with pytest.raises(gov.GovernanceError, match="changed before publication"):
        invoke(api, pr=original)
    assert len(update_writes(api)) == 1


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("job_id", True),
        ("update_config_id", 0),
        ("package_ecosystem", "github-actions"),
        ("directories", ["/other"]),
        ("target_branch", "feature"),
        ("status", "unknown"),
        ("multi_ecosystem_group", "mixed"),
        ("pull_requests", [True]),
    ],
)
def test_native_pip_refuses_misbound_job(field: str, value: object) -> None:
    api = FixtureApi()
    api.job[field] = value
    with pytest.raises(gov.GovernanceError, match="job identity or selector"):
        invoke(api)
    assert len(update_writes(api)) == 1


@pytest.mark.parametrize(
    ("status", "errors"),
    [("failed", []), ("cancelled", []), ("completed", [{"type": "resolution_failure"}])],
)
def test_native_pip_surfaces_terminal_failure_without_replay(status: str, errors: list) -> None:
    api = FixtureApi()
    api.job.update(status=status, errors=errors)
    with pytest.raises(gov.GovernanceError, match="job failed"):
        invoke(api)
    with pytest.raises(gov.GovernanceError, match="job failed"):
        invoke(api, now=NOW + timedelta(minutes=1))
    assert len(update_writes(api)) == 1


def test_native_pip_completed_unchanged_source_is_not_success() -> None:
    api = FixtureApi()
    api.job["status"] = "completed"
    with pytest.raises(gov.GovernanceError, match="without refreshing"):
        invoke(api)
    assert len(update_writes(api)) == 1


def test_native_pip_job_has_bounded_observation_lease() -> None:
    api = FixtureApi()
    invoke(api)
    with pytest.raises(gov.GovernanceError, match="observation lease"):
        invoke(api, now=NOW + timedelta(minutes=CONFIG["nativeRefreshEscalationMinutes"]))
    assert len(update_writes(api)) == 1


def test_native_pip_recovers_only_recent_ambiguous_intent() -> None:
    api = FixtureApi()
    api.fail_post = True
    with pytest.raises(gov.GovernanceError, match="ambiguous"):
        invoke(api)
    api.fail_post = False
    invoke(api, now=NOW + timedelta(seconds=10))
    assert len(api.comments) == 1
    assert len(update_writes(api)) == 2
    late = FixtureApi()
    late.fail_post = True
    with pytest.raises(gov.GovernanceError):
        invoke(late)
    late.fail_post = False
    with pytest.raises(gov.GovernanceError, match="outside coalescing"):
        invoke(late, now=NOW + timedelta(seconds=30))
    assert len(update_writes(late)) == 1


@pytest.mark.parametrize("change", ["owner", "head", "main", "label", "closed"])
def test_native_pip_refuses_identity_and_live_races(change: str) -> None:
    api = FixtureApi()
    original = copy.deepcopy(api.pr)
    if change == "owner":
        api.owner["id"] = 1
    elif change == "head":
        api.pr["head"]["sha"] = "d" * 40
    elif change == "main":
        api.main = "e" * 40
    elif change == "closed":
        api.pr["state"] = "closed"
    else:
        api.pr["labels"] = [{"name": "manual-review"}]
    with pytest.raises(gov.GovernanceError):
        invoke(api, pr=original)
    assert not update_writes(api)
    assert not api.comments


def test_native_pip_refuses_duplicates_and_forged_receipt_subject() -> None:
    api = FixtureApi()
    invoke(api)
    api.comments.append(dict(api.comments[0], id=2))
    with pytest.raises(gov.GovernanceError, match="duplicate"):
        invoke(api)
    api.comments.pop()
    parts = api.comments[0]["body"].splitlines()
    record = json.loads(parts[1])
    record["request"]["directory"] = "/other"
    parts[1] = json.dumps(record)
    api.comments[0]["body"] = "\n".join(parts)
    with pytest.raises(gov.GovernanceError, match="subject is invalid"):
        invoke(api)
    assert len(update_writes(api)) == 1


@pytest.mark.parametrize(
    "paths",
    [
        [],
        ["../pyproject.toml"],
        ["/pyproject.toml"],
        ["a//pyproject.toml"],
        ["a/pyproject.toml", "b/pyproject.toml"],
    ],
)
def test_native_pip_selector_rejects_ambiguous_manifest_authority(paths: list) -> None:
    with pytest.raises(gov.GovernanceError):
        gov._native_pip_update_selector({**CONFIG, "pipManifestPaths": paths})


def test_native_pip_selector_derives_nested_directory() -> None:
    selected = gov._native_pip_update_selector(
        {
            **CONFIG,
            "pipManifestPaths": ["services/evals/pyproject.toml"],
        }
    )
    assert selected["directory"] == "/services/evals"


def test_native_pip_api_version_is_scoped_to_update_endpoint() -> None:
    class Response(io.BytesIO):
        def __enter__(self) -> Response:
            return self

        def __exit__(self, *args: object) -> None:
            self.close()

    client = gov.GitHubApi("fixture-token", CONFIG["repository"])
    response = Response(b'{"job_id":901}')
    with patch.object(gov.urllib.request, "urlopen", return_value=response) as send:
        client.request(
            "POST",
            "/dependabot/updates",
            {"package_ecosystem": "pip"},
            api_version="2026-03-10",
        )
        request = send.call_args.args[0]
        assert request.full_url.endswith("/dependabot/updates")
        assert request.get_header("X-github-api-version") == "2026-03-10"
    with pytest.raises(gov.GovernanceError, match="outside Dependabot"):
        client.request("POST", "/pulls/17/merge", {}, api_version="2026-03-10")


def test_native_pip_integration_retains_source_semantic_admission() -> None:
    source = (ROOT / ".github/scripts/dependency_governance.py").read_text()
    section = source.split("def _request_stale_dependabot_refresh(", 1)[1].split(
        "\ndef _owner_review_decision(", 1
    )[0]
    call = section.index("return _request_native_pip_update(")
    assert section.index("validate_commits(api, number, config)") < call
    assert section.index("validate_change_semantics(") < call


@pytest.mark.parametrize("directory", ["/", "/.", "/./"])
def test_native_job_accepts_equivalent_root_only(directory: str) -> None:
    api = FixtureApi()
    api.job["directories"] = [directory]
    assert invoke(api)
    assert len(update_writes(api)) == 1
    assert json.loads(api.comments[0]["body"].splitlines()[1])["jobId"] == 901


@pytest.mark.parametrize("directory", ["/other", "/../", "//", "/a/../", "relative", None])
def test_refused_selector_retains_observation_without_replaying_update(directory: object) -> None:
    api = FixtureApi()
    api.job["directories"] = [directory]
    with pytest.raises(gov.GovernanceError, match="job identity or selector"):
        invoke(api)
    record = json.loads(api.comments[0]["body"].splitlines()[1])
    assert record["state"] == "submitted"
    assert record["jobId"] == 901
    with pytest.raises(gov.GovernanceError, match="job identity or selector"):
        invoke(api, now=NOW + timedelta(minutes=2))
    assert len(update_writes(api)) == 1


def test_native_diagnostics_exclude_secret_and_unbounded_fields() -> None:
    result = gov._native_job_diagnostic(
        {
            "job_id": 901,
            "update_config_id": 42,
            "status": "queued",
            "package_ecosystem": "pip",
            "target_branch": "main",
            "directories": ["/"] * 1000,
            "errors": [{"secret": "must-not-appear"}],
            "pull_requests": [],
            "token": "must-not-appear",
            "unknown": "x" * 100000,
        }
    )
    assert "must-not-appear" not in result
    assert "token" not in result and "unknown" not in result
    assert len(result) < 1500
    assert len(json.loads(result)["directories"]) == 8
