"""Bounded provenance and per-hypothesis checks, never publisher authentication.

Untrusted page text can indicate a dependency. Lack of a detected dependency
is NOT affirmative evidence of independence. Keep the raw text out of receipts.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from itertools import combinations
from typing import Any
from urllib.parse import urlsplit

from noyra.core.errors import IntegrityError
from noyra.core.types import content_hash

from .discovery import host_key

_DOI = re.compile(r"(?<![a-z0-9])10\.\d{4,9}/[-._()/:a-z0-9]+", re.I)
_FIELDS = re.compile(
    r"(?:^|[\n;|。])\s*(publisher|published by|institution|research institution|"
    r"publisher organization|发布机构|出版机构|研究机构|实验机构|source|来源|原文|"
    r"original source|original article|原始出处|转载自|原文链接|原文地址|编译自|改编自|转引自|"
    r"reprinted from|republished from|adapted from|originally published by|"
    r"article doi|study doi|论文doi|论文 doi|dataset doi|data doi|数据集doi|数据集 doi)"
    r"[ \t]*:[ \t]*([^\n;|。]{1,250})(?=$|[\n;|。])"
)
_REPRINT = re.compile(
    r"转载自|转引自|原文[链接地址]*\s*:|编译自|改编自|本文转载|"
    r"\b(?:reprinted from|republished from|adapted from|"
    r"originally (?:published|appeared) (?:by|in|on)|syndicated by)\b"
)
_WORDS = re.compile(r"[\u3400-\u9fff]|[^\W_\u3400-\u9fff]+")


def _norm(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold()


def _url(value: str) -> str:
    try:
        parts = urlsplit(value)
        if parts.scheme in ("https", "http") and parts.hostname:
            return host_key(value) + parts.path.rstrip("/")
    except ValueError:
        pass
    return ""


@dataclass(frozen=True)
class Trace:
    url: str
    organizations: frozenset[str]
    identifiers: frozenset[str]
    upstream: frozenset[str]
    shingles: frozenset[tuple[str, ...]]
    secondary: bool
    primary: bool

    def origin_keys(self) -> set[str]:
        # Bound the notebook's immutable review reason, even on metadata spam.
        keys = {content_hash(["organization", v]) for v in sorted(self.organizations)[:4]}
        keys.update(content_hash(["source", v]) for v in sorted(self.upstream)[:4])
        if self.url:
            keys.add(content_hash(["source", self.url]))
        return keys


def trace(url: str, body: str, *, truncated: bool = False) -> Trace:
    """Screen a bounded primary document. Do not fetch embedded URLs or parse prose as proof."""
    text = _norm(body[:4096])
    location = _url(_norm(url))
    organizations: set[str] = set()
    upstream: set[str] = set()
    papers: set[str] = set()
    datasets: set[str] = set()
    institutions: set[str] = set()
    secondary = bool(_REPRINT.search(text))
    for label, value in _FIELDS.findall(text):
        value = value.strip().rstrip(".,")
        if "doi" in label:
            if _DOI.fullmatch(value):
                target = datasets if label.startswith(("data", "数据")) else papers
                target.add(value)
            continue
        institution = label in ("institution", "research institution", "研究机构", "实验机构")
        if not institution and label not in (
            "publisher",
            "published by",
            "publisher organization",
            "发布机构",
            "出版机构",
        ):
            link = _url(value)
            if link and link == location:
                continue
            secondary = True
            if link:
                upstream.add(link)
                continue
        name = "".join(_WORDS.findall(value))
        if len(name) >= 3 and name not in (
            "unknown",
            "anonymous",
            "unspecified",
            "none",
            "不详",
            "未知机构",
        ):
            organizations.add(name)
            if institution:
                institutions.add(name)
    identifiers = {v.rstrip(".,;") for v in _DOI.findall(_norm(url) + " " + text)}
    tokens = _WORDS.findall(text)
    shingles = frozenset(tuple(tokens[i : i + 5]) for i in range(len(tokens) - 4))
    primary = bool(
        location
        and not secondary
        and not truncated
        and len(body) <= 4096
        and len(institutions) == 1
        and len(organizations) <= 4
        and len(papers) == len(datasets) == 1
        and papers.isdisjoint(datasets)
        and (papers | datasets) <= identifiers
        and len(identifiers) <= 16
        and len(shingles) >= 24
    )
    return Trace(
        location,
        frozenset(organizations),
        frozenset(identifiers),
        frozenset(upstream),
        shingles,
        secondary,
        primary,
    )


def overlap(left: Trace, right: Trace) -> set[str]:
    flags = set()
    if left.url and left.url.split("/")[0] == right.url.split("/")[0]:
        flags.add("same_host")
    if not left.organizations.isdisjoint(right.organizations):
        flags.add("same_organization")
    if not left.identifiers.isdisjoint(right.identifiers):
        flags.add("shared_identifier")
    if (
        left.url in right.upstream
        or right.url in left.upstream
        or not left.upstream.isdisjoint(right.upstream)
    ):
        flags.add("linked_origin")
    size = min(len(left.shingles), len(right.shingles))
    if size >= 24 and len(left.shingles & right.shingles) * 5 >= size * 4:
        flags.add("near_copy")
    return flags


def screen(traces: dict[str, Trace]) -> dict[str, Any]:
    """Freeze dependency edges and fingerprints, not the raw external labels."""
    edges = []
    for a, b in combinations(sorted(traces), 2):
        flags = overlap(traces[a], traces[b])
        if flags:
            edges.append(dict(events=[a, b], signals=sorted(flags)))
    return dict(
        format="origin-screen/v1",
        edges=edges,
        documents={
            event: dict(
                location=content_hash(t.url) if t.url else None,
                primary=t.primary,
                secondary=t.secondary,
                organizations=sorted(content_hash(v) for v in t.organizations)[:4],
                identifiers=sorted(content_hash(v) for v in t.identifiers)[:16],
                upstream=sorted(content_hash(v) for v in t.upstream)[:4],
            )
            for event, t in traces.items()
        },
    )


def _dated_result(source: dict[str, Any], reviewed_at: str) -> bool:
    """Independent literal check for unassessed world claims; never edit their stance.

    A page timestamp or the fetch date alone cannot date the measurement. Require
    a single, complete, explicitly labelled numeric result with its own ISO date.
    """
    if source["claim_assessment"] != dict(stance="supports", basis="unknown", freshness="unknown"):
        return False
    excerpt = source["excerpt"]
    if source["excerpt_truncated"]:
        excerpt = excerpt.rpartition("\n")[0]
    lines = re.findall(
        r"^(?:measurement|measured result|实测结果|测量结果)[ \t]*[:\uFF1A][ \t]*(.+)$",
        excerpt,
        re.I | re.M,
    )
    if len(lines) != 1 or lines[0].strip() != source["proposition"].strip():
        return False
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\s+(.{8,})", lines[0].strip())
    if not match or not re.search(
        r"(?<![A-Za-z0-9_])\d+(?:\.\d+)?[ \t]*(?:mm|cm|m|km|mg|kg|g|s|ms|°C|K|Hz|Pa|%|"
        r"毫米|厘米|米|千克|秒|摄氏度)(?![A-Za-z0-9_])",
        match[2],
    ):
        return False
    try:
        measured = date.fromisoformat(match[1])
        fetched = datetime.fromisoformat(source["fetched_at"])
        reviewed = datetime.fromisoformat(reviewed_at)
    except ValueError:
        return False
    return bool(
        fetched.tzinfo
        and reviewed.tzinfo
        and fetched <= reviewed
        and measured <= fetched.astimezone(UTC).date()
        and reviewed.astimezone(UTC).date() - measured <= timedelta(days=30)
    )


def _later_test(
    previous: dict[str, Any],
    current: dict[str, Any],
    finding: dict[str, Any],
    sources: dict[str, Any],
) -> bool:
    """A fresh discriminating comparison, not a search intention or mere repetition."""
    prior = {f["slot"]: f for f in previous["findings"]}
    old = prior[finding["slot"]]
    if (
        old["state"] != "provisional"
        or old["falsifier"] != finding["falsifier"]
        or not all(c["relation"] == "support" for c in old["citations"])
    ):
        return False
    when = datetime.fromisoformat(previous["reviewed_at"])
    end = datetime.fromisoformat(current["reviewed_at"])
    if not when.tzinfo or not end.tzinfo:
        return False
    for c in finding["citations"]:
        fetched = datetime.fromisoformat(sources[c["event_id"]]["fetched_at"])
        if not fetched.tzinfo or not when < fetched <= end:
            return False
    # A rival must have been specified *before* these readings. Both fresh
    # citations must speak against it, not merely be unrelated or uncertain.
    return any(
        f["slot"] != finding["slot"]
        and f["statement"].strip() == old["falsifier"].strip()
        and f["state"] == "withdrawn"
        and prior[f["slot"]]["state"] == "untested"
        and all(c["relation"] == "counter" for c in f["citations"])
        for f in current["findings"]
    )


def _screen_flags(review: dict[str, Any], sources: dict[str, Any]) -> set[str]:
    """Validate frozen coverage and cross-check fingerprint conflicts on replay.

    Only live acceptance can rebuild near-copy edges from the original bodies.
    """
    docs = review["documents"]
    if review["format"] != "origin-screen/v1" or set(docs) != set(sources):
        raise IntegrityError("invalid origin coverage")
    flags: set[str] = set()
    hosts: set[str] = set()
    for event, doc in docs.items():
        src = sources[event]
        location = _url(_norm(src["url"]))
        if src["event_id"] != event or doc["location"] != (
            content_hash(location) if location else None
        ):
            raise IntegrityError("inconsistent origin binding")
        host = location.split("/")[0]
        if host in hosts:
            flags.add("same_host")
        hosts.add(host)
        for field, limit in (("organizations", 4), ("identifiers", 16), ("upstream", 4)):
            values = doc[field]
            if (
                not isinstance(values, list)
                or len(values) > limit
                or any(
                    not isinstance(v, str) or not re.fullmatch("[a-f0-9]{64}", v) for v in values
                )
                or sorted(set(values)) != values
            ):
                raise IntegrityError("invalid origin fingerprint")
        if type(doc["primary"]) is not bool or type(doc["secondary"]) is not bool:
            raise IntegrityError("invalid attribution type")
        if doc["primary"] and (
            not host
            or doc["secondary"]
            or doc["upstream"]
            or not doc["organizations"]
            or len(doc["identifiers"]) < 2
        ):
            raise IntegrityError("incomplete primary origin")
    for a, b in combinations(docs.values(), 2):
        if set(a["organizations"]).intersection(b["organizations"]):
            flags.add("same_organization")
        if set(a["identifiers"]).intersection(b["identifiers"]):
            flags.add("shared_identifier")
    for edge in review["edges"]:
        events = edge["events"]
        if (
            len(events) != 2
            or events[0] >= events[1]
            or not set(events) <= docs.keys()
            or not edge["signals"]
            or not set(edge["signals"])
            <= {"same_host", "same_organization", "linked_origin", "near_copy", "shared_identifier"}
        ):
            raise IntegrityError("invalid origin edge")
        flags.update(edge["signals"])
    return flags


def assess(report: dict[str, Any]) -> dict[str, Any]:
    try:
        return _assess(report)
    except (ValueError, TypeError, AttributeError, LookupError, OverflowError) as exc:
        raise IntegrityError("invalid evidence review") from exc


def _assess(report: dict[str, Any]) -> dict[str, Any]:
    """Derive the strongest *scoped* level; never transfer it to another slot."""
    result: dict[str, Any] = dict(level=1, signals=[], findings=[])
    history = report["history"]
    sources = report["sources"]
    review = report.get("origin_screen")
    if review is None and history:
        return {**result, "level": None, "signals": ["legacy"]}
    if (
        report["status"] != "reviewed"
        or report["invalidated_events"]
        or any(s["issues"] for s in sources.values())
    ):
        return {**result, "signals": ["not_current"]}
    if not history or len(history) > 3 or history[-1]["findings"] != report["current_findings"]:
        raise IntegrityError("invalid evidence timeline")
    if not isinstance(review, dict) or len(sources) != 2 * len(history):
        raise IntegrityError("invalid evidence count")
    flags = _screen_flags(review, sources)
    seen: set[str] = set()
    quoted = 0
    weak = False
    statements: dict[str, str] = {}
    last_review = None
    for epoch in history:
        reviewed = datetime.fromisoformat(epoch["reviewed_at"])
        if not reviewed.tzinfo or (last_review and reviewed < last_review):
            raise IntegrityError("invalid comparison time")
        last_review = reviewed
        findings = epoch["findings"]
        slots = {f["slot"]: f["statement"] for f in findings}
        if (
            not 2 <= len(slots) == len(findings) <= 3
            or not set(slots) <= set("ABC")
            or len(set(slots.values())) != len(slots)
            or any(
                f["state"] not in ("untested", "provisional", "contested", "weakened", "withdrawn")
                or not f["statement"].strip()
                or not f["falsifier"].strip()
                for f in findings
            )
            or (statements and slots != statements)
        ):
            raise IntegrityError("invalid comparison slots")
        statements = slots
        pair = {c["event_id"] for c in findings[0]["citations"]}
        if len(pair) != 2 or seen & pair or not pair <= sources.keys():
            raise IntegrityError("invalid comparison pair")
        seen |= pair
        for event in pair:
            src = sources[event]
            fetched = datetime.fromisoformat(src["fetched_at"])
            if not fetched.tzinfo or fetched > reviewed:
                weak = True
                continue
            if src["claim_assessment"] == dict(
                stance="supports", basis="direct", freshness="current"
            ):
                continue
            if _dated_result(src, history[-1]["reviewed_at"]):
                quoted += 1
            else:
                weak = True
        for f in findings:
            if (
                len(f["citations"]) != 2
                or {c["event_id"] for c in f["citations"]} != pair
                or any(
                    c["relation"] not in ("support", "counter", "uncertain", "unrelated")
                    or sources[c["event_id"]]["revision_id"] != c["revision_id"]
                    for c in f["citations"]
                )
            ):
                raise IntegrityError("invalid evidence revision")
    if seen != sources.keys():
        raise IntegrityError("incomplete evidence comparison")
    if any(
        len({s[field] for s in sources.values()}) != len(sources)
        for field in ("source_id", "revision_id", "observation_id")
    ):
        flags.add("origin_overlap")
    if len({s["content_hash"] for s in sources.values()}) != len(sources):
        flags.add("same_content")
    if any(t["shared_origin"] or t["repeated_origin"] or t["related_origin"] for t in history):
        flags.add("origin_overlap")
    if any(d["secondary"] for d in review["documents"].values()):
        flags.add("secondary")
    if not all(d["primary"] is True for d in review["documents"].values()):
        flags.add("unconfirmed_origin")
    if sum(f["state"] == "provisional" for f in history[-1]["findings"]) > 1:
        flags.add("competing_support")
    if weak:
        flags.add("weak_claim")
    result["dated_matches"] = quoted
    base = 1 if "same_content" in flags or "near_copy" in flags else 2
    result.update(level=base, signals=sorted(flags))
    for f in history[-1]["findings"]:
        slot = f["slot"]
        chain = [next(x for x in t["findings"] if x["slot"] == slot) for t in history]
        level = base
        reasons = []
        if any(
            x["state"] in ("contested", "weakened", "withdrawn")
            or any(c["relation"] == "counter" for c in x["citations"])
            for x in chain
        ):
            reasons.append("counterevidence")
        if f["state"] != "provisional" or not all(
            c["relation"] == "support" for c in f["citations"]
        ):
            reasons.append("insufficient_support")
        if not flags and not reasons:
            level = 3
            if len(history) > 1 and _later_test(history[-2], history[-1], f, sources):
                level = 4
            else:
                reasons.append("no_discriminating_test")
        result["findings"].append(dict(slot=slot, level=level, reasons=reasons))
        result["level"] = max(level, result["level"])
    return result


def separated_pair(entries: list[dict[str, Any]]) -> bool:
    """An opt-in project check, never a report-level conclusion.

    Only full accepted archived bodies qualify: a shortened excerpt cannot
    exclude a missing attribution or a dependence outside the excerpt.
    """
    candidates = []
    for item in entries:
        if (
            item.get("excerpt_truncated") is not False
            or not item.get("url")
            or content_hash(item["excerpt"]) != item["content_hash"]
        ):
            continue
        evidence = trace(item["url"], item["excerpt"])
        if evidence.primary:
            candidates.append((item, evidence))
    return any(
        a["content_hash"] != b["content_hash"]
        and a["source_id"] != b["source_id"]
        and a["observation_id"] != b["observation_id"]
        and not overlap(left, right)
        for (a, left), (b, right) in combinations(candidates, 2)
    )
