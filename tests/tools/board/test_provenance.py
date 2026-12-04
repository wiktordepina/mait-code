"""Tests for the readiness gate's provenance: approving ``auto`` and review records.

Covers migration 9, ``service.approve_card`` and the refusal of ``auto``
through ``edit``/``refine``, design-review records, the gate's ordering rules
between content, review and approval, and the ``approve`` and
``design-review record`` commands.
"""

import argparse
import json
import sqlite3

import pytest

from mait_code.tools.board import export, readiness, service
from mait_code.tools.board.cli import (
    cmd_approve,
    cmd_design_review_record,
    cmd_edit,
    cmd_refine,
    cmd_show,
)
from mait_code.tools.board.columns import ARCHIVED, DONE

from tests.tools.board.conftest import TEST_PROJECT
from tests.tools.board.test_readiness import READY_DESCRIPTION

T0 = "2026-12-04T10:00:00+00:00"
T1 = "2026-12-04T11:00:00+00:00"
T2 = "2026-12-04T12:00:00+00:00"


def _card(conn: sqlite3.Connection) -> int:
    cid = service.add_card(conn, project=TEST_PROJECT, title="c")
    service.refine_card(conn, cid, description=READY_DESCRIPTION, acceptance="a")
    return cid


def _codes(conn: sqlite3.Connection, cid: int) -> list[str]:
    return [r["code"] for r in readiness.check_card(conn, cid)["reasons"]]


def _ns(**kwargs):
    kwargs.setdefault("json", False)
    return argparse.Namespace(**kwargs)


def _stamp(conn, cid, *, content, review, approved) -> None:
    """Pin the content, review and approval times, so ordering tests can't tie."""
    service.record_design_review(conn, cid, "report", author="claude")
    service.approve_card(conn, cid, via="cli")
    conn.execute(
        "UPDATE cards SET content_updated_at = ?, autonomy_approved_at = ? "
        "WHERE id = ?",
        (content, approved, cid),
    )
    conn.execute(
        "UPDATE card_design_reviews SET created_at = ? WHERE card_id = ?",
        (review, cid),
    )
    conn.commit()


# --- Migration 9 ---


def test_migration_9_upgrades_a_v8_board(tmp_path, monkeypatch):
    from mait_code.tools.board import migrate

    path = tmp_path / "v8.db"
    with monkeypatch.context() as m:
        m.setattr(migrate, "MIGRATIONS", migrate.MIGRATIONS[:8])
        conn = sqlite3.connect(path)
        migrate.ensure_schema(conn)
        conn.execute(
            "INSERT INTO cards (project, title, status, priority, created_at, "
            "updated_at, autonomy) VALUES ('p', 'old', 'refined', 'medium', "
            "'2026-01-01', '2026-01-01', 'auto')"
        )
        conn.commit()
        conn.close()

    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys = ON")
    migrate.ensure_schema(conn)
    card = service.get_card(conn, 1)
    assert card["autonomy"] == "auto"
    assert card["autonomy_approved_at"] is None
    # An auto level set before approvals existed doesn't pass the gate.
    assert "auto_unapproved" in _codes(conn, 1)
    assert service.get_design_reviews(conn, 1) == []
    conn.close()


def test_approval_via_check_constraint(board_db):
    cid = _card(board_db)
    with pytest.raises(sqlite3.IntegrityError):
        board_db.execute(
            "UPDATE cards SET autonomy_approved_via = 'remote' WHERE id = ?", (cid,)
        )


def test_review_body_check_constraint(board_db):
    cid = _card(board_db)
    with pytest.raises(sqlite3.IntegrityError):
        board_db.execute(
            "INSERT INTO card_design_reviews (card_id, author, body, created_at) "
            "VALUES (?, 'me', '   ', ?)",
            (cid, T0),
        )


# --- Approving auto ---


@pytest.mark.parametrize("via", ["cli", "tui"])
def test_approve_sets_auto_and_stamps(board_db, via):
    cid = _card(board_db)
    service.approve_card(board_db, cid, via=via)
    card = service.get_card(board_db, cid)
    assert card["autonomy"] == "auto"
    assert card["autonomy_approved_via"] == via
    assert card["autonomy_approved_at"] is not None


def test_approve_refuses_an_unknown_surface(board_db):
    cid = _card(board_db)
    with pytest.raises(ValueError, match="via must be one of"):
        service.approve_card(board_db, cid, via="remote")
    assert service.get_card(board_db, cid)["autonomy"] is None


