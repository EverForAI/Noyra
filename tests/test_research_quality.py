"""Signals from documents are never grants or publisher credentials."""

from __future__ import annotations

import json
from typing import Any

import pytest

from noyra.cognition.execution import (
    ProjectExecutionValidationError,
    _delivery_receipt,
    delivery_rules,
)
from noyra.cognition.research_quality import assess, overlap, screen, trace
from noyra.cognition.research_report import ResearchReportStore
from noyra.core.errors import IntegrityError
from noyra.core.types import content_hash


def article(index: int) -> str:
    return (
        f"Research institution: Institute {index}\nStudy DOI: 10.400{index}/paper\n"
        f"Dataset DOI: 10.500{index}/data\n" + " ".join(f"point{index}n{n}" for n in range(40))
    )


def test_cross_site_reposts_shared_ids_and_multihop_attribution_are_not_independent() -> None:
    origin = trace("https://www.first.example/paper", article(1))
    mirror = trace(
        "https://mirror.example/news",
        "Foreword.\nOriginal source: https://FIRST.example/paper?campaign=one\n" + article(1),
    )
    rewrite = trace(
        "https://rewrite.example",
        "Adapted from: a news agency\nSource: https://mirror.example/news#intro\n" + article(2),
    )
    assert not mirror.primary and not rewrite.primary
    assert overlap(origin, mirror) >= {
        "near_copy",
        "same_organization",
        "shared_identifier",
        "linked_origin",
    }
    assert "linked_origin" in overlap(mirror, rewrite)
    frozen = screen({"a": origin, "b": mirror, "c": rewrite})
    assert frozen["documents"]["a"]["location"] in frozen["documents"]["b"]["upstream"]
    assert frozen["documents"]["b"]["location"] in frozen["documents"]["c"]["upstream"]
    assert "example" not in str(frozen) and "Institute" not in str(frozen)
    assert frozen == screen({"c": rewrite, "a": origin, "b": mirror})


@pytest.mark.parametrize(
    "other,signal",
    [
        (article(2).replace("Institute 2", "INSTITUTE-1"), "same_organization"),
        (article(2) + "\nAppendix cites 10.5001/DATA.", "shared_identifier"),
        (article(1).splitlines()[-1].replace(" ", " ,  ") + " a new ending", "near_copy"),
    ],
)
def test_different_host_cannot_override_a_dependency(other: str, signal: str) -> None:
    assert signal in overlap(
        trace("https://a.example", article(1)), trace("https://b.example", other)
    )


def test_chinese_copy_and_normalized_publisher_names() -> None:
    body = "".join(f"第{i}号浮标在同一条件下测得不同水温" for i in range(25))
    a = trace("https://a.example", "发布机构\uff1a海洋 研究院\n" + body)
    b = trace(
        "https://b.example",
        "出版机构: 海洋研究院\n导读\uff1a\n" + body.replace("条件", "条件\uff0c") + "完",
    )
    assert overlap(a, b) >= {"same_organization", "near_copy"}
    assert not a.primary and not b.primary


def test_unconfirmed_or_truncated_documents_never_qualify_by_default() -> None:
    url = "https://a.example"
    assert trace(url, article(1)).primary
    assert not trace(url, article(1), truncated=True).primary
    for body in (
        "a new report",
        article(1).replace("Institute 1", "unknown"),
        article(1).replace("10.5001/data", "10.4001/paper"),
        article(1) + "x" * 4097,
        article(1) + "\nReprinted from: https://[invalid",
        article(1) + "\n研究机构\uff1a另一个机构",
    ):
        assert not trace(url, body).primary


