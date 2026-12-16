"""Recover a missed lottery run via the existing workflow, not a second collector."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

WORKFLOW = "actions/workflows/monitor.yml"
RUNS = WORKFLOW + "/runs?per_page=100"
MAX_GAP = timedelta(hours=4, minutes=30)
COOLDOWN = timedelta(hours=2)
Api = Callable[[str, dict[str, Any] | None], dict[str, Any]]


def github(path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    # No retry on an ambiguous dispatch response: the next check reads history afresh.
    args = ["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}"]
    if payload is not None:
        args += ["--method", "POST", "--input", "-"]
    result = subprocess.run(
        args,
        text=True,
        input=json.dumps(payload) if payload is not None else None,
        stdout=subprocess.PIPE,
        check=True,
        timeout=25,
    )
    return json.loads(result.stdout) if result.stdout.strip() else {}


def live_dispatch(api: Api, run_id: int) -> bool:
    # Run listings omit inputs. This gate is skipped on dry-run, baseline and arm.
    jobs = api(f"actions/runs/{run_id}/jobs?filter=latest", None)
    if jobs["total_count"] != 1 or len(jobs["jobs"]) != 1:
        raise ValueError("Ambiguous dispatch history")
    job = jobs["jobs"][0]
    steps = {s["name"]: s["conclusion"] for s in job["steps"]}
    if job["name"] != "monitor" or job["conclusion"] != "success":
        raise ValueError("Unexpected completed job")
    if steps["Validate secrets for live run"] == "skipped":
        return False
    for name in ("Validate secrets for live run", "Execute monitor", "Persist monitor state"):
        if steps[name] != "success":
            raise ValueError("Could not confirm production mode")
    return True


def guard(api: Api, now: datetime) -> str:
    workflow = api(WORKFLOW, None)
    if workflow["state"] != "active" or workflow["path"] != ".github/workflows/monitor.yml":
        return "Inactive or unexpected workflow"
    history = api(RUNS, None)
    rows = history["workflow_runs"]
    if not rows or len(rows) != min(100, history["total_count"]):
        raise ValueError("Missing or incomplete monitor history")
    if any(row["status"] != "completed" for row in rows):
        return "Monitor already pending or running"

    # Look at completion, not when Actions originally queued a delayed job.
    # Limit dispatch detail reads to successes newer than the last known live run.
    for row in sorted(rows, key=lambda r: r["updated_at"], reverse=True):
        if row["workflow_id"] != workflow["id"] or not row["conclusion"]:
            raise ValueError("Inconsistent run metadata")
        if row["head_branch"] != "main":
            continue
        age = now - datetime.fromisoformat(row["updated_at"])
        if age < COOLDOWN:
            return "Recent monitor attempt; waiting"
        if row["conclusion"] != "success":
            continue
        if row["event"] == "workflow_dispatch":
            if not live_dispatch(api, int(row["id"])):
                continue
        elif row["event"] not in ("schedule", "push"):
            raise ValueError("Unrecognized monitor trigger")
        if age <= MAX_GAP:
            return "Live monitor is current"
        break
    else:
        raise ValueError("No verified live success in monitor history")

    # A normal schedule or another manual run may have started during the checks.
    if api(RUNS, None) != history:
        return "Monitor history changed; deferring"
    api(WORKFLOW + "/dispatches", {"ref": "main", "inputs": {"mode": "run"}})
    return "Requested one live monitor run after a gap; completion not yet verified"


if __name__ == "__main__":
    if os.environ.get("GITHUB_EVENT_NAME") != "schedule" or (
        os.environ.get("GITHUB_REF") != "refs/heads/main"
    ):
        raise SystemExit("Only scheduled checks on main may request recovery")
    print(guard(github, datetime.now(UTC)))
