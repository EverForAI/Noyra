# Runtime, database, and recovery compatibility

Package version `0.1.0` is not a deployable-build identifier: different commits
can report the same package version. For each installation, record the full Git
commit SHA, actual database schema, and the recovery material/key generation
that belongs to that deployment. Never infer rollback safety from the package
version or matching schema numbers alone.

## Runtime and database boundary

The current source tree has package version `0.1.0` and schema ceiling `141`.
The schema ceiling and migration list are defined in
[`src/noyra/core/schema/base.py`](../../src/noyra/core/schema/base.py) and
[`src/noyra/core/schema/migrations.py`](../../src/noyra/core/schema/migrations.py).

| Runtime class | Database at startup | Upgrade and rollback boundary |
| --- | --- | --- |
| A build whose schema ceiling is `124` | A valid schema `124` database is within its ceiling; a schema `125` database is rejected as newer than the runtime. | This build must not be pointed at a database already migrated to `125`. |
| A build whose schema ceiling is `125` | A fresh database is initialized at `125`; a valid schema `124` database can migrate forward through migration `125`. | Migration `125` adds entity-creation-evidence preservation/invalidation rules and an index for private-erasure receipt lookup. Returning to a schema-`124` build after migration requires restoring a matching pre-upgrade backup; changing only the runtime pointer is not a data rollback. |
| A build whose schema ceiling is `126` | Migration `125 → 126` binds active memory search postings to stable integer document IDs. | Verify an encrypted backup before migration. Do not open the upgraded database with a `125` runtime. Restore the matching pre-upgrade image for rollback. |
| A build whose schema ceiling is `127` | Migration `126 → 127` adds bounded, subject-scoped memory planning hints. | Restore a matching encrypted pre-upgrade backup to return to 126. Restored hints are invalidated; the full planner remains authoritative. |
| A build whose schema ceiling is `128` | Migration `127 → 128` adds append-only receipt references without rewriting prior evidence. | Save an encrypted pre-upgrade backup even if delta writing is disabled. Restore that image for a 127 runtime. Disabling new writes does not remove historical references. |
| A build whose schema ceiling is `129` | Migration `128 → 129` changes the receipt insert guard for mixed tails. Existing retained seals are unchanged. | Back up before migration. Older readers cannot verify mixed receipts. Roll back with the pre-upgrade image, not a flag change. |
| A build whose schema ceiling is `130` | Migration `129 → 130` adds immutable exclusions for sparse receipt sets. Prior references and hashes stay intact. | Verify an encrypted backup before upgrading. Restore the pre-upgrade image to roll back; a flag change does not downgrade storage. |
| A build whose schema ceiling is `131` | Migration `130 → 131` installs the database-wide memory mutation fence. Tracking runs even when the optimization is off. | Verify an encrypted backup before migration. Restore the matching pre-upgrade image to roll back. |
| A build whose schema ceiling is `133` | Migration `131 → 132` adds private research topics, revision history and evidence references. `132 → 133` adds private topic lineage. Neither promotes an existing goal. | Verify an encrypted pre-upgrade backup. Rollback requires restoring that matching image, not just changing the executable. |
| A build whose schema ceiling is `138` | Versions 134–138 add revision evidence, versioned reports, reassessment decisions, deliveries and follow-up records. | Restore the pre-upgrade image with its matching executable for rollback. |
| A build whose schema ceiling is `139` | Adds one optional discovery position row per subject. No topic, identity, receipt or archived content is rewritten. Positions only guide sampling; they are not evidence. | Verify the encrypted backup before migration. Restore the matching image and executable for rollback. |
| A build whose schema ceiling is `140` | Adds subject-scoped reassessment positions and retry holds. No report, decision or historical receipt is rewritten. | Verify an encrypted backup before migration. Restore the pre-upgrade image and matching executable for rollback. |
| A build whose schema ceiling is `141` | Adds four read-path indexes for research windows and history pages. No report or receipt is rewritten. | Allow space and time for index creation. Verify an encrypted backup first; restore the matching pre-upgrade database and binary for rollback. |

