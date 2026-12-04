"""Tests for the board tool - migrations, CLI commands, and DB operations."""

import argparse
import json
import sqlite3

import pytest

from mait_code.tools.board.cli import _now
from mait_code.tools.board.columns import (
    ARCHIVED,
    BACKLOG,
    BLOCKED_TAG,
    DONE,
    IN_PROGRESS,
    REFINED,
)
from mait_code.tools.board.migrate import MIGRATIONS, ensure_schema

from tests.tools.board.conftest import TEST_PROJECT


# --- Migration tests ---


def test_ensure_schema_creates_tables(board_db: sqlite3.Connection):
    tables = board_db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    ).fetchall()
    names = [t[0] for t in tables]
    assert "cards" in names
    assert "card_comments" in names
    assert "card_tags" in names
    assert "card_references" in names
    assert "schema_version" in names


def test_ensure_schema_idempotent(board_db: sqlite3.Connection):
    ensure_schema(board_db)
    ensure_schema(board_db)
    versions = board_db.execute("SELECT version FROM schema_version").fetchall()
    assert len(versions) == 10
    assert versions[-1][0] == 10


def test_migration_blocked_becomes_refined_with_tag(tmp_path):
    """Migration #2 tags legacy blocked cards and moves them to refined."""
    from mait_code.tools.board.migrate import MIGRATIONS

    # Build a v1 database by applying only migration #1, then stamping the
    # schema at version 1 - the state a pre-tags board would be in on disk.
    conn = sqlite3.connect(tmp_path / "v1.db")
    conn.execute("PRAGMA foreign_keys = ON")
    for sql in MIGRATIONS[0][2]:
        conn.execute(sql)
    conn.execute(
        "CREATE TABLE schema_version (version INTEGER PRIMARY KEY, "
        "applied_at DATETIME DEFAULT CURRENT_TIMESTAMP, description TEXT)"
    )
    conn.execute("INSERT INTO schema_version (version) VALUES (1)")
    # 'blocked' as a *status* is the legacy v1 shape the migration fixes up.
    cid = _insert_card(conn, "stuck", status="blocked")
    conn.commit()

    ensure_schema(conn)

    status = conn.execute("SELECT status FROM cards WHERE id = ?", (cid,)).fetchone()[0]
    tags = [
        r[0]
        for r in conn.execute(
            "SELECT tag FROM card_tags WHERE card_id = ?", (cid,)
        ).fetchall()
    ]
    conn.close()
    assert status == REFINED
    assert tags == [BLOCKED_TAG]


def test_ensure_schema_supports_callable_migration(monkeypatch, tmp_path):
    """A callable migration body is invoked with the connection.

    The shipped board migrations are all SQL-list bodies, so this exercises the
    framework's documented callable branch by injecting a one-off migration.
    """
    from mait_code.tools.board import migrate

    called: list[sqlite3.Connection] = []

    def _body(conn: sqlite3.Connection) -> None:
        called.append(conn)
        conn.execute("CREATE TABLE callable_marker (id INTEGER)")

    monkeypatch.setattr(
        migrate, "MIGRATIONS", [*migrate.MIGRATIONS, (999, "callable", _body)]
    )

    conn = sqlite3.connect(tmp_path / "callable.db")
    try:
        migrate.ensure_schema(conn)
        assert called == [conn]
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE name='callable_marker'"
        ).fetchone()
        assert row is not None
    finally:
        conn.close()


def test_is_valid_status():
    """Every fixed column (including hidden archived) is valid; others are not."""
    from mait_code.tools.board.columns import (
        ALL_STATUSES,
        is_valid_status,
        label,
    )

    for status in ALL_STATUSES:
        assert is_valid_status(status)
    assert not is_valid_status("blocked")  # a tag now, not a status
    assert not is_valid_status("nonsense")
    # label falls back to the raw value for unknown statuses.
    assert label(BACKLOG) == "Backlog"
    assert label("nonsense") == "nonsense"


def test_cards_columns(board_db: sqlite3.Connection):
    columns = board_db.execute("PRAGMA table_info(cards)").fetchall()
    col_names = [c[1] for c in columns]
    assert col_names == [
        "id",
        "project",
        "title",
        "description",
        "acceptance_criteria",
        "status",
        "priority",
        "completion_summary",
        "created_at",
        "updated_at",
        "completed_at",
        "created_by",
        "kind",
        "parent_id",
        "autonomy",
        "content_updated_at",
        "autonomy_approved_at",
        "autonomy_approved_via",
    ]


def test_fk_cascade_deletes_comments(board_db: sqlite3.Connection):
    cid = _insert_card(board_db, "with comments")
    board_db.execute(
        "INSERT INTO card_comments (card_id, author, body, created_at) "
        "VALUES (?, ?, ?, ?)",
        (cid, "me", "a note", _now().isoformat()),
    )
    board_db.commit()
    board_db.execute("DELETE FROM cards WHERE id = ?", (cid,))
    board_db.commit()
    remaining = board_db.execute(
        "SELECT COUNT(*) FROM card_comments WHERE card_id = ?", (cid,)
    ).fetchone()[0]
    assert remaining == 0


def test_any_project_accepted(board_db: sqlite3.Connection):
    _insert_card(board_db, "free-form", project="some-idea-no-repo")
    row = board_db.execute(
        "SELECT project FROM cards WHERE title = 'free-form'"
    ).fetchone()
    assert row[0] == "some-idea-no-repo"


# --- Helpers ---


def _insert_card(
    conn,
    title,
    status=BACKLOG,
    priority="medium",
    project=TEST_PROJECT,
    description=None,
    acceptance=None,
    created_at=None,
):
    now = _now().isoformat()
    conn.execute(
        "INSERT INTO cards (project, title, description, acceptance_criteria, "
        "status, priority, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            project,
            title,
            description,
            acceptance,
            status,
            priority,
            created_at or now,
            now,
        ),
    )
    conn.commit()
    return conn.execute("SELECT last_insert_rowid()").fetchone()[0]


