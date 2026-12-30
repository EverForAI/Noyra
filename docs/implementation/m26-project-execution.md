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
  accepted readings without injection signals (threshold 1-12). Duplicate
  copies count once. Different content is not proof of independent authorship.
- `noyra-check/v2:source-separation:2` is opt-in for those same reading outputs.
  At least two accepted usable readings need distinct sources, observations and
  contents, complete hash-matching archive text (currently at most 1,200 characters),
  primary-document signals as defined below and no detected dependency between
  them. The measurement is 2 for a qualifying pair, not a publisher count. This
  tests reading evidence, never a hypothesis, conclusion or software behavior.
- `noyra-check/v1:contains:index.html:Measured prototype` for
  `software_prototype` looks for the case-sensitive UTF-8 literal in that
  exact logical output file. Use a normalized relative path and at least
  three non-padding characters. The test manifest cannot be the target.
  This check uses the already verified file tree, never an arbitrary file
  lookup. It supplements syntax checks and replay of `prototype-tests.json`
  covering every output; none of these runs generated code.

New successful deliveries of these three types use `project-execution/v4`.
The validator stores `noyra-delivery/v1` (v2 for contracts including source
separation) under `acceptance.validator.delivery`:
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

## Private inquiry report and corrections

`ResearchTopicStore.dossier(topic_id, settings)["research_report"]` produces a
`noyra-research-report/v1` snapshot on read. Use `text` for plain-text
inspection, not as trusted markup or instructions. Interests, queries and
excerpts remain private. No new model calls or external actions are required.

The scope is the latest inquiry cycle (at most three comparisons). `history`
retains alternatives, previous and resulting states, model rationale, falsifiers
and evidence positions. Each position references `sources` by event ID and
pins the original claim revision. A claim assessment describes the observation
relative to that claim, not its relation to a hypothesis. Unknown freshness,
non-supporting assessments and overlap signals are explicit. Origin reflections,
recent search plans and interest interpretations are context, not citations.

If an earlier premise is superseded or retracted, the report retains its original
citation and exposes the current revision ID and issues. Current findings are
withheld pending reassessment, even when the last pair itself is unchanged.
The same dependency check guards reuse of the review in goal and planning
context. Withdrawal is distinct from lack of evidence. A withdrawn hypothesis
is a negative result, not a positive conclusion.

`store.verify_report(topic_id, settings, snapshot)` reconstructs the report
in a fresh read transaction and raises `IntegrityError` on divergence. This
checks reproducibility against current records, not third-party truth. Even a
valid historical copy may no longer match as the topic evolves. This API does
not create immutable report versions, mark projects complete, schedule fresh
reads, change beliefs or grant permission to publish.


## Versioned delivery and re-assessment queue

Schema 135 adds `research_report_versions` and
`research_report_reassessments`. `ResearchTopicStore.snapshot_report()` stores
one immutable, subject-bound report snapshot. The same report hash is
idempotent; a changed snapshot gets a new report ID and a `supersedes` link.
Report JSON and its digest are checked when loaded. Version rows have append-
only update/delete guards, and reassessment provenance cannot be rewritten or
deleted.

A report marked `requires_reassessment` creates one pending, deduplicated
reassessment request. This is a durable candidate only: it does not dispatch a
search, activate a goal, spend a budget, or claim that the issue has been
resolved. `pending_report_reassessments()` exposes the queue for autonomous
scheduling policy; `resolve_report_reassessment()` is an explicit resolution
marker and does not itself assert that new evidence exists. A later snapshot
must be generated from the current records before a request is resolved.

## Version comparison and autonomous re-assessment governance

Schema 136 adds an append-only `research_report_diffs` record for every
successive report version. `ResearchTopicStore.report_diffs()` exposes a
deterministic comparison of sources, invalidations/restorations, finding state
changes, suspended findings, new questions, and follow-on topics. It never
interprets a model explanation as evidence and never treats a temporary
`requires_reassessment` view as a retraction.

