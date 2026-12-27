# M26: Explicit Project Execution

M26 connects autonomous project phases to existing authorized cognition
capabilities. It does not add shell execution or silently grant permissions.

## Execution identity

Every phase attempt receives an append-only execution record keyed by
`project_id`, `phase_id`, and the phase attempt number. The execution ledger
tracks workflow, status, durable result references, acceptance evidence, and
hash-checked revisions. Repeating a phase attempt after restart resolves to the
same execution record and cannot create a duplicate tool intent.

Research and search actions now carry explicit project and phase references.
Legacy unbound research remains supported; project resource reconciliation only
uses the old goal/time fallback for those legacy records.

## Research evidence

`research_note` and `knowledge_collection` phases dispatch to the existing
autonomous research planner. The dispatcher validates that the project and
phase are owned by the subject, active, and tied to the selected autonomous
goal. API search, browser search, and model fallback remain separate resource
pools and retain their existing authorization and rate limits.

The model cannot complete a phase by assertion. A successful research execution
requires a durable accepted research record with at least one result and an
accepted source. For modern runs with verified reading receipts, the execution
artifact also contains a deterministic `noyra-research-evidence/v1` archive:
source and observation IDs, canonical URLs, content hashes, fetch times, bounded
excerpts, and separate accepted/usable flags. Search results and accepted
sources are not represented as actual readings. The archive explicitly states
that it is evidence collection, not a synthesized or independently validated
research conclusion. Historical executions retain their original receipt semantics. New research
artifacts use `phases/<phase>/<execution>/research-result.json` so a later
attempt cannot overwrite an earlier blocked attempt. Deferred work remains
open and unknown outcomes require reconciliation, not blind retries.

## Replayable phase delivery checks

A phase can declare a machine-checkable item in its `acceptance_criteria`
when the project is formed. Each item occupies a separate string. The
`noyra-check` prefix is reserved: unknown versions, malformed checks and
checks for the wrong output type reject formation. These rules do not apply
to project-level prose. Examples:

- `noyra-check/v1:distinct-content:2` for `research_note` or
  `knowledge_collection` requires at least two distinct content hashes among
  accepted readings without injection signals (threshold 1¨C12). Duplicate
  copies count once. Different content is not proof of independent authorship.
- `noyra-check/v1:contains:index.html:Measured prototype` for
  `software_prototype` looks for the case-sensitive UTF-8 literal in that
  exact logical output file. Use a normalized relative path and at least
  three non-padding characters. The test manifest cannot be the target.
  This check uses the already verified file tree, never an arbitrary file
  lookup. It supplements syntax checks and replay of `prototype-tests.json`
  covering every output; none of these runs generated code.

New successful deliveries of these three types use `project-execution/v4`.
The validator stores `noyra-delivery/v1` under `acceptance.validator.delivery`:
measurement scope, phase criteria digest, measurements, and zero-based
`passed_indices` and `unmeasured_indices`. The enclosing receipt binds the
artifact and evidence hashes. Old v2/v3 successes need no backfill. A failed
rule blocks the attempt with `delivery_criterion_failed_<index>`; model claims
and self-authored passing tests cannot override it. Review receives the
receipt and error code without raw excerpts or prototype claims. Completion
replays checks on the current attempt, including inside the commit transaction.

Prose-only phases still use the existing typed validator. Prose is not
machine-certified, and the reviewer must assess it separately. These receipts
verify reading evidence or static output, not factual conclusions, application
behavior, or approval by a third party.

## Recovery and visibility

Prepared, executing, and terminal execution states are durable. Existing action
recovery continues to quarantine interrupted external reads as unknown. Public
project projections expose only execution count and the latest safe status;
authenticated runtime exports include the complete execution ledger, hashes,
and revisions with existing secret redaction.

Prediction, self-experiment and collaboration adapters keep their own typed
validation. A delivery receipt does not replace the separate phase review.