def _ns(**kwargs):
    kwargs.setdefault("json", False)  # parsers define --json on every subcommand
    # Relationship flags every handler now reads: --epic, --parent, --from, --ready.
    kwargs.setdefault("epic", None)
    kwargs.setdefault("parent", None)
    kwargs.setdefault("origin", None)
    kwargs.setdefault("ready", False)
    kwargs.setdefault("autonomy", None)
    return argparse.Namespace(**kwargs)


# --- add ---


def test_cmd_add(mock_conn, capsys):
    from mait_code.tools.board.cli import cmd_add

    cmd_add(
        _ns(title=["Fix", "login"], description=None, priority="medium", project=None)
    )
    rows = mock_conn.execute(
        "SELECT title, status, priority, project FROM cards"
    ).fetchall()
    assert rows[0] == ("Fix login", BACKLOG, "medium", TEST_PROJECT)
    assert "Fix login" in capsys.readouterr().out


def test_cmd_add_priority_and_description(mock_conn):
    from mait_code.tools.board.cli import cmd_add

    cmd_add(_ns(title=["Card"], description="details", priority="high", project=None))
    row = mock_conn.execute("SELECT priority, description FROM cards").fetchone()
    assert row == ("high", "details")


def test_cmd_add_project_override(mock_conn):
    from mait_code.tools.board.cli import cmd_add

    cmd_add(
        _ns(title=["Idea"], description=None, priority="medium", project="app-idea")
    )
    row = mock_conn.execute("SELECT project FROM cards").fetchone()
    assert row[0] == "app-idea"


def test_cmd_add_empty_title(mock_conn):
    from mait_code.tools.board.cli import cmd_add

    with pytest.raises(SystemExit):
        cmd_add(_ns(title=["   "], description=None, priority="medium", project=None))


# --- list ---


def test_cmd_list_project_scoped(mock_conn, capsys):
    _insert_card(mock_conn, "mine", project=TEST_PROJECT)
    _insert_card(mock_conn, "theirs", project="other")
    from mait_code.tools.board.cli import cmd_list

    cmd_list(
        _ns(
            session=None,
            mine=False,
            all=False,
            status=None,
            archived=False,
            json=False,
            search=None,
        )
    )
    out = capsys.readouterr().out
    assert "mine" in out
    assert "theirs" not in out


def test_cmd_list_excludes_archived_by_default(mock_conn, capsys):
    _insert_card(mock_conn, "live")
    _insert_card(mock_conn, "old", status=ARCHIVED)
    from mait_code.tools.board.cli import cmd_list

    cmd_list(
        _ns(
            session=None,
            mine=False,
            all=False,
            status=None,
            archived=False,
            json=False,
            search=None,
        )
    )
    out = capsys.readouterr().out
    assert "live" in out
    assert "old" not in out


def test_cmd_list_archived_flag(mock_conn, capsys):
    _insert_card(mock_conn, "old", status=ARCHIVED)
    from mait_code.tools.board.cli import cmd_list

    cmd_list(
        _ns(
            session=None,
            mine=False,
            all=False,
            status=None,
            archived=True,
            json=False,
            search=None,
        )
    )
    assert "old" in capsys.readouterr().out


def test_cmd_list_all_projects(mock_conn, capsys):
    _insert_card(mock_conn, "a", project="proj-a")
    _insert_card(mock_conn, "b", project="proj-b")
    from mait_code.tools.board.cli import cmd_list

    cmd_list(
        _ns(
            session=None,
            mine=False,
            all=True,
            status=None,
            archived=False,
            json=False,
            search=None,
        )
    )
    out = capsys.readouterr().out
    assert "a" in out and "b" in out
    assert "[proj-a]" in out and "[proj-b]" in out


def test_cmd_list_priority_order(mock_conn, capsys):
    _insert_card(mock_conn, "low one", priority="low")
    _insert_card(mock_conn, "high one", priority="high")
    from mait_code.tools.board.cli import cmd_list

    cmd_list(
        _ns(
            session=None,
            mine=False,
            all=False,
            status=None,
            archived=False,
            json=False,
            search=None,
        )
    )
    out = capsys.readouterr().out
    assert out.index("high one") < out.index("low one")


def test_cmd_list_grouped_headers(mock_conn, capsys):
    _insert_card(mock_conn, "b1", status=BACKLOG)
    _insert_card(mock_conn, "r1", status=REFINED)
    from mait_code.tools.board.cli import cmd_list

    cmd_list(
        _ns(
            session=None,
            mine=False,
            all=False,
            status=None,
            archived=False,
            json=False,
            search=None,
        )
    )
    out = capsys.readouterr().out
    assert "Backlog (1):" in out
    assert "Refined (1):" in out


def test_cmd_list_json(mock_conn, capsys):
    _insert_card(mock_conn, "j1")
    from mait_code.tools.board.cli import cmd_list

    cmd_list(
        _ns(
            session=None,
            mine=False,
            all=False,
            status=None,
            archived=False,
            json=True,
            search=None,
        )
    )
    data = json.loads(capsys.readouterr().out)
    assert isinstance(data, list)
    assert data[0]["title"] == "j1"


def test_cmd_list_empty(mock_conn, capsys):
    from mait_code.tools.board.cli import cmd_list

    cmd_list(
        _ns(
            session=None,
            mine=False,
            all=False,
            status=None,
            archived=False,
            json=False,
            search=None,
        )
    )
    assert "No cards" in capsys.readouterr().out


def test_cmd_list_search_filters_by_title(mock_conn, capsys):
    _insert_card(mock_conn, "board tui polish")
    _insert_card(mock_conn, "memory backlinks")
    from mait_code.tools.board.cli import cmd_list

    cmd_list(
        _ns(
            session=None,
            mine=False,
            all=False,
            status=None,
            archived=False,
            json=False,
            search="TUI",
        )
    )
    out = capsys.readouterr().out
    assert "board tui polish" in out
    assert "memory backlinks" not in out


