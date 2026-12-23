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
