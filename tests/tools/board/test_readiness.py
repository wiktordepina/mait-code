"""Tests for the readiness gate: autonomy, the description sections, ``gate``.

Covers migration 8's columns, ``--autonomy`` on ``refine`` and ``edit``, the
``content_updated_at`` stamp, the section parser's format rules, one test per
reason code, and the ``gate`` command's exit codes and JSON.
"""

import argparse
import json
import sqlite3

import pytest

from mait_code.tools.board import export, readiness, service
from mait_code.tools.board.cli import GATE_INELIGIBLE, cmd_edit, cmd_gate, cmd_refine
from mait_code.tools.board.columns import BLOCKS, IN_PROGRESS, REFINED

from tests.tools.board.conftest import TEST_PROJECT

READY_DESCRIPTION = """\
Make the widget faster.

**Rubric**

- Oracle: 2 - the benchmark test fails until it's done
- Blast radius: 1 - one module, no schema
- Reversibility: 2 - a revert undoes it

**Paths**

- Allowed: `src/widget/**`, `tests/widget/**`
- Forbidden: `.github/**`

**Stop rules**

- 2 failed rounds of checks

**Testing strategy**

- **unit**: the benchmark test
"""


def _ready_card(conn: sqlite3.Connection, description: str = READY_DESCRIPTION) -> int:
    """A card that passes the gate: refined, auto, reviewed, every section."""
    cid = service.add_card(conn, project=TEST_PROJECT, title="ready")
    service.refine_card(
        conn, cid, description=description, acceptance="- [ ] fast", autonomy="auto"
    )
    _review(conn, cid)
    return cid


def _review(conn: sqlite3.Connection, cid: int) -> None:
    """Record a run whose design-review step is done, then end it."""
    service.start_run(conn, cid, "work", ["refine", "design-review", "implement"])
    service.set_step(conn, cid, "design-review", "done")
    service.end_run(conn, cid)


def _codes(conn: sqlite3.Connection, cid: int) -> list[str]:
    return [r["code"] for r in readiness.check_card(conn, cid)["reasons"]]


def _ns(**kwargs):
    kwargs.setdefault("json", False)
    kwargs.setdefault("autonomy", None)
    return argparse.Namespace(**kwargs)


def _with_section(name: str, body: str) -> str:
    """READY_DESCRIPTION with section *name*'s bullets replaced by *body*."""
    sections = readiness.parse_sections(READY_DESCRIPTION)
    old = "\n".join(f"- {b}" for b in sections[name][0])
    assert old in READY_DESCRIPTION
    return READY_DESCRIPTION.replace(old, body)


# --- Schema and autonomy ---


def test_new_cards_have_no_autonomy_or_content_stamp(board_db):
    cid = service.add_card(board_db, project=TEST_PROJECT, title="c")
    card = service.get_card(board_db, cid)
    assert card is not None
    assert card["autonomy"] is None
    assert card["content_updated_at"] is None


def test_autonomy_check_constraint(board_db):
    cid = service.add_card(board_db, project=TEST_PROJECT, title="c")
    with pytest.raises(sqlite3.IntegrityError):
        board_db.execute("UPDATE cards SET autonomy = 'yolo' WHERE id = ?", (cid,))


def test_service_refuses_unknown_autonomy(board_db):
    cid = service.add_card(board_db, project=TEST_PROJECT, title="c")
    with pytest.raises(ValueError, match="autonomy must be one of"):
        service.refine_card(board_db, cid, autonomy="yolo")
    with pytest.raises(ValueError, match="autonomy must be one of"):
        service.edit_card(board_db, cid, autonomy="yolo")


def test_refine_sets_and_keeps_autonomy(mock_conn):
    cid = service.add_card(mock_conn, project=TEST_PROJECT, title="c")
    cmd_refine(_ns(id=cid, description="d", acceptance="a", autonomy="assisted"))
    assert service.get_card(mock_conn, cid)["autonomy"] == "assisted"
    cmd_refine(_ns(id=cid, description="d2", acceptance=None))
    assert service.get_card(mock_conn, cid)["autonomy"] == "assisted"