def test_approve_refuses_an_epic(board_db):
    eid = service.add_card(board_db, project=None, title="e", kind="epic")
    with pytest.raises(service.RelationError, match="epic"):
        service.approve_card(board_db, eid, via="cli")


@pytest.mark.parametrize("status", [DONE, ARCHIVED])
def test_approve_refuses_a_closed_card(board_db, status):
    cid = _card(board_db)
    service.move_card(board_db, cid, status)
    with pytest.raises(service.CardClosed):
        service.approve_card(board_db, cid, via="cli")
    assert service.get_card(board_db, cid)["autonomy"] is None


def test_approve_unknown_card(board_db):
    with pytest.raises(service.CardNotFound):
        service.approve_card(board_db, 999, via="cli")


def test_edit_and_refine_refuse_auto(board_db):
    cid = _card(board_db)
    with pytest.raises(service.ApprovalRequired, match="mc-tool-board approve"):
        service.edit_card(board_db, cid, autonomy="auto")
    with pytest.raises(service.ApprovalRequired):
        service.refine_card(board_db, cid, autonomy="auto")
    assert service.get_card(board_db, cid)["autonomy"] is None


def test_refused_auto_edit_changes_nothing_else(board_db):
    cid = _card(board_db)
    with pytest.raises(service.ApprovalRequired):
        service.edit_card(board_db, cid, title="new", autonomy="auto")
    assert service.get_card(board_db, cid)["title"] == "c"


@pytest.mark.parametrize("level", ["assisted", "manual", None])
def test_lowering_autonomy_clears_the_approval(board_db, level):
    cid = _card(board_db)
    service.approve_card(board_db, cid, via="cli")
    service.edit_card(board_db, cid, autonomy=level)
    card = service.get_card(board_db, cid)
    assert card["autonomy"] == level
    assert card["autonomy_approved_at"] is None
    assert card["autonomy_approved_via"] is None


def test_refine_lowering_autonomy_clears_the_approval(board_db):
    cid = _card(board_db)
    service.approve_card(board_db, cid, via="cli")
    service.refine_card(board_db, cid, autonomy="manual")
    assert service.get_card(board_db, cid)["autonomy_approved_at"] is None


def test_edit_without_autonomy_keeps_the_approval(board_db):
    cid = _card(board_db)
    service.approve_card(board_db, cid, via="cli")
    service.edit_card(board_db, cid, priority="high")
    assert service.get_card(board_db, cid)["autonomy_approved_via"] == "cli"


# --- Design-review records ---


def test_record_and_list_reviews(board_db):
    cid = _card(board_db)
    service.record_design_review(board_db, cid, "first", author="claude")
    service.record_design_review(board_db, cid, "second", author="me")
    reviews = service.get_design_reviews(board_db, cid)
    assert [(r["author"], r["body"]) for r in reviews] == [
        ("claude", "first"),
        ("me", "second"),
    ]


def test_record_refuses_a_blank_body(board_db):
    cid = _card(board_db)
    with pytest.raises(ValueError, match="needs a body"):
        service.record_design_review(board_db, cid, "  \n", author="claude")


def test_record_refuses_an_epic(board_db):
    eid = service.add_card(board_db, project=None, title="e", kind="epic")
    with pytest.raises(service.RelationError):
        service.record_design_review(board_db, eid, "report", author="me")


def test_record_is_not_a_content_change(board_db):
    cid = _card(board_db)
    before = service.get_card(board_db, cid)["content_updated_at"]
    service.record_design_review(board_db, cid, "report", author="claude")
    assert service.get_card(board_db, cid)["content_updated_at"] == before


def test_reviews_go_with_a_removed_card(board_db):
    cid = _card(board_db)
    service.record_design_review(board_db, cid, "report", author="claude")
    service.remove_card(board_db, cid)
    count = board_db.execute("SELECT COUNT(*) FROM card_design_reviews").fetchone()
    assert count[0] == 0


# --- The gate's ordering ---


