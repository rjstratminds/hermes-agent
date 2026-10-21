from __future__ import annotations

import os
import sqlite3
import sys

import pytest


@pytest.fixture()
def kb(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)
    for name in list(sys.modules):
        if name.startswith("hermes_cli") or name.startswith("hermes_state") or name == "hermes_constants":
            del sys.modules[name]
    from hermes_cli import kanban_db

    return kanban_db


def _set_running(module, board: str, count: int) -> None:
    with module.connect_closing(board=board) as conn:
        for index in range(count):
            task_id = module.create_task(conn, title=f"running-{board}-{index}", assignee="default")
            with module.write_txn(conn):
                conn.execute(
                    "UPDATE tasks SET status = 'running', claim_lock = 'test' WHERE id = ?",
                    (task_id,),
                )


def test_other_board_count_is_read_only_bounded_and_fail_open(kb, monkeypatch):
    kb.create_board(slug="alpha", name="Alpha")
    kb.create_board(slug="beta", name="Beta")
    _set_running(kb, "default", 1)
    _set_running(kb, "alpha", 2)
    _set_running(kb, "beta", 3)

    broken_dir = kb.board_dir("broken")
    broken_dir.mkdir(parents=True)
    (broken_dir / "board.json").write_text('{"slug":"broken"}', encoding="utf-8")
    (broken_dir / "kanban.db").write_bytes(b"not sqlite")

    initialized_before = set(kb._INITIALIZED_PATHS)
    sqlite_opens = []
    original_sqlite_connect = sqlite3.connect

    def readonly_connect(database, *args, **kwargs):
        sqlite_opens.append((database, kwargs.copy()))
        return original_sqlite_connect(database, *args, **kwargs)

    monkeypatch.setattr(kb.sqlite3, "connect", readonly_connect)
    monkeypatch.setattr(
        kb,
        "connect",
        lambda *args, **kwargs: pytest.fail("sibling count used initializing connect()"),
    )

    assert kb.count_running_tasks_other_boards("alpha") == 4
    assert kb._INITIALIZED_PATHS == initialized_before
    assert sqlite_opens
    assert all(str(database).endswith("?mode=ro") for database, _ in sqlite_opens)
    assert all(options["uri"] is True for _, options in sqlite_opens)
    assert all(options["timeout"] <= 0.25 for _, options in sqlite_opens)


def test_dispatch_uses_host_wide_cap_without_opening_writer_path(kb, monkeypatch):
    kb.create_board(slug="other", name="Other")
    _set_running(kb, "other", 2)
    with kb.connect_closing(board="default") as conn:
        kb.create_task(conn, title="ready", assignee="default")

    original_connect = kb.connect
    monkeypatch.setattr(
        kb,
        "connect",
        lambda *args, **kwargs: pytest.fail("sibling count used initializing connect()"),
    )
    conn = original_connect(board="default")
    try:
        result = kb.dispatch_once(
            conn,
            board="default",
            max_in_progress=2,
            dry_run=True,
            spawn_fn=lambda *args, **kwargs: 123,
        )
    finally:
        conn.close()

    assert result.spawned == []
