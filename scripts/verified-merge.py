"""Reuse only an identical, fully tested PR tree on a normal main merge push."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

REQUIRED = {
    "docker",
    "frontend",
    "cloud-profile",
    "fast-quality",
    "validation-plan",
    "public-source (ubuntu-24.04)",
    "public-source (windows-2022)",
    *(
        f"test ({os_name}, {version})"
        for os_name in ("ubuntu-24.04", "windows-2022")
        for version in ("3.11", "3.12")
    ),
}


def api(path: str) -> Any:
    url = f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}/{path}"
    request = Request(url, headers={"Authorization": f"Bearer {os.environ['GH_TOKEN']}"})
    with urlopen(request, timeout=10) as response:
        return json.load(response)


def verified_run(event: dict[str, Any], commit: str, get: Callable[[str], Any]) -> int | None:
    # Read the checked-out Git objects, not commit messages or branch names.
    fields = commit.split()
    if len(fields) != 4 or not all(re.fullmatch("[0-9a-f]{40}", field) for field in fields):
        return None
    sha, tree, base, head = fields
    if (
        event["ref"] != "refs/heads/main"
        or event["forced"] is not False
        or event["created"] is not False
        or event["before"] != base
        or event["after"] != sha
    ):
        return None
    prs = [
        pr
        for pr in get(f"commits/{sha}/pulls")
        if pr["merged_at"]
        and pr["merge_commit_sha"] == sha
        and pr["base"]["ref"] == "main"
        and pr["base"]["sha"] == base
        and pr["head"]["sha"] == head
    ]
    if len(prs) != 1:
        return None
    receipt = f"tree-{prs[0]['number']}-{base}-{tree}"
    runs = get(f"actions/workflows/ci.yml/runs?event=pull_request&head_sha={head}&per_page=10")[
        "workflow_runs"
    ]
    for run in runs:
        if (
            run["event"] != "pull_request"
            or run["head_sha"] != head
            or run["status"] != "completed"
            or run["conclusion"] != "success"
            or run["path"] != ".github/workflows/ci.yml"
        ):
            continue
        run_id = int(run["id"])
        result = get(f"actions/runs/{run_id}/jobs?filter=latest&per_page=100")
        jobs = result["jobs"]
        if (
            len(jobs) == result["total_count"]
            and all(job["conclusion"] == "success" for job in jobs)
            and REQUIRED | {receipt} <= {job["name"] for job in jobs}
        ):
            return run_id
        break
    return None


def main() -> None:
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        commit = subprocess.check_output(
            ["git", "show", "-s", "--format=%H %T %P", "HEAD"], text=True
        )
        run_id = verified_run(event, commit, api)
    except Exception as error:
        # Missing API access, rate limits and malformed responses all require full CI.
        print(f"Cannot verify PR evidence ({type(error).__name__}).")
        run_id = None
    if run_id:
        print(f"Reusing identical merge tree from successful quality run {run_id}.")
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
            output.write("reuse=true\n")
    else:
        print("Running the complete matrix.")


if __name__ == "__main__":
    main()
