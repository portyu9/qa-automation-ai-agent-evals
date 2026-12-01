# ADR 0095: Admit official dependency-review action updates in trusted SARIF provenance

**Status:** Accepted
**Date:** 2026-12-01
**Supersedes:** Only the missing publisher action-identity entry for GitHub's dependency-review action; all other CodeQL publication and signed-bot verification contracts remain authoritative.

## Context

Accepted main `40da2fef37c02dd1933a7416ac6c49f92dac114a` successfully merged the CodeQL producer-isolation architecture and retired its temporary bootstrap exception. However, native Dependabot PR #458 upgrades `actions/dependency-review-action` from release 5.0.0 to 5.0.1 alongside other official action updates. The main-owned CodeQL PR-head publisher fails its exact-head SARIF provenance discovery with `BLOCKED: unreviewed upstream action ecosystem`. This is not evidence of a vulnerable release: the trusted source-identity allowlist omitted the official action already used in required scanner workflow and previously governed by separate static and signed Dependabot checks.

The upstream `actions/dependency-review-action` `refs/tags/v5.0.1` resolves to immutable commit `bbc44d14a204704ccc493733616cd1e93a0321ec`, whose GitHub commit verification reports `verified=true` and `reason=valid`. The specific release was independently checked against GitHub's official upstream tag and commit APIs; the publisher must repeat that exact verification for every candidate release, rather than equate a SHA-shaped string to trusted provenance.

## Decision

Add the exact canonical `actions/dependency-review-action` identity to the accepted-main SARIF producer's official upstream action registry and scoped read-only upstream GitHub API origin matcher. Do **not** allow arbitrary `actions/*`, alternate owners, mutable tags, unverified commits, or unknown versions. Retain the signed native Dependabot actor and source-commit attestation, repository/head/base freshness and merge-tree integrity checks, exact action-only workflow patch and dependency-version matching, official upstream semver tag resolution (including signed annotated tag dereference where applicable), verified release commit signature, and the unchanged zero-alert native CodeQL SARIF and privilege boundaries.

Extend full signed-bot group positive fixtures to include this identity and an official immutable tag, and add adversarial rejection of moved dependency-review tags, mutable vendor paths, wrong owners and unreviewed ecosystem identities. The registry contains action identities, not release SHA allowlists. No client-controlled workflow or fork can add an arbitrary trusted action.

## Consequences

The governance publisher can authenticate a legitimate new release of the dependency-review action without needing a new release-SHA source patch each time. Future upgrades still require signed Dependabot provenance, unchanged security semantics, fresh successful CodeQL scans, authentic original SARIF, zero alerts, and native GitHub Code Scanning result. Any missing API access, moved tag, unverified commit, malformed signed metadata, or changed source scope is blocked.

## Assurance impact

This correction is confined to `.github/scripts/verify_codeql_pr_publication.py` and this new append-only ADR. It does not modify the candidate Dependabot branch or relax the read-only PR scan. Preflight accepted main `40da2fef37c02dd1933a7416ac6c49f92dac114a` and publisher blob `937c6bf8fdcff78a3bb87c44fdcff0f7d86b1372`. The sole open bot PR #458 head `178fbeb283902f69a1f79438265768db4dc7599a` is one commit ahead of accepted main and contains four workflow action-pin-only changes: **must preserve** for native bot promotion. Historical PRs #459, #461 and #462 and their unique contributions are already accepted; only `main` and the open bot head were present in branch inventory before this change. No other divergent branch was present to salvage.

## Non-claims

- An authentic upstream action signature is not a guarantee of vulnerability-free code.
- This ADR does not assert PR #458's dependency-graph entitlement or actual change-aware review availability.
- This change does not authorize forged or unprivileged SARIF publications, synthetic native CodeQL success, weakened scan coverage, or bypass of blocked administrative prerequisites.
- PR #458 is not mergeable until its *newest* exact-head native CodeQL, CI, security and governance checks all qualify.
