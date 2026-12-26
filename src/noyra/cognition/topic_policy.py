"""Deterministic, private topic matching. Similarity alone never merges evidence."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

from .discovery import topic_terms


# Preserve term order, entities, numbers, comparators and negation. Only a small
# set of interchangeable question frames can establish equivalence.
def frame(text: str) -> str:
    text = re.sub(r"^what is the reason (?:that|why) ", "why ", text)
    text = re.sub(r"^why (?:do|does) ", "why ", text)
    text = re.sub(r"^how (?:do|does) ", "how ", text)
    return re.sub(r"^(?:为什么|为何)\s*", "为何", text)


def similarity(left: str, right: str) -> float:
    a, b = topic_terms(frame(left)), topic_terms(frame(right))
    if len(a & b) < 2:
        return 0.0
    return len(a & b) / len(a | b)


def parts(question: str) -> tuple[str, ...]:
    # Never split lists, conjunctions or alternatives within a single question.
    raw = re.split(r"(?<=[?\uff1f])\s*(?:[;\uff1b]\s*)?", question.strip())
    items = tuple(s.strip() for s in raw if s.strip())
    if not 2 <= len(items) <= 3 or any(
        not s.endswith(("?", "\uff1f")) or len(topic_terms(s)) < 2 for s in items
    ):
        return ()
    return items


def available(db: Any, version: int = 133) -> bool:
    row = db.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
    return bool(row and int(row[0]) >= version)


def neighbors(db: Any, subject: str) -> list[Any]:
    return list(
        db.execute(
            "SELECT topic_id,normalized_question,question,status,updated_at FROM research_topics "
            "WHERE subject_id=? ORDER BY updated_at DESC,topic_id LIMIT 128",
            (subject,),
        )
    )


def cooling(row: Any, now: datetime) -> bool:
    return bool(
        row["status"] == "deferred"
        and now < datetime.fromisoformat(row["updated_at"]) + timedelta(days=2)
    )


def effort(db: Any, subject: str, call: str) -> float:
    # Relative attention cost, not a financial estimate. Charge retries and use
    # reservations when metering is unavailable. The actual ledger stays authoritative.
    tokens, attempts = db.execute(
        "SELECT sum(coalesce(input_tokens,reserved_input_tokens) + "
        "coalesce(output_tokens,reserved_output_tokens)), count(*) FROM model_attempts "
        "WHERE subject_id=? AND call_id=? AND status!='cancelled'",
        (subject, call),
    ).fetchone()
    if not attempts:
        return 1.0
    return min(1.0, 0.10 + float(tokens) / 32000 + 0.12 * (int(attempts) - 1))
