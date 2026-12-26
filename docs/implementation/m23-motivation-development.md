# M23 Intrinsic Motivation, Value Development and Long-Term Mission Formation

M23 gives Noyra a durable layer for developing what matters to it across experience. Values and
missions are not initial personality settings, user assignments, immutable rules or a single model
answer. They are revisioned hypotheses about recurring preferences and long-horizon direction.

## Formation evidence

Motivation review begins only after repeated completed sleep. Its private bounded context combines:

- durable non-interaction events;
- active autobiographical, semantic and reflective memories;
- current beliefs and autonomous goals;
- relationship state without private message bodies;
- affect, verified outcomes and private thought results;
- existing value and mission histories.

Human message text and human-proposed goals are excluded. A new value requires at least two
supplied events plus interpreted evidence from memory, belief or autonomous goals. New values start
as candidates with bounded weight and confidence; later reviews may strengthen, weaken, contest or
retire them only through small revisions.

## Mission maturity

A mission candidate requires multiple developed values, at least three supplied events and repeated
sleep. It begins with bounded commitment and confidence. Adoption requires additional sleep and high
support, so a single dramatic experience or model call cannot define Noyra's life direction. Mission
history remains revisable and append-only; one adopted mission may exist at a time. No mission or
value profile is required to form or govern a legitimate short-term autonomous goal. The model sees
the actual local validation limits, and a no-change review remains a valid result.

Motivation review cannot create or activate goals, execute tools, contact people, claim progress or
perform external actions. Developed values and mission candidates are later supplied as private
evidence to self-model and goal-governance cognition, where they influence but do not dictate
decisions.

## M6 - Measurable intrinsic-motivation feedback

Motivation reviews also retain bounded, topic-specific interest interpretations. Each interpretation
is a revisable model hypothesis with a disposition (`sustain`, `reconsider`, `release` or
`uncertain`), a reason, a statement of what evidence could change it, and references only to
subject-owned topics, events, measured action/research outcomes and predictions. This record is
stored inside the existing immutable, content-hashed motivation review; no parallel mutable
interest table is needed. New reviews receive recent trajectory history so persistence and changes
can be explained over time instead of inferred from a one-time score. Rejection receipts use a
versioned offline validator and snapshot the topic/outcome/prediction IDs available at decision
time; diagnostics never validate an old rejection against current live state.

The internal review context includes unresolved/recent research topics, current affect, prediction
calibration, completed outcomes, observed strategy performance and the available motivation-call
budget. These are distinct evidence types: prediction error informs uncertainty; strategy success
informs method fit and capability estimates; neither automatically increases or erases a topic
interest. Resource limits constrain what can be attempted, not what should matter. External topics
or observations are not treated as proof of internal intent, and motivation review still cannot
launch work or spend research/action resources.

When a topic is bound to an active autonomous goal, research planning can receive the latest
matching interest interpretation as explicitly fallible context. It is never an instruction. The
interpretation is pinned into the planner context identity and rechecked before execution, so a
stale reflection cannot silently authorize a search after the topic/interest context changes.
A missing, withdrawn, unrelated or unbound topic supplies no such reflection. Existing measured
strategy profiles remain the operational evidence for method performance; this stage does not
replace them with model-declared preferences.

### Limits and evidence

This is an auditable motivation-feedback mechanism, not proof of consciousness or wholly
self-originating desire. The trajectory describes what the model inferred from the supplied
history; independent production review is still needed to determine whether those inferences are
well calibrated. Empty reflection, uncertainty, release, no-change, model failure and lack of
supporting evidence remain valid states. No deterministic interest score is introduced.

## Persistence and visibility

Value, mission and review histories are content-hashed and integrity checked. Developer runtime
export includes the complete private records. Public state exposes only aggregate value counts and
the title, maturity, commitment and confidence of the current mission candidate; private evidence
and reasoning remain hidden.

## Configuration

- `NOYRA_MOTIVATION_REVIEW_INTERVAL_SECONDS`
- `NOYRA_MAX_MOTIVATION_MODEL_CALLS_PER_DAY`
- `NOYRA_MAX_MOTIVATION_CONTEXT_CHARS`
- `NOYRA_MAX_VALUE_WEIGHT_DELTA`
- `NOYRA_MINIMUM_MISSION_VALUE_COUNT`
- `NOYRA_MINIMUM_MISSION_SLEEP_COUNT`
- `NOYRA_MINIMUM_MISSION_ADOPTION_SLEEP_COUNT`

## Rejection evidence and recovery

