# ADR 0104: Bind scheduled checks and MCP challenges to their source

**Status:** Accepted
**Date:** 2027-01-01
**Supersedes:** None

## Context

In scheduled run 52962093194, the package gate rejected a truncated list of runs
for an unchanged main commit. Recurring jobs pushed the successful post-merge
CodeQL and security evidence past the first 100 results.

In PR #481, MCP 2.4.0 returned a Bearer discovery challenge without an error for
an anonymous request. The lab had looked for proof of an invalid token in that
response even though a separate request actually sent an invalid token.

## Decision

Query each eligible event for the exact commit and read its complete result set
before evaluating the existing workflow, branch, attempt and job requirements.
Scheduled CI still requires post-merge evidence from push or workflow dispatch.
Reject short pages, changing counts, duplicate IDs, inconsistent event or commit
identities and inventories beyond GitHub's 1,000-result filtered search limit.

Record both 401 challenges in the canonical MCP observation. Require the same
protected-resource metadata on each Bearer challenge. Only the invalid-token
request can establish the invalid_token error. Discovery accepts the historical
error or its omission, consistent with RFC 6750 section 3.1. Require the scope
error on the 403 response and explicitly enable SDK audience validation alongside
the lab's exact issuer and resource checks.

## Consequences

An unchanged main can accumulate unrelated scheduled jobs without exhausting the
gate's first page. Each eligible event costs at least one API request. A failed
peer still blocks qualification even when another eligible event succeeded.

New observations use the agent-evals/mcp-remote-auth-observation/v2 domain.
The v1 receipt envelope still hashes the supplied observation bytes. Its
historical root calculation and policy identity remain unchanged. The existing
diagnostic field retains its missing-credentials meaning. Older diagnostic
results can omit the additional invalid-token challenge but cannot supply that
evidence for a new receipt.

## Assurance impact

Regression tests exercise page boundaries, an unsuccessful peer on a later
page, incomplete inventories and both discovery formats. Loopback tests
recompute the observation digest and reject misattributed or missing challenge
evidence. A fixed historical receipt root checks compatibility.

## Non-claims

The API pages do not provide an atomic snapshot. The loopback probes exercise
the deterministic resource server and confer no production identity or release
authority.
