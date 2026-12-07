# ADR 0097: Derive mutation-tool identity from the locked subject

**Status:** Accepted
**Date:** 2026-12-07
**Supersedes:** the duplicated version declaration portion of ADR 0076, not its assurance boundaries.

## Context

Dependabot PR #465 upgraded Mutmut to 3.9.0 and regenerated the dependency locks. Its exact-head quality and compatibility jobs failed on an obsolete literal 3.8.1 expectation; the deep runner rejected the installed version before executing any campaigns. Ordinary mutation assurance on that head passed. The dependency controller correctly blocked merge rather than overriding failed CI. The raw core coverage on the current main and failing head is 89.92%, so the rounded report also lacks a margin above the intended 90% floor.

## Decision

Use the exact unconditional stable Mutmut 3.x declaration in the checked-out pyproject.toml as the sole version authority. Manifest schema 2 names that source rather than duplicating its value. Require a unique canonical exact pin and equality with the installed distribution before any campaign. Keep evidence summary schema 1 and retain the actual installed version and exact manifest digest. Keep all hash-lock and compatibility provenance verification. Add regression tests for future version changes, malformed/duplicate pins, mismatched installation, independent manifest pins, and invalid statistical evidence records. Do not change either assurance floor or coverage exclusions.

## Consequences

Routine compatible 3.x updates need no bespoke edits to the runner, manifest, or test version literals. They must still pass real CI, exact dependency qualification, and the deep mutation campaigns. An incompatible export or major tool upgrade must fail closed; this decision does not grant an automatic schema waiver.

Lineage preflight: accepted main 2d4fd5bfcd6ced0718f7f1c6266e53076ddef331; open #465 head 30aba41daa44addbbd702bb39240c8ece43406cc is two commits ahead and zero behind, contains the unique dependency changes and twelve regenerated lock files and must be preserved. The only live branches were main and the bot branch; merged #433 (949488ffbb800e111d6d5bbcc4b7041f39cc584c) is already accepted and its exact-pin duplication decision is superseded only as described above. Recent maintenance PRs #464 and #466 are accepted. Existing runner blob 7649b938e6b3df842552301a038bdbbbb3fd918b, manifest 00ba53c13eb5da91626f1255811082aca80ecfde, policy test 361d4e4ca7e10864af9cbc8b3afe5923a4628c6b, and documentation bb50ba8fc73d7ff0275eacb04c2b85d27da3bdcc are inherited from main. This branch contains only the forward policy repair, not a duplicate bot update.

## Assurance impact

Preserve ten campaigns, 95% mutation threshold, exact subject, complete mutant accounting, clean execution, and independently qualified required checks. Regression tests exercise statistical evidence validation without changing production behavior. A new dependency version is not automatically qualified merely because its pin is canonical.

## Non-claims

This change does not establish successful full CI or deep mutation on either head until observed. It does not bypass review, grant release authority, waive dependency hash validation, or attest that every future Mutmut release is compatible.