def test_cmd_list_search_no_match(mock_conn, capsys):
    _insert_card(mock_conn, "alpha")
    from mait_code.tools.board.cli import cmd_list

    cmd_list(
        _ns(
            session=None,
            mine=False,
            all=False,
            status=None,
            archived=False,
            json=False,
            search="zzz",
        )
    )
    assert "No cards" in capsys.readouterr().out


# --- show ---


def test_cmd_show(mock_conn, capsys):
    cid = _insert_card(mock_conn, "showme", description="d", acceptance="ac")
    mock_conn.execute(
        "INSERT INTO card_comments (card_id, author, body, created_at) "
        "VALUES (?, ?, ?, ?)",
        (cid, "claude", "a comment", _now().isoformat()),
    )
    mock_conn.commit()
    from mait_code.tools.board.cli import cmd_show

    cmd_show(_ns(id=cid, json=False))
    out = capsys.readouterr().out
    assert "showme" in out
    assert "a comment" in out
    assert "ac" in out


def test_cmd_show_json(mock_conn, capsys):
    cid = _insert_card(mock_conn, "j")
    mock_conn.execute(
        "INSERT INTO card_comments (card_id, author, body, created_at) "
        "VALUES (?, ?, ?, ?)",
        (cid, "me", "note", _now().isoformat()),
    )
    mock_conn.commit()
    from mait_code.tools.board.cli import cmd_show

    cmd_show(_ns(id=cid, json=True))
    data = json.loads(capsys.readouterr().out)
    assert data["title"] == "j"
    assert data["comments"][0]["body"] == "note"


def test_cmd_show_not_found(mock_conn):
    from mait_code.tools.board.cli import cmd_show

    with pytest.raises(SystemExit):
        cmd_show(_ns(id=999, json=False))


# --- move ---


def test_cmd_move(mock_conn):
    cid = _insert_card(mock_conn, "m")
    from mait_code.tools.board.cli import cmd_move

    cmd_move(_ns(id=cid, status=IN_PROGRESS))
    row = mock_conn.execute("SELECT status FROM cards WHERE id = ?", (cid,)).fetchone()
    assert row[0] == IN_PROGRESS


def test_cmd_move_to_done_sets_completed_at(mock_conn):
    cid = _insert_card(mock_conn, "m")
    from mait_code.tools.board.cli import cmd_move

    cmd_move(_ns(id=cid, status=DONE))
    row = mock_conn.execute(
        "SELECT status, completed_at FROM cards WHERE id = ?", (cid,)
    ).fetchone()
    assert row[0] == DONE
    assert row[1] is not None


def test_cmd_move_out_of_done_clears_completed_at(mock_conn):
    cid = _insert_card(mock_conn, "m", status=DONE)
    mock_conn.execute(
        "UPDATE cards SET completed_at = ? WHERE id = ?", (_now().isoformat(), cid)
    )
    mock_conn.commit()
    from mait_code.tools.board.cli import cmd_move

    cmd_move(_ns(id=cid, status=BACKLOG))
    row = mock_conn.execute(
        "SELECT status, completed_at FROM cards WHERE id = ?", (cid,)
    ).fetchone()
    assert row[0] == BACKLOG
    assert row[1] is None


def test_cmd_move_not_found(mock_conn):
    from mait_code.tools.board.cli import cmd_move

    with pytest.raises(SystemExit):
        cmd_move(_ns(id=999, status=DONE))


# --- refine ---


def test_cmd_refine(mock_conn):
    cid = _insert_card(mock_conn, "r")
    from mait_code.tools.board.cli import cmd_refine

    cmd_refine(_ns(id=cid, description="why", acceptance="done when X"))
    row = mock_conn.execute(
        "SELECT status, description, acceptance_criteria FROM cards WHERE id = ?",
        (cid,),
    ).fetchone()
    assert row == (REFINED, "why", "done when X")


def test_cmd_refine_warns_without_acceptance(mock_conn, capsys):
    cid = _insert_card(mock_conn, "r")
    from mait_code.tools.board.cli import cmd_refine

    cmd_refine(_ns(id=cid, description="why", acceptance=None))
    assert "no acceptance criteria" in capsys.readouterr().err


# --- next ---


def test_cmd_next_top_priority(mock_conn, capsys):
    _insert_card(mock_conn, "low", status=REFINED, priority="low")
    _insert_card(mock_conn, "high", status=REFINED, priority="high")
    from mait_code.tools.board.cli import cmd_next

    cmd_next(_ns(project=None, claim=False, json=False))
    assert "high" in capsys.readouterr().out


def test_cmd_next_oldest_within_priority(mock_conn, capsys):
    _insert_card(mock_conn, "newer", status=REFINED, created_at="2026-05-02T00:00:00Z")
    _insert_card(mock_conn, "older", status=REFINED, created_at="2026-05-01T00:00:00Z")
    from mait_code.tools.board.cli import cmd_next

    cmd_next(_ns(project=None, claim=False, json=True))
    data = json.loads(capsys.readouterr().out)
    assert data["title"] == "older"


def test_cmd_next_claim_moves_to_in_progress(mock_conn):
    cid = _insert_card(mock_conn, "pick", status=REFINED)
    from mait_code.tools.board.cli import cmd_next

    cmd_next(_ns(project=None, claim=True, json=True))
    row = mock_conn.execute("SELECT status FROM cards WHERE id = ?", (cid,)).fetchone()
    assert row[0] == IN_PROGRESS