def test_edit_sets_and_clears_autonomy(mock_conn):
    cid = service.add_card(mock_conn, project=TEST_PROJECT, title="c")
    edit = dict(id=cid, title=None, description=None, priority=None, acceptance=None)
    cmd_edit(_ns(**edit, project=None, parent=None, autonomy="auto"))
    assert service.get_card(mock_conn, cid)["autonomy"] == "auto"
    cmd_edit(_ns(**edit, project=None, parent=None, autonomy="none"))
    assert service.get_card(mock_conn, cid)["autonomy"] is None


@pytest.mark.parametrize("verb", ["refine", "edit"])
def test_autonomy_option_refuses_an_invalid_value(mock_conn, monkeypatch, capsys, verb):
    from mait_code.tools.board import cli

    cid = service.add_card(mock_conn, project=TEST_PROJECT, title="c")
    monkeypatch.setattr(
        "sys.argv", ["mc-tool-board", verb, str(cid), "--autonomy", "yolo"]
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    assert "invalid choice: 'yolo'" in capsys.readouterr().err
    assert service.get_card(mock_conn, cid)["autonomy"] is None


def test_show_and_export_display_autonomy(mock_conn, capsys):
    from mait_code.tools.board.cli import cmd_show

    cid = service.add_card(mock_conn, project=TEST_PROJECT, title="c")
    service.edit_card(mock_conn, cid, autonomy="manual")
    cmd_show(_ns(id=cid))
    assert "autonomy: manual" in capsys.readouterr().out
    cmd_show(_ns(id=cid, json=True))
    assert json.loads(capsys.readouterr().out)["autonomy"] == "manual"
    assert "- **Autonomy:** manual" in export.export_card(mock_conn, cid)


def test_show_omits_unset_autonomy(mock_conn, capsys):
    from mait_code.tools.board.cli import cmd_show

    cid = service.add_card(mock_conn, project=TEST_PROJECT, title="c")
    cmd_show(_ns(id=cid))
    assert "autonomy" not in capsys.readouterr().out


# --- content_updated_at ---


@pytest.mark.parametrize("field", ["title", "description", "acceptance_criteria"])
def test_edit_stamps_a_content_change(board_db, field):
    cid = service.add_card(board_db, project=TEST_PROJECT, title="c")
    service.edit_card(board_db, cid, **{field: "new"})
    card = service.get_card(board_db, cid)
    assert card["content_updated_at"] == card["updated_at"]


def test_refine_stamps_a_content_change(board_db):
    cid = service.add_card(board_db, project=TEST_PROJECT, title="c")
    service.refine_card(board_db, cid, acceptance="a")
    assert service.get_card(board_db, cid)["content_updated_at"] is not None


def test_unrelated_and_unchanged_edits_leave_the_stamp(board_db):
    cid = service.add_card(board_db, project=TEST_PROJECT, title="c", description="d")
    service.edit_card(board_db, cid, priority="high", autonomy="auto")
    # The TUI saves every field, so the same text must not count as a change.
    service.edit_card(board_db, cid, title="c", description="d")
    service.refine_card(board_db, cid, description="d")
    assert service.get_card(board_db, cid)["content_updated_at"] is None


# --- Section format ---


def test_parse_sections_collects_each_section():
    sections = readiness.parse_sections(READY_DESCRIPTION)
    assert sections["Stop rules"] == [["2 failed rounds of checks"]]
    assert len(sections["Rubric"][0]) == 3
    assert readiness.parse_sections(None) == {}


def test_section_ends_at_next_bold_paragraph_or_heading():
    text = "**Stop rules**\n\n- one\n\n**Other**\n\n- not mine\n\n## Next\n\n- nor me"
    assert readiness.parse_sections(text) == {"Stop rules": [["one"]]}
    text = "**Stop rules**\n\n- one\n\n# Heading\n\n- not mine"
    assert readiness.parse_sections(text) == {"Stop rules": [["one"]]}


def test_star_bullets_count():
    assert readiness.parse_sections("**Stop rules**\n\n* one\n- two") == {
        "Stop rules": [["one", "two"]]
    }


def test_fenced_code_is_ignored():
    text = "**Stop rules**\n\n- real\n```\n**Rubric**\n- fake\n```\n- also real"
    assert readiness.parse_sections(text) == {"Stop rules": [["real", "also real"]]}


def test_heading_must_be_exact():
    assert readiness.parse_sections("**stop rules**\n\n- one") == {}
    assert readiness.parse_sections("**Stop rules:**\n\n- one") == {}


@pytest.mark.parametrize("dash", ["-", "\u2013", "\u2014"])
def test_rubric_accepts_each_dash(dash):
    bullets = [
        f"Oracle: 2 {dash} why",
        f"Blast radius: 1 {dash} why",
        f"Reversibility: 2 {dash} why",
    ]
    rubric = readiness.parse_rubric(bullets)
    assert rubric is not None
    assert rubric.scores == {"Oracle": 2, "Blast radius": 1, "Reversibility": 2}


def test_rubric_axis_names_ignore_case():
    bullets = ["ORACLE: 1 - w", "blast RADIUS: 1 - w", "reversibility: 1 - w"]
    assert readiness.parse_rubric(bullets) is not None


@pytest.mark.parametrize(
    "bullets",
    [
        pytest.param(["Oracle: 2 - w", "Blast radius: 1 - w"], id="missing-axis"),
        pytest.param(
            [
                "Oracle: 2 - w",
                "Oracle: 1 - w",
                "Blast radius: 1 - w",
                "Reversibility: 1 - w",
            ],
            id="duplicate-axis",
        ),
        pytest.param(
            ["Oracle: 3 - w", "Blast radius: 1 - w", "Reversibility: 1 - w"],
            id="score-out-of-range",
        ),
        pytest.param(
            ["Oracle: 2", "Blast radius: 1 - w", "Reversibility: 1 - w"],
            id="no-reason",
        ),
        pytest.param(
            [
                "Oracle: 2 - w",
                "Blast radius: 1 - w",
                "Reversibility: 1 - w",
                "Fun: 2 - w",
            ],
            id="unknown-axis",
        ),
    ],
)
def test_rubric_malformed(bullets):
    assert readiness.parse_rubric(bullets) is None


def test_paths_parse_backticked_globs_and_ignore_label_case():
    paths = readiness.parse_paths(["allowed: `a/**`, `b.py`", "FORBIDDEN: `c/*`"])
    assert paths == {"allowed": ["a/**", "b.py"], "forbidden": ["c/*"]}


@pytest.mark.parametrize(
    "bullets",
    [
        pytest.param(["Allowed: `a`", "Allowed: `b`"], id="duplicate-label"),
        pytest.param(["Allowed: `a`", "Maybe: `b`"], id="unknown-label"),
        pytest.param(["Allowed: `src/**`, tests/**"], id="unquoted-glob"),
        pytest.param(
            ["Allowed: `src/**`", "Forbidden: .github/**"], id="unquoted-only"
        ),
        pytest.param(["Allowed: `src/**` and more"], id="stray-text"),
        pytest.param(["Allowed: `/etc/**`"], id="absolute"),
        pytest.param(["Allowed: `~/x`"], id="home"),
        pytest.param(["Allowed: `src/**`, `../other/**`"], id="parent-dir"),
        pytest.param(["Allowed: `src/**`", "Forbidden: `a/../../b`"], id="climbs-out"),
    ],
)
def test_paths_malformed(bullets):
    assert readiness.parse_paths(bullets) is None


# --- The gate, one test per reason ---


def test_ready_card_is_eligible(board_db):
    cid = _ready_card(board_db)
    assert readiness.check_card(board_db, cid) == {
        "id": cid,
        "eligible": True,
        "reasons": [],
    }


def test_one_line_backlog_card_lists_every_reason(board_db):
    cid = service.add_card(board_db, project=TEST_PROJECT, title="do the thing")
    assert _codes(board_db, cid) == [
        "not_refined",
        "acceptance_missing",
        "design_review_missing",
        "not_auto",
        "testing_strategy_missing",
        "rubric_missing",
        "paths_missing",
        "stop_rules_missing",
    ]


def test_epic_is_refused_alone(board_db):
    eid = service.add_card(board_db, project=None, title="e", kind="epic")
    assert _codes(board_db, eid) == ["epic"]


def test_not_refined(board_db):
    cid = _ready_card(board_db)
    service.move_card(board_db, cid, IN_PROGRESS)
    assert _codes(board_db, cid) == ["not_refined"]


def test_acceptance_missing(board_db):
    cid = _ready_card(board_db)
    service.edit_card(board_db, cid, acceptance_criteria="  ")
    _review(board_db, cid)
    assert _codes(board_db, cid) == ["acceptance_missing"]


def test_design_review_missing(board_db):
    cid = service.add_card(board_db, project=TEST_PROJECT, title="c")
    service.refine_card(
        board_db, cid, description=READY_DESCRIPTION, acceptance="a", autonomy="auto"
    )
    assert _codes(board_db, cid) == ["design_review_missing"]


def test_skipped_design_review_does_not_count(board_db):
    cid = service.add_card(board_db, project=TEST_PROJECT, title="c")
    service.refine_card(
        board_db, cid, description=READY_DESCRIPTION, acceptance="a", autonomy="auto"
    )
    service.start_run(board_db, cid, "work", ["design-review"])
    service.set_step(board_db, cid, "design-review", "skipped", reason="docs")
    assert _codes(board_db, cid) == ["design_review_missing"]


def test_open_run_review_counts(board_db):
    cid = service.add_card(board_db, project=TEST_PROJECT, title="c")
    service.refine_card(
        board_db, cid, description=READY_DESCRIPTION, acceptance="a", autonomy="auto"
    )
    service.start_run(board_db, cid, "work", ["design-review", "implement"])
    service.set_step(board_db, cid, "design-review", "done")
    assert readiness.check_card(board_db, cid)["eligible"]


def test_changed_after_review(board_db):
    cid = _ready_card(board_db)
    service.edit_card(board_db, cid, description=READY_DESCRIPTION + "\nMore.")
    assert _codes(board_db, cid) == ["changed_after_review"]


def test_title_change_after_review(board_db):
    cid = _ready_card(board_db)
    service.edit_card(board_db, cid, title="a wider scope")
    assert _codes(board_db, cid) == ["changed_after_review"]


def test_autonomy_or_priority_change_after_review_is_not_a_content_change(board_db):
    cid = _ready_card(board_db)
    service.edit_card(board_db, cid, autonomy="assisted")
    service.edit_card(board_db, cid, autonomy="auto", priority="high")
    assert readiness.check_card(board_db, cid)["eligible"]


@pytest.mark.parametrize("level", [None, "assisted", "manual"])
def test_not_auto(board_db, level):
    cid = _ready_card(board_db)
    service.edit_card(board_db, cid, autonomy=level)
    assert _codes(board_db, cid) == ["not_auto"]


def _gate_codes_for(board_db, description: str) -> list[str]:
    cid = _ready_card(board_db, description)
    return _codes(board_db, cid)


def test_testing_strategy_missing(board_db):
    text = READY_DESCRIPTION.replace("- **unit**: the benchmark test\n", "")
    assert _gate_codes_for(board_db, text) == ["testing_strategy_missing"]


def test_testing_strategy_malformed(board_db):
    text = READY_DESCRIPTION + "\n**Testing strategy**\n\n- again\n"
    assert _gate_codes_for(board_db, text) == ["testing_strategy_malformed"]


def test_rubric_missing(board_db):
    text = READY_DESCRIPTION.replace("**Rubric**", "Rubric")
    assert _gate_codes_for(board_db, text) == ["rubric_missing"]


def test_rubric_malformed_reason(board_db):
    text = _with_section("Rubric", "- Oracle: 2 - w")
    assert _gate_codes_for(board_db, text) == ["rubric_malformed"]


def test_rubric_duplicated(board_db):
    text = READY_DESCRIPTION + "\n**Rubric**\n\n- Oracle: 2 - w\n"
    assert _gate_codes_for(board_db, text) == ["rubric_malformed"]


def test_rubric_zero(board_db):
    text = READY_DESCRIPTION.replace("Blast radius: 1", "Blast radius: 0")
    codes = _gate_codes_for(board_db, text)
    assert codes == ["rubric_zero"]


def test_rubric_zero_names_the_axes(board_db):
    text = READY_DESCRIPTION.replace("Oracle: 2", "Oracle: 0").replace(
        "Reversibility: 2", "Reversibility: 0"
    )
    cid = _ready_card(board_db, text)
    (reason,) = readiness.check_card(board_db, cid)["reasons"]
    assert "Oracle, Reversibility" in reason["message"]


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("- Forbidden: `x`", id="no-allowed"),
        pytest.param("- Allowed:", id="allowed-without-glob"),
    ],
)
def test_paths_missing(board_db, body):
    text = _with_section("Paths", body)
    assert _gate_codes_for(board_db, text) == ["paths_missing"]


