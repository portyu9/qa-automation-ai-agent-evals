# ADR 0093: Bootstrap an immutable isolated CodeQL producer transition

**Status:** Accepted
**Date:** 2026-11-30
**Supersedes:** Only the assumption that the candidate's scanner-inventory executable must run in the CodeQL producer's mutable workspace; the existing trusted publisher contract remains mandatory.

## Context

A first-party scanner-inventory script, `.github/scripts/validate_security_stack.py`, was executed from checked-out pull-request content before native CodeQL analysis on the same worker. The accepted-main verifier must reject changing that file: malicious candidate code could modify the scan workspace and falsify or suppress analysis. The required fix for an obsolete dependency-review action SHA in PR #459 was therefore correctly blocked by the publisher, despite its other security checks succeeding. Stale validator hardcodes cannot remain permanent, but broadly exempting the script from verification while it still executes in the producer would create a real security gap.

## Decision

Authorize **one** immutable, reviewed migration consisting of exact old/new Git blobs for both the scanner-inventory source and the CodeQL workflow, bound to the original same-repository owner-authored PR #459, its fixed branch namespace, and an exhaustive changed-file list. The new workflow runs the scanner-inventory validator in a separate, unprivileged `scanner-policy` job. The downstream `CodeQL` job depends on that veto but runs in a fresh, isolated runner with the independent zero-alert validator and SARIF producer still protected by blob identity. A separate semantic workflow-graph validator asserts that the policy job always runs without elevated tokens, the CodeQL job depends on it, and the producer never reintroduces scanner-inventory execution.

The accepted-main publisher performs all existing original-run authentication, live head/base/tree revalidation, exact source-version checks, SARIF artifact identity checking, zero-result verification, and preupload revalidation. Candidate script text cannot authorize its own release: the authority is the *accepted main* verifier and the precise immutable reviewed file replacements. Existing native signed Dependabot action-only workflow pin qualification is preserved.

## Consequences

The temporary grant expires as soon as the accepted-main source preimage identities change. If PR #459 adds an unexpected file, changes an expected file's blob, swaps actor or branch, drops the required policy check, or attempts a new main ancestry without the identical approved preimages, publication fails closed. A second, separately tested and gated change must then retire the temporary grant and remove the isolated scanner-inventory file from `SAFE_PRODUCER_FILES`, so routine future scanner maintenance no longer causes producer-authority circularity. Until that follow-up merges, arbitrary future scanner edits remain blocked.

## Assurance impact

The migration includes fail-closed negative fixtures for wrong owner, PR number, branch, preimage, candidate blob, missing documentation, extra paths, and old historical grant replay. It retains existing fork and modified SARIF producer failures. The main-owned uploader continues to use `security-events: write` only in trusted workflows and is never allowed to checkout or execute candidate code. The owner is never impersonated for review, and no synthetic native CodeQL success is posted.

## Non-claims

- This ADR does not declare PR #459 or the Dependabot action upgrade safe to merge without successful independent exact-head checks.
- It does not permit arbitrary changes to a CodeQL workflow, SARIF verifier, or candidate-executable code in a producer workspace.
- It does not claim available administrator permissions for security scanning features that GitHub has not enabled.
- It does not make CodeQL or vulnerability detection immune to future unknown vulnerabilities.