Pending re-assessments now pass through an explicit governance record. The
runtime checks subject and topic binding, report freshness, topic state, model
budget, settings, and the existing goal links before it can select a candidate.
`select_for_research` is only an input to normal topic/goal governance; it does
not activate a goal, dispatch a search, or spend a budget. `defer` and
`abandon` are durable decisions with reason, resource context, and a hash.
Decisions and diffs are append-only and tampering fails closed. The autonomous
thought refresh rotates through previously compared topics and revisits at most
one bounded candidate per refresh, so one stale report cannot monopolize the
research loop. Governance context receives selected candidates as optional
inputs and retains the existing isolated-goal guard.


## Disputed claims in an inquiry

Only a committed comparison can raise a dispute. Exactly one hypothesis must
quote the supported proposition verbatim, with a supporting observation and a
counterexample from the other pinned revision. Both citations must still be
eligible, supporting their respective claims, without shared or repeated origin
signals. Related memories cannot substitute for either reading. A simultaneous
goal proposal does not revise its own premise. The transaction appends a
`contested` revision with both evidence positions and the model call reference;
it does not rewrite text, lower confidence or automatically retract a claim.
Existing report re-assessment handles the invalidated premise. Growth counts
transitions into dispute separately from rewrites and retractions.

## Independent research delivery acceptance

Schema 137 adds `research_report_deliveries`. A report can be accepted only when
it is a current `reviewed` report with non-invalidated cited observations and
explicit criteria (`noyra-check/v1:distinct-content:N` or the report-level
v2 rules below). The acceptance receipt
contains the report hash, criteria hash, measured distinct content count, cited
source count, and an acceptance hash. It is idempotent for the same report and
criteria and is append-only.

`ResearchTopicStore.accept_research_delivery()` creates the receipt and
`verify_research_delivery()` reconstructs it from the immutable report. A report
marked `requires_reassessment`, a report with stale/invalid citations, model
self-reports, or prose-only criteria cannot pass.

When a project execution includes `report_delivery_id` in its evidence, the
project execution validator additionally checks that the delivery is present,
bound to the same subject, topic and research goal, and reconstructs the
acceptance from the hashed report version rather than trusting a reported score. This is an
optional stronger gate and does not change historical v2/v3 executions.


### Document screening and optional report grades

A new cited version freezes `origin-screen/v1` inside the report hash. Screening
uses the canonical observation URL, at most the first 4,096 characters of each
already loaded body and up to three comparisons. It records fingerprints and
pairwise dependency signals, not additional raw labels or URLs. Signals include
same host, normalized organization names, DOI overlap, original-source links
and near copies (at least 24 distinct five-token shingles per text, at least 80%
coverage of the smaller set). Matching ignores case and normalizes Unicode;
original links ignore query and fragment. Shared citations and site boilerplate
can cause false positives. Translations, deep rewrites and undisclosed common
ownership can escape the screen. No external URL or registry is queried.

A primary-document signal requires a complete body within that bound, sufficient
text, one named research institution, distinct labelled study and dataset DOIs,
no reprint signal and bounded metadata. Examples of recognized fields include
`Research institution:`, `Study DOI:`, `Dataset DOI:`, `Publisher:` and `Source:`.
They are untrusted page declarations, not verified identities or DOI registrations.
A different hostname or absence of a detected dependency alone is insufficient.

Report contracts can request minimum grades. L1 and L2 apply to the version;
L3 and L4 must specify an existing hypothesis slot A, B or C. Examples:

- `noyra-check/v2:evidence-level:L1`: reviewed materials with bound citations.
- `noyra-check/v2:evidence-level:L2`: comparison of different content without
  detected identical or near-copy bodies. A shared institution can still limit
  this to L2. Comparison need not imply support.
- `noyra-check/v2:evidence-level:L3:A`: two current supporting positions on
  provisional A, no recorded counters or prior dispute for A in this cycle,
  no competing provisional result, primary-document signals throughout, no
  detected dependencies and current direct support for the underlying claims.
  For a supporting claim with **both** basis and freshness unknown, a narrow
  alternative checks a single complete `Measurement:` or equivalent labelled
  line in the citation excerpt against the exact proposition, including ISO
  date and numeric quantity with a recognized unit. Measurement date must be
  no later than acquisition and within 30 UTC calendar days of the last review.
  This is a literal match, separately counted, not a change to the claim or an
  override of an indirect, stale, uncertain or opposing assessment.
