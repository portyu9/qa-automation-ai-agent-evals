# ADR 0101: Durable native-job observation and late CodeQL proof recovery

**Status:** Accepted
**Date:** 2026-12-18

## Context

Native jobs1802151006/1802151093 regenerated the stale signed source, but strict response validation failed before retaining its job ID. Service logs use both `/` and `/.` for root. A separate Package integrity wait expired15 seconds before real native CodeQL publication, requiring an isolated rerun.

## Decision

Normalize harmless dot separators in native response directory identity; reject traversal, alternate roots, missing/non-string values and foreign directories. Preserve every other selector and job check. Retain a positive returned job ID before remaining validation, authorizing only GET observation rather than another update. Emit bounded structural diagnostics without credentials or raw API error data.

Permit one automatic Package integrity rerun only for the latest exact-head CI attempt, configured owner/native-bot actors, exactly one failed native-CodeQL wait step, and the exact timestamp-bounded no-proof-yet timeout. Require actual current native check and analysis using the existing verifier; rebind signed source/lock semantics, main and run identity before mutation. Respect the existing two-attempt cap. No functional, type, vulnerability, policy or mixed failure is retryable.

## Consequences

No new workflow permissions or credentials. Readonly native evidence validation uses the already verified owner credential only in trusted-main governance; the existing Actions token requests the one job rerun. No extended wait, synthetic status, approval, automatic candidate qualification or failed security result suppression.

Lineage: latest accepted main851cdd839e0c94b4e056d97989f1407488f6f136 includes #473/#474 plus the autonomously merged #472 source56891753004dc2ba49ac14197532671d06da7f4c and child88160f4c4fefd99817bd774802bce19d05d6bc81. Controller blob2597c1868bd3458cc6d69d6a7cc88fc4f817e60a is incrementally extended; newly accepted SDK/Ruff/locks are untouched. Only main remains, no competing lane. Existing308-PR salvage classifications recorded on #472 remain valid.

## Assurance impact

Tests cover root aliases, durable refused-job observation with no write replay, diagnostic redaction, latest run/actor/attempt constraints, exact log attribution, no retry of tests or mixed failures, independent native evidence, source/run races and ordinary provenance refusal. Existing gates remain authoritative.

## Non-claims

A job ID is not successful source regeneration. A late-proof retry is not permission to rerun arbitrary tests or ignore real security findings. Exact-head and exact-main success remain required; neither submission nor rerun alone establishes recovery.
