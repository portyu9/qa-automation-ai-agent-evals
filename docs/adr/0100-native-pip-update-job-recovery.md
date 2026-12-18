# ADR 0100: Monitor native Dependabot jobs for stale pip recovery

**Status:** Accepted
**Date:** 2026-12-18

## Context

After accepted ADR0099 repaired the handoff typing error, the published bot source remained stale. A combined rebase comment produced no new source or native job. Comment publication is not evidence that Dependabot is doing work.

## Decision

For an otherwise proven stale pip proposal, use GitHub's native version-update API with the existing verified owner token. Derive directory from accepted pipManifestPaths and target from baseBranch. No PR, package version or alert identifier is embedded in implementation. Other ecosystems retain their policy.

Persist an owner-authenticated per-source intent before submission and store its returned canonical job ID. Monitor that exact job and validate ecosystem, directory, branch, status and identity. Reject malformed/misbound evidence, duplicate/forged receipts, live source/main races, terminal job errors, completed jobs without a changed source, and expired observation leases. Recover an interrupted ambiguous intent only within30 seconds using documented one-minute coalescing; never replay later uncertain writes.

## Consequences

The job is only transport, not merge authority. Preserve source signature, trusted lock-child, immutable dependency semantics, independent CodeQL, CI, owner veto and merge rules. Only Dependabot changes its branch and only the trusted publisher generates locks. No new credentials/settings/permissions. The newer API version is scoped to the exact Dependabot-update endpoint family.

Lineage: base93ac5a3defc23d796c49f28c58f5c3f80da709c5 includes #473; controller blob7e81db269fb461c26f0a3c7900328ccd5cd483f9. Preserve #472 source67c4e225e23df6545af5bead32c78797ce4436e1 and child27dc01a2144f8abce967ee361624b76e5ee4d81d. All live refs/open PRs reconciled; prior308 closed-PR classifications on #472 remain valid. No duplicated repair or stranded capability.

## Assurance impact

Tests cover actual REST method/version scoping, dynamic selectors, ownership, source/main races, receipt/monitor lifecycle, bounded coalescing, job identity, terminal failure, no-progress failure and bounded observation. Existing self-tests, gates, token boundaries and source/lock validation stay intact.

## Non-claims

API acceptance does not establish source regeneration or merge. Completion without a changed source is failure, not authority to edit or merge it. No guarantee of arbitrary future package compatibility or universal remediation of every source defect.

Protocol reference: https://docs.github.com/en/rest/dependabot/updates
