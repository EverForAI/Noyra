# Integrity health and read-only diagnosis

`/health/live` remains process liveness. `/health` and the detailed authenticated
readiness endpoint expose separate integrity and integrity-watchdog components.
The controller reports observed findings, evidence availability and accumulated
coverage. The main-service watchdog snapshot reports `not_checked`, `ok`,
`backoff`, `escalated` or `evidence_unavailable` without asking the HTTP thread
to load the watchdog database state.

A current watchdog/evidence transition invalidates a cached health result.
An old green cache cannot hide a newly failed checker or persist after its
recovery. Public health remains a compact service/status response; check details
and private error metadata stay behind the existing operator authentication.
The management overview includes current controller status and coverage without
mutating the observer's cached data.

Readiness now returns 503 when an enabled checker has no completed observation,
is rebuilding evidence, has findings, or its watchdog is unavailable/in backoff.
It returns 200 when the existing storage/encryption/cloud gates and observed
integrity checks are ready. Partial registered coverage is shown explicitly;
clean startup coverage is not described as a complete deep audit. A watchdog
that has not entered the loop yet is shown as `not_checked` while a valid startup
controller result can still satisfy readiness. `off` remains explicitly disabled.

This is an operational health contract, not a change to action policy:
`alert` does not automatically pause for findings and `pause` still quarantines.
The existing loop protection on checker exceptions remains fail-closed. A health
request does not reopen admission, retry model calls, create goals or send
anything. In pause mode incomplete evidence reconstruction also prevents
operator resume/wake and boot completion until the required checks finish.
A deployment using readiness for routing should account for the more accurate
503 response even in alert mode; management diagnostics remain accessible.

The periodic `core.sqlite_quick_check` has a separate minimum hard deadline,
configurable with `NOYRA_INTEGRITY_SQLITE_QUICK_CHECK_DEADLINE_SECONDS` (default
180 seconds). The effective bound is the larger of this value and
`NOYRA_INTEGRITY_PERIODIC_DEADLINE_SECONDS`; it applies only to that full-database
SQLite scan. Other periodic shards keep the ordinary periodic deadline. The worker
remains isolated and terminable, so a slow or stuck check still reports incomplete
evidence instead of blocking the runtime or being treated as healthy. The separate
limit gives a full-database scan more time without weakening its failure semantics. Startup checks
continue to use their existing startup deadline.

## Local evidence diagnosis

Use the installed application Python from the same release:

```sh
python scripts/diagnose-integrity-evidence.py SUBJECT_INTEGRITY_DIRECTORY
```

This validates the current state and latest derived view, returns bounded
metadata and counts, and performs no SQLite access in evidence-only mode.
It neither repairs nor deletes evidence and has no resume/clear-quarantine path.
A missing or unreadable derived view may still produce a diagnostic exit code
of 2 while the verified state commit remains authoritative for the controller.

To perform a limited independent core check, provide an explicitly sealed,
journal-free SQLite copy and its subject ID:

```sh
python scripts/diagnose-integrity-evidence.py SUBJECT_INTEGRITY_DIRECTORY \
  --snapshot SEALED_DATABASE_COPY --subject SUBJECT_ID
```

The copy must contain all committed data and have no concurrent writer. Do not
copy only a live main file while its WAL is active. Snapshot mode refuses visible
SQLite journal sidecars and is opened read-only/immutable without initialization.
The five selected checks cover schema contract, SQLite quick-check, foreign
keys, identity continuity and event-chain tail, with fixed time/row/byte limits.
It does not run provider/network checks or the complete deep registry. The output
marks this scope and omits private payloads/exception text. Existing live evidence
and lifecycle are unchanged, including when a real schema trigger is damaged.
A successful snapshot diagnosis does not clear a finding on the running instance.
Resolve the cause and let its owned controller complete the required audit.

The same-file commit is compatible with verified legacy sidecars on read.
Rollback to older writers needs coordinated handling of evidence and runtime
state: an old writer can rewrite a new envelope without updating its marker.
New readers will reject that mismatch rather than treat an old green report
as current evidence. Do not edit checksums or remove findings to force readiness.

## Verified recovery while manually paused or sleeping

A changed or rebuilt registry cannot reuse the previous green report as proof
that new checks passed. Startup-only coverage leaves deep-only checks pending;
incomplete or corrupt results retain quarantine until the required evidence is
complete and clean. Tests advance an injected clock through these stages rather
than relying on scheduler delays or clearing the pending flag by hand.

After a clean report removes that integrity quarantine, a paused runtime regains
its management control lane while ordinary admission remains closed. Lifecycle
and admission epoch are unchanged; only an authenticated operator's normal resume
control can return a manually paused subject to active work. Old operation leases
remain invalid. Recovery is bound to the observed admission epoch; a newer
quarantine or invalidation prevents that older observation from clearing it.
A verified sleeping runtime can likewise continue its existing sleep protocol
without enabling ordinary cognition early.

This recovery does not clear a migration fence, reopen a draining runtime, bypass
ownership, or treat an unavailable/incomplete/corrupt result as clean. It retains
the existing `off`, `alert` and `pause` policy meanings. Known findings and the
report's actual registered coverage remain visible.

## Delayed startup recovery failures

When startup waits for integrity evidence, runtime admission remains closed
through the final recovery, including policy synchronization and cognition
bootstrap. Confirmed transient SQLite contention or temporary OS resource
errors drain the runtime and return a nonzero exit after releasing ownership.
The existing service restart delay and start limit govern a fresh process's
recovery attempt.

Other recovery failures keep the process in quarantine for operator review.
The liveness and readiness endpoints remain available, including authenticated
readiness. Readiness reports `integrity_boot_recovery_review_required`. The
service journal records the exception type. Resolve the underlying cause before
restarting the service to run startup recovery again.