- `noyra-check/v2:evidence-level:L4:A`: additionally, the preceding comparison
  supported A and specified another hypothesis verbatim as its falsifier. Two
  new readings fetched after that review support A and both counter that rival,
  which moves from untested to withdrawn. Repetition or merely intending to
  search for counterevidence is insufficient. This checks the recorded comparison
  process, not semantic validity, experimental replication or truth.

V2 receipts bind recomputed per-slot findings and limits. Acceptance rebuilds
current evidence; historical verification instead replays the frozen version.
Loss of eligibility blocks new acceptance without erasing a prior receipt.
Pre-screen versions are ungraded and cannot obtain a retrospective v2 receipt;
their v1 hashes and comparisons remain usable. A new screen alone does not
force an old report into reassessment. Automatic notebook delivery still uses
v1 material coverage, with detected pairwise dependencies now blocking that
automatic step. It never certifies L3 or L4 on behalf of a project.

## Follow-up question lifecycle after accepted research

From schema 138, a newly committed qualifying comparison also runs a private
notebook check in the thought transaction. The live candidate must have a
reviewed report for this call, no origin overlap or non-supporting source
assessments, rival findings with at least one informative state, and two distinct
cited contents. The receipt certifies evidence coverage, not truth or publisher
independence. No receipt is awarded by backfill, changing context, or replaying
an accepted call. This does not complete a project or grant external authority.

Automatic admission waits for the existing question selector to choose the
question under its backlog cap with two fresh, distinct readings. Only then
are the queue record, admission and lineage written together for a current
accepted version. Waiting for evidence does not consume a pending slot. The
independent discovery path remains available without a receipt; it does not
claim that an outdated version passed a fresh check.

Schema 138 adds `research_report_followups`. With explicit acceptance, the latest reviewed `next_question` enters a
queue only if there are no existing child IDs in `follow_on_topics`. The queue is
deduplicated and subject-bound. The queue preserves the report that produced
each question and the question hash. It does not create a goal or dispatch
research.

A follow-up can be explicitly `admit`, `defer`, or `abandon`. Admission creates
only a gathering research topic through the existing topic registration path; it
does not activate a goal. Deferred and abandoned questions retain their
provenance and reason. Follow-up provenance is append-only, and altered
questions or cross-subject bindings fail closed. This prevents a successful
report from silently creating an unbounded chain of autonomous work while still
allowing genuine new questions to enter the normal topic lifecycle.

For a queued question, agenda discovery respects pending, deferred and abandoned
states. Admission alone does not open an agenda. The normal fresh material,
independent origin, review and backlog checks still apply to the exact admitted
child. A prior version can be replayed for historical verification but cannot
be newly accepted after the live report changes.

## Longitudinal evidence in the operator overview

`growth/v1` is an optional projection of the runtime observer's existing read
transaction. No new timer, database, model call or external fetch is involved.
Each pair is `[previous, recent]` for two adjacent 30-day UTC periods ending at
`as_of` (inclusive start, exclusive end). These are retained event cohorts, not
historical database snapshots. Coverage shows whole days of subject lifetime
within each period, not proof of continuous monitoring. Retention, later analysis and evidence changes
can affect counts. Current topic states and reasons are not window totals.

* Exploration counts distinct queries in verified, goal-linked research outcomes,
  including unsuccessful searches but not waits or rejections. Short references
  are display hints, not identifiers for joining evidence. No query or title is sent.
* Reading counts analyzed, unflagged reader observations by fetch time and
  deduplicates bodies within each period. Host concentration counts observations,
  not publishers. A new-direction hint requires a non-withdrawn topic with at least
  two source records and two extractable terms, sharing none with eligible topics
  created in the previous window. Without a baseline the hint is unavailable.
  Vocabulary drift is not proof of a new discipline.