def test_cmd_next_ignores_non_refined(mock_conn, capsys):
    _insert_card(mock_conn, "backlogged", status=BACKLOG)
    from mait_code.tools.board.cli import cmd_next

    cmd_next(_ns(project=None, claim=False, json=False))
    assert "No ready cards" in capsys.readouterr().out


def test_cmd_next_empty_json(mock_conn, capsys):
    from mait_code.tools.board.cli import cmd_next

    cmd_next(_ns(project=None, claim=False, json=True))
    assert capsys.readouterr().out.strip() == "null"


def test_cmd_next_project_scoped(mock_conn, capsys):
    _insert_card(mock_conn, "other-refined", status=REFINED, project="other")
    from mait_code.tools.board.cli import cmd_next

    cmd_next(_ns(project=None, claim=False, json=False))
    assert "No ready cards" in capsys.readouterr().out


# --- complete ---


def test_cmd_complete(mock_conn, capsys):
    cid = _insert_card(mock_conn, "c", status=IN_PROGRESS)
    from mait_code.tools.board.cli import cmd_complete

    cmd_complete(_ns(id=cid, summary=["shipped", "it"]))
    row = mock_conn.execute(
        "SELECT status, completion_summary, completed_at FROM cards WHERE id = ?",
        (cid,),
    ).fetchone()
    assert row[0] == DONE
    assert row[1] == "shipped it"
    assert row[2] is not None
    assert "completed" in capsys.readouterr().out


def test_cmd_complete_not_found(mock_conn):
    from mait_code.tools.board.cli import cmd_complete

    with pytest.raises(SystemExit):
        cmd_complete(_ns(id=999, summary=[]))


# --- block / unblock / archive ---


def test_cmd_block(mock_conn):
    cid = _insert_card(mock_conn, "b", status=IN_PROGRESS)
    from mait_code.tools.board.cli import cmd_block

    cmd_block(_ns(id=cid, reason=[]))
    # Blocking tags the card in place; its status is untouched.
    status = mock_conn.execute(
        "SELECT status FROM cards WHERE id = ?", (cid,)
    ).fetchone()[0]
    tag = mock_conn.execute(
        "SELECT tag FROM card_tags WHERE card_id = ?", (cid,)
    ).fetchone()
    assert status == IN_PROGRESS
    assert tag[0] == BLOCKED_TAG


def test_cmd_block_records_reason_as_comment(mock_conn):
    cid = _insert_card(mock_conn, "b")
    from mait_code.tools.board.cli import cmd_block

    cmd_block(_ns(id=cid, reason=["need", "a", "decision"]))
    row = mock_conn.execute(
        "SELECT body FROM card_comments WHERE card_id = ?", (cid,)
    ).fetchone()
    assert row[0] == "Blocked: need a decision"


def test_cmd_unblock(mock_conn):
    from mait_code.tools.board import service
    from mait_code.tools.board.cli import cmd_unblock

    cid = _insert_card(mock_conn, "u", status=IN_PROGRESS)
    service.block_card(mock_conn, cid)
    cmd_unblock(_ns(id=cid))
    # Tag removed; flow position preserved.
    status = mock_conn.execute(
        "SELECT status FROM cards WHERE id = ?", (cid,)
    ).fetchone()[0]
    remaining = mock_conn.execute(
        "SELECT COUNT(*) FROM card_tags WHERE card_id = ? AND tag = ?",
        (cid, BLOCKED_TAG),
    ).fetchone()[0]
    assert status == IN_PROGRESS
    assert remaining == 0


def test_cmd_tag(mock_conn):
    cid = _insert_card(mock_conn, "t")
    from mait_code.tools.board.cli import cmd_tag

    cmd_tag(_ns(id=cid, tag="urgent"))
    row = mock_conn.execute(
        "SELECT tag FROM card_tags WHERE card_id = ?", (cid,)
    ).fetchone()
    assert row[0] == "urgent"


def test_cmd_tag_empty(mock_conn):
    cid = _insert_card(mock_conn, "t")
    from mait_code.tools.board.cli import cmd_tag

    with pytest.raises(SystemExit):
        cmd_tag(_ns(id=cid, tag="   "))


def test_cmd_tag_not_found(mock_conn):
    from mait_code.tools.board.cli import cmd_tag

    with pytest.raises(SystemExit):
        cmd_tag(_ns(id=999, tag="urgent"))


def test_cmd_untag(mock_conn):
    from mait_code.tools.board import service
    from mait_code.tools.board.cli import cmd_untag

    cid = _insert_card(mock_conn, "t")
    service.add_tag(mock_conn, cid, "urgent")
    cmd_untag(_ns(id=cid, tag="urgent"))
    remaining = mock_conn.execute(
        "SELECT COUNT(*) FROM card_tags WHERE card_id = ?", (cid,)
    ).fetchone()[0]
    assert remaining == 0


def test_cmd_show_renders_tags(mock_conn, capsys):
    from mait_code.tools.board import service
    from mait_code.tools.board.cli import cmd_show

    cid = _insert_card(mock_conn, "t")
    service.add_tag(mock_conn, cid, "urgent")
    cmd_show(_ns(id=cid, json=False))
    assert "tags: urgent" in capsys.readouterr().out


def test_cmd_list_renders_tags(mock_conn, capsys):
    from mait_code.tools.board import service
    from mait_code.tools.board.cli import cmd_list

    cid = _insert_card(mock_conn, "t", status=REFINED)
    service.add_tag(mock_conn, cid, "urgent")
    cmd_list(
        _ns(
            session=None,
            mine=False,
            all=False,
            status=None,
            archived=False,
            json=False,
            search=None,
        )
    )
    assert "#urgent" in capsys.readouterr().out


# --- references ---


def test_add_and_list_references_preserve_order(board_db):
    from mait_code.tools.board import service

    cid = _insert_card(board_db, "r")
    service.add_reference(board_db, cid, "JIRA", "WIKTOR-1")
    service.add_reference(board_db, cid, "PR", "https://example.com/pr/1")
    refs = service.list_references(board_db, cid)
    assert refs == [
        {"label": "JIRA", "value": "WIKTOR-1"},
        {"label": "PR", "value": "https://example.com/pr/1"},
    ]


