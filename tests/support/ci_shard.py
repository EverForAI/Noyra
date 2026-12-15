"""Explicit CI-only pytest partitioning; normal pytest runs never load this plugin."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest


def shard_index(nodeid: str, count: int) -> int:
    return int.from_bytes(hashlib.sha256(nodeid.encode("utf-8")).digest()[:8], "big") % count


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--ci-shard-index", type=int, required=True)
    parser.addoption("--ci-shard-count", type=int, required=True)
    parser.addoption("--ci-shard-manifest", type=Path, required=True)


_manifest: Path | None = None
_shard_index = 0
_shard_count = 1
_total = 0
_finished: set[str] = set()
_failed: set[str] = set()
_skipped: set[str] = set()
_active_since: float | None = None


def _replace_progress(temporary: Path, target: Path) -> None:
    import os
    import time

    # The parent runner reads this file while polling. On Windows an open reader
    # can briefly deny replacement; progress is telemetry, not a test outcome.
    # Retry short sharing violations, then retain the last valid snapshot rather
    # than aborting the shard and losing its final test/coverage results.
    delays = (0.01, 0.02, 0.04, 0.08, 0.16, 0.32)
    for attempt, delay in enumerate(delays):
        try:
            os.replace(temporary, target)
            return
        except PermissionError:
            if attempt == len(delays) - 1:
                return
            time.sleep(delay)


def _write_progress() -> None:
    if _manifest is None:
        return
    import os
    import time

    completed = len(_finished)
    payload = {
        "shard": _shard_index,
        "shards": _shard_count,
        "total": _total,
        "completed": completed,
        "passed": completed - len(_failed) - len(_skipped),
        "failed": len(_failed),
        "skipped": len(_skipped),
        "active_since": _active_since,
        "updated_at": int(time.time()),
    }
    temporary = _manifest.with_suffix(".progress.tmp")
    target = _manifest.with_suffix(".progress.json")
    temporary.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    # The parent runner reads this file while polling. On Windows an open reader
    # can briefly deny replacement; progress is telemetry, not a test outcome.
    # Retry short sharing violations, then keep the last valid snapshot rather
    # than aborting the shard and discarding coverage/results.
    for attempt, delay in enumerate((0.01, 0.02, 0.04, 0.08, 0.16, 0.32)):
        try:
            os.replace(temporary, target)
            return
        except PermissionError:
            if attempt == 5:
                return
            time.sleep(delay)


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    index = int(config.getoption("ci_shard_index"))
    count = int(config.getoption("ci_shard_count"))
    if count < 1 or not 0 <= index < count:
        raise pytest.UsageError("invalid CI shard index/count")
    all_ids = sorted(item.nodeid for item in items)
    if len(all_ids) != len(set(all_ids)):
        raise pytest.UsageError("duplicate collected node IDs cannot prove CI coverage")
    selected = [item for item in items if shard_index(item.nodeid, count) == index]
    deselected = [item for item in items if shard_index(item.nodeid, count) != index]
    Path(config.getoption("ci_shard_manifest")).write_text(
        json.dumps(
            {
                "index": index,
                "count": count,
                "all": all_ids,
                "selected": sorted(item.nodeid for item in selected),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    items[:] = selected
    config.hook.pytest_deselected(items=deselected)
    global _manifest, _shard_index, _shard_count, _total
    _manifest = Path(config.getoption("ci_shard_manifest"))
    _shard_index = index
    _shard_count = count
    _total = len(selected)
    _write_progress()


def pytest_runtest_logstart(nodeid: str, location: tuple[str, int, str]) -> None:
    import time

    global _active_since
    _active_since = time.time()
    _write_progress()


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if report.failed:
        _failed.add(report.nodeid)
        _skipped.discard(report.nodeid)
    elif report.skipped and report.nodeid not in _failed:
        _skipped.add(report.nodeid)


def pytest_runtest_logfinish(nodeid: str, location: tuple[str, int, str]) -> None:
    global _active_since
    _finished.add(nodeid)
    _active_since = None
    _write_progress()
