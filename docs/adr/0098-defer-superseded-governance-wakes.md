# ADR 0098: Defer superseded privileged governance wakes without suppressing authorization faults

**Status:** Accepted
**Date:** 2026-12-07
**Supersedes:** only the stale-wake failure behavior of accepted main governance; it preserves publisher attestation and merge identity contracts.

## Context

After the exact-head repair and signed Dependabot refresh, PR #465 merged into b68e007ddb23d3add791e81fc181e81593a4f765. Earlier governance workflow run 47732968573 failed during publisher completion authentication because main advanced across its queued wake. The previous shell script treated every current-main mismatch as an authorization failure even when its subject was a superseded main commit.

## Decision

Trusted, read-only pre-checks for native push and CodeQL publisher wakes now emit an exact boolean freshness output. Canonical but superseded main subjects return a successful deferred, no-action observation with diagnostic; they never authorize checkout, owner-token, recovery, or merge execution. Only fully verified current-main wakes pass the shared step-level admission guard. Schedule and explicitly dispatched reconciliation retain their established policy and safety checks. All privileged triggers, including manually dispatched workflows, now require the protected default-branch ref at job admission; a feature-branch dispatch cannot reach the governance write token or owner secrets. Malformed refs, wrong publisher identity, invalid provenance, API errors, unsatisfied exact-subject checks, and owner authorization failures remain hard failures, not deferrals.

Semantic workflow graph validation now requires protected-main admission at job level and the exact freshness guard on every subsequent executable step. Negative fixtures detect removed or inverted gates. Publisher ID, repo, branch, success, original event, exact subject and read-only preflight all remain binding.

## Consequences

A queued governance wake overtaken by a newly accepted main cannot report a spurious operational failure or exercise privileged merge authority. A new main push or publisher completion independently wakes the controller. Downstream exact-subject and live-base safety checks continue to prevent stale PR merges.

Lineage and salvage preflight: latest accepted main b68e007ddb23d3add791e81fc181e81593a4f765, tree 5dada1d8f3a4676885f81b16a90814427b5d34a2. Only live divergent branch is merged Dependabot #465 head 17d7319d2e8f06b33b59adab02a48e33e47218ba, now incorporated into main. No open PRs. PR #467 head 48f7d9dca122697fedd9cabde36f4603ec435d20, #466 and #464 are already accepted. Inherited workflow blob 2b0dfe8a04659e9b49d5cc55da1582b0b8c605e8 and graph validator blob fdcbdb22c993c7f1b42e97a3521cec570bacdf3d remain the base of this change. No unique unmerged lane code was found.

## Assurance impact

Preserve exact-subject required CI, CodeQL, dependency security and mutation assurance; no thresholds lowered and no statuses forged. Deferral is a no-op, not a substitute for fresh qualification, and never performs privileged merge or recovery actions.

## Non-claims

A deferred stale wake is not evidence of successful remediation or zero security vulnerabilities. Authorization, publisher API failures, changed PR heads, incomplete required checks and incompatible dependencies still block progression.