def test_remove_reference_by_display_position(board_db):
    from mait_code.tools.board import service

    cid = _insert_card(board_db, "r")
    for label_, value in [("a", "1"), ("b", "2"), ("c", "3")]:
        service.add_reference(board_db, cid, label_, value)
    # Remove the middle one; the third should slide up to position 2.
    assert service.remove_reference(board_db, cid, 2) is True
    refs = service.list_references(board_db, cid)
    assert [r["label"] for r in refs] == ["a", "c"]
    # The new position 2 ('c') removes cleanly - no stale-position gap.
    assert service.remove_reference(board_db, cid, 2) is True
    assert [r["label"] for r in service.list_references(board_db, cid)] == ["a"]


def test_remove_reference_out_of_range_returns_false(board_db):
    from mait_code.tools.board import service

    cid = _insert_card(board_db, "r")
    service.add_reference(board_db, cid, "a", "1")
    assert service.remove_reference(board_db, cid, 5) is False
    assert service.remove_reference(board_db, cid, 0) is False
    assert len(service.list_references(board_db, cid)) == 1


def test_set_references_replaces_and_renumbers(board_db):
    from mait_code.tools.board import service

    cid = _insert_card(board_db, "r")
    service.add_reference(board_db, cid, "old", "0")
    service.set_references(
        board_db,
        cid,
        [{"label": "PR", "value": "p"}, {"label": "JIRA", "value": "j"}],
    )
    refs = service.list_references(board_db, cid)
    assert refs == [
        {"label": "PR", "value": "p"},
        {"label": "JIRA", "value": "j"},
    ]
    # Positions renumber from 1, so display-order removal stays stable.
    assert service.remove_reference(board_db, cid, 1) is True
    assert [r["label"] for r in service.list_references(board_db, cid)] == ["JIRA"]


def test_set_references_to_empty_clears(board_db):
    from mait_code.tools.board import service

    cid = _insert_card(board_db, "r")
    service.add_reference(board_db, cid, "gone", "x")
    service.set_references(board_db, cid, [])
    assert service.list_references(board_db, cid) == []


def test_add_reference_card_not_found(board_db):
    from mait_code.tools.board import service

    with pytest.raises(service.CardNotFound):
        service.add_reference(board_db, 999, "a", "1")


def test_references_cascade_on_card_delete(board_db):
    from mait_code.tools.board import service

    cid = _insert_card(board_db, "r")
    service.add_reference(board_db, cid, "a", "1")
    board_db.execute("DELETE FROM cards WHERE id = ?", (cid,))
    board_db.commit()
    remaining = board_db.execute(
        "SELECT COUNT(*) FROM card_references WHERE card_id = ?", (cid,)
    ).fetchone()[0]
    assert remaining == 0


def test_get_card_attaches_references(board_db):
    from mait_code.tools.board import service

    cid = _insert_card(board_db, "r")
    service.add_reference(board_db, cid, "PR", "https://example.com")
    card = service.get_card(board_db, cid)
    assert card["references"] == [{"label": "PR", "value": "https://example.com"}]


def test_list_cards_attaches_empty_references(board_db):
    from mait_code.tools.board import service

    _insert_card(board_db, "r")
    cards = service.list_cards(board_db)
    assert cards[0]["references"] == []


def test_cmd_ref_add(mock_conn):
    from mait_code.tools.board.cli import cmd_ref_add

    cid = _insert_card(mock_conn, "r")
    cmd_ref_add(_ns(id=cid, label="PR", value=["https://example.com/x"]))
    row = mock_conn.execute(
        "SELECT label, value FROM card_references WHERE card_id = ?", (cid,)
    ).fetchone()
    assert row == ("PR", "https://example.com/x")


def test_cmd_ref_add_joins_multiword_value(mock_conn):
    from mait_code.tools.board.cli import cmd_ref_add

    cid = _insert_card(mock_conn, "r")
    cmd_ref_add(_ns(id=cid, label="Note", value=["see", "the", "plan"]))
    row = mock_conn.execute(
        "SELECT value FROM card_references WHERE card_id = ?", (cid,)
    ).fetchone()
    assert row[0] == "see the plan"


def test_cmd_ref_add_empty_label_or_value(mock_conn):
    from mait_code.tools.board.cli import cmd_ref_add

    cid = _insert_card(mock_conn, "r")
    with pytest.raises(SystemExit):
        cmd_ref_add(_ns(id=cid, label="   ", value=["v"]))
    with pytest.raises(SystemExit):
        cmd_ref_add(_ns(id=cid, label="L", value=["   "]))


def test_cmd_ref_add_not_found(mock_conn):
    from mait_code.tools.board.cli import cmd_ref_add

    with pytest.raises(SystemExit):
        cmd_ref_add(_ns(id=999, label="PR", value=["v"]))


def test_cmd_ref_remove(mock_conn):
    from mait_code.tools.board import service
    from mait_code.tools.board.cli import cmd_ref_remove

    cid = _insert_card(mock_conn, "r")
    service.add_reference(mock_conn, cid, "a", "1")
    cmd_ref_remove(_ns(id=cid, position=1))
    assert service.list_references(mock_conn, cid) == []


def test_cmd_ref_remove_out_of_range_exits(mock_conn):
    from mait_code.tools.board.cli import cmd_ref_remove

    cid = _insert_card(mock_conn, "r")
    with pytest.raises(SystemExit):
        cmd_ref_remove(_ns(id=cid, position=3))