def _report() -> dict[str, Any]:
    history = []
    sources = {}
    traces = {}
    for epoch in (0, 1):
        citations = []
        for index in (epoch * 2, epoch * 2 + 1):
            event = f"e{index}"
            stamp = f"2026-01-0{epoch + 1}T10:00:00Z"
            body = article(index)
            traces[event] = trace(f"https://lab{index}.example", body)
            sources[event] = dict(
                event_id=event,
                url=f"https://lab{index}.example",
                observation_id=f"obs{index}",
                source_id=f"src{index}",
                revision_id=f"r{index}",
                content_hash=content_hash(body),
                issues=[],
                fetched_at=stamp,
                excerpt=body,
                excerpt_truncated=False,
                proposition="Measured rise in sea level",
                claim_assessment=dict(stance="supports", basis="direct", freshness="current"),
            )
            citations.append(dict(event_id=event, revision_id=f"r{index}"))
        rival = "Level is stable after calibration."
        history.append(
            dict(
                reviewed_at=f"2026-01-0{epoch + 1}T12:00:00Z",
                shared_origin=False,
                repeated_origin=False,
                related_origin=False,
                findings=[
                    dict(
                        slot="A",
                        statement="Level increased.",
                        state="provisional",
                        falsifier=rival,
                        citations=[dict(c, relation="support") for c in citations],
                    ),
                    dict(
                        slot="B",
                        statement=rival,
                        state="withdrawn" if epoch else "untested",
                        falsifier="Level increased.",
                        citations=[
                            dict(c, relation="counter" if epoch else "uncertain") for c in citations
                        ],
                    ),
                ],
            )
        )
    return dict(
        format="noyra-research-report/v1",
        topic_id="t",
        status="reviewed",
        history=history,
        current_findings=history[-1]["findings"],
        sources=sources,
        origin_screen=screen(traces),
        invalidated_events=[],
        search_history=[],
    )


def _seal(report: dict[str, Any]) -> dict[str, Any]:
    return {**report, "report_hash": content_hash(report)}


@pytest.mark.parametrize("state", ["contested", "weakened", "withdrawn"])
def test_older_counterevidence_cannot_be_erased_by_two_new_votes(state: str) -> None:
    report = _report()
    report["history"][0]["findings"][0]["state"] = state
    report["history"][0]["findings"][0]["citations"][0]["relation"] = "counter"
    assessment = assess(report)
    assert assessment["level"] == 2 and "counterevidence" in assessment["findings"][0]["reasons"]
    with pytest.raises(IntegrityError):
        ResearchReportStore.delivery_receipt(_seal(report), ("noyra-check/v2:evidence-level:L3:A",))


@pytest.mark.parametrize(
    "field,value",
    [
        ("basis", "indirect"),
        ("freshness", "unknown"),
        ("stance", "counters"),
        ("stance", "uncertain"),
    ],
)
def test_weak_world_assessment_cannot_be_overridden_by_the_model(field: str, value: str) -> None:
    report = _report()
    report["sources"]["e2"]["claim_assessment"][field] = value
    assert assess(report)["level"] == 2
    assert "weak_claim" in assess(report)["signals"]


@pytest.mark.parametrize("change", ["old_read", "unrelated", "moving_target", "different_rival"])
def test_repeating_support_is_not_a_predeclared_discriminating_test(change: str) -> None:
    report = _report()
    assert assess(report)["level"] == 4
    if change == "old_read":
        report["sources"]["e2"]["fetched_at"] = report["history"][0]["reviewed_at"]
    elif change == "unrelated":
        report["current_findings"][1]["citations"][0]["relation"] = "unrelated"
    elif change == "moving_target":
        report["current_findings"][0]["falsifier"] = "A new target."
    else:
        for review in report["history"]:
            review["findings"][0]["falsifier"] = "Unrelated experiment."
    assert assess(report)["level"] == 3
    with pytest.raises(IntegrityError):
        ResearchReportStore.delivery_receipt(_seal(report), ("noyra-check/v2:evidence-level:L4:A",))


