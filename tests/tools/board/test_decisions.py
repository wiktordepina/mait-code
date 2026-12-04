"""Tests for the decision log: decisions a playbook run makes in place of asking.

Covers migration 10's constraints, the service's add / list / resolve rules
(which run a log is read from, per-run numbering, the note requirement), and
the ``decision`` CLI verbs with the ``show`` and export surfaces.
"""

import json
import sqlite3

import pytest

from mait_code.tools.board import export, service
from mait_code.tools.board.columns import (
    DECIDER_USER,
    DECISION_ACCEPTED,
    DECISION_AMENDED,
    DECISION_OPEN,
    DECISION_OVERRIDDEN,
    DONE,
    IN_PROGRESS,
)
from mait_code.tools.board.db import connection

from tests.tools.board.conftest import TEST_PROJECT

STEPS = ["refine", "implement"]


def _card(conn, *, run: bool = True) -> int:
    cid = service.add_card(conn, project=TEST_PROJECT, title="card")
    service.move_card(conn, cid, IN_PROGRESS)
    if run:
        service.start_run(conn, cid, "work", STEPS)
    return cid


def _add(conn, cid: int, choice: str = "a choice", **fields) -> int:
    fields.setdefault("step", "implement")
    fields.setdefault("category", "assumption")
    return service.add_decision(conn, cid, choice=choice, **fields)


def _log(conn, cid: int) -> dict:
    group = service.get_decisions(conn, cid)
    assert group is not None
    return group


# --- Schema ---


def test_seq_is_unique_per_run(board_db: sqlite3.Connection):
    cid = _card(board_db)
    _add(board_db, cid)
    run_id = _log(board_db, cid)["run"]["id"]
    with pytest.raises(sqlite3.IntegrityError):
        board_db.execute(
            "INSERT INTO card_decisions (card_id, run_id, seq, step, category, "
            "choice, decided_by, created_at) "
            "VALUES (?, ?, 1, 'implement', 'assumption', 'x', 'claude', 'now')",
            (cid, run_id),
        )


def test_removing_a_card_removes_its_decisions(board_db: sqlite3.Connection):
    cid = _card(board_db)
    _add(board_db, cid)
    service.remove_card(board_db, cid)
    assert board_db.execute("SELECT COUNT(*) FROM card_decisions").fetchone()[0] == 0


# --- add ---


def test_add_numbers_decisions_per_run(board_db: sqlite3.Connection):
    cid = _card(board_db)
    assert [_add(board_db, cid) for _ in range(3)] == [1, 2, 3]
    service.start_run(board_db, cid, "work", STEPS, replace=True)
    assert _add(board_db, cid) == 1


def test_add_records_every_field(board_db: sqlite3.Connection):
    cid = _card(board_db)
    _add(
        board_db,
        cid,
        "  keep it in service.py  ",
        step="refine",
        category="naming",
        context="ctx",
        alternatives="a module of its own",
        reasoning="the runs live there",
        depends_on="D0 holds",
    )
    (decision,) = _log(board_db, cid)["decisions"]
    assert decision["id"] == "D1"
    assert decision["choice"] == "keep it in service.py"
    assert decision["step"] == "refine"
    assert decision["category"] == "naming"
    assert decision["context"] == "ctx"
    assert decision["alternatives"] == "a module of its own"
    assert decision["reasoning"] == "the runs live there"
    assert decision["depends_on"] == "D0 holds"
    assert decision["decided_by"] == "claude"
    assert decision["status"] == DECISION_OPEN
    assert decision["resolution"] is None
    assert decision["resolved_at"] is None


def test_add_accepted_by_user_is_resolved_at_once(board_db: sqlite3.Connection):
    cid = _card(board_db)
    _add(
        board_db,
        cid,
        category="finding-fixed",
        decided_by=DECIDER_USER,
        status=DECISION_ACCEPTED,
    )
    (decision,) = _log(board_db, cid)["decisions"]
    assert decision["decided_by"] == DECIDER_USER
    assert decision["status"] == DECISION_ACCEPTED
    assert decision["resolved_at"] is not None


