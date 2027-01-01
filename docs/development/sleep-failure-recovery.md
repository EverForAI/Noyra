# Sleep failure and recovery

An abnormal sleep exit is a failed run, not a completed reflection or completed
restoration. The protocol can terminate `winding_down`, `reflective_sleep`,
`deep_sleep` or `waking` in one writer transaction. It verifies the owned subject's
sleep history, current version, matching lifecycle and fatigue integrity before
writing a failed terminal state, cancelling that run's cognitive waits, appending
a private deterministic `sleep_failed` receipt and transitioning to `paused`.

The receipt binds the previous phase/version/state hash, terminal state hash,
reason and completion timestamp. Validation checks its payload digest and phase
binding, including after supported event archiving. A missing new-format receipt
is an integrity error. Historical failed runs without this protocol remain
readable. Repeating the accepted original version is idempotent; a stale snapshot
cannot terminate a later run. A generic public lifecycle pause cannot bypass the
sleep protocol.

Failure preserves fatigue, prior reflection integrations, snapshots and model
accounting. It does not fabricate reflection, release unknown reservations,
resend a request or automatically resume active operation. Cancelling a cognitive
wait records that the parent sleep failed; it does not settle its model call.
All phase writes verify the subject and matching lifecycle, so a late reflection
cannot commit after failure. Invalid or damaged evidence remains an integrity
error; recovery is not a way to suppress it.

Sleep and fatigue operations accept a shared clock. Sleep timestamps are
normalized to UTC milliseconds. No schema migration or historical data rewrite
is needed for this protocol.

## Unsent expression at sleep admission

A single prepared autonomous draft may be withheld at sleep entry when the
planner, private draft, initial action revision and one completed review attempt
agree. Both the call and attempt must record `provider_outcome_unknown` with
unknown status. The draft must never have started or charged a capability.
Ambiguous evidence, other blockers and assistance actions retain the ordinary
conflict policy. Cancellation, its behavior log, the private round receipt and
sleep admission commit together. The unknown model outcome and reservation are
not settled, retried or counted as publication. Already paused subjects still
require explicit operator review; this path does not resume them.

## Loop advancement and persistent failures

Each sleep tick has a tracked lease, including while its reflection callback
awaits a model. Restarted sleep may obtain a dedicated `sleep_tick` lease while
ordinary cognition admission is closed. The kernel must still own the subject,
the durable lifecycle must still be a sleep phase, and quarantine, migration,
shutdown and epoch fencing remain effective. Completed waking reopens ordinary
admission only while the runtime is still active and the control boundary permits
it. Cancellation releases the lease without manufacturing a reflection failure.

Stage failures are scoped to the sleep ID and exact run version. Private
`sleep_stage_failed` events retain the count across restarts. Existing generic
error backoff and circuit cooldown remain; when the configured consecutive
failure threshold is reached, the run enters the atomic failure protocol before
another callback. If the failure exit itself is interrupted, the next tick can
complete it before waiting for a circuit cooldown. Integrity/ownership/epoch
errors cannot be converted into a benign sleep failure.

An absent optional reflection callback does not block already committed
reflection, deep sleep or waking. A run that actually needs a missing callback
reports `sleep_state_wait` and records bounded failure evidence; persistent
absence reaches `sleep_failed_paused`, without inventing a plan. The existing
model-call cap, validated successful-response recovery and no-change local
fallbacks still apply.

A deep pool that has no eligible route, is waiting for its normal retry time,
or requires a capability probe can defer reflection without recording a sleep
stage failure. The loop reconsiders it on its normal sleep ticks, respecting
the router's retry time and the model budget. On the first such deferral at or
after ten minutes in reflective sleep (or the planned wake time, if earlier),
it commits only the existing local no-change plan: available context counts and
the reason remote reflection was skipped. No extra probe, alternate model,
public diary entry, or cognitive revision is created by this fallback. Normal
sleep and waking still use their existing transitions and admission checks.
The deadline is anchored to the persisted phase timestamp across restarts and
uses elapsed monotonic time once observed in-process.

A provider call with an unknown outcome stays reserved under its original
request identity. When the router fences that request on a later tick, the loop
commits a local reflection with context counts and the reason for skipping the
remote response. The original call and attempt remain pending reconciliation as
sleep progresses to its normal wake phase. The local reflection carries no
model-response reference or cognitive revisions.

The loop, sleep engine, fatigue tracker, scheduled wake calculation and error
cooldown use the injected timezone-aware clock. Wake deadlines and budget sleep
day changes are evaluated in UTC. A clock rollback cannot cause an early wake;
this does not authorize a budget reset or resolve a general wall-clock anomaly.