def test_cmd_ref_list(mock_conn, capsys):
    from mait_code.tools.board import service
    from mait_code.tools.board.cli import cmd_ref_list

    cid = _insert_card(mock_conn, "r")
    service.add_reference(mock_conn, cid, "JIRA", "WIKTOR-9")
    cmd_ref_list(_ns(id=cid, json=False))
    out = capsys.readouterr().out
    assert "1. JIRA: WIKTOR-9" in out


def test_cmd_ref_list_json(mock_conn, capsys):
    from mait_code.tools.board import service
    from mait_code.tools.board.cli import cmd_ref_list

    cid = _insert_card(mock_conn, "r")
    service.add_reference(mock_conn, cid, "PR", "https://example.com")
    cmd_ref_list(_ns(id=cid, json=True))
    data = json.loads(capsys.readouterr().out)
    assert data == [{"label": "PR", "value": "https://example.com"}]


def test_cmd_show_renders_references(mock_conn, capsys):
    from mait_code.tools.board import service
    from mait_code.tools.board.cli import cmd_show

    cid = _insert_card(mock_conn, "r")
    service.add_reference(mock_conn, cid, "JIRA", "WIKTOR-9")
    cmd_show(_ns(id=cid, json=False))
    out = capsys.readouterr().out
    assert "References (1):" in out
    assert "1. JIRA: WIKTOR-9" in out


def test_cmd_show_json_includes_references(mock_conn, capsys):
    from mait_code.tools.board import service
    from mait_code.tools.board.cli import cmd_show

    cid = _insert_card(mock_conn, "r")
    service.add_reference(mock_conn, cid, "PR", "https://example.com")
    cmd_show(_ns(id=cid, json=True))
    data = json.loads(capsys.readouterr().out)
    assert data["references"] == [{"label": "PR", "value": "https://example.com"}]


def test_cmd_archive_then_excluded_from_next(mock_conn, capsys):
    cid = _insert_card(mock_conn, "a", status=REFINED)
    from mait_code.tools.board.cli import cmd_archive, cmd_next

    cmd_archive(_ns(id=cid))
    row = mock_conn.execute("SELECT status FROM cards WHERE id = ?", (cid,)).fetchone()
    assert row[0] == ARCHIVED
    cmd_next(_ns(project=None, claim=False, json=False))
    assert "No ready cards" in capsys.readouterr().out


# --- comment / edit / remove ---


def test_cmd_comment(mock_conn):
    cid = _insert_card(mock_conn, "c")
    from mait_code.tools.board.cli import cmd_comment

    cmd_comment(_ns(id=cid, body=["looks", "good"], author="claude"))
    row = mock_conn.execute(
        "SELECT author, body FROM card_comments WHERE card_id = ?", (cid,)
    ).fetchone()
    assert row == ("claude", "looks good")


def test_cmd_comment_empty(mock_conn):
    cid = _insert_card(mock_conn, "c")
    from mait_code.tools.board.cli import cmd_comment

    with pytest.raises(SystemExit):
        cmd_comment(_ns(id=cid, body=["  "], author="me"))


def test_cmd_edit(mock_conn):
    cid = _insert_card(mock_conn, "old title")
    from mait_code.tools.board.cli import cmd_edit

    cmd_edit(
        _ns(
            id=cid,
            title="new title",
            description=None,
            priority="high",
            acceptance=None,
            project=None,
        )
    )
    row = mock_conn.execute(
        "SELECT title, priority FROM cards WHERE id = ?", (cid,)
    ).fetchone()
    assert row == ("new title", "high")


def test_cmd_edit_project(mock_conn):
    cid = _insert_card(mock_conn, "c")
    from mait_code.tools.board.cli import cmd_edit

    cmd_edit(
        _ns(
            id=cid,
            title=None,
            description=None,
            priority=None,
            acceptance=None,
            project="other-project",
        )
    )
    row = mock_conn.execute("SELECT project FROM cards WHERE id = ?", (cid,)).fetchone()
    assert row == ("other-project",)


@pytest.mark.parametrize("blank", ["", "   "])
def test_cmd_edit_blank_project_rejected(mock_conn, capsys, blank):
    cid = _insert_card(mock_conn, "c")
    from mait_code.tools.board.cli import cmd_edit

    with pytest.raises(SystemExit) as exc:
        cmd_edit(
            _ns(
                id=cid,
                title="renamed",
                description=None,
                priority=None,
                acceptance=None,
                project=blank,
            )
        )
    assert exc.value.code == 1
    assert "--project cannot be blank" in capsys.readouterr().err
    # Nothing is written, not even the other fields in the same call.
    row = mock_conn.execute(
        "SELECT title, project FROM cards WHERE id = ?", (cid,)
    ).fetchone()
    assert row == ("c", TEST_PROJECT)


def test_cmd_edit_no_fields(mock_conn):
    cid = _insert_card(mock_conn, "c")
    from mait_code.tools.board.cli import cmd_edit

    with pytest.raises(SystemExit):
        cmd_edit(
            _ns(
                id=cid,
                title=None,
                description=None,
                priority=None,
                acceptance=None,
                project=None,
            )
        )


def test_cmd_remove_cascades(mock_conn):
    cid = _insert_card(mock_conn, "r")
    mock_conn.execute(
        "INSERT INTO card_comments (card_id, author, body, created_at) "
        "VALUES (?, ?, ?, ?)",
        (cid, "me", "x", _now().isoformat()),
    )
    mock_conn.commit()
    from mait_code.tools.board.cli import cmd_remove

    cmd_remove(_ns(id=cid))
    assert (
        mock_conn.execute("SELECT id FROM cards WHERE id = ?", (cid,)).fetchone()
        is None
    )
    assert (
        mock_conn.execute(
            "SELECT COUNT(*) FROM card_comments WHERE card_id = ?", (cid,)
        ).fetchone()[0]
        == 0
    )


def test_cmd_remove_not_found(mock_conn):
    from mait_code.tools.board.cli import cmd_remove

    with pytest.raises(SystemExit):
        cmd_remove(_ns(id=999))


