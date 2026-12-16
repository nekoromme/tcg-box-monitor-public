import json
import runpy
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

GUARD = runpy.run_path("scripts/monitor_schedule_guard.py")
NOW = datetime(2026, 12, 16, 0, 50, tzinfo=UTC)
WORKFLOW = "actions/workflows/monitor.yml"


def run(hours=17, event="schedule", conclusion="success", status="completed", number=513):
    return {
        "event": event,
        "conclusion": conclusion,
        "status": status,
        "id": number,
        "head_branch": "main",
        "workflow_id": 42,
        "updated_at": (NOW - timedelta(hours=hours)).isoformat(),
    }


def jobs(gate):
    return {
        "total_count": 1,
        "jobs": [
            {
                "name": "monitor",
                "conclusion": "success",
                "steps": [
                    {"name": "Validate secrets for live run", "conclusion": gate},
                    {"name": "Execute monitor", "conclusion": "success"},
                    {"name": "Persist monitor state", "conclusion": "success"},
                ],
            }
        ],
    }


class Fake:
    def __init__(self, *runs, gate="skipped"):
        self.rows = list(runs)
        self.details = jobs(gate)
        self.posts = []
        self.state = "active"
        self.concurrent = False
        self.reads = 0

    def __call__(self, path, payload):
        if payload is not None:
            self.posts.append((path, payload))
            return {}
        if path == WORKFLOW:
            return {"id": 42, "state": self.state, "path": ".github/workflows/monitor.yml"}
        if path == WORKFLOW + "/runs?per_page=100":
            self.reads += 1
            rows = self.rows.copy()
            if self.concurrent and self.reads > 1:
                rows.insert(0, run(status="queued", number=515))
            return {"workflow_runs": rows, "total_count": len(rows)}
        assert path == "actions/runs/514/jobs?filter=latest"
        return self.details


@pytest.mark.parametrize("event", ["schedule", "push", "workflow_dispatch"])
def test_stale_production_triggers_one_normal_run_not_replay(event):
    api = Fake(run(4.51, event, number=514), gate="success")
    GUARD["guard"](api, NOW)
    assert api.posts == [(WORKFLOW + "/dispatches", {"ref": "main", "inputs": {"mode": "run"}})]


@pytest.mark.parametrize(
    "status",
    [
        "pending",
        "queued",
        "requested",
        "waiting",
        "in_progress",
        "unknown",
    ],
)
def test_no_dispatch_if_active_or_unsure(status):
    api = Fake(run(status=status, number=514), run())
    GUARD["guard"](api, NOW)
    assert not api.posts


@pytest.mark.parametrize(
    "recent",
    [
        run(4.5),
        run(3, "push"),
        run(1.5, conclusion="failure"),
        run(1.5, conclusion="cancelled"),
        run(3, "workflow_dispatch", number=514),
    ],
)
def test_fresh_live_success_or_recent_attempt_suppresses_recovery(recent):
    api = Fake(recent, run(18, number=512), gate="success")
    GUARD["guard"](api, NOW)
    assert not api.posts


def test_manual_dry_run_does_not_count_as_live_success():
    api = Fake(run(3, "workflow_dispatch", number=514), run(6), gate="skipped")
    GUARD["guard"](api, NOW)
    assert len(api.posts) == 1


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [run(conclusion="failure")],
        [run(event="workflow_dispatch", number=514)],
        [run(event="other")],
        [run() | {"updated_at": "invalid"}],
    ],
)
def test_ambiguous_history_fails_closed(rows):
    api = Fake(*rows)
    with pytest.raises(ValueError):
        GUARD["guard"](api, NOW)
    assert not api.posts


def test_incomplete_api_evidence_inactive_and_competing_run():
    api = Fake(run(3, "workflow_dispatch", number=514), run())
    api.details = {}
    with pytest.raises(KeyError):
        GUARD["guard"](api, NOW)
    api.state = "disabled_manually"
    GUARD["guard"](api, NOW)
    assert not api.posts
    api = Fake(run())
    api.concurrent = True
    GUARD["guard"](api, NOW)
    assert not api.posts


def test_scheduled_entrypoint_uses_only_actions_metadata_and_one_post(monkeypatch):
    api = Fake(run(), run(19, "push", "failure", number=512))

    def execute(args, *, input, **kwargs):
        assert args[:2] == ["gh", "api"]
        assert args[2].startswith("repos/test/project/actions/")
        path = args[2].removeprefix("repos/test/project/")
        payload = json.loads(input) if input else None
        assert args[3:] == (["--method", "POST", "--input", "-"] if payload else [])
        return subprocess.CompletedProcess(args, 0, json.dumps(api(path, payload)))

    monkeypatch.setattr(subprocess, "run", execute)
    monkeypatch.setenv("GITHUB_REPOSITORY", "test/project")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    with pytest.raises(SystemExit):
        runpy.run_path("scripts/monitor_schedule_guard.py", run_name="__main__")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    api.rows[0]["updated_at"] = (datetime.now(UTC) - timedelta(hours=17)).isoformat()
    api.rows[1]["updated_at"] = (datetime.now(UTC) - timedelta(hours=19)).isoformat()
    runpy.run_path("scripts/monitor_schedule_guard.py", run_name="__main__")
    assert len(api.posts) == 1


def test_keepalive_permissions_and_existing_production_gates():
    workflows = Path(".github/workflows")
    cfg = yaml.safe_load((workflows / "repository-keepalive.yml").read_text())
    keepalive = cfg["jobs"]["keepalive"]
    assert "github.event.schedule == '41 0 * * *'" in keepalive["if"]
    assert "github.event_name == 'workflow_dispatch'" in keepalive["if"]
    assert keepalive["permissions"] == {"contents": "write"}
    guard = cfg["jobs"]["monitor-guard"]
    assert guard["permissions"] == {"contents": "read", "actions": "write"}
    assert "github.event_name == 'schedule'" in guard["if"]
    monitor = yaml.safe_load((workflows / "monitor.yml").read_text())
    assert monitor["concurrency"]["group"] == "monitor-state"
    steps = {s.get("name"): s for s in monitor["jobs"]["monitor"]["steps"]}
    assert "inputs.mode == 'run'" in steps["Validate secrets for live run"]["if"]
    assert "Execute monitor" in steps and "Persist monitor state" in steps