@pytest.mark.parametrize(
    ("content", "review", "approved", "codes"),
    [
        # refine, review, approve: the order the gate wants.
        (T0, T1, T2, []),
        # approve, then review: the user approved without seeing it.
        (T0, T2, T1, ["approved_before_review"]),
        # review, approve, then edit: both the review and approval are stale.
        (T2, T0, T1, ["changed_after_review", "changed_after_approval"]),
        # review after the edit, but the approval predates both.
        (T1, T2, T0, ["changed_after_approval", "approved_before_review"]),
    ],
    ids=["in-order", "approved-before-review", "edited-last", "approval-oldest"],
)
def test_gate_orders_content_review_and_approval(
    board_db, content, review, approved, codes
):
    cid = _card(board_db)
    _stamp(board_db, cid, content=content, review=review, approved=approved)
    assert _codes(board_db, cid) == codes


def test_auto_unapproved(board_db):
    cid = _card(board_db)
    service.record_design_review(board_db, cid, "report", author="claude")
    # Only a pre-v9 board, or a direct write, holds auto without a stamp.
    board_db.execute("UPDATE cards SET autonomy = 'auto' WHERE id = ?", (cid,))
    assert _codes(board_db, cid) == ["auto_unapproved"]


def _ticking_clock(monkeypatch) -> None:
    """Make every service stamp strictly later than the last and than T2."""
    ticks = iter(range(1, 1000))
    monkeypatch.setattr(
        service, "_now", lambda: f"2030-01-01T00:{next(ticks):02d}:00+00:00"
    )


def test_reapproving_after_an_edit_restores_eligibility(board_db, monkeypatch):
    cid = _card(board_db)
    _stamp(board_db, cid, content=T0, review=T1, approved=T2)
    _ticking_clock(monkeypatch)
    service.edit_card(board_db, cid, acceptance_criteria="b")
    service.record_design_review(board_db, cid, "second look", author="claude")
    assert _codes(board_db, cid) == [
        "changed_after_approval",
        "approved_before_review",
    ]
    service.approve_card(board_db, cid, via="tui")
    assert readiness.check_card(board_db, cid)["eligible"]


def test_a_project_move_withdraws_review_and_approval(board_db, monkeypatch):
    """Paths globs resolve in the card's repository, so a move is a new card."""
    cid = _card(board_db)
    _stamp(board_db, cid, content=T0, review=T1, approved=T2)
    _ticking_clock(monkeypatch)
    service.edit_card(board_db, cid, project="another-repo")
    assert _codes(board_db, cid) == ["changed_after_review", "changed_after_approval"]


def test_saving_the_same_project_is_not_a_move(board_db):
    cid = _card(board_db)
    _stamp(board_db, cid, content=T0, review=T1, approved=T2)
    service.edit_card(board_db, cid, project=TEST_PROJECT)
    assert readiness.check_card(board_db, cid)["eligible"]


@pytest.mark.parametrize("column", ["autonomy_approved_at", "autonomy_approved_via"])
def test_edit_refuses_the_approval_columns(board_db, column):
    cid = _card(board_db)
    with pytest.raises(ValueError, match="approve_card sets the approval"):
        service.edit_card(board_db, cid, **{column: "2099-01-01T00:00:00+00:00"})
    assert service.get_card(board_db, cid)[column] is None


def test_latest_review_is_the_one_that_counts(board_db):
    cid = _card(board_db)
    _stamp(board_db, cid, content=T1, review=T0, approved=T2)
    assert "changed_after_review" in _codes(board_db, cid)
    service.record_design_review(board_db, cid, "after the edit", author="claude")
    service.approve_card(board_db, cid, via="cli")
    assert readiness.check_card(board_db, cid)["eligible"]


# --- Commands ---


def test_cmd_approve(mock_conn, capsys):
    cid = _card(mock_conn)
    cmd_approve(_ns(id=cid))
    assert "approved for auto" in capsys.readouterr().out
    assert service.get_card(mock_conn, cid)["autonomy_approved_via"] == "cli"


def test_cmd_approve_json(mock_conn, capsys):
    cid = _card(mock_conn)
    cmd_approve(_ns(id=cid, json=True))
    assert json.loads(capsys.readouterr().out)["autonomy"] == "auto"


def test_cmd_approve_closed_card_exits_one(mock_conn, capsys):
    cid = _card(mock_conn)
    service.move_card(mock_conn, cid, DONE)
    with pytest.raises(SystemExit) as exc:
        cmd_approve(_ns(id=cid))
    assert exc.value.code == 1
    assert "only open cards run" in capsys.readouterr().err


def test_cmd_approve_missing_card(mock_conn):
    with pytest.raises(SystemExit) as exc:
        cmd_approve(_ns(id=999))
    assert exc.value.code == 1


