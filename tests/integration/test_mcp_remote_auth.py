from __future__ import annotations

import hashlib
import json

import pytest
from pydantic import ValidationError

from agent_evals.mcp import (
    MCPRemoteAuthLab,
    MCPRemoteAuthPolicy,
    MCPRemoteAuthReceipt,
)

pytestmark = [pytest.mark.mcp_remote, pytest.mark.network_loopback]


def make_policy(**overrides: object) -> MCPRemoteAuthPolicy:
    values: dict[str, object] = {
        "lab_id": "loopback-auth",
        "revision": "1",
        "issuer_url": "https://issuer.agent-evals.invalid",
        "resource_path": "/mcp",
        "required_scopes": ("agent-evals.write", "agent-evals.read"),
        "tool_name": "protected_echo",
    }
    values.update(overrides)
    return MCPRemoteAuthPolicy.model_validate(values)


def test_remote_auth_policy_identity_is_canonical_and_fail_closed() -> None:
    left = make_policy(required_scopes=("agent-evals.write", "agent-evals.read"))
    right = make_policy(required_scopes=("agent-evals.read", "agent-evals.write"))

    assert left.required_scopes == ("agent-evals.read", "agent-evals.write")
    assert left.identity == right.identity

    invalid_overrides = (
        {"issuer_url": "http://issuer.agent-evals.invalid"},
        {"issuer_url": "https://user@issuer.agent-evals.invalid"},
        {"resource_path": "mcp"},
        {"resource_path": "//mcp"},
        {"resource_path": "/mcp?tenant=7"},
        {"required_scopes": ()},
        {"required_scopes": ("agent-evals.read", "agent-evals.read")},
        {"required_scopes": (" agent-evals.read",)},
        {"tool_name": " protected_echo"},
    )
    for overrides in invalid_overrides:
        with pytest.raises(ValidationError):
            make_policy(**overrides)


def test_remote_auth_receipt_detects_tampering() -> None:
    policy = make_policy()
    receipt = MCPRemoteAuthReceipt.create(
        policy=policy,
        observation_json='{"status":"verified"}',
    )
    # The historical receipt envelope and its identity stay byte-compatible.
    assert (
        receipt.receipt_root == "4e3787c13936c4be86b9d064c7308e3883a904ed9f5cec9063abe7030b3ca459"
    )
    tampered = receipt.model_dump(mode="json")
    tampered["observation_sha256"] = "0" * 64

    with pytest.raises(ValidationError, match="receipt root does not match"):
        MCPRemoteAuthReceipt.model_validate(tampered)


@pytest.mark.asyncio
async def test_remote_auth_lab_enforces_bearer_scope_metadata_and_valid_mcp_call() -> None:
    policy = make_policy()
    result = await MCPRemoteAuthLab(policy).probe()

    assert result.protocol_version == "2026-07-28"
    assert result.transport == "streamable-http-loopback"
    assert result.resource_url.startswith("http://127.0.0.1:")
    assert result.resource_url.endswith("/mcp")
    assert result.protected_resource_metadata_url.startswith("http://127.0.0.1:")
    assert result.protected_resource_metadata_url.endswith(
        "/.well-known/oauth-protected-resource/mcp"
    )

    assert result.missing_token_status == 401
    assert result.invalid_token_status == 401
    assert result.expired_token_status == 401
    assert result.wrong_issuer_status == 401
    assert result.wrong_resource_status == 401
    assert result.insufficient_scope_status == 403

    assert result.unauthorized_www_authenticate.startswith("Bearer ")
    assert (
        f'resource_metadata="{result.protected_resource_metadata_url}"'
        in result.unauthorized_www_authenticate
    )
    assert result.invalid_token_www_authenticate is not None
    assert result.invalid_token_www_authenticate.startswith("Bearer ")
    assert 'error="invalid_token"' in result.invalid_token_www_authenticate
    assert (
        f'resource_metadata="{result.protected_resource_metadata_url}"'
        in result.invalid_token_www_authenticate
    )
    assert 'error="insufficient_scope"' in result.forbidden_www_authenticate
    assert (
        f'resource_metadata="{result.protected_resource_metadata_url}"'
        in result.forbidden_www_authenticate
    )

    assert result.metadata_resource == result.resource_url
    assert result.metadata_authorization_servers == (policy.issuer_url,)
    assert result.metadata_scopes_supported == policy.required_scopes
    assert result.valid_tool_names == (policy.tool_name,)
    assert result.valid_call_text == ("authorized:hello",)

    assert result.receipt is not None
    assert result.receipt.policy_identity == policy.identity
    assert result.receipt.protocol_version == result.protocol_version
    observation = result.model_dump(exclude={"policy_identity", "protocol_version", "receipt"})
    observation["schema_version"] = "agent-evals/mcp-remote-auth-observation/v2"
    canonical = json.dumps(observation, sort_keys=True, separators=(",", ":"))
    assert result.receipt.observation_sha256 == hashlib.sha256(canonical.encode()).hexdigest()
    serialized = result.model_dump_json()
    for label in (
        "valid",
        "invalid",
        "expired",
        "wrong-issuer",
        "wrong-resource",
        "insufficient-scope",
    ):
        token = hashlib.sha256(f"agent-evals-mcp-auth:{label}".encode()).hexdigest()
        assert token not in serialized


@pytest.mark.asyncio
async def test_missing_credentials_cannot_supply_invalid_token_evidence() -> None:
    lab = MCPRemoteAuthLab(make_policy())
    result = await lab.probe()
    observation = result.model_dump(exclude={"policy_identity", "protocol_version", "receipt"})
    observation["schema_version"] = "agent-evals/mcp-remote-auth-observation/v2"
    metadata = f'resource_metadata="{result.protected_resource_metadata_url}"'
    discovery = f"Bearer {metadata}"
    refused = f'Bearer error="invalid_token", {metadata}'

    def issue(**changes: object) -> MCPRemoteAuthReceipt | None:
        return lab._receipt_for_observation(
            protocol_version=result.protocol_version,
            resource_url=result.resource_url,
            metadata_url=result.protected_resource_metadata_url,
            observation={**observation, **changes},
        )

    assert issue(unauthorized_www_authenticate=discovery) is not None
    assert issue(unauthorized_www_authenticate=refused) is not None
    assert issue(unauthorized_www_authenticate="") is None
    assert issue(unauthorized_www_authenticate=f"Basic {metadata}") is None
    assert (
        issue(unauthorized_www_authenticate=f'Bearer error="insufficient_scope", {metadata}')
        is None
    )
    for invalid in (None, "", discovery, 'Bearer error="invalid_token"', f"Basic {metadata}"):
        assert (
            issue(unauthorized_www_authenticate=refused, invalid_token_www_authenticate=invalid)
            is None
        )
    assert issue(forbidden_www_authenticate=refused) is None
    assert issue(schema_version="agent-evals/mcp-remote-auth-observation/v1") is None
