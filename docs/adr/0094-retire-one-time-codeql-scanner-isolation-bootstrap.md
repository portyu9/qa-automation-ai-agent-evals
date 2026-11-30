# ADR 0094: Retire the one-time CodeQL scanner isolation bootstrap

**Status:** Accepted
**Date:** 2026-11-30
**Supersedes:** Only the temporary, exact-blob scanner isolation migration authorization defined in ADR 0093; all accepted CodeQL scanning and SARIF evidence policies remain mandatory.

## Context

Accepted main `a5ffb68fc365077952249360c5ddfba728549117` merged both the reviewed bootstrap and the permanent isolated scanner policy. The new `codeql.yml` blob `492dd00786d1ffe5612c1792cb4c37946a666396` runs untrusted candidate scanner-inventory Python only in a separate, read-only `scanner-policy` job and makes the downstream `CodeQL` producer depend on that successful veto. The producer runs in a fresh runner and uses only the unchanged, immutable reviewed `validate_codeql_sarif.py` and `validate_codeql_sarif_selfcheck.py` scripts for zero-alert validation. Static workflow graph tests actively reject co-locating candidate scanner code with the CodeQL producer. The main-owned trusted SARIF publisher has already authenticated and published PR #459's genuinely successful CodeQL evidence under the one-time grant. Keeping that historical PR number, actor, branch, and old/new Git blob pair in trusted source is unnecessary long-term authority and causes future legitimate scanner inventory upgrades to deadlock.

## Decision

Remove the one-time `SCANNER_ISOLATION_MIGRATION` grant and its helper entirely, and replace the temporary tests with permanent proof that `validate_security_stack.py` is absent from the CodeQL **producer** executable inventory. The file remains mandatory in isolated scanner-policy and repository security jobs and those jobs must retain an independent fail-closed veto. Only the exact unchanged CodeQL workflow and its two zero-alert validators are trusted as executable producer sources. Authenticated signed Dependabot action-only pin changes to the workflow remain separately qualified by the existing accepted-main vendor-signature and immutable action-release guards. Every other changed producer file remains blocked.

Add adversarial checks that modifying the zero-alert verifier, its self-check, or the CodeQL workflow still fails publisher qualification, while changing the scanner-inventory code alone does not alter trusted CodeQL producer authority. Continue independently checking successful source CodeQL job, exact live PR/head/base/merge tree, SHA-pinned workflow, original immutable SARIF archive identity, zero findings and authentic GitHub-native CodeQL result. No candidate code may be granted SARIF publication authority.

## Consequences

The temporary, historical, hardcoded migration IDs and Git blobs disappear from the long-term trusted publisher. Safe future scanner-inventory changes can be qualified without special one-off exemptions as long as candidate scanner-policy and all independent checks pass. A candidate modifying the actual CodeQL workflow or its SARIF validators remains blocked unless separately authorized by existing trustworthy signed action-only provenance. The accepted graph policy protects the separate runner boundary.

## Assurance impact

The preflight accepted main is `a5ffb68fc365077952249360c5ddfba728549117` and publisher blob `90daece824ba3c7b99b9fe483863a780dd1d7ecd`. Both owner PR #461 (the bootstrap) and PR #459 (isolation) were merged with independent CI/Security/CodeQL/native SARIF evidence, and their feature branches are absent. The one remaining open signed Dependabot PR #458 head `0f1553bd971d448d0f5f98b3d45a3ef4274db7ac` has one unmerged signed action-update commit, classified **must preserve**, against an outdated accepted base; do not mutate, delete, or treat it as approved by this cleanup. No other branch contains unmerged capability. The current change touches only the accepted-main trusted CodeQL publisher and this append-only ADR.

## Non-claims

- Scanner inventory updates do not become self-authorizing: they are still subject to separate fail-closed scanner-policy, security and CI gates.
- A publisher source change is not intrinsically safe; exact-head CI, independent real CodeQL security and native SARIF checks must still qualify this PR.
- This change does not unlock GitHub administrator-only security features, forgive older failed runs, or bypass branch protection.
- The repository may still contain open dependency remediation PRs requiring separately authenticated signed updates.
