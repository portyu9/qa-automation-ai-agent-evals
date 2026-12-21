# ADR 0103: Retain queued control work without weakening scanner or lint authority

**Status:** Accepted
- Date: 2026-12-21

## Context

ADR 0102 introduced calendar-day scanner discovery without changing a protected CodeQL producer. The genuine signed native update then passed trusted publication, exact-head qualification, owner approval, automatic merge and successful actual-main CI, CodeQL and security validation. The accepted scanner is immutable CodeQL Action v4.39.7 with default CLI 2.27.7. Noncanceling concurrency alone does not retain all pending controller wakes.

## Decision

Keep the accepted CodeQL producer and both SARIF executable files byte-for-byte unchanged. Keep the trusted publisher verifier, credentials, exact-main and source-signature authority unchanged. Add a protected scanner guard to required repository policy, security preparation and read-only governance tests.

Add `queue: max` only to dependency governance, trusted CodeQL publication and verified dependency-lock publication. Preserve each existing group and `cancel-in-progress: false`. Preserve separate read-only PR groups and branch-specific atomic lock publication. Queue retention is scheduling, not authorization; every worker must still authenticate its current subject before acting.

Require an independently protected semantic queue validator in the unconditional repository-policy job, before the dependent Actions-security job. Reject duplicate, hidden, recursive or unauthorized queue policy; missing or changed groups; cancellation; missing retention; absent control-path protection; and skipped test or lint execution. Positive/adversarial tests exercise those refusals.

Pinned actionlint 1.7.12 lacks the native `queue` key in its concurrency grammar. Retain its checksum-verified binary and complete original workflow input. Exclude only its exact anchored unknown-queue schema diagnostic; the independent mandatory queue validator checks every occurrence, and the unchanged pinned zizmor version understands this key. All other lint errors remain blocking. General ignores, filtered source, skipped lint, allowed failures and hidden shell failure suppression remain prohibited.

## Consequences

Native queues retain up to 100 pending runs without canceling active control work. This is bounded, not exactly-once or unlimited delivery. Existing scheduled recovery and exact-live-subject checks remain necessary. New source files and control boundaries are owner-reviewed, protected, watched and exercised in required CI. Runtime dependency locks, package provenance, multi-interpreter compatibility, mutation assurance and external-service boundaries are unchanged.

## Assurance impact

This adds queue retention and independent scanner/lint semantics without removing any existing qualifying test or granting a new privileged event, token scope or merge authority. Full candidate and actual-main CI, CodeQL and security qualification are still required. The signed native scanner transition is already accepted; this decision does not authorize owner-authored changes to its protected producer path.

## Non-claims

A quiet queue is not proof of successful processing. Independent green scanners are not native Dependency Review coverage, and native service access remains a separately tracked administrative exception. No unlimited reliability, global absence of vulnerabilities or unobserved real dependency transition is claimed.