New local rejections commit a private `noyra-intrinsic-decision/v1` receipt atomically with the
rejected review. It records the specific reason code, validator version, validation-time context
hash, evidence IDs, value/mission state and applicable limits. Rejected proposals do not partially
create values or missions. These diagnostic events are excluded from future motivation context;
a rejected review respects its review interval even when unrelated input changes.

A successful provider response awaiting its local review can be recovered after the new-call daily
cap is reached, without another request. Unknown/executing calls wait for reconciliation. If an
older uncommitted response belongs to a different context, the runtime reports
`motivation_development_waiting_previous_context` instead of silently spending a new call or
validating it as though the original context were known. The condition does not block other
workflows. Existing reconciliation and private-evidence procedures determine recovery.

The local read-only diagnostic accepts an exact subject and review ID:

```sh
python scripts/diagnose-motivation-review.py /path/to/noyra.sqlite3 \
  --subject SUBJECT_ID --review REVIEW_ID
```

It opens the existing database read-only and reports request-capture status, response availability,
recorded reason/version and whether the captured validation inputs reproduce the reason. It does
not contact a provider, modify a record, print private prompt bodies, or validate an old proposal
against today's state. Offline reproduction is available for recorded `motivation/v1` and `motivation/v2` policies;
a different implementation/policy is reported as unavailable. Historical reviews without the
original validation snapshot report `historical_evidence_insufficient`, even if a response remains.
No reason is invented and no old paid call is replayed. Private receipts follow the existing event
export and archival boundary; operators should keep diagnostic exports private.


## Cognitive activity summary (stage six feedback loop)

The authenticated read-only endpoint `GET /api/admin/cognitive-activity?days=30` provides a
bounded, database-derived projection for the management activity panel. The window accepts 1–365
days. It summarizes research topic lifecycle, recent topic updates and recorded interest
interpretations, search-run outcomes/methods, accepted source references, evaluated research
outcomes, strategy feedback, and prediction review/calibration evidence. The projection is scoped
to the current subject and returns no raw model response or full motivation proposal/evidence
chain.

Search result rows and accepted source IDs are reported separately from evidence-backed reading.
The follow-up behavior projection compares each integrity-checked committed/no-change interest
interpretation with later research runs connected through subject-owned topic-to-goal links. Runs
with the same timestamp as the review are excluded because their ordering cannot be established.
The projection reuses the research integrity and reading-receipt verifier; rejected motivation
proposals, foreign/unlinked topics, ambiguous multi-topic goal links, invalid run records and
unverified reading claims are not promoted as behavior evidence. It distinguishes an integrity-
verified run, an actual verified reading receipt, and a recorded outcome evaluation. No search
count is called a completed research result. Missing links or outcome records remain insufficient
evidence; no-action is explicitly not treated as disinterest. The comparison is descriptive, does
not claim that an interpretation caused an action, and does not cause topic state transitions.

The private motivation context also supplies bounded, per-topic behavior windows between available
successive reviews. Each run is counted only in the strict interval after one review and before the
next; a timestamp equal to either boundary is excluded because its causal order cannot be
established. This supports comparison over time without reusing a run as evidence for multiple
reviews. Retained review history is bounded, so these windows do not claim lifetime coverage. Each
interval also reports when its research-run sample is capped; counters then describe a bounded
sample rather than a complete total. Ambiguous or excessive goal links fail closed instead of
attributing only a convenient subset. Missing activity remains an observation gap, not evidence of
disinterest. Cost per effective result is unavailable until persisted token/currency usage supports
a valid calculation; this projection does not invent cost estimates.


### Append-only interest interpretation reassessment

Each committed or no-change motivation review remains an immutable historical record. A newer
trajectory for the same subject-owned topic now links to the latest prior trajectory by its
motivation review ID and records one of `supported`, `weakened`, `refuted`, or
`insufficient_evidence`, together with a bounded explanation. The original interpretation is not
overwritten; old records without an explicit assessment are displayed as `insufficient_evidence`
and are not retroactively relabeled.

The latest predecessor is retained per active topic even when it is older than the bounded recent
review context. The validator requires a valid same-topic predecessor and subject-scoped evidence
IDs for any non-insufficient assessment. The model is instructed that continued research, reading, or absence
of action alone cannot prove or disprove an internal motive. The assessment is an evidence-bound
model interpretation, not a deterministic motivation score or automatic topic-state transition.
The v3 rejection receipt snapshots the predecessor links so its validation result can be
reproduced offline; v1/v2 receipts retain their historical validation rules.
