"""Ordered historical migrations, collected without changing SQL or versions."""

from __future__ import annotations

from ..private_erasure_schema import MIGRATION_V120, MIGRATION_V121, MIGRATION_V124, MIGRATION_V125
from .common_knowledge_trusted_publishers import COMMON_KNOWLEDGE_TRUSTED_PUBLISHERS_SCHEMA
from .email_identity import EMAIL_IDENTITY_SCHEMA
from .memory_block_event_lineage import MEMORY_BLOCK_EVENT_LINEAGE_SCHEMA
from .memory_block_lineage import MEMORY_BLOCK_LINEAGE_SCHEMA
from .memory_plan import MIGRATION_127, MIGRATION_131
from .migrations_v002_v005 import MIGRATIONS_V002_V005
from .migrations_v006_v017 import MIGRATIONS_V006_V017
from .migrations_v018_v021 import MIGRATIONS_V018_V021
from .migrations_v022_v034 import MIGRATIONS_V022_V034
from .migrations_v035_v042 import MIGRATIONS_V035_V042
from .migrations_v043_v052 import MIGRATIONS_V043_V052
from .migrations_v053_v054 import MIGRATIONS_V053_V054
from .migrations_v055_v069 import MIGRATIONS_V055_V069
from .migrations_v070_v107 import MIGRATIONS_V070_V107
from .migrations_v132 import RESEARCH_TOPIC_SCHEMA
from .workflow_exports import WORKFLOW_EXPORT_SCHEMA
from .workflow_increments import WORKFLOW_INCREMENT_SCHEMA
from .workflow_publication_guards import WORKFLOW_PUBLICATION_GUARDS_SCHEMA
from .world_poll import WORLD_POLL_SCHEMA