@pytest.mark.parametrize("verb", ["edit", "refine"])
def test_cli_refuses_auto_with_a_pointer(mock_conn, capsys, verb):
    cid = _card(mock_conn)
    with pytest.raises(SystemExit) as exc:
        if verb == "edit":
            cmd_edit(
                _ns(
                    id=cid,
                    title=None,
                    description=None,
                    priority=None,
                    acceptance=None,
                    project=None,
                    parent=None,
                    autonomy="auto",
                )
            )
        else:
            cmd_refine(_ns(id=cid, description=None, acceptance=None, autonomy="auto"))
    assert exc.value.code == 1
    assert f"mc-tool-board approve {cid}" in capsys.readouterr().err
    assert service.get_card(mock_conn, cid)["autonomy"] is None


def test_cmd_design_review_record(mock_conn, capsys):
    cid = _card(mock_conn)
    cmd_design_review_record(_ns(id=cid, body="the report", author="claude"))
    assert "Design review recorded" in capsys.readouterr().out
    (review,) = service.get_design_reviews(mock_conn, cid)
    assert (review["author"], review["body"]) == ("claude", "the report")


def test_cmd_design_review_record_reads_a_file(mock_conn, tmp_path, monkeypatch):
    import mait_code.tools.board.cli as cli_mod

    path = tmp_path / "review.md"
    path.write_text("## Findings\n\nnone\n")
    monkeypatch.setattr(cli_mod, "_read_text_file", lambda p: path.read_text()[:-1])
    cid = _card(mock_conn)
    cmd_design_review_record(
        _ns(id=cid, body=None, body_file=str(path), author="claude")
    )
    assert service.get_design_reviews(mock_conn, cid)[0]["body"] == (
        "## Findings\n\nnone"
    )


def test_design_review_record_requires_an_author(mock_conn, monkeypatch, capsys):
    from mait_code.tools.board import cli

    cid = _card(mock_conn)
    monkeypatch.setattr(
        "sys.argv",
        ["mc-tool-board", "design-review", "record", str(cid), "--body", "r"],
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    assert "--author" in capsys.readouterr().err
    assert service.get_design_reviews(mock_conn, cid) == []


def test_cmd_design_review_record_refuses_blank(mock_conn):
    cid = _card(mock_conn)
    with pytest.raises(SystemExit) as exc:
        cmd_design_review_record(_ns(id=cid, body="  ", author="me"))
    assert exc.value.code == 1
    assert service.get_design_reviews(mock_conn, cid) == []


def test_show_lists_reviews_briefly_and_json_carries_bodies(mock_conn, capsys):
    cid = _card(mock_conn)
    service.record_design_review(mock_conn, cid, "a long report body", author="claude")
    cmd_show(_ns(id=cid))
    out = capsys.readouterr().out
    assert "Design reviews (1):" in out
    assert "[claude]" in out
    assert "a long report body" not in out
    cmd_show(_ns(id=cid, json=True))
    payload = json.loads(capsys.readouterr().out)
    assert payload["design_reviews"][0]["body"] == "a long report body"


@pytest.mark.parametrize(
    ("approve", "expected"),
    [(True, "auto (approved via cli, "), (False, "auto (unapproved)")],
)
def test_show_and_export_display_the_approval_state(
    mock_conn, capsys, approve, expected
):
    cid = _card(mock_conn)
    if approve:
        service.approve_card(mock_conn, cid, via="cli")
    else:
        mock_conn.execute("UPDATE cards SET autonomy = 'auto' WHERE id = ?", (cid,))
    cmd_show(_ns(id=cid))
    assert f"autonomy: {expected}" in capsys.readouterr().out
    assert f"- **Autonomy:** {expected}" in export.export_card(mock_conn, cid)


def test_export_markdown_carries_review_bodies(board_db):
    cid = _card(board_db)
    service.record_design_review(board_db, cid, "the report", author="claude")
    document = export.export_card(board_db, cid)
    assert "## Design reviews" in document
    assert "> the report" in document


def test_autonomy_text():
    assert export.autonomy_text({"autonomy": None}) == ""
    assert export.autonomy_text({"autonomy": "manual"}) == "manual"
    assert (
        export.autonomy_text(
            {
                "autonomy": "auto",
                "autonomy_approved_at": T0,
                "autonomy_approved_via": "tui",
            }
        )
        == "auto (approved via tui, 2026-12-04 10:00)"
    )
