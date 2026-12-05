# ADR 0096: Daily security audits and exact-current-main incident lifecycle

**Status:** Accepted
**Date:** 2026-12-05
**Supersedes:** The weekly cadence and lack of current-main incident reconciliation in the separate security workflow. This ADR does not supersede accepted hash-locked dependency, native CI, CodeQL publication, or owner-gated change authority.

## Context

The repository's independently required Security workflow executes Bandit and `pip-audit` after installing an exact, hash-verified Python profile. The security gate is fail closed, but its scheduled run previously occurred on Thursdays. An advisory published after a weekly scan could remain unnoticed between runs, and a failed scheduled run had no durable, deduplicated current-main issue record. Pip Dependabot was also scheduled weekly, with a seven-day cooldown required by the independent Zizmor Dependabot-hardening policy; that cooldown is retained, while scheduled vulnerability detection runs daily.

This security task was prompted by a newly disclosed transitive npm vulnerability in other QA-automation repositories. AI Agent Evals has a Python dependency ecosystem rather than an npm lockfile; copying an npm-specific override or advisory fix would be incorrect. Its own current security scan previously passed. Independent scanner evidence, not a hardcoded advisory or silent skip, must determine whether new Python vulnerabilities exist.

The branch-lineage preflight identified accepted `main@083ed9fa49b12dc7d59531e5d688d188937a7f94`, no open PR, and only the main branch. Unmerged #422 (`9de3a2addc498904cdcd9cc45d4aa6ae74fe6425`) and #417 (`a03140e930cc0c124e2ea6501e62a6fa037d510f`) contain older GitHub Actions pin updates superseded by current immutable action versions; neither supplies unique security testing or control-plane logic to salvage.

## Decision

1. Schedule the existing `security` workflow at 06:53 UTC every day, including weekends, retaining its original required security-scanners job and exact `security-gate` success requirement. No audit severity threshold, installed dependency inventory, script execution policy, or evidence veto changes.
2. Schedule the pip ecosystem's Dependabot checks daily, retaining the scanner-required pip seven-day cooldown; preserve approved update groups, direct-dependency scope, and separate GitHub Actions schedule and cooldown. Dependabot does not acquire merge authority.
3. Add an issue-only `security-incident` job for ordinary `push` to main and genuine `schedule` events. Its job-scoped GitHub token grants `issues: write` and `contents: read`, while workflow-level permissions remain read-only. The job runs after the unchanged security gate, including gate failures, and independently requests the live GitHub `refs/heads/main` SHA before any issue mutation. If the scan does not match current main, it does nothing.
4. Deduplicate open incidents using a fixed versioned marker: a current-main failure opens a single issue or comments on the existing issue; a current-main success closes the issue with successful run evidence. Multiple active incident records are a hard error, not silently merged.
5. Preserve PR-head security checks and CodeQL/CI qualification. Incident handling cannot approve a PR, publish SARIF, alter branches, modify artifacts, disable a gate, or repair packages without a separately reviewed change.

## Consequences

Newly published Python advisories become observable during the next daily scan and can generate an actionable security incident instead of relying on retrospective manual CI inspection. The daily scheduling checks for updates more often, but Zizmor-required cooldown remains in force for dependency proposals; current security-gate failures independently become actionable incidents. The existing signed-bot provenance and exact-head qualification remain the only path to acceptance. Scanner failures remain failures, and the incident job is not a substitute for a passing security check. Scheduled GitHub Actions may be delayed or unavailable; a scheduled trigger alone does not guarantee execution or successful remediation.

## Assurance impact

The modified surfaces are `.github/workflows/security.yml` and the pip entry of `.github/dependabot.yml`, plus this new ADR. No evaluator code, lock hash, direct dependency version, lock publisher, trusted token or security-gate implementation changes. The primary assurance signals are the exact-head required CI, independent Security, CodeQL, and governance checks, followed by verification on accepted `main`. Only the incident job receives the minimum issue-write permission; top-level and scanner permissions remain read-only.

## Non-claims

This decision does not prove that all future vulnerabilities are preventable, that daily GitHub schedules run at an exact wall-clock time, that unattended Dependabot updates are safe without qualification, or that the incident handler independently discovers CVEs. It does not remediate a Python package without new authoritative security evidence and a tested dependency update. It does not grant automation administrator privileges or change any other QA repository or the portfolio deployment.