def test_paths_section_missing(board_db):
    start = READY_DESCRIPTION.index("**Paths**")
    end = READY_DESCRIPTION.index("**Stop rules**")
    text = READY_DESCRIPTION[:start] + READY_DESCRIPTION[end:]
    assert _gate_codes_for(board_db, text) == ["paths_missing"]


def test_empty_forbidden_is_well_formed():
    assert readiness.parse_paths(["Allowed: `a`", "Forbidden:"]) == {
        "allowed": ["a"],
        "forbidden": [],
    }


def test_review_comparison_parses_timestamps(board_db):
    cid = _ready_card(board_db)
    # As strings "...00Z" sorts after "...00.500000+00:00", though it is the
    # earlier instant: the gate must compare times, not text.
    board_db.execute(
        "UPDATE card_run_steps SET finished_at = '2026-12-03T10:00:00.500000+00:00' "
        "WHERE name = 'design-review'"
    )
    board_db.execute(
        "UPDATE cards SET content_updated_at = '2026-12-03T10:00:00Z' WHERE id = ?",
        (cid,),
    )
    assert readiness.check_card(board_db, cid)["eligible"]


def test_broad_glob_is_well_formed():
    assert readiness.parse_paths(["Allowed: `**`"]) == {
        "allowed": ["**"],
        "forbidden": [],
    }


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("- Allowed: `a`\n- Allowed: `b`", id="duplicate-label"),
        pytest.param("- Allowed: everything", id="unquoted"),
    ],
)
def test_paths_malformed_reason(board_db, body):
    text = _with_section("Paths", body)
    assert _gate_codes_for(board_db, text) == ["paths_malformed"]


