"""Bounded acquisition signals, not a publisher identity or truth assessment."""

from __future__ import annotations

from collections import Counter
from typing import Any
from urllib.parse import urlsplit

from noyra.research import SearchResult


def host_key(url: str) -> str:
    return (urlsplit(url).hostname or "").rstrip(".").removeprefix("www.")


def spread_results(
    items: list[tuple[str, SearchResult, str]],
) -> list[tuple[str, SearchResult, str]]:
    """Keep the best hit, then visit each host before its second URL, stably."""
    counts: Counter[str] = Counter()

    def depth(item: tuple[str, SearchResult, str]) -> int:
        host = host_key(item[0])
        counts[host] += 1
        return counts[host]

    return sorted(items, key=depth)


def exposure(connection: Any, subject: str) -> dict[str, int]:
    rows = connection.execute(
        "SELECT w.url,w.source_type,o.content_hash,o.status FROM observations o "
        "JOIN world_sources w ON w.source_id=o.source_id AND w.subject_id=o.subject_id "
        "WHERE o.subject_id=? ORDER BY o.rowid DESC LIMIT 64",
        (subject,),
    ).fetchall()
    hosts = Counter(host_key(row[0]) for row in rows)
    clean = [row for row in rows if row[3] == "analyzed"]
    analyzed_hosts = Counter(host_key(row[0]) for row in clean)
    return dict(
        observations=len(rows),
        hosts=len(hosts),
        largest_host=max(hosts.values(), default=0),
        feed_items=sum(row[1] in ("rss", "atom") for row in rows),
        analyzed=len(clean),
        analyzed_hosts=len(analyzed_hosts),
        dominant_analyzed=max(analyzed_hosts.values(), default=0),
        distinct_analyzed_content=len({row[2] for row in clean}),
    )


def discovery_mode(connection: Any, subject: str) -> str:
    stats = exposure(connection, subject)
    if stats["observations"] < 8 or 4 * stats["largest_host"] < 3 * stats["observations"]:
        return ""
    turns = connection.execute(
        "SELECT count(*) FROM research_search_runs WHERE subject_id=? AND project_id IS NULL",
        (subject,),
    ).fetchone()[0]
    return ("contrast", "primary", "adjacent")[turns % 3]


def evidence_gaps(connection: Any, subject: str) -> list[dict[str, Any]]:
    """Bounded private reflection, never a search query or authorization."""
    from noyra.core.types import content_hash

    questions = []
    for kind, query, prompt in (
        (
            "forecast",
            "SELECT prediction_id,statement FROM predictions WHERE subject_id=? "
            "AND status='resolved' "
            "AND brier_score>=0.49 ORDER BY resolved_at DESC,prediction_id LIMIT 1",
            "A forecast was substantially off. Which assumption needs checking?",
        ),
        (
            "dispute",
            "SELECT claim_id,proposition FROM world_claims WHERE subject_id=? "
            "AND status='contested' ORDER BY updated_at DESC,claim_id LIMIT 1",
            "What independent observation would settle this disputed claim?",
        ),
    ):
        row = connection.execute(query, (subject,)).fetchone()
        if row:
            questions.append(
                dict(
                    source_type="question",
                    source_id=content_hash([subject, kind, row[0]]),
                    topic=f"{prompt} Untrusted historical statement: {row[1][:240]}",
                    urgency=0.52,
                    novelty=0.65,
                    emotional_weight=0.15,
                )
            )
    return questions


def low_yield_sources(connection: Any, subject: str) -> set[str]:
    # Same-source duplicates never enter observations. Count later copies
    # across different sources, not missing forecasts or an absence of goals.
    rows = connection.execute(
        "SELECT source_id,content_hash FROM observations WHERE subject_id=? "
        "AND status='analyzed' ORDER BY rowid DESC LIMIT 64",
        (subject,),
    ).fetchall()
    first: dict[str, str] = {}
    copies: dict[str, list[bool]] = {}
    for source, digest in reversed(rows):
        copies.setdefault(source, []).append(first.setdefault(digest, source) != source)
    return {source for source, samples in copies.items() if sum(samples[-6:]) >= 4}


def unread_lead(connection: Any, subject: str, title: str, description: str) -> str | None:
    """Choose at most one previously discovered page related to the current interest."""
    import re

    def terms(text: str) -> set[str]:
        words = set(re.findall(r"[a-z0-9]{4,}", text.casefold())) - {
            "this",
            "that",
            "with",
            "from",
            "about",
            "report",
            "public",
            "source",
            "evidence",
            "research",
            "study",
            "data",
        }
        for run in re.findall(r"[\u4e00-\u9fff]+", text):
            words.update(run[i : i + 2] for i in range(len(run) - 1))
        return words

    interest = terms(title + " " + description[:700])
    rows = connection.execute(
        """SELECT s.source_id,s.name FROM world_sources s JOIN world_source_revisions r
        ON r.source_id=s.source_id AND r.revision_number=s.current_revision
        WHERE s.subject_id=? AND s.status='candidate' AND s.current_revision=1
        AND r.reason IN ('autonomous api discovery; not yet read',
        'autonomous browser discovery; not yet read','autonomous model discovery; not yet read')
        AND NOT EXISTS (SELECT 1 FROM world_poll_state p WHERE p.source_id=s.source_id)
        AND NOT EXISTS (SELECT 1 FROM observations o WHERE o.source_id=s.source_id)
        AND NOT EXISTS (SELECT 1 FROM actions a WHERE a.subject_id=s.subject_id
            AND a.action_type='web_read' AND a.target=s.url)
        ORDER BY s.created_at,s.source_id LIMIT 32""",
        (subject,),
    )
    for sid, name in rows:
        if len(terms(name) & interest) >= 2:
            return str(sid)
    return None
