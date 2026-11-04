"""Real profile catalog and assignment-entry regressions; no workers are started."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli import kanban_db as kb


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text("toolsets: [kanban]\n", encoding="utf-8")
    profile = home / "profiles" / "alpha"
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text("toolsets: []\n", encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    for key in ("HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_TASK", "HERMES_PROFILE"):
        monkeypatch.delenv(key, raising=False)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    with kb.connect_closing() as conn:
        yield home, conn


@pytest.fixture
def client(catalog):
    path = Path(__file__).resolve().parents[2] / "plugins/kanban/dashboard/plugin_api.py"
    spec = importlib.util.spec_from_file_location("kanban_worker_choice_api", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    app = FastAPI()
    app.include_router(module.router, prefix="/kanban")
    with TestClient(app) as result:
        yield result


def test_history_does_not_register_a_worker(catalog, client):
    _, conn = catalog
    # Legacy/imported/manual task records remain readable, not selectable.
    task = kb.create_task(conn, title="Legacy task", assignee="phantom")
    response = client.get("/kanban/assignees")
    assert response.status_code == 200
    body = response.json()
    assert {row["name"] for row in body["assignees"]} == {"alpha", "default"}
    assert all(row["assignable"] for row in body["assignees"])
    assert body["unavailable_assignees"] == [
        {"name": "phantom", "on_disk": False, "assignable": False, "counts": {"ready": 1}}
    ]
    assert kb.get_task(conn, task).assignee == "phantom"


def test_unknown_worker_is_rejected_before_task_creation(catalog, client):
    _, conn = catalog
    response = client.post("/kanban/tasks", json={"title": "No ghost work", "assignee": "phantom"})
    assert response.status_code == 400
    assert "Choose one of: alpha, default" in response.json()["detail"]
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def test_registered_worker_can_be_chosen(catalog, client):
    _, conn = catalog
    response = client.post("/kanban/tasks", json={"title": "Real choice", "assignee": "ALPHA"})
    assert response.status_code == 200
    task = kb.get_task(conn, response.json()["task"]["id"])
    assert task.assignee == "alpha"
    assert task.claim_lock is None
    assert task.worker_pid is None


def test_removed_profile_is_revalidated_after_picker(catalog, client):
    home, conn = catalog
    assert "alpha" in {r["name"] for r in client.get("/kanban/assignees").json()["assignees"]}
    (home / "profiles/alpha/config.yaml").unlink()
    response = client.post("/kanban/tasks", json={"title": "Stale choice", "assignee": "alpha"})
    assert response.status_code == 400
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


@pytest.mark.parametrize("route,payload", [
    ("patch", {"assignee": "phantom", "status": "done"}),
    ("bulk", {"assignee": "phantom", "archive": True}),
    ("reassign", {"profile": "phantom", "reclaim_first": True}),
])
def test_invalid_assignment_does_not_mutate_or_reclaim_task(catalog, client, route, payload):
    _, conn = catalog
    task_id = kb.create_task(conn, title="Keep owner", assignee="alpha")
    kb.claim_task(conn, task_id)
    before = kb.get_task(conn, task_id)
    if route == "patch":
        response = client.patch(f"/kanban/tasks/{task_id}", json=payload)
    elif route == "bulk":
        response = client.post("/kanban/tasks/bulk", json={"ids": [task_id], **payload})
    else:
        response = client.post(f"/kanban/tasks/{task_id}/reassign", json=payload)
    assert response.status_code == 400
    after = kb.get_task(conn, task_id)
    assert (after.status, after.assignee, after.claim_lock, after.current_run_id) == (
        before.status, before.assignee, before.claim_lock, before.current_run_id
    )


def test_unassignment_is_explicit_without_fallback(catalog, client):
    _, conn = catalog
    task = kb.create_task(conn, title="Unassign", assignee="alpha")
    response = client.patch(f"/kanban/tasks/{task}", json={"assignee": ""})
    assert response.status_code == 200
    assert kb.get_task(conn, task).assignee is None


@pytest.mark.parametrize("command", ["create", "assign", "reassign"])
def test_cli_rejects_unknown_worker_without_writing(catalog, monkeypatch, capsys, command):
    from hermes_cli import kanban
    monkeypatch.setattr(kb, "connect_closing", lambda *a, **kw: pytest.fail("assignment must validate before writing"))
    args = SimpleNamespace(assignee="phantom", profile="phantom")
    assert getattr(kanban, "_cmd_" + command)(args) == 2
    assert "Choose one of: alpha, default" in capsys.readouterr().err


def test_model_tool_rejects_unknown_worker_before_workspace_or_task(catalog, monkeypatch):
    from tools import kanban_tools
    monkeypatch.setattr(kanban_tools, "_connect", lambda *a, **kw: pytest.fail("no task or workspace may be created"))
    result = json.loads(kanban_tools._handle_create({"title": "Bad choice", "assignee": "phantom", "workspace_kind": "worktree"}))
    assert "Choose one of: alpha, default" in result["error"]


def test_model_board_listing_exposes_current_choices(catalog, monkeypatch):
    from tools import kanban_tools
    monkeypatch.setattr(kanban_tools, "_require_orchestrator_tool", lambda *args: None)
    result = json.loads(kanban_tools._handle_list({}))
    assert result["available_assignees"] == ["alpha", "default"]


def test_registry_failure_never_assigns_a_fallback(catalog, monkeypatch):
    def unavailable():
        raise OSError("catalog unavailable")
    monkeypatch.setattr(kb, "list_profiles_on_disk", unavailable)
    with pytest.raises(ValueError, match="registry unavailable; assignment held"):
        kb.validate_assignee_choice("alpha")


def test_native_dispatch_revalidates_before_claim_or_workspace(catalog, monkeypatch):
    home, conn = catalog
    task = kb.create_task(conn, title="Queued before deletion", assignee="alpha")
    (home / "profiles/alpha/config.yaml").unlink()
    monkeypatch.setattr(kb, "resolve_workspace", lambda *a, **kw: pytest.fail("no workspace may be created"))
    result = kb.dispatch_once(conn)
    assert task in result.skipped_nonspawnable
    assert not result.spawned
    after = kb.get_task(conn, task)
    assert after.status == "ready"
    assert after.claim_lock is None
    assert after.worker_pid is None


def test_native_spawn_rejects_missing_profile_before_process(catalog, monkeypatch):
    import subprocess
    _, conn = catalog
    task_id = kb.create_task(conn, title="Legacy phantom", assignee="phantom")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("no worker may start"))
    with pytest.raises(ValueError, match="Unknown worker"):
        kb._default_spawn(kb.get_task(conn, task_id), str(catalog[0]))


def test_native_spawn_preserves_selected_registered_profile(catalog, monkeypatch):
    import subprocess
    home, conn = catalog
    task_id = kb.create_task(conn, title="Registered worker", assignee="alpha")
    captured = {}
    def launch(argv, **kwargs):
        captured.update(argv=argv, **kwargs)
        return SimpleNamespace(pid=123456)
    monkeypatch.setattr(subprocess, "Popen", launch)
    assert kb._default_spawn(kb.get_task(conn, task_id), str(home)) == 123456
    assert captured["argv"][captured["argv"].index("-p") + 1] == "alpha"
    assert Path(captured["env"]["HERMES_HOME"]) == home / "profiles/alpha"