def test_add_without_an_open_run_is_refused(board_db: sqlite3.Connection):
    cid = _card(board_db, run=False)
    with pytest.raises(service.DecisionRefused, match="no open run"):
        _add(board_db, cid)
    service.start_run(board_db, cid, "work", STEPS)
    service.end_run(board_db, cid)
    with pytest.raises(service.DecisionRefused, match="no open run"):
        _add(board_db, cid)


def test_add_refuses_a_step_the_run_lacks(board_db: sqlite3.Connection):
    cid = _card(board_db)
    with pytest.raises(service.DecisionRefused, match="no step 'deploy'"):
        _add(board_db, cid, step="deploy")


@pytest.mark.parametrize(
    "fields",
    [
        {"category": "whim"},
        {"decided_by": "robot"},
        {"status": DECISION_OVERRIDDEN},
        {"choice": "   "},
    ],
)
def test_add_refuses_bad_values(board_db: sqlite3.Connection, fields):
    cid = _card(board_db)
    with pytest.raises(ValueError):
        service.add_decision(
            board_db,
            cid,
            **{"step": "implement", "category": "assumption", "choice": "x", **fields},
        )


def test_decisions_leave_content_updated_at_alone(board_db: sqlite3.Connection):
    cid = _card(board_db)
    before = service.get_card(board_db, cid)["content_updated_at"]
    _add(board_db, cid)
    service.resolve_decision(board_db, cid, 1, DECISION_ACCEPTED)
    service.accept_open_decisions(board_db, cid)
    assert service.get_card(board_db, cid)["content_updated_at"] == before


# --- Which run ---


def test_no_runs_means_no_log(board_db: sqlite3.Connection):
    cid = _card(board_db, run=False)
    assert service.get_decisions(board_db, cid) is None
    assert service.list_decisions(board_db, cid) == []


def test_log_falls_back_to_the_latest_ended_run(board_db: sqlite3.Connection):
    cid = _card(board_db)
    _add(board_db, cid, "first run")
    service.end_run(board_db, cid)
    log = _log(board_db, cid)
    assert log["run"]["playbook"] == "work"
    assert log["run"]["ended_at"] is not None
    assert [d["choice"] for d in log["decisions"]] == ["first run"]


def test_log_survives_closing_the_card(board_db: sqlite3.Connection):
    cid = _card(board_db)
    _add(board_db, cid, "kept")
    service.complete_card(board_db, cid, summary="done")
    assert service.get_card(board_db, cid)["status"] == DONE
    assert [d["choice"] for d in _log(board_db, cid)["decisions"]] == ["kept"]


def test_open_run_wins_over_a_later_numbered_ended_one(board_db: sqlite3.Connection):
    cid = _card(board_db)
    _add(board_db, cid, "old")
    service.start_run(board_db, cid, "work", STEPS, replace=True)
    _add(board_db, cid, "new")
    assert [d["choice"] for d in _log(board_db, cid)["decisions"]] == ["new"]


def test_list_decisions_covers_every_run_newest_first(board_db: sqlite3.Connection):
    cid = _card(board_db)
    _add(board_db, cid, "old")
    service.start_run(board_db, cid, "work", STEPS, replace=True)
    groups = service.list_decisions(board_db, cid)
    assert [[d["choice"] for d in g["decisions"]] for g in groups] == [[], ["old"]]


# --- resolve ---


def test_resolve_needs_a_note_to_override_or_amend(board_db: sqlite3.Connection):
    cid = _card(board_db)
    _add(board_db, cid)
    for status in (DECISION_OVERRIDDEN, DECISION_AMENDED):
        with pytest.raises(service.DecisionRefused, match="needs a note"):
            service.resolve_decision(board_db, cid, 1, status)
    service.resolve_decision(board_db, cid, 1, DECISION_AMENDED, note="tweak it")
    (decision,) = _log(board_db, cid)["decisions"]
    assert decision["status"] == DECISION_AMENDED
    assert decision["resolution"] == "tweak it"
    assert decision["resolved_at"] is not None