* Comparisons are deduplicated by review call across retained reviewed reports;
  reconstructed acceptance receipts count each version once per window. Neither
  metric certifies truth. When results are available, `delivery_levels` splits
  the same delivered versions by highest formation-time grade (L1 to L4 or
  legacy) separately in both windows. Multiple contracts cannot multiply one
  version in a window. These counts are not a count of verified conclusions.
  If a supplemental grade for v1 material cannot be reconstructed, the whole
  histogram is withheld (`limits.delivery_levels = unavailable`), not counted
  as legacy or zero. The verified delivery and comparison totals remain visible.
  A failed v2 receipt reconstruction still invalidates the results group.
  Claim edits compare adjacent propositions; transitions
  to retracted are separate, potentially overlapping events. Interest dispositions
  are verified review entries, not an objective measure of motivation.
* Unit cost uses all non-cancelled attempt costs for world cognition calls created
  in the period, divided by distinct associated analyzed, unflagged bodies from
  successful calls. Missing prices, legacy or unsettled usage suppress the rate;
  estimates are labelled. This is neither a bill nor a whole-project cost.

The observer uses at most 40% of its 250 ms query budget for growth after
required health checks and before optional diagnostics. Each group has a deadline,
with part of the remaining time reserved for later groups. These are cooperative
limits, not wall-clock guarantees. If health checks exhaust the budget the entire
projection can be absent. `limits` distinguishes timeouts, row or payload caps and
other unavailability. No previous successful group is substituted for a failed one.

`inventory` counts retained topic rows by recorded state, without authenticating
each row. `portfolio` separately checks the five current workload states and pause
reasons. The two creation cohorts in `topics` no longer compete with all old topics
for row slots. `volume` counts logical world calls, attempts, reviewed report versions
and joined report rows over 60 days. These are input counts, not credited results
or charges. Row caps are 512 each for recent topics, portfolio, links and claim
changes, 2048 for reads and attempt joins, and 64 for report joins, interest
reviews and exploration outcomes. Reports over 256 KiB exceed the display budget.
Schema 141 adds date-range indexes for reviewed versions and deliveries and
ordered access for topic and report pages. Recent versions still contribute all
contracts to verification. For older versions, only in-window receipts are in
scope. Both ranges use SQLite UTC dates and the same half-open boundaries.
The join cap is checked on keys before fetching report bodies. The observer
streams one immutable version at a time, sharing its verified evidence grade
between contracts while independently reconstructing each receipt. Neither
versions nor grades are cached across read transactions. A limited or
unverifiable section yields no totals; it does not override service
health. No raw reason, question, report, provider response or address is exposed.

### Evidence coverage and planner feedback

`monthly` groups retained logical calls created in the last 30 days by task family
and first reserved input tokens (up to 4096, above 4096, or unknown). Retries do
not add samples. The window is half-open at the reported UTC millisecond cutoff.
The denominator for structural success is successes plus failures. Structural
errors are a subset of failures. Pending and unknown calls are separate. Fewer
than 20 known outcomes in a bucket is flagged as a small sample. Input volume
is not task difficulty, and this is not a monthly business-effect rate.

The separate pipeline sample uses the most recent 100 logical calls across all
purposes, not the monthly cohorts. A dispatched call has at least one attempt
beyond authorization or cancellation. Missing legacy attempt evidence is not
proof that a request was never sent. A structured success can still be rejected,
committed without effect, or unverified. Rejections are matched only to retained
receipts. A pending or unknown response never triggers a retry from this view.
World effects require the subject's private commit receipt, an analyzed clean
observation, and original claim revisions bound to that observation. A later
correction does not erase the original work. Thought effects are state changes
or created goals; planning effects require accepted reading evidence; sleep and
expression use their own reflection or action receipts. A review with no unique
selection proof remains unverified. No stage counts imply factual correctness.

Research cohorts count result hits across search rounds (including duplicates),
then distinct clean bodies with verified reading receipts, current analysis
status, and linked claim receipts. Missing historical reading evidence is
reported separately. Never add these counts to the all-source reading totals.
A stricter unit cost uses the same attempt numerator and only distinct bodies
with verified claim effects. Missing prices or unverified successes suppress
that rate instead of presenting a misleading zero.

