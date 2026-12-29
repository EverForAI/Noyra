"""Bounded acquisition signals, not a publisher identity or truth assessment."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Callable
from typing import Any, TypeVar
from urllib.parse import urlsplit

_T = TypeVar("_T")


def host_key(url: str) -> str:
    return (urlsplit(url).hostname or "").rstrip(".").removeprefix("www.")


def spread_results(items: list[_T], url_of: Callable[[_T], str]) -> list[_T]:
    """Keep the best hit, then visit each host before its second URL, stably."""
    counts: Counter[str] = Counter()

    def depth(item: _T) -> int:
        host = host_key(url_of(item))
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


def discovery_policy(connection: Any, subject: str) -> tuple[str, bool]:
    """Return the optional corrective prompt and whether the baseline is established."""
    stats = exposure(connection, subject)
    if stats["observations"] < 8:
        return "", False
    if 4 * stats["largest_host"] < 3 * stats["observations"]:
        # Every eighth independent search is an opportunity, never a quota.
        # A wait does not earn another turn or repeat the optional prompt.
        searches, last_search, last_run = connection.execute(
            "SELECT count(CASE WHEN status!='waited' THEN 1 END), "
            "max(CASE WHEN status!='waited' THEN rowid END),max(rowid) "
            "FROM research_search_runs WHERE subject_id=? AND project_id IS NULL "
            "AND phase_id IS NULL",
            (subject,),
        ).fetchone()
        if searches % 8 == 7 and last_search == last_run:
            return "serendipity", True
        return "", True
    turns = connection.execute(
        "SELECT count(*) FROM research_search_runs WHERE subject_id=? AND project_id IS NULL",
        (subject,),
    ).fetchone()[0]
    return ("contrast", "primary", "adjacent")[turns % 3], True


def evidence_gaps(connection: Any, subject: str) -> list[dict[str, Any]]:
    """Bounded private reflection, never a search query or authorization."""
    from noyra.core.types import content_hash

    # Match the squared-error calculation in PredictionStore even at the
    # boundary: 0.70 squared in binary floating point is just below 0.49.
    questions = []
    for kind, query, prompt in (
        (
            "forecast",
            "SELECT prediction_id,statement FROM predictions WHERE subject_id=? "
            "AND status='resolved' "
            "AND brier_score>=0.70*0.70 ORDER BY resolved_at DESC,prediction_id LIMIT 1",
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


_UNREAD_SQL = """SELECT s.source_id,s.name,s.created_at FROM world_sources s
        JOIN world_source_revisions r
        ON r.source_id=s.source_id AND r.revision_number=s.current_revision
        WHERE s.subject_id=? AND s.status='candidate' AND s.current_revision=1
        AND r.reason IN ('autonomous api discovery; not yet read',
        'autonomous browser discovery; not yet read','autonomous model discovery; not yet read')
        AND NOT EXISTS (SELECT 1 FROM world_poll_state p WHERE p.source_id=s.source_id)
        AND NOT EXISTS (SELECT 1 FROM observations o WHERE o.source_id=s.source_id)
        AND NOT EXISTS (SELECT 1 FROM actions a WHERE a.subject_id=s.subject_id
            AND a.action_type='web_read' AND a.target=s.url)
        """


def unread_candidates(connection: Any, subject: str) -> list[tuple[str, str]]:
    # Keep both ends visible. In a long backlog, rotate the middle in
    # 16-item pages by committed research round, never by wall-clock time.
    # Only IDs and titles in the selected page leave SQLite.
    rows = connection.execute(
        "WITH eligible AS (" + _UNREAD_SQL + "), ranked AS ("
        "SELECT source_id,name,row_number() OVER (ORDER BY created_at,source_id) AS n, "
        "count(*) OVER () AS total FROM eligible), turns AS ("
        "SELECT count(*) AS turn FROM research_search_runs "
        "WHERE subject_id=? AND project_id IS NULL) "
        "SELECT source_id,name FROM ranked CROSS JOIN turns "
        "WHERE total<=32 OR n<=8 OR n>total-8 OR "
        "(n-9+total-16-(turn*16)%max(1,total-16))%max(1,total-16)<16 "
        "ORDER BY n LIMIT 32",
        (subject, subject),
    )
    return [(str(row[0]), str(row[1])) for row in rows]


def still_unread(connection: Any, subject: str, source_id: str) -> bool:
    # A prepared call must revalidate the original source, not today's shortlist.
    return (
        connection.execute(_UNREAD_SQL + " AND s.source_id=?", (subject, source_id)).fetchone()
        is not None
    )


# Lexical retrieval only. Never use these lossy features for identity or merging.
_GRAMMAR = (
    "a an the and or as at be by for has had have in is it its of on that to was were are "
    "do did does how who why can may will not but if so vs via per all any our you your "
    "what when where which would should could these their this with from about "
    "report public source sources investigate compare evidence research study data "
    "как что почему где когда или это для при чем без из на по ли "
    "que como cómo por los las una del con para les des une est dans der die das und"
)
_STOP = frozenset(_GRAMMAR.split())

# Separate rather than delete frames: never invent a bigram across their boundaries.
_FRAME = re.compile(
    r"为什么|為什麼|为何|為何|怎么样|怎麼樣|怎样|如何|什么|什麼|哪些|是否|能否|可以|"
    r"有什么|有何|关于|關於|之间|之間|以及|的|了|吗|呢|なぜ|どうして|ですか|ますか|とは"
)
_CJK = r"[\u3400-\u9fff\u3040-\u30ff\U00020000-\U0002fa1f]+"
_UNSPACED = re.compile(_CJK)
_TOKEN = re.compile(r"[^\W_]+(?:\.\d+)*")


def topic_terms(text: str) -> set[str]:
    """Extract matching signals, not a language detector or a semantic verdict."""
    normalized = _FRAME.sub(" ", unicodedata.normalize("NFKC", text).casefold())
    words: set[str] = set()
    for run in _UNSPACED.findall(normalized):
        words.update(run[i : i + 2] for i in range(len(run) - 1))
    for word in _TOKEN.findall(_UNSPACED.sub(" ", normalized)):
        if len(word) >= 2 and word not in _STOP and not word.isdecimal():
            words.add(word)
    return words


def unread_lead(rows: list[tuple[str, str]], title: str, description: str) -> str | None:
    """Rank eligible leads; preserve shortlist order on exact ties."""
    primary = topic_terms(title)
    interest = primary | topic_terms(description[:700])
    best = None
    highest = (0, 0, 0)
    for sid, name in rows:
        terms = topic_terms(name)
        overlap = terms & interest
        if len(overlap) < 2:
            continue
        score = (len(overlap & primary), len(overlap), -len(terms - interest))
        if score > highest:
            highest = score
            best = str(sid)
    return best
