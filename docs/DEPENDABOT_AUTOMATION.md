# Dependabot automation authority

The default-branch `dependency-governance` workflow is the repository's sole autonomous Dependabot merge authority. The previous standalone green-check auto-merger is retired by the same change that introduces this control plane.

## Green-path merge

Autonomous merge covers canonical Dependabot Python and GitHub Actions version/security updates, including major versions, only after exact-subject qualification. Governance requires a current `main` base, repository-owned head, verified Dependabot commit provenance, an exact prospective merge subject, and green `ci-gate` plus `CodeQL` checks on the exact head.

GitHub Actions changes must be one-for-one immutable action-SHA replacements for the same action identity and an advancing semantic version. As in the accepted k6 controller, that exact action-pin-only shape is the reviewed semantic boundary even inside an otherwise protected workflow such as `codeql.yml`; any other change to a protected workflow remains manual and fail-closed. Python changes must modify only `pyproject.toml` dependency specifications: package identities and optional-dependency groups must remain unchanged, additions/removals/renames are rejected, direct URL/VCS/path/marker authority is rejected, and every non-dependency TOML semantic must remain identical. The CI matrix installs the candidate `pyproject.toml` graph on Python 3.11-3.14 and `ci-gate` aggregates the behavioral, typing, security, packaging, mutation, OpenAI, and MCP evidence before merge.

Governance/recovery/workflow control-plane files, manual-review labels, and mixed-ecosystem diffs remain fail-closed. A best-effort ten-minute reconciliation schedule and an independently authenticated, trusted main-owned CodeQL publisher completion detect stale canonical Dependabot proposals. Through an identity-verified `DEPENDABOT_OWNER_TOKEN`, governance requests one native `@dependabot rebase` per exact signed bot head/current-main pair. If no signed update follows within the configured 30-minute escalation interval, it may request at most one native `@dependabot recreate` for the same pair; there is no guaranteed service response and neither command qualifies the stale head. The controller never uses the update-branch API or edits bot branches. The same owner-scoped token is used only for native recovery commands, the exact-head audit comment, and exact-head approval after all qualification gates pass. The controller revalidates current main, the unchanged signed head, every qualification gate, and the latest owner decision immediately before merge (ADRs 0068, 0069, 0077, 0078, 0079).

## Red-path recovery

Recovery has no merge authority. It can request at most one rerun (`maxRunAttempts == 2`) for the reviewed `CI` workflow, and only when exactly one non-aggregate leaf job and exactly one code-owned infrastructure/upload step fail with timestamp-bounded transient network/service evidence. Deterministic dependency-resolution, hash, policy, HTTP 4xx/rate-limit, permission, and disk failures override any transient-looking text and block recovery.

Tests, mutation scores, OpenAI/MCP behavioral lanes, package verification, security analysis, CodeQL, and `ci-gate` are never recovery targets. A second failed attempt remains red for manual investigation.

## Code scanning

`codeql.yml` runs Python and GitHub Actions CodeQL with `security-extended` queries on pull requests, `main`, a weekly schedule, and manual dispatch. The analysis retains SARIF evidence for 14 days and a fail-closed zero-alert gate rejects every CodeQL result before the `CodeQL` check can become green; scanner execution success alone is not merge evidence. External-fork pull requests do not receive write-capable code-scanning execution.

A tracked-source inventory contract also fails closed if a first-party code language appears without scanner coverage. Today the repository's first-party executable stack is Python plus GitHub Actions, so the required CodeQL mapping is exactly `python,actions`; adding another recognized code language requires extending the scanner contract in the same change.

The owner token must authenticate `portyu9` (numeric user ID `35150859`) and be repository-scoped with only the permissions needed to comment on issues/pull requests and submit pull-request reviews. It is not used for repository contents writes, Actions reruns, or merges; those remain on the repository workflow token and existing exact-head governance path.

## Calendar-day scanner discovery and protected producer upgrades

GitHub Actions discovery runs every calendar day at 09:00 America/New_York using an explicit cron schedule. Ordinary Actions retain the existing seven-day stabilization period. Only `github/codeql-action/*` is excluded from that cooldown so a scanner security release can enter qualification promptly. The exclusion is not merge authorization: canonical signed native provenance, immutable upstream release proof, trusted SARIF publication, all required checks, distinct owner approval and exact-head merge protection remain mandatory.

The pip schedule, seven-day pip cooldown, grouping, compatibility boundaries and four-interpreter lock publication are unchanged. Changes to the protected CodeQL producer must continue through the accepted signed native action-pin path. An owner-authored discovery-policy change does not authorize a human-authored producer patch, a synthetic bot identity or weaker publication verification.

This discovery stage does not itself certify a new scanner runtime, add retained controller queues or restore native Dependency Review access. Those outcomes require their own accepted source and successful actual-main evidence. Native comparison access remains independently tracked in issue #440. See [ADR 0102](adr/0102-calendar-day-scanner-discovery.md).