def test_resolve_again_replaces_the_verdict(board_db: sqlite3.Connection):
    cid = _card(board_db)
    _add(board_db, cid)
    service.resolve_decision(board_db, cid, 1, DECISION_OVERRIDDEN, note="no")
    service.resolve_decision(board_db, cid, 1, DECISION_ACCEPTED)
    (decision,) = _log(board_db, cid)["decisions"]
    assert decision["status"] == DECISION_ACCEPTED
    assert decision["resolution"] is None


def test_resolve_reaches_an_ended_run(board_db: sqlite3.Connection):
    cid = _card(board_db)
    _add(board_db, cid)
    service.end_run(board_db, cid)
    service.resolve_decision(board_db, cid, 1, DECISION_ACCEPTED)
    assert _log(board_db, cid)["decisions"][0]["status"] == DECISION_ACCEPTED


def test_resolve_refuses_unknown_decisions_and_runless_cards(
    board_db: sqlite3.Connection,
):
    cid = _card(board_db)
    with pytest.raises(service.DecisionRefused, match="no decision D4"):
        service.resolve_decision(board_db, cid, 4, DECISION_ACCEPTED)
    bare = _card(board_db, run=False)
    with pytest.raises(service.DecisionRefused, match="no runs"):
        service.resolve_decision(board_db, bare, 1, DECISION_ACCEPTED)
    with pytest.raises(service.DecisionRefused, match="no runs"):
        service.accept_open_decisions(board_db, bare)
    with pytest.raises(ValueError):
        service.resolve_decision(board_db, cid, 1, DECISION_OPEN)


def test_accept_open_leaves_settled_decisions_alone(board_db: sqlite3.Connection):
    cid = _card(board_db)
    for _ in range(3):
        _add(board_db, cid)
    service.resolve_decision(board_db, cid, 2, DECISION_OVERRIDDEN, note="other")
    assert service.accept_open_decisions(board_db, cid) == 2
    statuses = [d["status"] for d in _log(board_db, cid)["decisions"]]
    assert statuses == [DECISION_ACCEPTED, DECISION_OVERRIDDEN, DECISION_ACCEPTED]
    assert service.accept_open_decisions(board_db, cid) == 0


@pytest.mark.parametrize(
    ("text", "seq"), [("D3", 3), ("d3", 3), ("3", 3), (" D12 ", 12)]
)
def test_parse_decision_id(text: str, seq: int):
    assert service.parse_decision_id(text) == seq


@pytest.mark.parametrize("text", ["", "D", "D0", "X3", "D-1", "3a"])
def test_parse_decision_id_refuses(text: str):
    with pytest.raises(ValueError):
        service.parse_decision_id(text)


# --- Rendering ---


def test_decision_lines_group_by_category(board_db: sqlite3.Connection):
    cid = _card(board_db)
    _add(board_db, cid, "card it", category="proposed-card")
    _add(board_db, cid, "assume it", reasoning="one\ntwo")
    lines = export.decision_lines(_log(board_db, cid))
    assert lines[0].startswith("Decisions: 2 (2 open) · run ")
    assert lines[1:] == [
        "  assumption",
        "    D2 [open] (implement, claude) assume it",
        "        reasoning: one\n                   two",
        "  proposed-card",
        "    D1 [open] (implement, claude) card it",
    ]
    brief = export.decision_lines(_log(board_db, cid), full=False)
    assert not any("reasoning" in line for line in brief)


# --- CLI ---


def _main(monkeypatch, *argv: str) -> None:
    from mait_code.tools.board.cli import main

    monkeypatch.setattr("mait_code.tools.board.cli.get_project", lambda: TEST_PROJECT)
    monkeypatch.setattr("sys.argv", ["mc-tool-board", *argv])
    main()


def _cli_card() -> int:
    with connection() as conn:
        return _card(conn)