Interest cohorts count review entries followed by autonomous research, and the
subset with a verified reading, strictly before the next review of that topic
or the current cutoff. Reports use the review date, not the action date. Offset
and submillisecond comparisons use exact UTC instants. Project work, waits and
ambiguous goal bindings earn no credit. The 24-run sample limit, incomplete
validation or insufficient linkage is disclosed as insufficient attribution.
These are associations, not proof that the reflection caused the action.

An eligible independent planner may consider a counterexample to a provisional
or disputed hypothesis tied to its active goal. The prompt uses the current
verified comparison and a concrete falsifier; it does not generate an extra
request. Existing diversification and serendipity turns take priority. The
challenge marker is pinned in the request identity across interruption and
suppressed when either of the last two independent runs used it. Waiting and
choosing another goal remain legal. A prompt is not evidence that a
counterexample was found.

### Operator research history

The overview does not fetch research text on load. An explicit operator action
reads `GET /api/v1/admin/research-history`. The catalog returns up to 24 topics per
page, including paused and withdrawn work. Pass `next_cursor` as `cursor` for
the next page in descending update order, breaking ties by ascending topic ID.
The cursor retains the original timestamp even if its anchor moves. Each request
uses a fresh snapshot: a topic updated between requests may move to the front.
Refresh the first page or open `ref` directly. It resolves one unambiguous topic
within the same subject, not just the current page. It is not a credential.
Read-only monitoring tokens cannot access the history. Hide the view before
screen sharing; questions, hypothesis statements and interpretations are private.
Leaving the overview, clearing the view or signing out invalidates pending reads.

The detail view verifies up to 32 revisions per page, replays the latest agenda's
comparisons and checks their pinned claim versions. It labels superseded claims
and separates historical from current comparisons. Interest is the latest
matching verified interpretation in the 16-review sample, not external proof.
Related context is limited to three neighbors actually present in a current
review. A direction hint requires different question vocabulary, at least two
shared claim terms and no detected overlapping or repeated origins. This is a
lexical lead, not a classification of disciplines or publisher independence.

Reports are read eight at a time. Only the eight visible bodies are loaded;
the ninth key is a continuation probe. Shared searches, reading matches and
attempt costs are reused only inside the same subject's page snapshot. Reading
matches include the review cutoff in their key. Each version still computes its
own stage assignments, completeness and totals. The catalog cursor and selected
topic share one subject-wide collision check, not a page-local lookup.
With `ref`, pass `next_revision` as `revision`
and `next_report` as `report` to read earlier records independently. Both are
exclusive positions; absent or null continuation fields mean no earlier page.
Paging does not change the agenda cycle displayed. The earliest recorded delivery
receipt per version is reconstructed. Private `evidence_review` displays the
formation-time level and statement for each hypothesis, with limitations. The
slot is joined within its own report version, not by array position or the
latest agenda. The statement is not added to receipts or aggregate growth data.
Missing or malformed
grades are not promoted; legacy reports remain ungraded. The highest slot does
not transfer to competing explanations. Costs are for linked calls only: recorded search plans
with attributable decisions, world cognition of cited observations up to the
last comparison, and comparison calls. Repeated call IDs count once within a
version. Non-cancelled attempts include failed retries. Unknown pricing, missing
links, unsettled attempts and unpriced external searches prevent a complete
linked total. The latest eight matching plans are selected before byte checks;
unreadable plans are not replaced with older ones. The frozen report records
omissions and whether a ninth plan existed. Either condition suppresses the total;
exactly eight readable plans alone do not. Legacy snapshots with a linked goal
but no coverage metadata cannot establish completeness. This frozen context
does not itself invalidate a judgment or change a previous receipt. Estimates
are flagged. No topic lifetime bill is inferred. Subtotals are not marginal costs and must
not be added across reports. Non-model overhead and unrelated planning work are
outside this measure. The query uses a separate query-only transaction with a
one-second execution budget. No archive download, model request or state
transition is triggered by opening the view.