def test_stop_rules_missing(board_db):
    text = READY_DESCRIPTION.replace("- 2 failed rounds of checks\n", "")
    assert _gate_codes_for(board_db, text) == ["stop_rules_missing"]


def test_stop_rules_malformed(board_db):
    text = READY_DESCRIPTION + "\n**Stop rules**\n\n- again\n"
    assert _gate_codes_for(board_db, text) == ["stop_rules_malformed"]


def test_blocked(board_db):
    cid = _ready_card(board_db)
    service.add_tag(board_db, cid, "blocked")
    assert _codes(board_db, cid) == ["blocked"]


def test_waiting(board_db):
    cid = _ready_card(board_db)
    blocker = service.add_card(board_db, project=TEST_PROJECT, title="first")
    service.add_link(board_db, blocker, cid, BLOCKS)
    assert _codes(board_db, cid) == ["waiting"]


def test_archived_blocker(board_db):
    cid = _ready_card(board_db)
    blocker = service.add_card(board_db, project=TEST_PROJECT, title="first")
    service.add_link(board_db, blocker, cid, BLOCKS)
    service.archive_card(board_db, blocker)
    assert _codes(board_db, cid) == ["archived_blocker"]


def test_missing_card_raises(board_db):
    with pytest.raises(service.CardNotFound):
        readiness.check_card(board_db, 999)


