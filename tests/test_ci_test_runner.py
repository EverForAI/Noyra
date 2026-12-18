from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType

import pytest

from support.ci_shard import shard_index

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "scripts" / "run-ci-tests.py"


def load_runner() -> ModuleType:
    spec = importlib.util.spec_from_file_location("noyra_ci_runner", RUNNER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("damage", ["none", "omitted", "duplicated", "different", "missing"])
def test_ci_inventory_cannot_accept_missing_or_duplicate_tests(tmp_path: Path, damage: str) -> None:
    first = {"index": 0, "count": 2, "all": ["a", "b"], "selected": ["a"]}
    second = {"index": 1, "count": 2, "all": ["a", "b"], "selected": ["b"]}
    if damage == "omitted":
        second["selected"] = []
    elif damage == "duplicated":
        second["selected"] = ["a"]
    elif damage == "different":
        second["all"] = ["a", "c"]
        second["selected"] = ["c"]
    (tmp_path / "shard-0.json").write_text(json.dumps(first), encoding="utf-8")
    if damage != "missing":
        (tmp_path / "shard-1.json").write_text(json.dumps(second), encoding="utf-8")
    runner = load_runner()
    if damage == "none":
        assert runner.verify_manifests(tmp_path, 2) == 2
    else:
        with pytest.raises((ValueError, OSError)):
            runner.verify_manifests(tmp_path, 2)


@pytest.mark.parametrize("fail,encoding", [(False, "utf-8"), (True, "utf-8"), (True, "gbk")])
def test_ci_runner_runs_every_test_and_propagates_worker_failure(
    tmp_path: Path, fail: bool, encoding: str
) -> None:
    # Root the synthetic suite here so node IDs are identical on both platforms.
    names: list[str] = []
    for index in range(2):
        names.extend(
            f"test_case_{number}"
            for number in range(50)
            if shard_index(f"test_sample.py::test_case_{number}", 2) == index
        )
        names = names[: (index + 1) * 2]
    assert len(names) == len(set(names)) == 4
    sample = tmp_path / "test_sample.py"
    failure_message = "intentional CI worker failure \ufffd"
    sample.write_text(
        "import os\nfrom pathlib import Path\n"
        "from noyra.core.types import content_hash\n\n"
        + "\n\n".join(
            f"def {name}(tmp_path):\n"
            "    assert tmp_path.is_relative_to(Path(os.environ['TEMP']) / 'pytest')\n"
            f"    assert len(content_hash({name!r})) == 64\n"
            + (f"    assert False, {failure_message!r}\n" if fail and i == 0 else "")
            for i, name in enumerate(names)
        ),
        encoding="utf-8",
    )
    environment = {k: v for k, v in os.environ.items() if not k.startswith("COV_CORE_")}
    # Clear ancestor pytest workers' coverage startup hooks in this nested test.
    environment.pop("COVERAGE_PROCESS_START", None)
    environment["PYTHONIOENCODING"] = encoding
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            str(RUNNER),
            "--workers",
            "2",
            "--output-dir",
            str(tmp_path / "nested" / "evidence"),
            "--temp-root",
            str(tmp_path / "short scratch"),
            "--",
            str(sample),
            "--rootdir",
            str(tmp_path),
            "-q",
            "--tb=short",
        ],
        env=environment,
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding=encoding,
        timeout=120,
    )
    assert result.returncode == int(fail), result.stdout + result.stderr
    assert f"=== CI shard 0: exit {int(fail)} ===" in result.stdout
    scratch_line = next(
        line for line in result.stdout.splitlines() if line.startswith("CI test scratch:")
    )
    scratch = Path(scratch_line.removeprefix("CI test scratch: ")).resolve()
    assert scratch.is_relative_to((tmp_path / "short scratch").resolve())
    assert "=== CI shard 1: exit 0 ===" in result.stdout
    summary = next(
        line for line in result.stdout.splitlines() if line.startswith("CI shard final progress:")
    )
    assert "test_case_" not in summary
    assert [entry["completed"] for entry in json.loads(summary.split(": ", 1)[1])] == [2, 2]
    evidence = next((tmp_path / "nested" / "evidence").glob("noyra-ci-*"))
    assert load_runner().verify_manifests(evidence, 2) == 4
    for index in range(2):
        assert (scratch / f"tmp-{index}" / "pytest").is_dir()
        progress = json.loads(
            (evidence / f"shard-{index}.progress.json").read_text(encoding="utf-8")
        )
        assert progress["completed"] == progress["total"] == 2
        assert progress["failed"] == int(fail and index == 0)
        assert progress["active_since"] is None
        assert "test_case_" not in json.dumps(progress)
    assert (evidence / ".coverage").is_file()
    assert "CI inventory verified: 4 tests assigned exactly once" in result.stdout
    if fail:
        expected = (
            failure_message if encoding == "utf-8" else r"intentional CI worker failure \ufffd"
        )
        assert expected in result.stdout
        failed_log = evidence / "shard-0.log"
        assert failure_message in failed_log.read_text(encoding="utf-8")


