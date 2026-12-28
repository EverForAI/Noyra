from __future__ import annotations

RESEARCH_TOPIC_SCHEMA = r"""
CREATE TABLE IF NOT EXISTS research_topics (
    topic_id TEXT PRIMARY KEY,
    subject_id TEXT NOT NULL REFERENCES subject_identity(subject_id),
    fingerprint TEXT NOT NULL,
    question TEXT NOT NULL,
    normalized_question TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN (
        'discovered','gathering','candidate','proposed','accepted','deferred',
        'active','paused','evolving','completed','withdrawn')),
    maturity REAL NOT NULL CHECK(maturity>=0 AND maturity<=1),
    novelty REAL NOT NULL CHECK(novelty>=0 AND novelty<=1),
    testability REAL NOT NULL CHECK(testability>=0 AND testability<=1),
    information_gain REAL NOT NULL CHECK(information_gain>=0 AND information_gain<=1),
    resource_cost REAL NOT NULL CHECK(resource_cost>=0 AND resource_cost<=1),
    conflict_score REAL NOT NULL CHECK(conflict_score>=0 AND conflict_score<=1),
    source_count INTEGER NOT NULL CHECK(source_count>=0),
    hypothesis_count INTEGER NOT NULL CHECK(hypothesis_count>=0),
    current_revision INTEGER NOT NULL CHECK(current_revision>0),
    state_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(subject_id,fingerprint)
);
CREATE INDEX IF NOT EXISTS idx_research_topics_subject_status
 ON research_topics(subject_id,status,updated_at DESC,topic_id);
CREATE TABLE IF NOT EXISTS research_topic_revisions (
    revision_id TEXT PRIMARY KEY,
    topic_id TEXT NOT NULL REFERENCES research_topics(topic_id),
    subject_id TEXT NOT NULL REFERENCES subject_identity(subject_id),
    revision_number INTEGER NOT NULL CHECK(revision_number>0),
    status TEXT NOT NULL,
    question TEXT NOT NULL,
    maturity REAL NOT NULL CHECK(maturity>=0 AND maturity<=1),
    novelty REAL NOT NULL CHECK(novelty>=0 AND novelty<=1),
    testability REAL NOT NULL CHECK(testability>=0 AND testability<=1),
    information_gain REAL NOT NULL CHECK(information_gain>=0 AND information_gain<=1),
    resource_cost REAL NOT NULL CHECK(resource_cost>=0 AND resource_cost<=1),
    conflict_score REAL NOT NULL CHECK(conflict_score>=0 AND conflict_score<=1),
    source_count INTEGER NOT NULL CHECK(source_count>=0),
    hypothesis_count INTEGER NOT NULL CHECK(hypothesis_count>=0),
    reason TEXT NOT NULL,
    state_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(topic_id,revision_number)
);
CREATE INDEX IF NOT EXISTS idx_research_topic_revisions_topic
 ON research_topic_revisions(topic_id,revision_number);
CREATE TABLE IF NOT EXISTS research_topic_links (
    link_id TEXT PRIMARY KEY,
    topic_id TEXT NOT NULL REFERENCES research_topics(topic_id),
    subject_id TEXT NOT NULL REFERENCES subject_identity(subject_id),
    link_type TEXT NOT NULL CHECK(link_type IN (
        'agenda','observation','claim','hypothesis','goal','thought')),
    target_id TEXT NOT NULL,
    relation TEXT NOT NULL CHECK(length(trim(relation)) BETWEEN 1 AND 128),
    created_at TEXT NOT NULL,
    UNIQUE(topic_id,link_type,target_id,relation)
);
CREATE INDEX IF NOT EXISTS idx_research_topic_links_target
 ON research_topic_links(subject_id,link_type,target_id);
CREATE TRIGGER IF NOT EXISTS prevent_research_topic_revision_update
BEFORE UPDATE ON research_topic_revisions BEGIN
 SELECT RAISE(ABORT,'research topic revisions are append-only'); END;
CREATE TRIGGER IF NOT EXISTS prevent_research_topic_revision_delete
BEFORE DELETE ON research_topic_revisions BEGIN
 SELECT RAISE(ABORT,'research topic revisions are append-only'); END;
CREATE TRIGGER IF NOT EXISTS prevent_research_topic_link_update
BEFORE UPDATE ON research_topic_links BEGIN
 SELECT RAISE(ABORT,'research topic links are append-only'); END;
CREATE TRIGGER IF NOT EXISTS prevent_research_topic_link_delete
BEFORE DELETE ON research_topic_links BEGIN
 SELECT RAISE(ABORT,'research topic links are append-only'); END;
"""