def test_cli_add_list_resolve(monkeypatch, capsys):
    cid = _cli_card()
    _main(
        monkeypatch,
        "decision",
        "add",
        str(cid),
        "--step",
        "implement",
        "--category",
        "scope",
        "--choice",
        "leave the TUI alone",
    )
    assert capsys.readouterr().out == f"Card #{cid}: logged D1.\n"
    _main(
        monkeypatch,
        "decision",
        "add",
        str(cid),
        "--step",
        "refine",
        "--category",
        "finding-fixed",
        "--choice",
        "fixed H1",
        "--decided-by",
        "user",
        "--status",
        "accepted",
    )
    capsys.readouterr()

    _main(monkeypatch, "decision", "list", str(cid), "--open")
    out = capsys.readouterr().out
    assert "D1 [open] (implement, claude) leave the TUI alone" in out
    assert "D2" not in out

    _main(monkeypatch, "decision", "list", str(cid), "--step", "refine", "--json")
    payload = json.loads(capsys.readouterr().out)
    assert [d["id"] for d in payload["decisions"]] == ["D2"]
    assert payload["run"]["playbook"] == "work"

    _main(
        monkeypatch,
        "decision",
        "resolve",
        str(cid),
        "D1",
        "overridden",
        "--note",
        "touch it after all",
    )
    assert capsys.readouterr().out == f"Card #{cid}: D1 → overridden.\n"
    _main(monkeypatch, "decision", "resolve", str(cid), "--all-open", "accepted")
    assert capsys.readouterr().out == f"Card #{cid}: accepted 0 open decision(s).\n"


def test_cli_add_reads_text_files(monkeypatch, capsys, tmp_path):
    import mait_code.tools.board.cli as cli_mod

    monkeypatch.setattr(cli_mod, "TEXT_FILE_ROOT", tmp_path)
    reasoning = tmp_path / "why.md"
    reasoning.write_text("line one\nline two\n", encoding="utf-8")
    cid = _cli_card()
    _main(
        monkeypatch,
        "decision",
        "add",
        str(cid),
        "--step",
        "implement",
        "--category",
        "assumption",
        "--choice",
        "x",
        "--reasoning-file",
        str(reasoning),
        "--json",
    )
    card = json.loads(capsys.readouterr().out)
    assert card["decisions"]["decisions"][0]["reasoning"] == "line one\nline two"


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["D1", "overridden"], "needs a note"),
        (["D9", "accepted"], "no decision D9"),
        (["D1", "pending"], "status must be one of"),
        (["Dx", "accepted"], "not a decision id"),
        (["D1"], "give a decision and a status"),
        (["--all-open", "overridden"], "--all-open takes one status"),
    ],
)
def test_cli_resolve_refusals(monkeypatch, capsys, argv, message):
    cid = _cli_card()
    with connection() as conn:
        _add(conn, cid)
    with pytest.raises(SystemExit) as exc:
        _main(monkeypatch, "decision", "resolve", str(cid), *argv)
    assert exc.value.code == 1
    assert message in capsys.readouterr().err


def test_cli_list_without_runs(monkeypatch, capsys):
    with connection() as conn:
        cid = _card(conn, run=False)
    _main(monkeypatch, "decision", "list", str(cid))
    assert capsys.readouterr().out == f"Card #{cid} has no runs, so no decisions.\n"
    _main(monkeypatch, "decision", "list", str(cid), "--json")
    assert json.loads(capsys.readouterr().out) is None
    _main(monkeypatch, "decision", "list", str(cid), "--all", "--json")
    assert json.loads(capsys.readouterr().out) == []


def test_show_and_export_carry_the_ended_runs_log(monkeypatch, capsys):
    cid = _cli_card()
    with connection() as conn:
        _add(conn, cid, "kept after the run", reasoning="hidden in show")
        service.end_run(conn, cid)

    _main(monkeypatch, "show", str(cid))
    out = capsys.readouterr().out
    assert "D1 [open] (implement, claude) kept after the run" in out
    assert "hidden in show" not in out

    _main(monkeypatch, "show", str(cid), "--json")
    card = json.loads(capsys.readouterr().out)
    assert card["decisions"]["decisions"][0]["choice"] == "kept after the run"

    with connection() as conn:
        markdown = export.export_card(conn, cid)
        data = json.loads(export.export_card(conn, cid, export.JSON))
    assert "## Decisions" in markdown
    assert "- **D1** (open, implement, by claude): kept after the run" in markdown
    assert "  - *reasoning:* hidden in show" in markdown
    assert data["decisions"]["decisions"][0]["id"] == "D1"