def test_ci_job_keeps_matrix_and_runs_fast_quality_checks_before_full_suite() -> None:
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    preflight = workflow.split("  fast-quality:", 1)[1].split("\n  test:", 1)[0]
    test_job = workflow.split("  test:", 1)[1].split("\n  docker:", 1)[0]
    assert "runs-on: ubuntu-24.04" in preflight
    assert "    needs:" not in preflight  # The preflight and full matrix start independently.
    assert 'python-version: "3.12"' in preflight
    for command in (
        "ruff check .",
        "ruff format --check .",
        "mypy src tests",
        "pip_audit -r requirements.lock --no-deps --disable-pip",
        "pip_audit -r requirements.lock -r requirements-cloud.lock --no-deps --disable-pip",
        "pip_audit -r requirements-dev.lock --no-deps --disable-pip",
    ):
        assert command in preflight
    assert "os: [ubuntu-24.04, windows-2022]" in test_job
    assert 'python-version: ["3.11", "3.12"]' in test_job
    fingerprint = test_job.index(
        "tests/test_public_archive.py::test_public_schema_has_fixed_reviewed_fingerprints"
    )
    smoke_audit = test_job.index("audit-m41.py --scope targeted --profile smoke")
    full_suite = test_job.index("python scripts/run-ci-tests.py --workers 2")
    assert fingerprint < smoke_audit < full_suite
    assert "Verify Ubuntu installer backup boundary" in test_job
    # Preserve the original per-environment checks and SBOMs; the parallel
    # preflight adds early feedback but does not replace any matrix validation.
    for command in (
        "ruff check .",
        "ruff format --check .",
        "mypy src tests",
        "pip_audit -r requirements.lock --no-deps --disable-pip",
        "pip_audit -r requirements.lock -r requirements-cloud.lock --no-deps --disable-pip",
        "pip_audit -r requirements-dev.lock --no-deps --disable-pip",
    ):
        assert command in test_job
    audit_steps = [line.strip() for line in test_job.splitlines() if "python -m pip_audit" in line]
    assert len(audit_steps) == 4
    assert sum("-f cyclonedx-json" in step for step in audit_steps) == 1
    assert "name: sbom-${{ matrix.os }}-${{ matrix.python-version }}" in test_job
    assert "fail-fast: false" in test_job


