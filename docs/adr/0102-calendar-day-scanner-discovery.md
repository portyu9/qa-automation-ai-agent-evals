# ADR 0102: Calendar-day scanner discovery without bypassing protected producers

- Status: Accepted
- Date: 2026-12-21

## Context

The root GitHub Actions update lane currently checks weekly and applies a seven-day cooldown to every action, including security scanners. That delays discovery and qualification of reviewed scanner fixes. The trusted CodeQL publisher deliberately permits producer-workflow pin changes only from a canonical signed native dependency proposal; human-authored producer changes are blocked. That boundary remains necessary.

## Decision

Use an explicit calendar-day cron schedule at 09:00 America/New_York for the existing root Actions lane. Retain its seven-day ordinary cooldown and exempt only the exact `github/codeql-action/*` family. Keep the existing update group, rebase policy, proposal limit and commit metadata. Preserve the pip lane byte-for-byte.

Stage scanner acceptance rather than bypass it: first merge this discovery policy, then observe the genuine signed native action proposal through immutable upstream pin proof, trusted CodeQL publication, exact-head qualification, owner approval and automatic merge. Only accepted scanner source may become the basis for later currency and queue enforcement. No protected producer, SARIF verifier, owner identity, controller, workflow permission or runtime lock changes in this stage.

## Consequences

Eligible scanner releases may be proposed sooner, including weekends, while ordinary updates retain stabilization. Discovery may still find no eligible release or a proposal may fail qualification; neither outcome grants permission to forge provenance, waive required checks or merge stale evidence. Native update configuration ingestion and resulting actual-main validation must be observed independently.

## Assurance impact

The existing trusted publisher and immutable signed-source contracts are unchanged. The policy affects update scheduling and a narrowly scoped cooldown exception, not the strength of security checks or merge authorization. This record satisfies the append-only semantic ADR requirement for the Dependabot policy change. Existing governance, CodeQL, security, package-integrity, multi-interpreter, mutation and owner-review gates remain required.

## Non-claims

This policy alone does not prove that a patched scanner has executed, that controller pending work is retained, that every native update will qualify, or that native Dependency Review service access has been restored. The separate administrative exception remains open until the actual comparison succeeds.