MIGRATIONS: dict[int, str] = {
    **MIGRATIONS_V002_V005,
    **MIGRATIONS_V006_V017,
    **MIGRATIONS_V018_V021,
    **MIGRATIONS_V022_V034,
    **MIGRATIONS_V035_V042,
    **MIGRATIONS_V043_V052,
    **MIGRATIONS_V053_V054,
    **MIGRATIONS_V055_V069,
    **MIGRATIONS_V070_V107,
    132: RESEARCH_TOPIC_SCHEMA,
    133: r"""
CREATE TABLE IF NOT EXISTS research_topic_edges (
    subject_id TEXT NOT NULL REFERENCES subject_identity(subject_id),
    source_id TEXT NOT NULL REFERENCES research_topics(topic_id),
    target_id TEXT NOT NULL REFERENCES research_topics(topic_id),
    kind TEXT NOT NULL CHECK(kind IN ('split','merge','related')),
    reason TEXT NOT NULL CHECK(length(trim(reason)) BETWEEN 1 AND 1000),
    created_at TEXT NOT NULL,
    PRIMARY KEY(subject_id,source_id,kind,target_id),
    CHECK(source_id<>target_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_topic_single_merge
 ON research_topic_edges(source_id) WHERE kind='merge';
CREATE INDEX IF NOT EXISTS idx_topic_edge_target ON research_topic_edges(subject_id,target_id,kind);
CREATE TRIGGER IF NOT EXISTS check_topic_edge_subject BEFORE INSERT ON research_topic_edges
WHEN NOT EXISTS (SELECT 1 FROM research_topics WHERE topic_id=NEW.source_id
    AND subject_id=NEW.subject_id) OR NOT EXISTS (SELECT 1 FROM research_topics
    WHERE topic_id=NEW.target_id AND subject_id=NEW.subject_id)
BEGIN SELECT RAISE(ABORT,'invalid research topic edge'); END;
CREATE TRIGGER IF NOT EXISTS prevent_topic_edge_update BEFORE UPDATE ON research_topic_edges
BEGIN SELECT RAISE(ABORT,'research topic edges are append-only'); END;
CREATE TRIGGER IF NOT EXISTS prevent_topic_edge_delete BEFORE DELETE ON research_topic_edges
BEGIN SELECT RAISE(ABORT,'research topic edges are append-only'); END;
""",
    108: WORLD_POLL_SCHEMA,
    # v108 stays immutable: old installations must receive this guard through
    # a real additive migration, not a silently changed historical contract.
    109: """
CREATE TRIGGER IF NOT EXISTS prevent_world_feed_seen_update
BEFORE UPDATE ON world_feed_seen
BEGIN SELECT RAISE(ABORT,'world feed seen entries are immutable'); END;
""",
    110: """
CREATE INDEX IF NOT EXISTS idx_thought_agenda_revision_agenda
ON thought_agenda_revisions(agenda_id);
""",
    111: """
CREATE TABLE IF NOT EXISTS thought_round_closures (
    agenda_id TEXT NOT NULL REFERENCES thought_agenda_items(agenda_id),
    subject_id TEXT NOT NULL REFERENCES subject_identity(subject_id),
    round_number INTEGER NOT NULL CHECK(round_number >= 0),
    reason TEXT NOT NULL CHECK(reason IN ('model_failed','proposal_rejected')),
    call_evidence_json TEXT NOT NULL,
    closed_at TEXT NOT NULL,
    retry_after TEXT NOT NULL,
    state_hash TEXT NOT NULL,
    PRIMARY KEY(agenda_id,round_number)
);
CREATE INDEX IF NOT EXISTS idx_thought_round_closures_subject
    ON thought_round_closures(subject_id,agenda_id,round_number);
CREATE TRIGGER IF NOT EXISTS validate_thought_round_closure_subject
BEFORE INSERT ON thought_round_closures
WHEN NOT EXISTS(SELECT 1 FROM thought_agenda_items a WHERE a.agenda_id=NEW.agenda_id
    AND a.subject_id=NEW.subject_id)
BEGIN SELECT RAISE(ABORT,'thought round closure subject mismatch'); END;
CREATE TRIGGER IF NOT EXISTS prevent_thought_round_closure_update
BEFORE UPDATE ON thought_round_closures
BEGIN SELECT RAISE(ABORT,'thought round closures are append-only'); END;
CREATE TRIGGER IF NOT EXISTS prevent_thought_round_closure_delete
BEFORE DELETE ON thought_round_closures
BEGIN SELECT RAISE(ABORT,'thought round closures are append-only'); END;
""",
    112: """
CREATE TABLE IF NOT EXISTS autonomy_schedule_state (
    subject_id TEXT PRIMARY KEY REFERENCES subject_identity(subject_id),
    revision INTEGER NOT NULL CHECK(revision >= 1),
    state_json TEXT NOT NULL CHECK(length(state_json) <= 64000),
    state_hash TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS preserve_autonomy_schedule_subject
BEFORE UPDATE OF subject_id ON autonomy_schedule_state
WHEN NEW.subject_id IS NOT OLD.subject_id
BEGIN SELECT RAISE(ABORT,'autonomy schedule subject is immutable'); END;
""",
    113: EMAIL_IDENTITY_SCHEMA,
    114: """
CREATE INDEX IF NOT EXISTS idx_memories_subject_rank
    ON memories(subject_id,status,salience DESC,confidence DESC,updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_memories_subject_type_rank
    ON memories(subject_id,status,memory_type,salience DESC,confidence DESC,updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_workflow_checkpoints_subject_history
    ON workflow_checkpoints(subject_id,workflow_id,checkpoint_version);
""",
    115: WORKFLOW_EXPORT_SCHEMA,
    116: WORKFLOW_INCREMENT_SCHEMA,
    117: WORKFLOW_PUBLICATION_GUARDS_SCHEMA,
    118: COMMON_KNOWLEDGE_TRUSTED_PUBLISHERS_SCHEMA,
    # Keep the local runtime-observation wait sample on an ordered bounded path.
    119: """
CREATE INDEX IF NOT EXISTS idx_waiting_cognitive_subject_status_first_waited
    ON waiting_cognitive_tasks(subject_id,status,first_waited_at DESC,task_id DESC);
""",
    120: MIGRATION_V120,
    121: MIGRATION_V121,
    122: MEMORY_BLOCK_LINEAGE_SCHEMA,
    123: MEMORY_BLOCK_EVENT_LINEAGE_SCHEMA,
    124: MIGRATION_V124,
    125: MIGRATION_V125,
    # FTS rowids are independent of memories.rowid (including after VACUUM).
    # Build the locator from existing postings, not from insertion order.
    131: MIGRATION_131,
    130: """
CREATE TABLE IF NOT EXISTS memory_receipt_exclusions (
    consolidation_id TEXT NOT NULL REFERENCES memory_receipt_deltas(consolidation_id),
    source_memory_id TEXT NOT NULL REFERENCES memories(memory_id),
    PRIMARY KEY(consolidation_id,source_memory_id)
);
CREATE TRIGGER IF NOT EXISTS memory_exclusion_guard BEFORE INSERT ON memory_receipt_exclusions
BEGIN
    SELECT CASE WHEN NOT EXISTS (
        SELECT 1 FROM memory_receipt_deltas d JOIN memory_consolidation_members m
        ON m.consolidation_id=d.baseline_id AND m.source_memory_id=NEW.source_memory_id
        WHERE d.consolidation_id=NEW.consolidation_id AND m.disposition='retained'
    ) THEN RAISE(ABORT,'invalid receipt exclusion') END;
END;
CREATE TRIGGER IF NOT EXISTS memory_exclusion_update BEFORE UPDATE ON memory_receipt_exclusions
BEGIN
    SELECT RAISE(ABORT,'immutable receipt exclusion');
END;
CREATE TRIGGER IF NOT EXISTS memory_exclusion_delete BEFORE DELETE ON memory_receipt_exclusions
BEGIN
    SELECT RAISE(ABORT,'immutable receipt exclusion');
END;

DROP TRIGGER IF EXISTS memory_receipt_delta_guard;
CREATE TRIGGER IF NOT EXISTS memory_receipt_delta_guard BEFORE INSERT ON memory_receipt_deltas
BEGIN
    SELECT CASE WHEN NOT EXISTS (
        SELECT 1 FROM memory_consolidation_runs r JOIN memory_consolidation_runs b
        ON b.subject_id=r.subject_id AND b.rowid<r.rowid
        WHERE r.consolidation_id=NEW.consolidation_id AND b.consolidation_id=NEW.baseline_id
        AND r.status IN ('committed','no_change') AND b.status='no_change'
        AND r.reviewed_count<=b.reviewed_count+4096
        AND b.reviewed_count-NEW.inherited_count BETWEEN 0 AND 4096
        AND r.reviewed_count-NEW.inherited_count BETWEEN 0 AND 4096
        AND (r.reviewed_count>NEW.inherited_count OR b.reviewed_count>NEW.inherited_count)
        AND NOT EXISTS(SELECT 1 FROM memory_receipt_deltas
                       WHERE consolidation_id=b.consolidation_id)
        AND NOT EXISTS(SELECT 1 FROM memory_receipt_deltas WHERE baseline_id=r.consolidation_id)
    ) THEN RAISE(ABORT,'invalid memory receipt baseline') END;
END;
""",
    129: """
DROP TRIGGER IF EXISTS memory_receipt_delta_guard;
CREATE TRIGGER IF NOT EXISTS memory_receipt_delta_guard BEFORE INSERT ON memory_receipt_deltas
BEGIN
    SELECT CASE WHEN NOT EXISTS (
        SELECT 1 FROM memory_consolidation_runs r JOIN memory_consolidation_runs b
        ON b.subject_id=r.subject_id AND b.rowid<r.rowid
        WHERE r.consolidation_id=NEW.consolidation_id AND b.consolidation_id=NEW.baseline_id
        AND r.status IN ('committed','no_change') AND b.status='no_change'
        AND r.reviewed_count<=b.reviewed_count+4096
        AND b.reviewed_count=NEW.inherited_count AND r.reviewed_count>b.reviewed_count
        AND NOT EXISTS(SELECT 1 FROM memory_receipt_deltas
                       WHERE consolidation_id=b.consolidation_id)
        AND NOT EXISTS(SELECT 1 FROM memory_receipt_deltas WHERE baseline_id=r.consolidation_id)
    ) THEN RAISE(ABORT,'invalid memory receipt baseline') END;
END;
""",
    128: """
CREATE TABLE IF NOT EXISTS memory_receipt_deltas (
    consolidation_id TEXT PRIMARY KEY NOT NULL
        REFERENCES memory_consolidation_runs(consolidation_id),
    baseline_id TEXT NOT NULL REFERENCES memory_consolidation_runs(consolidation_id),
    inherited_count INTEGER NOT NULL CHECK(inherited_count > 0),
    evidence_hash TEXT NOT NULL CHECK(length(evidence_hash)=64),
    CHECK(consolidation_id <> baseline_id)
);
CREATE INDEX IF NOT EXISTS memory_receipt_baselines ON memory_receipt_deltas(baseline_id);
CREATE TRIGGER IF NOT EXISTS memory_receipt_delta_guard BEFORE INSERT ON memory_receipt_deltas
BEGIN
    SELECT CASE WHEN NOT EXISTS (
        SELECT 1 FROM memory_consolidation_runs r JOIN memory_consolidation_runs b
        ON b.subject_id=r.subject_id AND b.rowid<r.rowid
        WHERE r.consolidation_id=NEW.consolidation_id AND b.consolidation_id=NEW.baseline_id
        AND r.status='no_change' AND b.status='no_change'
        AND b.reviewed_count=NEW.inherited_count AND r.reviewed_count>b.reviewed_count
        AND NOT EXISTS(SELECT 1 FROM memory_receipt_deltas
                       WHERE consolidation_id=b.consolidation_id)
        AND NOT EXISTS(SELECT 1 FROM memory_receipt_deltas WHERE baseline_id=r.consolidation_id)
    ) THEN RAISE(ABORT,'invalid memory receipt baseline') END;
END;
CREATE TRIGGER IF NOT EXISTS memory_receipt_delta_update BEFORE UPDATE ON memory_receipt_deltas
BEGIN
    SELECT RAISE(ABORT,'immutable memory receipt delta');
END;
CREATE TRIGGER IF NOT EXISTS memory_receipt_delta_delete BEFORE DELETE ON memory_receipt_deltas
BEGIN
    SELECT RAISE(ABORT,'immutable memory receipt delta');
END;
""",
    127: MIGRATION_127,
    126: """
DROP TRIGGER IF EXISTS memory_fts_insert;
DROP TRIGGER IF EXISTS memory_fts_update;
DROP TRIGGER IF EXISTS memory_fts_delete;
CREATE TABLE IF NOT EXISTS memory_fts_locator (
    document_id INTEGER PRIMARY KEY,
    memory_id TEXT NOT NULL UNIQUE REFERENCES memories(memory_id) ON DELETE CASCADE
);
DELETE FROM memory_fts_locator;
INSERT INTO memory_fts_locator(document_id,memory_id)
    SELECT rowid,memory_id FROM memory_fts;
CREATE TRIGGER memory_fts_insert AFTER INSERT ON memories WHEN NEW.status='active' BEGIN
    INSERT INTO memory_fts_locator(memory_id) VALUES(NEW.memory_id);
    INSERT INTO memory_fts(rowid,memory_id,subject_id,content)
        VALUES(last_insert_rowid(),NEW.memory_id,NEW.subject_id,NEW.content);
END;
CREATE TRIGGER memory_fts_update AFTER UPDATE OF content,status ON memories BEGIN
    SELECT RAISE(ABORT,'memory search locator mismatch') WHERE OLD.status='active'
        AND NOT EXISTS (SELECT 1 FROM memory_fts_locator l JOIN memory_fts f
            ON f.rowid=l.document_id WHERE l.memory_id=OLD.memory_id
            AND f.memory_id=OLD.memory_id AND f.subject_id=OLD.subject_id);
    DELETE FROM memory_fts WHERE rowid=(SELECT document_id FROM memory_fts_locator
        WHERE memory_id=OLD.memory_id) AND memory_id=OLD.memory_id;
    DELETE FROM memory_fts_locator WHERE memory_id=OLD.memory_id;
    INSERT INTO memory_fts_locator(memory_id) SELECT NEW.memory_id WHERE NEW.status='active';
    INSERT INTO memory_fts(rowid,memory_id,subject_id,content)
        SELECT last_insert_rowid(),NEW.memory_id,NEW.subject_id,NEW.content
        WHERE NEW.status='active';
END;
CREATE TRIGGER memory_fts_delete BEFORE DELETE ON memories BEGIN
    DELETE FROM memory_fts WHERE rowid=(SELECT document_id FROM memory_fts_locator
        WHERE memory_id=OLD.memory_id) AND memory_id=OLD.memory_id;
END;
""",
    134: r"""
CREATE TABLE IF NOT EXISTS world_claim_revision_evidence (
    assessment_id TEXT PRIMARY KEY,
    subject_id TEXT NOT NULL REFERENCES subject_identity(subject_id),
    claim_id TEXT NOT NULL REFERENCES world_claims(claim_id),
    revision_id TEXT NOT NULL REFERENCES world_claim_revisions(revision_id),
    observation_id TEXT NOT NULL REFERENCES observations(observation_id),
    stance TEXT NOT NULL CHECK(stance IN ('supports','counters','uncertain')),
    basis TEXT NOT NULL CHECK(basis IN ('direct','indirect','unknown')),
    freshness TEXT NOT NULL CHECK(freshness IN ('current','stale','unknown')),
    reason TEXT NOT NULL CHECK(length(trim(reason)) BETWEEN 1 AND 2000),
    state_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(revision_id,observation_id)
);
CREATE INDEX IF NOT EXISTS idx_claim_revision_evidence_claim
 ON world_claim_revision_evidence(subject_id,claim_id,revision_id,stance);
CREATE INDEX IF NOT EXISTS idx_claim_revision_evidence_observation
 ON world_claim_revision_evidence(subject_id,observation_id);
CREATE TRIGGER IF NOT EXISTS validate_claim_revision_evidence_insert
BEFORE INSERT ON world_claim_revision_evidence BEGIN
    SELECT CASE WHEN NOT EXISTS(
        SELECT 1 FROM world_claims c JOIN world_claim_revisions r ON r.claim_id=c.claim_id
        JOIN observations o ON o.subject_id=c.subject_id
        WHERE c.claim_id=NEW.claim_id AND c.subject_id=NEW.subject_id
          AND r.revision_id=NEW.revision_id AND o.observation_id=NEW.observation_id
          AND o.subject_id=NEW.subject_id
          AND EXISTS(SELECT 1 FROM json_each(r.evidence_observation_ids_json) j
                     WHERE j.type='text' AND j.value=NEW.observation_id)
    ) THEN RAISE(ABORT,'claim evidence subject or revision mismatch') END;
END;
CREATE TRIGGER IF NOT EXISTS prevent_claim_revision_evidence_update
BEFORE UPDATE ON world_claim_revision_evidence BEGIN
 SELECT RAISE(ABORT,'claim revision evidence is append-only'); END;
CREATE TRIGGER IF NOT EXISTS prevent_claim_revision_evidence_delete
BEFORE DELETE ON world_claim_revision_evidence BEGIN
 SELECT RAISE(ABORT,'claim revision evidence is append-only'); END;
""",
    135: r"""
CREATE TABLE IF NOT EXISTS research_report_versions (
    report_id TEXT PRIMARY KEY,
    subject_id TEXT NOT NULL REFERENCES subject_identity(subject_id),
    topic_id TEXT NOT NULL REFERENCES research_topics(topic_id),
    topic_revision INTEGER NOT NULL CHECK(topic_revision>0),
    report_hash TEXT NOT NULL CHECK(length(report_hash)=64),
    report_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN (
        'reviewed','awaiting_comparison','requires_reassessment','withdrawn')),
    supersedes_report_id TEXT REFERENCES research_report_versions(report_id),
    created_at TEXT NOT NULL,
    UNIQUE(subject_id,topic_id,report_hash)
);
CREATE INDEX IF NOT EXISTS idx_research_report_versions_topic
 ON research_report_versions(subject_id,topic_id,created_at DESC,report_id);
CREATE TABLE IF NOT EXISTS research_report_reassessments (
    request_id TEXT PRIMARY KEY,
    subject_id TEXT NOT NULL REFERENCES subject_identity(subject_id),
    topic_id TEXT NOT NULL REFERENCES research_topics(topic_id),
    report_id TEXT NOT NULL REFERENCES research_report_versions(report_id),
    reason TEXT NOT NULL CHECK(length(trim(reason)) BETWEEN 1 AND 2000),
    status TEXT NOT NULL CHECK(status IN ('pending','deferred','resolved')),
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    UNIQUE(report_id,reason)
);
CREATE INDEX IF NOT EXISTS idx_research_report_reassessments_pending
 ON research_report_reassessments(subject_id,status,created_at,request_id);
CREATE TRIGGER IF NOT EXISTS prevent_research_report_version_update
BEFORE UPDATE ON research_report_versions BEGIN
 SELECT RAISE(ABORT,'research report versions are append-only'); END;
CREATE TRIGGER IF NOT EXISTS prevent_research_report_version_delete
BEFORE DELETE ON research_report_versions BEGIN
 SELECT RAISE(ABORT,'research report versions are append-only'); END;
CREATE TRIGGER IF NOT EXISTS prevent_research_report_reassessment_update
BEFORE UPDATE OF subject_id,topic_id,report_id,reason,created_at
ON research_report_reassessments BEGIN
 SELECT RAISE(ABORT,'research report reassessment provenance is immutable'); END;
CREATE TRIGGER IF NOT EXISTS prevent_research_report_reassessment_delete
BEFORE DELETE ON research_report_reassessments BEGIN
 SELECT RAISE(ABORT,'research report reassessments are append-only'); END;
""",
    141: r"""
CREATE INDEX IF NOT EXISTS idx_report_review_window
 ON research_report_versions(subject_id,julianday(created_at),report_id) WHERE status='reviewed';
CREATE INDEX IF NOT EXISTS idx_report_delivery_window
 ON research_report_deliveries(subject_id,julianday(created_at),report_id);
CREATE INDEX IF NOT EXISTS idx_topic_history_page
 ON research_topics(subject_id,updated_at DESC,topic_id);
CREATE INDEX IF NOT EXISTS idx_report_history_page
 ON research_report_versions(subject_id,topic_id);
""",
    140: r"""
CREATE TABLE IF NOT EXISTS research_reassessment_cursor (
    subject_id TEXT PRIMARY KEY REFERENCES subject_identity(subject_id),
    last_sequence INTEGER NOT NULL CHECK(last_sequence>0)
);
CREATE TABLE IF NOT EXISTS research_report_holds (
    subject_id TEXT NOT NULL REFERENCES subject_identity(subject_id),
    topic_id TEXT NOT NULL REFERENCES research_topics(topic_id),
    reason TEXT NOT NULL CHECK(reason IN ('archive_unavailable','plan_binding')),
    attempts INTEGER NOT NULL CHECK(attempts>0),
    failed_at TEXT NOT NULL,
    retry_at TEXT NOT NULL,
    PRIMARY KEY(subject_id,topic_id)
);
""",
    139: r"""
CREATE TABLE IF NOT EXISTS research_discovery_cursor (
    subject_id TEXT PRIMARY KEY REFERENCES subject_identity(subject_id),
    parents INTEGER NOT NULL CHECK(parents>=0),
    parked INTEGER NOT NULL CHECK(parked>=0),
    reviews INTEGER NOT NULL CHECK(reviews>=0),
    readings INTEGER NOT NULL CHECK(readings>=0),
    archived INTEGER NOT NULL CHECK(archived>=0),
    turn INTEGER NOT NULL CHECK(turn>=0)
);
""",
    138: r"""
CREATE TABLE IF NOT EXISTS research_report_followups (
    followup_id TEXT PRIMARY KEY,
    subject_id TEXT NOT NULL REFERENCES subject_identity(subject_id),
    report_id TEXT NOT NULL REFERENCES research_report_versions(report_id),
    question TEXT NOT NULL CHECK(length(trim(question)) BETWEEN 3 AND 2000),
    question_hash TEXT NOT NULL CHECK(length(question_hash)=64),
    status TEXT NOT NULL CHECK(status IN ('pending','admitted','deferred','abandoned')),
    topic_id TEXT REFERENCES research_topics(topic_id),
    reason TEXT,
    created_at TEXT NOT NULL,
    decided_at TEXT,
    UNIQUE(report_id,question_hash)
);
CREATE INDEX IF NOT EXISTS idx_research_report_followups_queue
 ON research_report_followups(subject_id,status,created_at,followup_id);
CREATE TRIGGER IF NOT EXISTS prevent_research_report_followup_provenance_update
 BEFORE UPDATE OF subject_id,report_id,question,question_hash,created_at
 ON research_report_followups BEGIN
 SELECT RAISE(ABORT,'research report follow-up provenance is immutable'); END;
CREATE TRIGGER IF NOT EXISTS prevent_research_report_followup_delete
 BEFORE DELETE ON research_report_followups BEGIN
 SELECT RAISE(ABORT,'research report follow-ups are append-only'); END;
""",
    137: r"""
CREATE TABLE IF NOT EXISTS research_report_deliveries (
    delivery_id TEXT PRIMARY KEY,
    subject_id TEXT NOT NULL REFERENCES subject_identity(subject_id),
    topic_id TEXT NOT NULL REFERENCES research_topics(topic_id),
    report_id TEXT NOT NULL REFERENCES research_report_versions(report_id),
    criteria_hash TEXT NOT NULL CHECK(length(criteria_hash)=64),
    acceptance_hash TEXT NOT NULL CHECK(length(acceptance_hash)=64),
    acceptance_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(report_id,criteria_hash)
);
CREATE INDEX IF NOT EXISTS idx_research_report_deliveries_topic
 ON research_report_deliveries(subject_id,topic_id,created_at,delivery_id);
CREATE TRIGGER IF NOT EXISTS prevent_research_report_delivery_update
 BEFORE UPDATE ON research_report_deliveries BEGIN
 SELECT RAISE(ABORT,'research report deliveries are append-only'); END;
CREATE TRIGGER IF NOT EXISTS prevent_research_report_delivery_delete
 BEFORE DELETE ON research_report_deliveries BEGIN
 SELECT RAISE(ABORT,'research report deliveries are append-only'); END;
""",
    136: r"""
CREATE TABLE IF NOT EXISTS research_report_cursor (
    subject_id TEXT PRIMARY KEY REFERENCES subject_identity(subject_id),
    last_topic TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_report_review_topics
 ON research_topic_links(subject_id,link_type,topic_id);
CREATE TABLE IF NOT EXISTS research_report_diffs (
    diff_id TEXT PRIMARY KEY,
    subject_id TEXT NOT NULL REFERENCES subject_identity(subject_id),
    topic_id TEXT NOT NULL REFERENCES research_topics(topic_id),
    from_report_id TEXT NOT NULL REFERENCES research_report_versions(report_id),
    to_report_id TEXT NOT NULL REFERENCES research_report_versions(report_id),
    diff_hash TEXT NOT NULL CHECK(length(diff_hash)=64),
    diff_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(from_report_id,to_report_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_report_diff_target
 ON research_report_diffs(to_report_id);
CREATE INDEX IF NOT EXISTS idx_research_report_diffs_topic
 ON research_report_diffs(subject_id,topic_id,created_at,diff_id);
CREATE TRIGGER IF NOT EXISTS prevent_research_report_diff_update
BEFORE UPDATE ON research_report_diffs BEGIN
 SELECT RAISE(ABORT,'research report diffs are append-only'); END;
CREATE TRIGGER IF NOT EXISTS prevent_research_report_diff_delete
BEFORE DELETE ON research_report_diffs BEGIN
 SELECT RAISE(ABORT,'research report diffs are append-only'); END;

CREATE TABLE IF NOT EXISTS research_report_decisions (
    sequence INTEGER PRIMARY KEY,
    request_id TEXT NOT NULL REFERENCES research_report_reassessments(request_id),
    decision TEXT NOT NULL CHECK(decision IN ('defer','select_for_research','abandon','resolve')),
    reason TEXT NOT NULL CHECK(length(trim(reason)) BETWEEN 1 AND 2000),
    context_json TEXT NOT NULL,
    decided_at TEXT NOT NULL,
    decision_hash TEXT NOT NULL UNIQUE CHECK(length(decision_hash)=64)
);
CREATE INDEX IF NOT EXISTS idx_report_decisions_request
 ON research_report_decisions(request_id,sequence);
CREATE TRIGGER IF NOT EXISTS prevent_report_decision_update
 BEFORE UPDATE ON research_report_decisions BEGIN
 SELECT RAISE(ABORT,'report decisions are append-only'); END;
CREATE TRIGGER IF NOT EXISTS prevent_report_decision_delete
 BEFORE DELETE ON research_report_decisions BEGIN
 SELECT RAISE(ABORT,'report decisions are append-only'); END;
CREATE TRIGGER IF NOT EXISTS guard_report_decision
 BEFORE INSERT ON research_report_decisions
WHEN NOT EXISTS (SELECT 1 FROM research_report_reassessments
 WHERE request_id=NEW.request_id AND status IN ('pending','deferred')) BEGIN
 SELECT RAISE(ABORT,'closed reassessment'); END;
CREATE TRIGGER IF NOT EXISTS apply_report_decision
 AFTER INSERT ON research_report_decisions BEGIN
 UPDATE research_report_reassessments SET
 status=CASE WHEN NEW.decision='defer' THEN 'deferred' ELSE 'resolved' END,
 resolved_at=CASE WHEN NEW.decision!='defer' THEN NEW.decided_at END
 WHERE request_id=NEW.request_id; END;
CREATE TRIGGER IF NOT EXISTS guard_report_queue
 BEFORE UPDATE OF request_id,status,resolved_at
ON research_report_reassessments WHEN NEW.request_id!=OLD.request_id OR NOT EXISTS (
 SELECT 1 FROM research_report_decisions d WHERE d.request_id=OLD.request_id
 AND d.sequence=(SELECT max(sequence) FROM research_report_decisions
 WHERE request_id=OLD.request_id)
 AND NEW.status=CASE WHEN d.decision='defer' THEN 'deferred' ELSE 'resolved' END
 AND NEW.resolved_at IS CASE WHEN d.decision!='defer' THEN d.decided_at END)
BEGIN SELECT RAISE(ABORT,'invalid reassessment transition'); END;
""",
}