def test_incomplete_host_git_environment_is_removed_from_test_workers() -> None:
    environment = {
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "credential.helper",
        "GIT_CONFIG_VALUE_0": "",
        "GIT_CONFIG_KEY_1": "core.autocrlf",
        "GIT_CONFIG_VALUE_1": "false",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    load_runner().sanitize_git_config_environment(environment)
    assert not any(
        key == "GIT_CONFIG_COUNT"
        or key.startswith("GIT_CONFIG_KEY_")
        or key.startswith("GIT_CONFIG_VALUE_")
        for key in environment
    )
    assert environment["GIT_CONFIG_NOSYSTEM"] == "1"


def test_complete_host_git_environment_is_preserved_for_test_workers() -> None:
    environment = {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.autocrlf",
        "GIT_CONFIG_VALUE_0": "false",
    }
    load_runner().sanitize_git_config_environment(environment)
    assert environment == {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.autocrlf",
        "GIT_CONFIG_VALUE_0": "false",
    }


def test_ci_progress_replace_retries_windows_reader_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import support.ci_shard as shard

    temporary = tmp_path / "progress.tmp"
    target = tmp_path / "progress.json"
    temporary.write_text("new", encoding="utf-8")
    target.write_text("old", encoding="utf-8")
    real_replace = os.replace
    calls = 0

    def replace_with_transient_lock(
        source: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        destination: str | bytes | os.PathLike[str] | os.PathLike[bytes],
    ) -> None:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise PermissionError("simulated Windows sharing violation")
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", replace_with_transient_lock)
    monkeypatch.setattr(time, "sleep", lambda _delay: None)
    shard._replace_progress(temporary, target)
    assert calls == 3
    assert target.read_text(encoding="utf-8") == "new"
    assert not temporary.exists()


def test_ci_progress_replace_failure_keeps_valid_snapshot_and_does_not_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import support.ci_shard as shard

    temporary = tmp_path / "progress.tmp"
    target = tmp_path / "progress.json"
    temporary.write_text("new", encoding="utf-8")
    target.write_text("old", encoding="utf-8")
    attempts = 0

    def permanently_locked(
        _source: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        _destination: str | bytes | os.PathLike[str] | os.PathLike[bytes],
    ) -> None:
        nonlocal attempts
        attempts += 1
        raise PermissionError("simulated persistent Windows sharing violation")

    monkeypatch.setattr(os, "replace", permanently_locked)
    monkeypatch.setattr(time, "sleep", lambda _delay: None)
    shard._replace_progress(temporary, target)
    assert attempts == 6
    assert target.read_text(encoding="utf-8") == "old"
    assert temporary.exists()


@pytest.mark.parametrize("joined", [True, False])
def test_runner_rejects_shared_pytest_base_before_starting_workers(
    tmp_path: Path, joined: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    reserved = tmp_path / "shared"
    args = [f"--basetemp={reserved}"] if joined else ["--basetemp", str(reserved)]
    with pytest.raises(SystemExit) as exit_info:
        load_runner().main(["--output-dir", str(tmp_path / "out"), "--", *args])
    assert exit_info.value.code == 2
    assert "--temp-root" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_progress_distinguishes_slow_work_from_missing_or_corrupt_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = load_runner()
    monkeypatch.setattr(runner.time, "time", lambda: 1000.0)
    path = tmp_path / "shard-0.progress.json"
    snapshot = dict(
        shard=0,
        shards=2,
        total=9,
        completed=3,
        passed=2,
        failed=1,
        skipped=0,
        updated_at=600,
        active_since=599.5,
        nodeid="private-test-text",
    )
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    active, missing = runner.read_progress(tmp_path, 2)
    assert active["snapshot_age_seconds"] == 400 and active["active_seconds"] == 400
    assert active["available"] and active["failed"] == 1 and "private" not in str(active)
    assert missing == {"shard": 1, "available": False}
    bad: object
    for bad in (
        [],
        {**snapshot, "active_since": float("inf")},
        {**snapshot, "updated_at": True},
        {**snapshot, "completed": 10},
        {**snapshot, "shard": False},
    ):
        path.write_text(json.dumps(bad), encoding="utf-8")
        assert runner.read_progress(tmp_path, 2)[0] == {"shard": 0, "available": False}
