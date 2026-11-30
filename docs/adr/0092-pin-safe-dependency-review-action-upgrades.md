# ADR 0092: Permit immutable dependency-review action upgrades without weakening the scanner

**Status:** Accepted
**Date:** 2026-11-30
**Supersedes:** The release-specific dependency-review action SHA equality check in the security-stack validator; all other scanner contracts remain mandatory.

## Context

On accepted main `d02085d009d8c70ad4be4c8971372a06607b6c13`, the first-party security-stack validator required the exact SHA of `actions/dependency-review-action` v5.0.0. Dependabot PR #458 proposed v5.0.1 using the new immutable commit `bbc44d14a204704ccc493733616cd1e93a0321ec`. The fixed historical SHA rejected the legitimate action update before any PR scanner execution. The resulting Repository policy, Security scanners, CodeQL, and governance failures cascaded from this one stale literal. The trusted Dependabot provenance and one-for-one workflow-diff verification exist separately; an obsolete SHA comparison is not a valid release-attestation boundary.

## Decision

Keep the exact trusted `actions/dependency-review-action` publisher, 40-character lowercase immutable commit pin, release annotation, PR-only event scope, explicit dependency-graph availability precondition, moderate-or-higher severity gate, vulnerability check, and `warn-only: "false"` behavior. Reject zero or multiple scanner invocations and weakened scanner settings.

The source validator must recognize safe action-pinned release updates without embedding a particular action SHA. Execute adversarial scanner-contract tests against publisher substitution, mutable/truncated pins, duplicates, absent invocation, removed release binding, warn-only bypass, disabled vulnerability checks, weakened severity threshold, and precondition bypass. Retain all existing Dependabot change-provenance, exact-head, dependency-graph, CI, SARIF, and post-merge policies independently.

## Consequences

A native Dependabot action update can pass static scanner-inventory validation without a code change on every action release. Future major versions still require separate compatibility evidence and full runtime checks. This decision is not a blanket approval of a new release; the updated action must actually run under the declared prerequisites and the exact-head CI, CodeQL, and security gates must succeed.

## Assurance impact

The trust boundary remains the immutable pinned action, the verified publisher, fail-closed scanner options, and independently enforced Dependabot provenance. Scanner integrity tests are run by the existing repository policy and security workflows. The release/commit provenance and workflow-diff gates continue to determine whether automation can promote a bot PR. Historical failures remain visible and are not relabeled as passes.

### CodeQL producer isolation and protected migration

The read-only CodeQL workflow previously executed `validate_security_stack.py` from the candidate branch in the same mutable workspace as CodeQL itself. Even though the scanner inventory is not the SARIF gate, arbitrary candidate Python execution before CodeQL analysis could interfere with the producer. Therefore, the accepted-main trusted publisher correctly blocked any change to that script; the block was a genuine security boundary, not a harmless false positive.

The workflow now executes the candidate scanner-inventory check in a separate read-only `scanner-policy` job. The `CodeQL` job depends on successful completion of that policy job, checks out the exact subject into a fresh isolated runner, executes only the unchanged `validate_codeql_sarif.py` and its mandatory self-check, performs native CodeQL analysis, enforces zero alerts, and retains the authentic evidence artifact. A malicious policy script cannot mutate the subsequent CodeQL producer's filesystem or credentials. The trusted publisher retains unaltered workflow, zero-alert gate, signature/subject, and original SARIF validation requirements.

The transition requires a one-time, exact-blob, owner-bound migration grant in trusted-main publisher verification. Only the exact reviewed workflow and scanner script blobs and the exact PR change inventory are eligible. After the merged workflow establishes process separation, a separate qualified change may remove the scanner-inventory script from the publisher's producer-executable input list. No permanent general exception may be introduced before the isolation is verified.

**Non-claims:** Scanner-inventory policy can never, by itself, prove that all future security configurations are safe. The new isolation does not authorize unchecked workflow changes, lower CodeQL severity, create a synthetic native check, or give PR code a privileged upload token.

## Non-claims

- A syntactically valid 40-character SHA is not independently authenticated provenance.
- This ADR does not prove Dependabot PR #458 is mergeable, conflict-free, vulnerability-free, or already qualified.
- This change does not enable unavailable GitHub dependency-graph capabilities, relax CodeQL zero-alert behavior, or authorize bypass of blocked administrator prerequisites.
- CI success is not proof of complete repository security or autonomous branch cleanup.
