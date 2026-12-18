# ADR 0099: Preserve variable-length SDK handoff history under strict typing

**Status:** Accepted
**Date:** 2026-12-18

## Context

The regenerated dependency graph in bot PR #472 selects Mypy 2.5.0. Both Python 3.11 and 3.14 quality jobs reject the handoff injector: the string-history branch implicitly inferred a fixed two-item tuple, while the existing tuple-history branch appends one item to an arbitrary-length history. The SDK adapter tests, security and independent CodeQL passed; the controller correctly refused failed aggregate CI.

## Decision

Declare the local injected history as `tuple[object, ...]` before the existing shape branches. History items are opaque SDK-owned objects that this injector preserves, not a fixed pair of string-only dictionaries. Keep both existing branches and their runtime behavior unchanged. Do not introduce a cast, an Any escape, a type-ignore, a checker-version rollback or a reduced typing gate.

Add SDK-free core contract tests for string, empty-tuple, single-item and multi-item histories, including opaque objects and tool-output records. Verify item identity and order, cloning rather than source mutation, unchanged handoff items, exactly one appended fixture, one-shot delivery, independent per-trial state and digest-bound evidence without raw payload disclosure. Unsupported history shapes, unavailable clone methods, clone failures and malformed attack payloads must not manufacture delivery receipts.

## Consequences

The existing source semantics now have an explicit variable-length annotation compatible with the stricter checker. Core quality jobs exercise these branch contracts without installing the optional SDK; the separate native SDK, compatibility and composed-handoff suites remain authoritative for integration. The bot source and trusted lock-child commits stay untouched until native refresh and lock publication produce a newly qualified proposal.

Lineage: accepted main `16f6d33508ae554641c1b4b4c19304396aa1a5ca`; adapter blob `5ede99cf6d84bd9f9cf74ac2671e948a7cb94352`. Open #472 preserves signed source `67c4e225e23df6545af5bead32c78797ce4436e1` and trusted generated child `27dc01a2144f8abce967ee361624b76e5ee4d81d`. The live refs and all 308 closed PRs were audited before branching; exact-identity salvage classifications are recorded on #472. Older SDK proposal #471 is superseded by the preserved open proposal; historical complexity, telemetry and mutation drafts are already accepted or superseded by the stronger current contracts, not abandoned here.

## Assurance impact

No authority, destination, cloning, delivery, receipt, state-reader, coverage, mutation, security, hash-lock or merge-policy boundary changes. The repair documents a typing invariant and adds adversarial coverage for existing behavior. Every required exact-head check, independent CodeQL publication, owner approval and exact-main verification must still succeed.

## Non-claims

These tests do not establish compatibility with every future SDK or checker release, validate arbitrary SDK history payloads, or prove live provider behavior. A green repair PR does not by itself prove autonomous recovery of the bot PR. No failure is retried, suppressed or reclassified as success by this change.