# --- The gate command ---


def test_gate_eligible_exits_zero(mock_conn, capsys):
    cid = _ready_card(mock_conn)
    cmd_gate(_ns(id=cid))
    assert "is eligible" in capsys.readouterr().out


def test_gate_ineligible_exits_three_and_lists_reasons(mock_conn, capsys):
    cid = service.add_card(mock_conn, project=TEST_PROJECT, title="c")
    with pytest.raises(SystemExit) as exc:
        cmd_gate(_ns(id=cid))
    assert exc.value.code == GATE_INELIGIBLE == 3
    out = capsys.readouterr().out
    assert "is not eligible" in out
    assert "(not_refined)" in out and "(stop_rules_missing)" in out


def test_gate_missing_card_exits_one(mock_conn):
    with pytest.raises(SystemExit) as exc:
        cmd_gate(_ns(id=999))
    assert exc.value.code == 1


def test_gate_json_shape(mock_conn, capsys):
    cid = service.add_card(mock_conn, project=TEST_PROJECT, title="c")
    service.move_card(mock_conn, cid, REFINED)
    with pytest.raises(SystemExit):
        cmd_gate(_ns(id=cid, json=True))
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"id", "eligible", "reasons"}
    assert payload["id"] == cid and payload["eligible"] is False
    assert all(set(r) == {"code", "message"} for r in payload["reasons"])
    assert "not_refined" not in [r["code"] for r in payload["reasons"]]