def test_dated_quote_is_not_a_freshness_guess_or_an_override_of_explicit_staleness() -> None:
    report = _report()
    source = report["sources"]["e2"]
    source["claim_assessment"] = dict(stance="supports", freshness="unknown", basis="unknown")
    for date in ("2025-01-01", "2026-02-31", "2026-01-03", "2026-01-02"):
        source["proposition"] = f"{date} Measured drift was 3 mm."
        source["excerpt"] = "Measurement: " + source["proposition"]
        assert assess(report)["level"] == (4 if date == "2026-01-02" else 2)
    source["excerpt_truncated"] = True
    assert assess(report)["level"] == 2
    source["excerpt_truncated"] = False
    source["claim_assessment"]["freshness"] = "stale"
    assert assess(report)["level"] == 2
    source["claim_assessment"]["freshness"] = "unknown"
    source["excerpt"] += " Not replicated."
    assert assess(report)["level"] == 2


def test_grade_replay_is_slot_specific_and_bound_to_frozen_report() -> None:
    report = _seal(_report())
    receipt = ResearchReportStore.delivery_receipt(
        {**report, "report_id": "v"}, ("noyra-check/v2:evidence-level:L4:A",)
    )
    row = dict(
        report_id="v",
        topic_id="t",
        criteria_hash=receipt["criteria_hash"],
        acceptance_hash=receipt["acceptance_hash"],
        acceptance_json=json.dumps(receipt),
    )
    assert ResearchReportStore.checked_receipt(row, report) == receipt
    for suffix in ("L3", "L3:B", "L4:B", "L4:C", "L4:A:extra", "L5:A"):
        with pytest.raises(IntegrityError):
            ResearchReportStore.delivery_receipt(
                report, ("noyra-check/v2:evidence-level:" + suffix,)
            )
    receipt["evidence_review"]["findings"][1]["level"] = 4
    receipt.pop("acceptance_hash")
    receipt["acceptance_hash"] = content_hash(receipt)
    with pytest.raises(IntegrityError):
        ResearchReportStore.checked_receipt(
            dict(
                row, acceptance_json=json.dumps(receipt), acceptance_hash=receipt["acceptance_hash"]
            ),
            report,
        )
    report["origin_screen"]["documents"]["e2"]["primary"] = False
    with pytest.raises(IntegrityError):
        ResearchReportStore.delivery_receipt(report, ("noyra-check/v2:evidence-level:L3:A",))


def test_legacy_report_keeps_its_hash_and_only_original_criteria() -> None:
    report = _report()
    live = _seal(report)
    report.pop("origin_screen")
    old = _seal(report)
    assert ResearchReportStore._matches(old, live)
    assert not ResearchReportStore._matches(live, old)
    assert assess(old)["level"] is None
    receipt = ResearchReportStore.delivery_receipt(old, ("noyra-check/v1:distinct-content:2",))
    assert receipt["format"] == "noyra-research-delivery/v1" and "evidence_review" not in receipt
    with pytest.raises(IntegrityError):
        ResearchReportStore.delivery_receipt(old, ("noyra-check/v2:evidence-level:L2",))
    with pytest.raises(IntegrityError):
        report["history"][0]["findings"][0]["citations"][0]["revision_id"] = "wrong"
        assess(live)


def test_project_contract_is_opt_in_bound_to_accepted_readings_and_not_a_conclusion() -> None:
    entries = [
        dict(
            source_id=f"s{i}",
            observation_id=f"o{i}",
            url=f"https://lab{i}.example",
            excerpt=article(i),
            excerpt_truncated=False,
            content_hash=content_hash(article(i)),
            usable_for_research=True,
            accepted_for_research=True,
        )
        for i in range(2)
    ]
    evidence = dict(reading_archive=dict(entries=entries))
    criteria = ["unmeasured prose", "noyra-check/v2:source-separation:2"]
    receipt = _delivery_receipt("research_note", criteria, evidence, None)
    assert receipt["scope"] == "reading_evidence_not_conclusion"
    assert receipt["passed_indices"] == [1] and receipt["unmeasured_indices"] == [0]
    original = entries[1]
    for patch in (
        dict(usable_for_research=False),
        dict(accepted_for_research=False),
        dict(excerpt_truncated=True),
        dict(source_id="s0"),
        dict(content_hash="forged"),
        dict(url="https://lab0.example"),
    ):
        entries[1] = {**original, **patch}
        with pytest.raises(ProjectExecutionValidationError):
            _delivery_receipt("knowledge_collection", criteria, evidence, None)
    with pytest.raises(ValueError):
        delivery_rules("software_prototype", tuple(criteria))
    with pytest.raises(ValueError):
        delivery_rules("research_note", ("noyra-check/v2:evidence-level:L4:A",))