These runtime classes may report package version `0.1.0`; the table therefore uses
the schema ceiling, not the package version, to distinguish them. The `124 → 125`
migration is in the current migration chain and is covered by schema/recovery
tests. The recovery-publication tests also exercise historical source/target
pairs `116 → 118`, `117 → 118`, and `124 → 125`; those tests do **not** certify
every historical runtime pair as safe for code rollback. Older schemas and
untested build pairs are not implied by this table. Review the exact candidate
SHA, migration path, and rollback requirements before each deployment.

## Recovery material is not interchangeable

| Material | Format / identity | Compatibility boundary |
| --- | --- | --- |
| Offline encrypted backup | `noyra-encrypted-backup/v1`, encrypted with a key from a separate `noyra-backup-keyring/v1` keyring; record the keyring generation and backup identity. | Restore only with the matching key material and into an absent or empty target under the deployment's required protected storage. Verify the restored database with the intended runtime before starting it. Backup-format compatibility does not make a newer schema readable by older code. See [backup and restore publication](../development/backup-restore-publication.md). |
| Online migration bundle | `noyra-migration-bundle/v1` envelope carrying `noyra-subject-state/v1`. | Used by the paired source/target migration protocol. It is not an offline rollback backup and does not replace source fencing, target proof-of-possession, target credential checks, or explicit activation approval. See [migration deployment](migration.md). |
| Registered backup for migration standby recovery | Encrypted backup plus registered recovery evidence. | Recovery admission checks the recorded schema against the recovery runtime's schema. Do not edit recorded schema metadata to force admission. |
| Automatic `.pre-migration` SQLite image | Local migration-failure recovery state. | Not a retained deployment backup and not a substitute for the matching encrypted pre-upgrade backup. |

Runtime, training, and diagnostic exports are not full subject backups. An
offline database backup may not include external archive objects, external key
references, protected configuration, or recovery credentials. Verify the
backup's actual inventory and retain the matching release and required external
state separately. Store backup keys separately from encrypted backup data and
protect both; do not place secrets in reports or logs.

## Before upgrade or rollback

1. Record the running and candidate full SHAs, source and target schema
   ceilings, backup identity, keyring generation, and required external state.
2. Verify the backup and rehearse restoration in an isolated target using the
   intended runtime. Check subject identity, genesis hash, event-chain anchor,
   schema fingerprints, database integrity, and required archive/credential
   bindings before switching service traffic.
3. If the candidate migrated the database beyond the previous runtime's
   schema ceiling, keep the service stopped for rollback. Select the matched
   pre-upgrade backup, account for writes made since that backup, restore and
   verify it, and only then start the previous runtime. Do not hand-edit schema
   metadata or point older code at a newer database.
4. Follow the applicable [Ubuntu installer procedure](ubuntu.md#updates-and-rollback)
   or platform-specific deployment procedure. A local restore rehearsal is not
   proof of host-specific durability or release acceptance.

When a change alters the schema or a supported recovery format, update this
compatibility record and the relevant deployment notes in the same change. Add
only the exact build/schema/recovery pairs that were reviewed or tested; do not
infer compatibility from `0.1.0`, a format label, or a matching schema number.

## Historical private deletion recovery

New deletion requests remain disabled. Before an offline restore, preserve the
current data root (including `privacy-deletions/`, the database and its WAL)
and the encrypted backup. Do not substitute an empty root to avoid a recovery
error: an older backup alone cannot establish later deletion history.

Boot and restore warn at 8,000 of 10,000 distinct subject/conversation pairs.
The journal is shared across subjects. A job missing a file still needs a slot;
a completed job or a marker without a surviving conversation is not disposable.
The restore limit applies to the **union** of both roots, not each separately.
For an offline inventory on a protected copy, use the installed runtime:

```python
from noyra.core import Database
from noyra.interaction.erasure import ConversationErasure

db = Database("noyra.sqlite3", initialize=False, read_only=True)
print(ConversationErasure(db).recovery_capacity())
```

Run from the copied data directory. Compare only aggregate counts over time;
this does not validate receipts or authorize publication. At the warning,
rehearse recovery into a fresh isolated target with the relevant older backups.
If capacity is exceeded, identities disagree, or evidence is unreadable, keep
service and exports stopped. Preserve both roots, investigate the discrepancy
and require a verified recovery plan before retrying. Never delete markers,
truncate jobs, raise the limit or edit completion flags to force startup.
A restart repeats the inventory; no persisted cursor skips deletion evidence.
