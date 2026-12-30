from __future__ import annotations

import runpy
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLAN = runpy.run_path(str(ROOT / "scripts/verified-merge.py"))
SHA, TREE, BASE, HEAD = (letter * 40 for letter in "abcd")


@pytest.mark.parametrize(
    "case",
    [
        "exact",
        "forced",
        "created",
        "branch",
        "before",
        "after",
        "direct",
        "octopus",
        "unmerged",
        "other_pr",
        "other_tree",
        "failed",
        "pending",
        "dispatch",
        "other_head",
        "other_workflow",
        "missing",
        "skipped",
        "partial",
    ],
)
def test_only_complete_identical_merge_reuses_ci(case: str) -> None:
    event = dict(
        ref="other" if case == "branch" else "refs/heads/main",
        forced=case == "forced",
        created=case == "created",
        before=TREE if case == "before" else BASE,
        after=HEAD if case == "after" else SHA,
    )
    commit = f"{SHA} {TREE} {BASE} {HEAD}"
    if case == "direct":
        commit = f"{SHA} {TREE} {BASE}"
    if case == "octopus":
        commit += f" {HEAD}"

    def get(path: str) -> Any:
        if path == f"commits/{SHA}/pulls":
            return [
                dict(
                    number=51,
                    merged_at=None if case == "unmerged" else "date",
                    merge_commit_sha=SHA,
                    base=dict(ref="main", sha=BASE),
                    head=dict(sha=HEAD),
                )
            ]
        if path == f"actions/workflows/ci.yml/runs?event=pull_request&head_sha={HEAD}&per_page=10":
            return dict(
                workflow_runs=[
                    dict(
                        id=123,
                        head_sha=BASE if case == "other_head" else HEAD,
                        event="workflow_dispatch" if case == "dispatch" else "pull_request",
                        path="other" if case == "other_workflow" else ".github/workflows/ci.yml",
                        status="queued" if case == "pending" else "completed",
                        conclusion="failure" if case == "failed" else "success",
                    )
                ]
            )
        assert path == "actions/runs/123/jobs?filter=latest&per_page=100"
        names = PLAN["REQUIRED"] | {
            f"tree-{52 if case == 'other_pr' else 51}-{BASE}-"
            f"{HEAD if case == 'other_tree' else TREE}"
        }
        if case == "missing":
            names.remove("test (windows-2022, 3.11)")
        return dict(
            total_count=len(names) + int(case == "partial"),
            jobs=[
                dict(
                    name=name,
                    conclusion="skipped" if case == "skipped" and name == "docker" else "success",
                )
                for name in names
            ],
        )

    assert PLAN["verified_run"](event, commit, get) == (123 if case == "exact" else None)


def test_only_push_matrix_can_be_reused() -> None:
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert ci.count("needs.validation-plan.outputs.reuse") == 1
    assert (
        "github.event_name != 'push' || needs.validation-plan.result != 'success' || "
        "needs.validation-plan.outputs.reuse != 'true'" in ci
    )
    assert "needs: [public-source, frontend, fast-quality, validation-plan, tested-tree]" in ci
    assert (
        "tree-${{ github.event.pull_request.number }}-"
        "${{ github.event.pull_request.base.sha }}-${{ needs.validation-plan.outputs.tree }}" in ci
    )


def test_api_failure_never_emits_reuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    event = tmp_path / "push.json"
    event.write_text("{}", encoding="utf-8")
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    def timeout(*args: Any) -> None:
        raise TimeoutError

    monkeypatch.setitem(PLAN["main"].__globals__, "verified_run", timeout)
    PLAN["main"]()
    assert not output.exists()
