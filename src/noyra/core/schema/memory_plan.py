"""Schema 127: disposable, bounded hints. Never a source of memory truth."""

from __future__ import annotations

MAX_PENDING = 4096


def _track(table: str, operation: str) -> str:
    refs = {"INSERT": ("NEW",), "UPDATE": ("OLD", "NEW"), "DELETE": ("OLD",)}
    body = ""
    for ref in refs[operation]:
        mid = f"{ref}.memory_id"
        owner = f"(SELECT subject_id FROM memories WHERE memory_id={mid})"
        if table == "memories":
            owner = f"{ref}.subject_id"
        condition = f"subject_id={owner} AND frozen=0"
        if operation == "UPDATE" and ref == "OLD":
            moved = "OLD.memory_id IS NOT NEW.memory_id"
            if table == "memories":
                moved += " OR OLD.subject_id IS NOT NEW.subject_id"
            condition += f" AND ({moved})"
        body += f"""
    UPDATE memory_plan_state SET sequence=sequence+1,
        overflow=MAX(overflow,pending_count>={MAX_PENDING}),
        rebuild_required=MAX(rebuild_required,pending_count>={MAX_PENDING})
        WHERE {condition};
    INSERT INTO memory_plan_dirty(subject_id,memory_id,sequence)
        SELECT subject_id,{mid},sequence FROM memory_plan_state WHERE {condition} AND overflow=0
        ON CONFLICT(subject_id,memory_id) DO UPDATE SET sequence=excluded.sequence;
"""
    return f"""
CREATE TRIGGER IF NOT EXISTS track_{table}_{operation.lower()} AFTER {operation} ON {table} BEGIN
{body}END;
"""


MIGRATION_127 = f"""
CREATE TABLE IF NOT EXISTS memory_plan_state (
    subject_id TEXT PRIMARY KEY NOT NULL REFERENCES subject_identity(subject_id) ON DELETE CASCADE,
    generation TEXT NOT NULL CHECK(length(generation)=32),
    sequence INTEGER NOT NULL DEFAULT 0 CHECK(sequence>=0),
    acknowledged INTEGER NOT NULL DEFAULT 0 CHECK(acknowledged BETWEEN 0 AND sequence),
    pending_count INTEGER NOT NULL DEFAULT 0 CHECK(pending_count BETWEEN 0 AND {MAX_PENDING}),
    rebuild_required INTEGER NOT NULL DEFAULT 1 CHECK(rebuild_required IN (0,1)),
    frozen INTEGER NOT NULL DEFAULT 0 CHECK(frozen IN (0,1)),
    overflow INTEGER NOT NULL DEFAULT 0 CHECK(overflow IN (0,1))
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS memory_plan_dirty (
    subject_id TEXT NOT NULL REFERENCES memory_plan_state(subject_id) ON DELETE CASCADE,
    memory_id TEXT NOT NULL,
    sequence INTEGER NOT NULL CHECK(sequence>0),
    PRIMARY KEY(subject_id,memory_id)
) WITHOUT ROWID;
DELETE FROM memory_plan_dirty;
DELETE FROM memory_plan_state;
INSERT INTO memory_plan_state(subject_id,generation,frozen)
    SELECT s.subject_id,hex(randomblob(16)),EXISTS(
        SELECT 1 FROM private_conversations c WHERE c.subject_id=s.subject_id
            AND c.status='deleting'
    ) FROM subject_identity s;
CREATE TRIGGER IF NOT EXISTS memory_plan_new_subject AFTER INSERT ON subject_identity BEGIN
    INSERT INTO memory_plan_state(subject_id,generation) VALUES(NEW.subject_id,hex(randomblob(16)));
END;
CREATE TRIGGER IF NOT EXISTS memory_plan_count AFTER INSERT ON memory_plan_dirty BEGIN
    UPDATE memory_plan_state SET pending_count=pending_count+1 WHERE subject_id=NEW.subject_id;
END;
CREATE TRIGGER IF NOT EXISTS memory_plan_privacy AFTER UPDATE OF status ON private_conversations
WHEN NEW.status IN ('deleting','deleted') BEGIN
    DELETE FROM memory_plan_dirty WHERE subject_id=NEW.subject_id;
    UPDATE memory_plan_state SET generation=hex(randomblob(16)),sequence=0,acknowledged=0,
        pending_count=0,overflow=0,rebuild_required=1,frozen=EXISTS(
            SELECT 1 FROM private_conversations WHERE subject_id=NEW.subject_id
                AND status='deleting'
        ) WHERE subject_id=NEW.subject_id;
END;
""" + "".join(
    _track(table, operation)
    for table in ("memories", "memory_accesses", "memory_revisions")
    for operation in ("INSERT", "UPDATE", "DELETE")
)