# --- --json on mutating subcommands ---


def test_cmd_add_json_emits_new_card(mock_conn, capsys):
    from mait_code.tools.board.cli import cmd_add

    cmd_add(
        _ns(
            title=["Fix", "login"],
            description="desc",
            priority="high",
            project=None,
            json=True,
        )
    )
    data = json.loads(capsys.readouterr().out)
    assert data["title"] == "Fix login"
    assert data["status"] == BACKLOG
    assert data["priority"] == "high"
    assert data["comments"] == []
    assert isinstance(data["id"], int)


def test_cmd_move_json_emits_card(mock_conn, capsys):
    from mait_code.tools.board.cli import cmd_move

    cid = _insert_card(mock_conn, "m")
    cmd_move(_ns(id=cid, status=REFINED, json=True))
    data = json.loads(capsys.readouterr().out)
    assert data["id"] == cid
    assert data["status"] == REFINED


def test_cmd_refine_json_keeps_warning_on_stderr(mock_conn, capsys):
    from mait_code.tools.board.cli import cmd_refine

    cid = _insert_card(mock_conn, "r")
    cmd_refine(_ns(id=cid, description="d", acceptance=None, json=True))
    captured = capsys.readouterr()
    assert "no acceptance criteria" in captured.err
    data = json.loads(captured.out)
    assert data["status"] == REFINED
    assert data["description"] == "d"


def test_cmd_complete_json_emits_card(mock_conn, capsys):
    from mait_code.tools.board.cli import cmd_complete

    cid = _insert_card(mock_conn, "c", status=IN_PROGRESS)
    cmd_complete(_ns(id=cid, summary=["shipped"], json=True))
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == DONE
    assert data["completion_summary"] == "shipped"
    assert data["completed_at"] is not None


def test_cmd_block_json_emits_tag_and_comment(mock_conn, capsys):
    from mait_code.tools.board.cli import cmd_block

    cid = _insert_card(mock_conn, "b")
    cmd_block(_ns(id=cid, reason=["waiting", "on", "infra"], json=True))
    data = json.loads(capsys.readouterr().out)
    assert BLOCKED_TAG in data["tags"]
    assert data["comments"][-1]["body"] == "Blocked: waiting on infra"


def test_cmd_unblock_json_emits_card(mock_conn, capsys):
    from mait_code.tools.board import service
    from mait_code.tools.board.cli import cmd_unblock

    cid = _insert_card(mock_conn, "b")
    service.block_card(mock_conn, cid)
    cmd_unblock(_ns(id=cid, json=True))
    data = json.loads(capsys.readouterr().out)
    assert BLOCKED_TAG not in data["tags"]


def test_cmd_tag_json_emits_card(mock_conn, capsys):
    from mait_code.tools.board.cli import cmd_tag

    cid = _insert_card(mock_conn, "t")
    cmd_tag(_ns(id=cid, tag="urgent", json=True))
    data = json.loads(capsys.readouterr().out)
    assert data["tags"] == ["urgent"]


def test_cmd_untag_json_emits_card(mock_conn, capsys):
    from mait_code.tools.board import service
    from mait_code.tools.board.cli import cmd_untag

    cid = _insert_card(mock_conn, "t")
    service.add_tag(mock_conn, cid, "urgent")
    cmd_untag(_ns(id=cid, tag="urgent", json=True))
    data = json.loads(capsys.readouterr().out)
    assert data["tags"] == []


def test_cmd_ref_add_json_emits_card(mock_conn, capsys):
    from mait_code.tools.board.cli import cmd_ref_add

    cid = _insert_card(mock_conn, "r")
    cmd_ref_add(_ns(id=cid, label="PR", value=["https://example.com/x"], json=True))
    data = json.loads(capsys.readouterr().out)
    assert data["references"] == [{"label": "PR", "value": "https://example.com/x"}]


def test_cmd_ref_remove_json_emits_card(mock_conn, capsys):
    from mait_code.tools.board import service
    from mait_code.tools.board.cli import cmd_ref_remove

    cid = _insert_card(mock_conn, "r")
    service.add_reference(mock_conn, cid, "a", "1")
    cmd_ref_remove(_ns(id=cid, position=1, json=True))
    data = json.loads(capsys.readouterr().out)
    assert data["references"] == []


def test_cmd_archive_json_emits_card(mock_conn, capsys):
    from mait_code.tools.board.cli import cmd_archive

    cid = _insert_card(mock_conn, "a")
    cmd_archive(_ns(id=cid, json=True))
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == ARCHIVED


def test_cmd_comment_json_emits_card(mock_conn, capsys):
    from mait_code.tools.board.cli import cmd_comment

    cid = _insert_card(mock_conn, "c")
    cmd_comment(_ns(id=cid, body=["looks", "good"], author="claude", json=True))
    data = json.loads(capsys.readouterr().out)
    assert data["comments"] == [
        {
            "author": "claude",
            "body": "looks good",
            "created_at": data["comments"][0]["created_at"],
        }
    ]


def test_cmd_edit_json_emits_card(mock_conn, capsys):
    from mait_code.tools.board.cli import cmd_edit

    cid = _insert_card(mock_conn, "old")
    cmd_edit(
        _ns(
            id=cid,
            title="new",
            description=None,
            priority=None,
            acceptance=None,
            project=None,
            json=True,
        )
    )
    data = json.loads(capsys.readouterr().out)
    assert data["title"] == "new"


def test_cmd_remove_json_emits_card_as_it_was(mock_conn, capsys):
    from mait_code.tools.board.cli import cmd_remove

    cid = _insert_card(mock_conn, "doomed")
    cmd_remove(_ns(id=cid, json=True))
    data = json.loads(capsys.readouterr().out)
    assert data["id"] == cid
    assert data["title"] == "doomed"
    assert (
        mock_conn.execute("SELECT id FROM cards WHERE id = ?", (cid,)).fetchone()
        is None
    )