@pytest.mark.parametrize(
    "label", ["Adapted from", "Republished from", "原文链接", "转引自", "编译自"]
)
def test_upstream_is_compared_to_the_original_without_fetching(label: str) -> None:
    original = trace("https://lab.example/field", article(1))
    summary = trace(
        "https://digest.example", f"{label}: https://lab.example/field?ref=x\n" + article(2)
    )
    assert summary.secondary and not summary.primary
    assert "linked_origin" in overlap(original, summary)


@pytest.mark.parametrize(
    "change", ["institution", "doi", "alias", "location", "relation", "date", "edge"]
)
def test_inconsistent_screen_or_citations_do_not_qualify_even_if_resealed(change: str) -> None:
    report = _report()
    profile = report["origin_screen"]["documents"]["e1"]
    if change == "institution":
        profile["organizations"] = []
    elif change == "doi":
        profile["identifiers"].pop()
    elif change == "alias":
        report["sources"]["e1"]["event_id"] = "e0"
    elif change == "location":
        report["sources"]["e1"]["url"] = "https://lab0.example"
    elif change == "relation":
        report["history"][0]["findings"][1]["citations"][0]["relation"] = "foreign"
    elif change == "date":
        report["history"][1]["reviewed_at"] = "2025-01-01T00:00:00Z"
    else:
        report["origin_screen"]["edges"] = [dict(events=["e0", "other"], signals=["near_copy"])]
    with pytest.raises(IntegrityError):
        ResearchReportStore.delivery_receipt(_seal(report), ("noyra-check/v2:evidence-level:L3:A",))


def test_mirror_and_shared_attribution_have_different_floors() -> None:
    report = _report()
    screen_data = report["origin_screen"]
    screen_data["documents"]["e2"]["organizations"] = screen_data["documents"]["e1"][
        "organizations"
    ]
    assert assess(report)["level"] == 2
    assert "same_organization" in assess(report)["signals"]
    screen_data["edges"] = [dict(events=["e1", "e2"], signals=["near_copy"])]
    assert assess(report)["level"] == 1
    assert (
        ResearchReportStore.delivery_receipt(_seal(report), ("noyra-check/v2:evidence-level:L1",))[
            "evidence_review"
        ]["level"]
        == 1
    )
    with pytest.raises(IntegrityError):
        ResearchReportStore.delivery_receipt(_seal(report), ("noyra-check/v2:evidence-level:L2",))


def test_numeric_identifier_is_not_a_measurement_and_quote_must_still_be_recent() -> None:
    report = _report()
    source = report["sources"]["e0"]
    source["claim_assessment"] = dict(stance="supports", freshness="unknown", basis="unknown")
    source["proposition"] = "2026-01-01 Station 42 reported increased drift."
    source["excerpt"] = "Measurement: " + source["proposition"]
    assert assess(report)["level"] == 2
    source["proposition"] = "2026-01-01 Station 42 reported 5 mm drift."
    source["excerpt"] = "Measurement " + source["proposition"]
    assert assess(report)["level"] == 2
    source["excerpt"] = "Measurement: " + source["proposition"]
    assert assess(report)["level"] == 4
    report["history"][-1]["reviewed_at"] = "2026-02-15T00:00:00Z"
    assert assess(report)["level"] == 2


def test_competing_positive_explanations_do_not_both_receive_strong_support() -> None:
    report = _report()
    rival = report["current_findings"][1]
    rival["state"] = "provisional"
    for citation in rival["citations"]:
        citation["relation"] = "support"
    quality = assess(report)
    assert quality["level"] == 2 and "competing_support" in quality["signals"]
    assert [f["level"] for f in quality["findings"]] == [2, 2]
