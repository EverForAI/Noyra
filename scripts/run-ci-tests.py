#!/usr/bin/env python3
"""Run the complete pytest selection in bounded processes and combine coverage.

Every worker collects the same suite. Acceptance requires identical inventories
and exactly one assignment per collected node ID. No dependency/plugin is added;
the partition hook is loaded explicitly only in these worker processes.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from io import TextIOWrapper
from pathlib import Path
from typing import TextIO

ROOT = Path(__file__).resolve().parents[1]


def sanitize_git_config_environment(environment: dict[str, str]) -> None:
    """Drop indexed Git overrides that cannot survive Windows env serialization.

    Desktop hosts can inject GIT_CONFIG_COUNT/KEY_n/VALUE_n for their own Git
    traffic. Windows may expose an empty VALUE_n to Python but omit it from the
    child process environment, making every spawned Git command fail before it
    can use its own repository configuration. Test workers are hermetic and do
    not need host credential helpers, so remove the malformed indexed block.
    """
    raw_count = environment.get("GIT_CONFIG_COUNT")
    if raw_count is None:
        return
    try:
        count = int(raw_count)
    except ValueError:
        return
    if not 0 <= count <= 256:
        return
    malformed = any(
        not environment.get(f"GIT_CONFIG_KEY_{index}")
        or not environment.get(f"GIT_CONFIG_VALUE_{index}")
        for index in range(count)
    )
    if not malformed:
        return
    environment.pop("GIT_CONFIG_COUNT", None)
    for name in tuple(environment):
        if re.fullmatch(r"GIT_CONFIG_(?:KEY|VALUE)_\d+", name):
            environment.pop(name, None)


def verify_manifests(folder: Path, count: int) -> int:
    universe: list[str] | None = None
    assigned: list[str] = []
    for index in range(count):
        payload = json.loads((folder / f"shard-{index}.json").read_text(encoding="utf-8"))
        if payload["index"] != index or payload["count"] != count:
            raise ValueError("CI shard identity mismatch")
        all_ids, selected = payload["all"], payload["selected"]
        if not all_ids or all_ids != sorted(set(all_ids)):
            raise ValueError("CI collection is empty or has duplicate node IDs")
        if not selected or selected != sorted(set(selected)):
            raise ValueError("CI shard is empty or has duplicate node IDs")
        if universe is None:
            universe = all_ids
        elif all_ids != universe:
            raise ValueError("CI workers collected different inventories")
        assigned.extend(selected)
    if sorted(assigned) != universe:
        raise ValueError("CI partition omitted or duplicated collected tests")
    return len(assigned)


def read_progress(folder: Path, count: int) -> list[dict[str, int | bool | None]]:
    """Read aggregate counters only; test IDs never enter progress output."""
    now = time.time()
    progress = []
    for index in range(count):
        try:
            data = json.loads((folder / f"shard-{index}.progress.json").read_text(encoding="utf-8"))
            if (
                not isinstance(data, dict)
                or type(data.get("shard")) is not int
                or type(data.get("shards")) is not int
                or data["shard"] != index
                or data["shards"] != count
            ):
                raise ValueError("progress identity mismatch")
            counts = {
                key: data.get(key) for key in ("total", "completed", "passed", "failed", "skipped")
            }
            if any(type(value) is not int or value < 0 for value in counts.values()):
                raise ValueError("invalid progress count")
            if counts["completed"] > counts["total"]:
                raise ValueError("completed tests exceed total")
            if sum(counts[key] for key in ("passed", "failed", "skipped")) != counts["completed"]:
                raise ValueError("inconsistent progress result counts")
            active_since = data.get("active_since")
            updated = data.get("updated_at")
            if (
                type(updated) is not int
                or updated < 0
                or (
                    active_since is not None
                    and (
                        type(active_since) not in (int, float)
                        or not 0 <= active_since <= updated + 1
                    )
                )
            ):
                raise ValueError("invalid progress timestamp")
            age = max(0, int(now - active_since)) if active_since is not None else None
            progress.append(
                {
                    "shard": index,
                    "available": True,
                    **counts,
                    "active": age is not None,
                    "active_seconds": age,
                    "snapshot_age_seconds": max(0, int(now) - updated),
                }
            )
        except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
            # Never present a locked/missing snapshot as a reset to zero tests.
            progress.append({"shard": index, "available": False})
    return progress


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, choices=(1, 2), default=2)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument(
        "--temp-root",
        type=Path,
        help="short, isolated parent for worker temp/bytecode (useful on Windows)",
    )
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    pytest_args = args.pytest_args
    if pytest_args[:1] == ["--"]:
        pytest_args = pytest_args[1:]
    # Pytest clears an explicit base before use. Never share a caller's
    # directory between workers or risk removing existing evidence.
    if any(arg.split("=", 1)[0] == "--basetemp" for arg in pytest_args):
        parser.error("use --temp-root before -- instead of passing --basetemp to pytest")
    parent = args.output_dir or Path(os.environ.get("RUNNER_TEMP", tempfile.gettempdir()))
    parent.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix="noyra-ci-", dir=parent)).resolve()
    print(f"CI test evidence: {folder}", flush=True)
    scratch_parent = parent
    if args.temp_root is not None:
        scratch_parent = args.temp_root.expanduser().resolve()
        scratch_parent.mkdir(parents=True, exist_ok=True)
    scratch_run = Path(tempfile.mkdtemp(prefix="nw-", dir=scratch_parent)).resolve()
    print(f"CI test scratch: {scratch_run}", flush=True)
    processes: list[subprocess.Popen[bytes]] = []
    logs: list[TextIO] = []
    codes: list[int] = []
    try:
        for index in range(args.workers):
            scratch = scratch_run / f"tmp-{index}"
            scratch.mkdir()
            environment = dict(os.environ)
            sanitize_git_config_environment(environment)
            environment.update(
                PYTHONPATH=os.pathsep.join(
                    (str(ROOT / "tests"), str(ROOT / "src"), environment.get("PYTHONPATH", ""))
                ),
                TEMP=str(scratch),
                TMP=str(scratch),
                TMPDIR=str(scratch),
                # Warm bytecode avoids reparsing the full application in
                # spawned deadline-bounded readers; keep it inside this shard.
                PYTHONDONTWRITEBYTECODE="",
                PYTHONPYCACHEPREFIX=str(scratch / "pycache"),
                PYTHONUTF8="1",
                PYTHONIOENCODING="utf-8",
                # Use an explicit, reproducible plugin set in CI and developer
                # shells that disable automatic plugin discovery.
                PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
                COVERAGE_FILE=str(folder / f".coverage.{index}"),
            )
            log = (folder / f"shard-{index}.log").open("w", encoding="utf-8")
            logs.append(log)
            processes.append(
                subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "pytest",
                        "-p",
                        "pytest_cov.plugin",
                        "-p",
                        "pytest_asyncio.plugin",
                        "-p",
                        "support.ci_shard",
                        f"--ci-shard-index={index}",
                        f"--ci-shard-count={args.workers}",
                        f"--ci-shard-manifest={folder / f'shard-{index}.json'}",
                        # Pytest's default pytest-of-<user>/pytest-N nesting
                        # is long enough to break deep Windows service paths.
                        # Each worker owns a fresh, isolated run-local base.
                        "--basetemp",
                        str(scratch / "pytest"),
                        "--cov=noyra",
                        "--cov-report=",
                        "-p",
                        "no:cacheprovider",
                        *pytest_args,
                    ],
                    cwd=ROOT,
                    env=environment,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
            )
        started = time.monotonic()
        next_report = time.monotonic() + 60
        while any(process.poll() is None for process in processes):
            if time.monotonic() >= next_report:
                progress = read_progress(folder, args.workers)
                elapsed = int(time.monotonic() - started)
                summary = json.dumps(progress, separators=(",", ":"))
                print(f"CI shard progress after {elapsed}s: {summary}", flush=True)
                next_report = time.monotonic() + 60
            time.sleep(1)
        codes = [process.wait() for process in processes]
        final = json.dumps(read_progress(folder, args.workers), separators=(",", ":"))
        print(f"CI shard final progress: {final}", flush=True)
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        for worker_log in logs:
            worker_log.close()
    for index, code in enumerate(codes):
        print(f"\n=== CI shard {index}: exit {code} ===", flush=True)
        print((folder / f"shard-{index}.log").read_text(encoding="utf-8", errors="replace"))
    try:
        total = verify_manifests(folder, args.workers)
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"CI inventory verification failed: {error}", file=sys.stderr)
        return 1
    print(f"CI inventory verified: {total} tests assigned exactly once", flush=True)
    # Require every coverage file explicitly: combine otherwise only warns and
    # skips unreadable files, which must never look like full-suite coverage.
    from coverage import CoverageData

    for index in range(args.workers):
        data = CoverageData(basename=str(folder / f".coverage.{index}"))
        data.read()
        if not data.measured_files():
            print(f"Missing coverage data from CI shard {index}", file=sys.stderr)
            return 1
    environment = dict(os.environ, COVERAGE_FILE=str(folder / ".coverage"))
    merged = subprocess.run(
        [sys.executable, "-m", "coverage", "combine", "--keep", str(folder)],
        cwd=ROOT,
        env=environment,
        check=False,
    )
    if merged.returncode:
        return 1
    report = subprocess.run(
        [sys.executable, "-m", "coverage", "report", "--show-missing"],
        cwd=ROOT,
        env=environment,
        check=False,
    )
    return int(any(codes) or report.returncode != 0)


if __name__ == "__main__":
    # Preserve the console encoding while keeping shard diagnostics printable.
    # The UTF-8 shard files retain the original text.
    if isinstance(sys.stdout, TextIOWrapper):
        sys.stdout.reconfigure(errors="backslashreplace")
    raise SystemExit(main())