def test_cmd_remove_json_not_found_exits(mock_conn, capsys):
    from mait_code.tools.board.cli import cmd_remove

    with pytest.raises(SystemExit):
        cmd_remove(_ns(id=999, json=True))
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "not found" in captured.err


# --- summary ---


def test_cmd_summary_counts(mock_conn, capsys):
    _insert_card(mock_conn, "b", status=BACKLOG)
    _insert_card(mock_conn, "r", status=REFINED)
    _insert_card(mock_conn, "r2", status=REFINED)
    from mait_code.tools.board.cli import cmd_summary

    cmd_summary(_ns(all=False, project=None, json=True, session=None))
    data = json.loads(capsys.readouterr().out)
    assert data["counts"][REFINED] == 2
    assert data["counts"][BACKLOG] == 1
    assert data["project"] == TEST_PROJECT


def test_cmd_summary_excludes_archived(mock_conn, capsys):
    _insert_card(mock_conn, "old", status=ARCHIVED)
    from mait_code.tools.board.cli import cmd_summary

    cmd_summary(_ns(all=False, project=None, json=False, session=None))
    assert "No cards" in capsys.readouterr().out


def test_cmd_summary_all_projects(mock_conn, capsys):
    _insert_card(mock_conn, "a", status=REFINED, project="proj-a")
    _insert_card(mock_conn, "b", status=DONE, project="proj-b")
    from mait_code.tools.board.cli import cmd_summary

    cmd_summary(_ns(all=True, project=None, json=True, session=None))
    data = json.loads(capsys.readouterr().out)
    assert data["project"] is None
    assert data["counts"][REFINED] == 1
    assert data["counts"][DONE] == 1


# --- Migration 6 and the locked runner ---


def _board_at(tmp_path, monkeypatch, version: int, name: str = "old.db"):
    """A board database migrated only as far as *version*, as on disk pre-upgrade."""
    from mait_code.tools.board import migrate

    path = tmp_path / name
    with monkeypatch.context() as m:
        m.setattr(migrate, "MIGRATIONS", migrate.MIGRATIONS[:version])
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA foreign_keys = ON")
        migrate.ensure_schema(conn)
        conn.close()
    return path


def test_migration_6_keeps_every_v5_row(tmp_path, monkeypatch):
    """Adding kind/parent_id/card_links leaves cards and their child rows intact."""
    path = _board_at(tmp_path, monkeypatch, 5)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys = ON")
    cid = _insert_card(conn, "survivor")
    conn.execute(
        "INSERT INTO card_comments (card_id, body, created_at) VALUES (?, 'c', 'x')",
        (cid,),
    )
    conn.execute("INSERT INTO card_tags (card_id, tag) VALUES (?, 'tui')", (cid,))
    conn.execute(
        "INSERT INTO card_references (card_id, position, label, value) "
        "VALUES (?, 1, 'PR', 'u')",
        (cid,),
    )
    conn.execute(
        "INSERT INTO card_sessions (card_id, session_id, pid, bound_at) "
        "VALUES (?, 's', 1, 'x')",
        (cid,),
    )
    conn.commit()
    tables = ("cards", "card_comments", "card_tags", "card_references", "card_sessions")

    def counts():
        return {
            t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables
        }

    before = counts()
    ensure_schema(conn)
    assert counts() == before
    assert conn.execute("SELECT kind, parent_id FROM cards").fetchall() == [
        ("card", None)
    ]
    assert (
        conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
        == MIGRATIONS[-1][0]
    )
    conn.close()


def test_ensure_schema_survives_a_stale_version_read(tmp_path, monkeypatch):
    """Two processes both read v5, one migrates first: the other must skip, not fail.

    This is the interleaving after an upgrade when the session-start hook, the
    CLI and the TUI open the board together - ``ADD COLUMN`` run twice would
    raise ``duplicate column``.
    """
    from mait_code.tools.board import migrate

    path = _board_at(tmp_path, monkeypatch, 5)
    first = sqlite3.connect(path)
    second = sqlite3.connect(path)
    try:
        migrate.ensure_schema(first)
        # The second connection's unlocked read happened before the first
        # committed, so it still believes the schema is at v5.
        monkeypatch.setattr(migrate, "_current_version", lambda conn: 5)
        migrate.ensure_schema(second)
        rows = second.execute(
            "SELECT COUNT(*) FROM schema_version WHERE version = 6"
        ).fetchone()[0]
        assert rows == 1
    finally:
        first.close()
        second.close()


def test_ensure_schema_from_two_threads_at_once(tmp_path, monkeypatch):
    """Real concurrency: two connections migrate the same v5 file together."""
    import threading

    path = _board_at(tmp_path, monkeypatch, 5)
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def migrate_once() -> None:
        conn = sqlite3.connect(path, timeout=10)
        try:
            barrier.wait()
            ensure_schema(conn)
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assert
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=migrate_once) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    conn = sqlite3.connect(path)
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM schema_version WHERE version = 6"
        ).fetchone()[0]
        == 1
    )
    conn.close()


def test_failed_migration_rolls_back_and_records_nothing(tmp_path, monkeypatch):
    from mait_code.tools.board import migrate

    def _boom(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE half_done (id INTEGER)")
        raise RuntimeError("boom")

    monkeypatch.setattr(migrate, "MIGRATIONS", [*migrate.MIGRATIONS, (999, "x", _boom)])
    conn = sqlite3.connect(tmp_path / "boom.db")
    try:
        with pytest.raises(RuntimeError):
            migrate.ensure_schema(conn)
        assert not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'half_done'"
        ).fetchone()
        # MIGRATIONS[-1] is the patched-in failure; the last real one stands.
        assert (
            conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
            == migrate.MIGRATIONS[-2][0]
        )
    finally:
        conn.close()