def test_epic_and_board_exports_leave_decisions_out(monkeypatch):
    cid = _cli_card()
    with connection() as conn:
        _add(conn, cid)
        board = json.loads(export.export_board(conn, fmt=export.JSON))
    assert all("decisions" not in card for card in board)


def test_resolve_reaches_a_replaced_run(board_db: sqlite3.Connection):
    cid = _card(board_db)
    _add(board_db, cid, "left open")
    old_run = _log(board_db, cid)["run"]["id"]
    service.start_run(board_db, cid, "work", STEPS, replace=True)
    _add(board_db, cid, "current")

    service.resolve_decision(
        board_db, cid, 1, DECISION_OVERRIDDEN, note="dropped", run_id=old_run
    )
    assert service.accept_open_decisions(board_db, cid, run_id=old_run) == 0
    (old,) = (
        g for g in service.list_decisions(board_db, cid) if g["run"]["id"] == old_run
    )
    assert old["decisions"][0]["status"] == DECISION_OVERRIDDEN
    assert _log(board_db, cid)["decisions"][0]["status"] == DECISION_OPEN


def test_resolve_refuses_another_cards_run(board_db: sqlite3.Connection):
    cid = _card(board_db)
    other = _card(board_db)
    other_run = _log(board_db, other)["run"]["id"]
    with pytest.raises(service.DecisionRefused, match=f"no run {other_run}"):
        service.resolve_decision(board_db, cid, 1, DECISION_ACCEPTED, run_id=other_run)
    with pytest.raises(service.DecisionRefused, match=f"no run {other_run}"):
        service.accept_open_decisions(board_db, cid, run_id=other_run)


def test_cli_resolve_with_run(monkeypatch, capsys):
    cid = _cli_card()
    with connection() as conn:
        _add(conn, cid)
        old_run = _log(conn, cid)["run"]["id"]
        service.start_run(conn, cid, "work", STEPS, replace=True)
    _main(
        monkeypatch,
        "decision",
        "resolve",
        str(cid),
        "--all-open",
        "accepted",
        "--run",
        str(old_run),
    )
    assert capsys.readouterr().out == f"Card #{cid}: accepted 1 open decision(s).\n"


def test_accept_open_refuses_open_proposed_cards(board_db: sqlite3.Connection):
    cid = _card(board_db)
    _add(board_db, cid, "an assumption")
    _add(board_db, cid, "card one", category="proposed-card")
    _add(board_db, cid, "card two", category="proposed-card")
    with pytest.raises(service.DecisionRefused, match="proposed cards D2, D3"):
        service.accept_open_decisions(board_db, cid)
    assert _log(board_db, cid)["decisions"][0]["status"] == DECISION_OPEN

    service.resolve_decision(board_db, cid, 2, DECISION_ACCEPTED, note="added as #9")
    service.resolve_decision(board_db, cid, 3, DECISION_OVERRIDDEN, note="dropped")
    assert service.accept_open_decisions(board_db, cid) == 1


def test_cli_filtered_list_counts_the_whole_log(monkeypatch, capsys):
    cid = _cli_card()
    with connection() as conn:
        _add(conn, cid, "settled", status=DECISION_ACCEPTED, decided_by=DECIDER_USER)
        _add(conn, cid, "still open")
    _main(monkeypatch, "decision", "list", str(cid), "--open")
    out = capsys.readouterr().out
    assert out.startswith("Decisions: 1 shown of 2 (1 open) · run ")
    assert "settled" not in out
    _main(monkeypatch, "decision", "list", str(cid))
    assert capsys.readouterr().out.startswith("Decisions: 2 (1 open) · run ")
