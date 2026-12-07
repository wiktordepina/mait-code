"""Tests for the Textual ``mait-code board`` TUI.

Driven by Textual's headless pilot (``App.run_test()`` wrapped in
``asyncio.run`` - no pytest-asyncio), mirroring ``test_settings_tui.py``. The
app takes a ``db_path`` so each scenario points at an isolated temp board; the
shared service layer is covered directly in ``test_service.py``, so here we
only check the TUI wiring on top of it.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from textual.widgets import Button, Input, Label, Markdown, Select, Static, TextArea

from mait_code.cli._board_tui import (
    BoardApp,
    CardScreen,
    CommentScreen,
    CompleteScreen,
    ExportScreen,
    NewCardScreen,
    TagScreen,
    _card_box,
)
from mait_code.tools.board import service
from mait_code.tools.board.columns import (
    ARCHIVED,
    BACKLOG,
    BLOCKED_TAG,
    DONE,
    IN_PROGRESS,
    IN_REVIEW,
    REFINED,
    label,
)
from mait_code.tools.board.db import get_connection
from mait_code.tui.filters import ALL_PROJECTS
from mait_code.tui.render import PALETTE_CHIPS


def _run(coro_factory):
    return asyncio.run(coro_factory())


@pytest.fixture
def board_path(tmp_path: Path) -> Path:
    """An empty temp board database path."""
    return tmp_path / "board.db"


def _seed(db_path: Path, cards: list[dict]) -> dict[str, int]:
    """Create cards (each a dict of overrides) and return title->id."""
    conn = get_connection(db_path)
    ids: dict[str, int] = {}
    try:
        for spec in cards:
            cid = service.add_card(
                conn,
                project=spec.get("project", "demo"),
                title=spec["title"],
                priority=spec.get("priority", "medium"),
            )
            status = spec.get("status", BACKLOG)
            if status != BACKLOG:
                service.move_card(conn, cid, status)
            ids[spec["title"]] = cid
    finally:
        conn.close()
    return ids


class TestBoot:
    def test_renders_columns_with_counts(self, board_path: Path) -> None:
        _seed(
            board_path,
            [
                {"title": "a", "status": BACKLOG},
                {"title": "b", "status": REFINED},
                {"title": "c", "status": REFINED},
            ],
        )

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                backlog = str(app.query_one("#head-backlog", Label).render())
                refined = str(app.query_one("#head-refined", Label).render())
                return backlog, refined

        backlog, refined = _run(scenario)
        assert "(1)" in backlog
        assert "(2)" in refined

    def test_archived_pane_hidden_by_default(self, board_path: Path) -> None:
        _seed(board_path, [{"title": "old", "status": ARCHIVED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                from textual.containers import Vertical

                return app.query_one("#col-archived", Vertical).display

        assert _run(scenario) is False

    def test_empty_board_boots(self, board_path: Path) -> None:
        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                return app.query_one("#head-backlog", Label).render()

        assert "(0)" in str(_run(scenario))


class TestMoving:
    def test_move_right_advances_and_follows(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("greater_than_sign")
                await pilot.pause()
                status = service.get_card(app._conn, ids["card"])["status"]
                # Cursor followed the card into the in_progress pane.
                followed = app._visible_statuses()[app._focused_col]
                return status, followed

        status, followed = _run(scenario)
        assert status == IN_PROGRESS
        assert followed == IN_PROGRESS

    def test_move_left_retreats(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "card", "status": IN_PROGRESS}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                app._focus_status(IN_PROGRESS)
                await pilot.press("less_than_sign")
                await pilot.pause()
                return service.get_card(app._conn, ids["card"])["status"]

        assert _run(scenario) == REFINED

    def test_move_past_end_is_noop(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "card", "status": DONE}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                await pilot.press("d")  # Done is hidden by default - reveal it
                await pilot.pause()
                app._focus_status(DONE)
                await pilot.press("greater_than_sign")
                await pilot.pause()
                return service.get_card(app._conn, ids["card"])["status"]

        assert _run(scenario) == DONE

    def test_move_to_done_sets_completed_at(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "card", "status": IN_REVIEW}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                app._focus_status(IN_REVIEW)
                await pilot.press("greater_than_sign")
                await pilot.pause()
                return service.get_card(app._conn, ids["card"])

        card = _run(scenario)
        assert card["status"] == DONE
        assert card["completed_at"] is not None


class TestInReview:
    @staticmethod
    def _pane_shown(app: BoardApp) -> bool:
        return app.query_one("#col-in_review").display

    def test_hidden_when_empty(self, board_path: Path) -> None:
        _seed(board_path, [{"title": "card", "status": IN_PROGRESS}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                return self._pane_shown(app), app._visible_statuses()

        shown, statuses = _run(scenario)
        assert not shown
        assert statuses == [BACKLOG, REFINED, IN_PROGRESS]

    def test_shown_while_it_holds_cards(self, board_path: Path) -> None:
        _seed(board_path, [{"title": "card", "status": IN_REVIEW}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                shown = self._pane_shown(app)
                # The toggle starts off, so one press turns it on...
                await pilot.press("v")
                await pilot.pause()
                toggled_on = app._show_review
                # ...and a second turns it off, which can't hide a non-empty pane.
                await pilot.press("v")
                await pilot.pause()
                return (
                    shown,
                    toggled_on,
                    app._show_review,
                    self._pane_shown(app),
                    app._visible_statuses(),
                )

        shown, toggled_on, toggle_after, still_shown, statuses = _run(scenario)
        assert shown
        assert toggled_on and not toggle_after
        assert still_shown
        assert statuses == [BACKLOG, REFINED, IN_PROGRESS, IN_REVIEW]

    def test_toggle_reveals_an_empty_pane(self, board_path: Path) -> None:
        _seed(board_path, [{"title": "card", "status": BACKLOG}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                await pilot.press("v")
                await pilot.pause()
                on = self._pane_shown(app)
                await pilot.press("v")
                await pilot.pause()
                return on, self._pane_shown(app)

        on, off = _run(scenario)
        assert on
        assert not off

    def test_move_right_from_in_progress_lands_in_review(
        self, board_path: Path
    ) -> None:
        ids = _seed(board_path, [{"title": "card", "status": IN_PROGRESS}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                app._focus_status(IN_PROGRESS)
                await pilot.press("greater_than_sign")
                await pilot.pause()
                status = service.get_card(app._conn, ids["card"])["status"]
                followed = app._visible_statuses()[app._focused_col]
                return status, followed, self._pane_shown(app)

        status, followed, shown = _run(scenario)
        assert status == IN_REVIEW
        assert followed == IN_REVIEW  # the pane appeared and the cursor followed
        assert shown

    def test_last_card_out_hides_pane_and_keeps_focus(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "card", "status": IN_REVIEW}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                app._focus_status(IN_REVIEW)
                await pilot.press("greater_than_sign")  # into the hidden Done
                await pilot.pause()
                status = service.get_card(app._conn, ids["card"])["status"]
                statuses = app._visible_statuses()
                focused = statuses[app._focused_col]
                widget = app.focused
                return status, statuses, focused, widget, self._pane_shown(app)

        status, statuses, focused, widget, shown = _run(scenario)
        assert status == DONE
        assert not shown
        assert IN_REVIEW not in statuses
        assert widget is not None and widget.id == f"tbl-{focused}"

    def test_toggle_keeps_focus_on_pane_to_its_right(self, board_path: Path) -> None:
        _seed(board_path, [{"title": "done", "status": DONE}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                await pilot.press("d")
                await pilot.pause()
                app._focus_status(DONE)
                await pilot.press("v")  # In Review slides in left of Done
                await pilot.pause()
                focused = app._visible_statuses()[app._focused_col]
                return focused, app.focused

        focused, widget = _run(scenario)
        assert focused == DONE
        assert widget is not None and widget.id == f"tbl-{DONE}"

    def test_done_toggle_keeps_focus_on_archived(self, board_path: Path) -> None:
        # Every pane toggle re-finds focus by status, not just In Review's.
        _seed(
            board_path,
            [
                {"title": "parked", "status": IN_REVIEW},
                {"title": "old", "status": ARCHIVED},
            ],
        )

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                await pilot.press("a")
                await pilot.pause()
                app._focus_status(ARCHIVED)
                await pilot.press("d")  # Done slides in left of Archived
                await pilot.pause()
                return app._visible_statuses()[app._focused_col]

        assert _run(scenario) == ARCHIVED

    def test_external_arrival_keeps_focus_on_its_pane(self, board_path: Path) -> None:
        ids = _seed(
            board_path,
            [
                {"title": "done", "status": DONE},
                {"title": "wip", "status": IN_PROGRESS},
            ],
        )

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                await pilot.press("d")
                await pilot.pause()
                app._focus_status(DONE)
                # Another connection parks a card in review: the pane appears
                # to the left of Done, and focus must stay on Done.
                other = get_connection(board_path)
                try:
                    service.move_card(other, ids["wip"], IN_REVIEW)
                finally:
                    other.close()
                await app._poll_external_changes()
                await pilot.pause()
                return app._visible_statuses()[app._focused_col], self._pane_shown(app)

        focused, shown = _run(scenario)
        assert shown
        assert focused == DONE


class TestBlocking:
    def test_block_tags_in_place(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("b")
                await pilot.pause()
                card = service.get_card(app._conn, ids["card"])
                # Cursor stayed in the refined pane (the card didn't move).
                pane = app._visible_statuses()[app._focused_col]
                return card, pane

        card, pane = _run(scenario)
        assert card["status"] == REFINED
        assert BLOCKED_TAG in card["tags"]
        assert pane == REFINED

    def test_blocked_card_still_moves(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("b")  # tag it blocked, in place
                await pilot.pause()
                await pilot.press("greater_than_sign")  # still on the flow line
                await pilot.pause()
                return service.get_card(app._conn, ids["card"])

        card = _run(scenario)
        # A blocked card now has a real status, so > advances it normally...
        assert card["status"] == IN_PROGRESS
        # ...and keeps its tag through the move.
        assert BLOCKED_TAG in card["tags"]

    def test_unblock_removes_tag(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("b")
                await pilot.pause()
                await pilot.press("u")
                await pilot.pause()
                return service.get_card(app._conn, ids["card"])

        card = _run(scenario)
        assert card["status"] == REFINED
        assert BLOCKED_TAG not in card["tags"]


class TestTagging:
    def test_tag_gesture_toggles(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                # First toggle adds the tag.
                await pilot.press("t")
                await pilot.pause()
                assert isinstance(app.screen, TagScreen)
                app.screen.query_one("#tag-input", Input).value = "urgent"
                await pilot.click("#tag-apply")
                await pilot.pause()
                await pilot.pause()
                added = service.list_tags(app._conn, ids["card"])
                # Second toggle of the same tag removes it.
                await pilot.press("t")
                await pilot.pause()
                app.screen.query_one("#tag-input", Input).value = "urgent"
                await pilot.click("#tag-apply")
                await pilot.pause()
                await pilot.pause()
                removed = service.list_tags(app._conn, ids["card"])
                return added, removed

        added, removed = _run(scenario)
        assert added == ["urgent"]
        assert removed == []

    def test_current_tag_chip_removes_tag(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                service.add_tag(app._conn, ids["card"], "alpha")
                service.add_tag(app._conn, ids["card"], "beta")
                app._reload()
                app._focus_status(REFINED)
                # The tag modal lists current tags as removable chips.
                await pilot.press("t")
                await pilot.pause()
                assert isinstance(app.screen, TagScreen)
                labels = {
                    str(b.label)
                    for b in app.screen.query(Button)
                    if (b.id or "").startswith("tag-rm-")
                }
                # Click the chip for "alpha" (tags are sorted -> tag-rm-0).
                await pilot.click("#tag-rm-0")
                await pilot.pause()
                await pilot.pause()
                return labels, service.list_tags(app._conn, ids["card"])

        labels, remaining = _run(scenario)
        assert labels == {"✕ alpha", "✕ beta"}
        assert remaining == ["beta"]

    def test_blocked_tag_paints_on_row(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "x", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            # Wide terminal so the column is broad enough that the tag suffix
            # isn't truncated off the card row.
            async with app.run_test(size=(220, 30)) as pilot:
                await pilot.pause()
                service.block_card(app._conn, ids["x"])
                app._reload()
                await pilot.pause()
                strips = app.screen._compositor.render_strips()
                painted = "\n".join(
                    "".join(seg.text for seg in strip) for strip in strips
                )
                return painted

        assert f"#{BLOCKED_TAG}" in _run(scenario)


class TestProjectFilter:
    def test_picker_filters_to_one_project(self, board_path: Path) -> None:
        _seed(
            board_path,
            [
                {"title": "a", "status": REFINED, "project": "alpha"},
                {"title": "b", "status": REFINED, "project": "beta"},
            ],
        )

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                # all projects -> both refined cards visible
                before = app.query_one("#tbl-refined").option_count
                await pilot.press("p")  # open the project picker
                await pilot.pause()
                # Pick a specific project from the Select (drives Changed -> apply).
                app.screen.query_one("#choice-select", Select).value = "alpha"
                await pilot.pause()
                after = app.query_one("#tbl-refined").option_count
                return before, after, app._project_filter

        before, after, filt = _run(scenario)
        assert before == 2
        assert after == 1
        assert filt == "alpha"

    def test_picker_all_projects_clears_filter(self, board_path: Path) -> None:
        _seed(
            board_path,
            [
                {"title": "a", "status": REFINED, "project": "alpha"},
                {"title": "b", "status": REFINED, "project": "beta"},
            ],
        )

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                # Filter to a single project first...
                await pilot.press("p")
                await pilot.pause()
                app.screen.query_one("#choice-select", Select).value = "alpha"
                await pilot.pause()
                filtered = app.query_one("#tbl-refined").option_count
                # ...then reopen and choose "All projects" to clear it.
                await pilot.press("p")
                await pilot.pause()
                app.screen.query_one("#choice-select", Select).value = ALL_PROJECTS
                await pilot.pause()
                cleared = app.query_one("#tbl-refined").option_count
                return filtered, cleared, app._project_filter

        filtered, cleared, filt = _run(scenario)
        assert filtered == 1
        assert cleared == 2
        assert filt is None

    def test_picker_escape_leaves_filter_unchanged(self, board_path: Path) -> None:
        _seed(
            board_path,
            [
                {"title": "a", "status": REFINED, "project": "alpha"},
                {"title": "b", "status": REFINED, "project": "beta"},
            ],
        )

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                await pilot.press("p")  # open the picker...
                await pilot.pause()
                await pilot.press("escape")  # ...then bail without choosing
                await pilot.pause()
                after = app.query_one("#tbl-refined").option_count
                return after, app._project_filter

        after, filt = _run(scenario)
        assert after == 2  # still all projects
        assert filt is None


class TestSearch:
    def test_search_filters_by_title(self, board_path: Path) -> None:
        _seed(
            board_path,
            [
                {"title": "board tui polish", "status": REFINED},
                {"title": "memory backlinks", "status": REFINED},
            ],
        )

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                before = app.query_one("#tbl-refined").option_count
                await pilot.press("slash")  # open search modal
                await pilot.pause()
                await pilot.press(*"tui")
                await pilot.press("enter")
                await pilot.pause()
                after = app.query_one("#tbl-refined").option_count
                return before, after, app._search

        before, after, search = _run(scenario)
        assert before == 2
        assert after == 1
        assert search == "tui"

    def test_empty_query_clears_filter(self, board_path: Path) -> None:
        _seed(
            board_path,
            [
                {"title": "alpha", "status": REFINED},
                {"title": "beta", "status": REFINED},
            ],
        )

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                app._search = "alpha"
                app._reload()
                await pilot.pause()
                filtered = app.query_one("#tbl-refined").option_count
                # Re-open search and submit an empty query to clear.
                await pilot.press("slash")
                await pilot.pause()
                # Clear the pre-filled "alpha" (5 chars) before submitting.
                await pilot.press(*(["backspace"] * len("alpha")))
                await pilot.press("enter")
                await pilot.pause()
                cleared = app.query_one("#tbl-refined").option_count
                return filtered, cleared, app._search

        filtered, cleared, search = _run(scenario)
        assert filtered == 1
        assert cleared == 2
        assert search is None

    def test_escape_keeps_active_filter(self, board_path: Path) -> None:
        _seed(
            board_path,
            [
                {"title": "alpha", "status": REFINED},
                {"title": "beta", "status": REFINED},
            ],
        )

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                app._search = "alpha"
                app._reload()
                await pilot.pause()
                await pilot.press("slash")
                await pilot.pause()
                await pilot.press("escape")  # cancel - filter untouched
                await pilot.pause()
                return app.query_one("#tbl-refined").option_count, app._search

        count, search = _run(scenario)
        assert count == 1
        assert search == "alpha"


class TestArchivedToggle:
    def test_toggle_reveals_archived(self, board_path: Path) -> None:
        _seed(board_path, [{"title": "old", "status": ARCHIVED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                await pilot.press("a")
                await pilot.pause()
                from textual.containers import Vertical

                shown = app.query_one("#col-archived", Vertical).display
                count = app.query_one("#tbl-archived").option_count
                return shown, count

        shown, count = _run(scenario)
        assert shown is True
        assert count == 1


class TestDoneToggle:
    def test_done_pane_hidden_by_default(self, board_path: Path) -> None:
        _seed(board_path, [{"title": "shipped", "status": DONE}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                from textual.containers import Vertical

                # Hidden column, and dropped from the focus ring entirely.
                return (
                    app.query_one("#col-done", Vertical).display,
                    DONE in app._visible_statuses(),
                )

        displayed, in_ring = _run(scenario)
        assert displayed is False
        assert in_ring is False

    def test_toggle_reveals_done(self, board_path: Path) -> None:
        _seed(board_path, [{"title": "shipped", "status": DONE}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                await pilot.press("d")
                await pilot.pause()
                from textual.containers import Vertical

                shown = app.query_one("#col-done", Vertical).display
                count = app.query_one("#tbl-done").option_count
                in_ring = DONE in app._visible_statuses()
                return shown, count, in_ring

        shown, count, in_ring = _run(scenario)
        assert shown is True
        assert count == 1
        assert in_ring is True

    def test_move_to_done_keeps_done_hidden(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "wip", "status": IN_REVIEW}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                app._focus_status(IN_REVIEW)
                await pilot.press("greater_than_sign")  # -> Done (hidden)
                await pilot.pause()
                from textual.containers import Vertical

                card = service.get_card(app._conn, ids["wip"])
                # Card moved, but Done stays hidden and focus didn't crash.
                return card["status"], app.query_one("#col-done", Vertical).display

        status, done_shown = _run(scenario)
        assert status == DONE
        assert done_shown is False


class TestLiveRefresh:
    """The board polls for commits from other connections and reloads."""

    def test_poll_picks_up_externally_added_card(self, board_path: Path) -> None:
        _seed(board_path, [{"title": "first", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                before = app.query_one("#tbl-refined").option_count
                # A separate connection (stands in for the CLI / a skill).
                other = get_connection(board_path)
                try:
                    service.add_card(
                        other, project="demo", title="second", priority="medium"
                    )
                    service.move_card(
                        other, service.list_cards(other)[-1]["id"], REFINED
                    )
                finally:
                    other.close()
                await app._poll_external_changes()
                await pilot.pause()
                return before, app.query_one("#tbl-refined").option_count

        before, after = _run(scenario)
        assert before == 1
        assert after == 2

    def test_poll_is_noop_without_external_change(self, board_path: Path) -> None:
        _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                baseline = app._data_version
                await app._poll_external_changes()  # nothing committed elsewhere
                return baseline, app._data_version

        baseline, after = _run(scenario)
        assert baseline == after

    def test_own_edits_do_not_trip_the_poll(self, board_path: Path) -> None:
        # A mutation on the app's own connection must not bump data_version,
        # so the next poll stays a no-op (no redundant reload after every key).
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("greater_than_sign")  # move via self._conn
                await pilot.pause()
                version_after_own_edit = app._read_data_version()
                return app._data_version, version_after_own_edit, ids

        seen, actual, _ = _run(scenario)
        assert seen == actual

    def test_refresh_preserves_selection(self, board_path: Path) -> None:
        ids = _seed(
            board_path,
            [
                {"title": "alpha", "status": REFINED},
                {"title": "beta", "status": REFINED},
            ],
        )

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                app._select_card(ids["beta"])
                # External edit to an unrelated card forces a reload.
                other = get_connection(board_path)
                try:
                    service.add_card(
                        other, project="demo", title="gamma", priority="low"
                    )
                finally:
                    other.close()
                await app._poll_external_changes()
                await pilot.pause()
                return app._selected_card_id()

        assert _run(scenario) == ids["beta"]

    def test_refresh_does_not_steal_focus_from_modal(self, board_path: Path) -> None:
        _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("enter")  # open the card screen (a modal)
                await pilot.pause()
                modal = app.screen
                other = get_connection(board_path)
                try:
                    service.add_card(
                        other, project="demo", title="late", priority="low"
                    )
                finally:
                    other.close()
                await app._poll_external_changes()
                await pilot.pause()
                # The modal is still on top; the board reloaded behind it.
                return app.screen is modal, app.query_one("#tbl-backlog").option_count

        same_modal, backlog_count = _run(scenario)
        assert same_modal is True
        assert backlog_count == 1

    def test_open_card_view_refreshes_in_place(self, board_path: Path) -> None:
        # The reported gap: a card open in detail view went stale on an
        # external edit (it had to be closed and reopened to see the change).
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("enter")  # open detail (view mode)
                await pilot.pause()
                screen = app.screen
                assert isinstance(screen, CardScreen)
                other = get_connection(board_path)
                try:
                    service.complete_card(other, ids["card"], summary="shipped it")
                finally:
                    other.close()
                await app._poll_external_changes()
                await pilot.pause()
                return (
                    screen.card_id,
                    screen._card["status"],
                    screen._card["completion_summary"],
                )

        cid, status, summary = _run(scenario)
        assert cid == ids["card"]
        assert status == DONE
        assert summary == "shipped it"

    def test_open_card_view_refreshes_on_an_outside_run_step(
        self, board_path: Path
    ) -> None:
        # A playbook drives the run from the CLI while the card is open here.
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])
        seed = get_connection(board_path)
        try:
            service.start_run(seed, ids["card"], "work", ["Refine", "Build"])
        finally:
            seed.close()

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("enter")
                await pilot.pause()
                screen = app.screen
                assert isinstance(screen, CardScreen)
                other = get_connection(board_path)
                try:
                    service.set_step(other, ids["card"], "1", "in_progress")
                finally:
                    other.close()
                await app._poll_external_changes()
                await pilot.pause()
                run_text = str(screen.query_one(".run", Static).render())
                return screen._card["run"]["current"], run_text

        current, run_text = _run(scenario)
        assert current == 1
        assert "Refine  in progress" in run_text
        assert "← current" in run_text

    def test_edit_mode_is_not_clobbered_by_refresh(self, board_path: Path) -> None:
        # A refresh must never discard an in-progress edit.
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("enter")  # open detail
                await pilot.press("e")  # enter edit mode
                await pilot.pause()
                screen = app.screen
                assert isinstance(screen, CardScreen)
                other = get_connection(board_path)
                try:
                    service.edit_card(other, ids["card"], title="changed elsewhere")
                finally:
                    other.close()
                await app._poll_external_changes()
                await pilot.pause()
                # Still editing, and the stale snapshot wasn't swapped out.
                return screen.is_editing, screen._card["title"]

        editing, title = _run(scenario)
        assert editing is True
        assert title == "card"


class TestComment:
    def test_comment_modal_writes_a_row(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("c")
                await pilot.pause()
                assert isinstance(app.screen, CommentScreen)
                app.screen.query_one("#comment-input", Input).value = "looks good"
                await pilot.click("#comment-add")
                await pilot.pause()
                await pilot.pause()
                return service.get_comments(app._conn, ids["card"])

        comments = _run(scenario)
        assert [c["body"] for c in comments] == ["looks good"]

    def test_comment_cancel_writes_nothing(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("c")
                await pilot.pause()
                app.screen.query_one("#comment-input", Input).value = "nope"
                await pilot.click("#comment-cancel")
                await pilot.pause()
                return service.get_comments(app._conn, ids["card"])

        assert _run(scenario) == []


class TestDetail:
    def test_detail_renders_comment_thread(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])
        conn = get_connection(board_path)
        service.add_comment(conn, ids["card"], "first note", author="claude")
        conn.close()

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("enter")
                await pilot.pause()
                assert isinstance(app.screen, CardScreen)
                assert app.screen._mode == "view"
                rendered = " ".join(str(s.render()) for s in app.screen.query(Static))
                return rendered

        rendered = _run(scenario)
        assert "first note" in rendered
        assert "claude" in rendered

    def test_detail_renders_tags(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])
        conn = get_connection(board_path)
        service.add_tag(conn, ids["card"], "urgent")
        conn.close()

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("enter")
                await pilot.pause()
                assert isinstance(app.screen, CardScreen)
                return " ".join(str(s.render()) for s in app.screen.query(Static))

        assert "urgent" in _run(scenario)

    def test_description_renders_as_markdown(self, board_path: Path) -> None:
        """The Description / Acceptance body renders through a Markdown widget
        (not an escaped Static), so markdown formatting is parsed rather than
        shown raw."""
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])
        conn = get_connection(board_path)
        service.edit_card(
            conn,
            ids["card"],
            description="**bold** and `code`",
            acceptance_criteria="- one\n- two",
        )
        conn.close()

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("enter")
                await pilot.pause()
                blocks = app.screen.query(Markdown)
                sources = [b.source for b in blocks]
                statics = " ".join(str(s.render()) for s in app.screen.query(Static))
                return sources, statics

        sources, statics = _run(scenario)
        # Both body sections are Markdown widgets carrying their raw source...
        assert "**bold** and `code`" in sources
        assert "- one\n- two" in sources
        # ...and the raw markdown is not sitting in a plain Static instead.
        assert "**bold**" not in statics

    def test_enter_then_e_switches_to_edit_in_place(self, board_path: Path) -> None:
        """Detail->edit without leaving the card screen (the headline gesture)."""
        _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("enter")
                await pilot.pause()
                assert isinstance(app.screen, CardScreen)
                assert app.screen._mode == "view"
                await pilot.press("e")
                await pilot.pause()
                # Same screen, now in edit mode (no separate modal pushed).
                assert isinstance(app.screen, CardScreen)
                return app.screen._mode

        assert _run(scenario) == "edit"

    def test_escape_from_edit_returns_to_view_then_closes(
        self, board_path: Path
    ) -> None:
        """Esc backs an edit out to view first, and only then closes the card."""
        _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("e")  # straight into edit
                await pilot.pause()
                assert app.screen._mode == "edit"
                await pilot.press("escape")
                await pilot.pause()
                # First Esc: edit->view, screen still open.
                assert isinstance(app.screen, CardScreen)
                first = app.screen._mode
                await pilot.press("escape")
                await pilot.pause()
                # Second Esc: closed, back on the board.
                return first, isinstance(app.screen, CardScreen)

        mode_after_first, still_open = _run(scenario)
        assert mode_after_first == "view"
        assert still_open is False


class TestCardBox:
    """Direct unit tests for the boxed card renderer (the OptionList option)."""

    def _card(self, **over):
        base = {
            "id": 1,
            "project": "demo",
            "priority": "high",
            "title": "x",
            "tags": [],
        }
        base.update(over)
        return base

    def _plain(self, renderable) -> str:
        """Render the box to plain text at a card-width console."""
        from rich.console import Console

        console = Console(width=40, record=True)
        console.print(renderable)
        return console.export_text()

    def test_blocked_box_has_error_border(self) -> None:
        # The strongest blocked signal is now the box border in the error colour.
        from mait_code.tui import palette as p

        box = _card_box(self._card(tags=[BLOCKED_TAG]), show_project=False)
        assert box.border_style == p.ERROR

    def test_blocked_box_keeps_marker_and_badge(self) -> None:
        # The leading marker and the #blocked badge are redundant signals that
        # read without colour and survive the highlighted-option tint.
        text = self._plain(
            _card_box(self._card(tags=[BLOCKED_TAG]), show_project=False)
        )
        assert "⊘" in text
        assert f"#{BLOCKED_TAG}" in text

    def test_unblocked_box_has_no_error_border_or_marker(self) -> None:
        from mait_code.tui import palette as p

        box = _card_box(self._card(tags=[]), show_project=False)
        assert box.border_style != p.ERROR
        assert "⊘" not in self._plain(box)

    def test_tags_render_in_box(self) -> None:
        text = self._plain(_card_box(self._card(tags=["urgent"]), show_project=False))
        assert "#urgent" in text

    def test_project_shown_only_when_unfiltered(self) -> None:
        shown = self._plain(_card_box(self._card(project="acme"), show_project=True))
        hidden = self._plain(_card_box(self._card(project="acme"), show_project=False))
        assert "acme" in shown
        assert "acme" not in hidden


class TestLayout:
    """Guards against the panes rendering at zero height (cards invisible)."""

    def test_panes_have_nonzero_height(self, board_path: Path) -> None:
        _seed(board_path, [{"title": "card", "status": BACKLOG}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.pause()
                from textual.containers import Vertical

                return app.query_one("#col-backlog", Vertical).size.height

        # Before the CSS height fix this was 0, so no card ever painted.
        assert _run(scenario) > 0

    def test_card_text_is_rendered(self, board_path: Path) -> None:
        _seed(board_path, [{"title": "Find me", "status": BACKLOG}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.pause()
                # Join the compositor's rendered line strips - a real paint of
                # the live screen, so a zero-height/blank column would not
                # contain the card text.
                strips = app.screen._compositor.render_strips()
                painted = "\n".join(
                    "".join(seg.text for seg in strip) for strip in strips
                )
                return "Find me" in painted

        assert _run(scenario) is True

    def test_selected_card_id_stays_legible(self, board_path: Path) -> None:
        # Regression: the highlighted option's background was solid $primary
        # (cyan), the same hue as the #id and tag glyphs - they vanished on the
        # selected card. The fix tints the slab instead, so fg != bg.
        _seed(board_path, [{"title": "Pick me", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.pause()
                app._focus_status(REFINED)  # focus + highlight the card
                await pilot.pause()
                strips = app.screen._compositor.render_strips()
                for strip in strips:
                    for seg in strip:
                        if "#1" in seg.text and seg.style and seg.style.color:
                            return seg.style.color.triplet, (
                                seg.style.bgcolor.triplet if seg.style.bgcolor else None
                            )
                return None

        fg, bg = _run(scenario)
        assert fg is not None and bg is not None
        assert fg != bg  # the id is not painted in its own background colour


class TestMutationModals:
    def test_new_card_creates_in_backlog(self, board_path: Path) -> None:
        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.pause()
                await pilot.press("n")
                await pilot.pause()
                assert isinstance(app.screen, NewCardScreen)
                app.screen.query_one("#new-title", Input).value = "Fresh card"
                app.screen.query_one("#new-project", Input).value = "demo"
                await pilot.click("#new-add")
                await pilot.pause()
                await pilot.pause()
                return service.list_cards(app._conn, project="demo")

        cards = _run(scenario)
        assert [c["title"] for c in cards] == ["Fresh card"]
        assert cards[0]["status"] == BACKLOG

    def test_new_card_empty_title_stays_open(self, board_path: Path) -> None:
        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.pause()
                await pilot.press("n")
                await pilot.pause()
                await pilot.click("#new-add")  # empty title
                await pilot.pause()
                still_open = isinstance(app.screen, NewCardScreen)
                count = len(service.list_cards(app._conn))
                return still_open, count

        still_open, count = _run(scenario)
        assert still_open is True
        assert count == 0

    def test_new_card_project_starts_empty_without_filter(
        self, board_path: Path, tmp_path: Path, monkeypatch
    ) -> None:
        # Launched from a directory that would name a project, the field
        # still starts empty - the cwd is not a default.
        launch = tmp_path / "launch-dir"
        launch.mkdir()
        monkeypatch.chdir(launch)

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.pause()
                await pilot.press("n")
                await pilot.pause()
                return app.screen.query_one("#new-project", Input).value

        assert _run(scenario) == ""

    def test_new_card_project_defaults_to_active_filter(self, board_path: Path) -> None:
        _seed(board_path, [{"title": "seed", "project": "alpha"}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.pause()
                app._project_filter = "alpha"
                app._reload()
                await pilot.press("n")
                await pilot.pause()
                return app.screen.query_one("#new-project", Input).value

        assert _run(scenario) == "alpha"

    def test_new_card_blank_project_stays_open(self, board_path: Path) -> None:
        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.pause()
                await pilot.press("n")
                await pilot.pause()
                app.screen.query_one("#new-title", Input).value = "No home"
                app.screen.query_one("#new-project", Input).value = "   "
                await pilot.click("#new-add")
                await pilot.pause()
                still_open = isinstance(app.screen, NewCardScreen)
                return still_open, len(service.list_cards(app._conn))

        still_open, count = _run(scenario)
        assert still_open is True
        assert count == 0

    def test_edit_card_updates_fields(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "old", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("e")
                await pilot.pause()
                assert isinstance(app.screen, CardScreen)
                assert app.screen._mode == "edit"
                app.screen.query_one("#edit-title", Input).value = "new title"
                app.screen.query_one("#edit-description", TextArea).text = "a desc"
                await pilot.click("#edit-save")
                await pilot.pause()
                await pilot.pause()
                # Saving flips back to view in place (the round-trip), and the
                # refreshed view shows the new title.
                view_mode = (
                    app.screen._mode if isinstance(app.screen, CardScreen) else None
                )
                rendered = (
                    " ".join(str(s.render()) for s in app.screen.query(Static))
                    if isinstance(app.screen, CardScreen)
                    else ""
                )
                return service.get_card(app._conn, ids["old"]), view_mode, rendered

        card, view_mode, rendered = _run(scenario)
        assert card["title"] == "new title"
        assert card["description"] == "a desc"
        assert view_mode == "view"
        assert "new title" in rendered

    def test_complete_with_summary_records_handoff(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "wip", "status": IN_PROGRESS}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.pause()
                app._focus_status(IN_PROGRESS)
                await pilot.press("C")
                await pilot.pause()
                assert isinstance(app.screen, CompleteScreen)
                app.screen.query_one("#complete-input", Input).value = "shipped it"
                await pilot.click("#complete-ok")
                await pilot.pause()
                await pilot.pause()
                return service.get_card(app._conn, ids["wip"])

        card = _run(scenario)
        assert card["status"] == DONE
        assert card["completion_summary"] == "shipped it"


class TestHelp:
    def test_question_mark_opens_help_with_live_bindings(
        self, board_path: Path
    ) -> None:
        from mait_code.tui.help import HelpScreen

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.pause()
                await pilot.press("question_mark")
                await pilot.pause()
                is_help = isinstance(app.screen, HelpScreen)
                descs = [d for _, d in app.screen._rows] if is_help else []
                await pilot.press("escape")
                await pilot.pause()
                closed = not isinstance(app.screen, HelpScreen)
                return is_help, descs, closed

        is_help, descs, closed = _run(scenario)
        assert is_help
        assert "New" in descs and "Help" in descs
        assert closed


class TestCardScreenActions:
    """#14 - acting on a card from inside the card screen, refreshed in place."""

    def _rendered(self, screen) -> str:
        return " ".join(str(s.render()) for s in screen.query(Static))

    def test_comment_from_card_screen_refreshes_in_place(
        self, board_path: Path
    ) -> None:
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("enter")
                await pilot.pause()
                assert isinstance(app.screen, CardScreen)
                # 'c' pushes the comment modal on top of the card screen.
                await pilot.press("c")
                await pilot.pause()
                assert isinstance(app.screen, CommentScreen)
                app.screen.query_one("#comment-input", Input).value = "in place"
                await pilot.click("#comment-add")
                await pilot.pause()
                await pilot.pause()
                # Back on the still-open card screen (view mode), comment shown.
                still_card = isinstance(app.screen, CardScreen)
                mode = app.screen._mode if still_card else None
                rendered = self._rendered(app.screen) if still_card else ""
                return (
                    service.get_comments(app._conn, ids["card"]),
                    still_card,
                    mode,
                    rendered,
                )

        comments, still_card, mode, rendered = _run(scenario)
        assert [c["body"] for c in comments] == ["in place"]
        assert still_card is True
        assert mode == "view"
        assert "in place" in rendered

    def test_block_from_card_screen_in_place(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("b")
                await pilot.pause()
                await pilot.pause()
                still_card = isinstance(app.screen, CardScreen)
                # The open screen's card refreshed in place (its tag list updated).
                tags = app.screen._card.get("tags", []) if still_card else []
                return service.get_card(app._conn, ids["card"]), still_card, tags

        card, still_card, tags = _run(scenario)
        assert card["status"] == REFINED  # block tags in place, never moves
        assert BLOCKED_TAG in card["tags"]
        assert still_card is True
        assert BLOCKED_TAG in tags

    def test_complete_from_card_screen_stays_open_shows_done(
        self, board_path: Path
    ) -> None:
        ids = _seed(board_path, [{"title": "wip", "status": IN_PROGRESS}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                app._focus_status(IN_PROGRESS)
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("C")
                await pilot.pause()
                assert isinstance(app.screen, CompleteScreen)
                app.screen.query_one("#complete-input", Input).value = "shipped here"
                await pilot.click("#complete-ok")
                await pilot.pause()
                await pilot.pause()
                still_card = isinstance(app.screen, CardScreen)
                rendered = self._rendered(app.screen) if still_card else ""
                return service.get_card(app._conn, ids["wip"]), still_card, rendered

        card, still_card, rendered = _run(scenario)
        assert card["status"] == DONE
        assert card["completion_summary"] == "shipped here"
        # Per the refinement: stay open and re-render to Done + summary in place.
        assert still_card is True
        assert "shipped here" in rendered
        assert label(DONE) in rendered

    def test_actions_inert_in_edit_mode(self, board_path: Path) -> None:
        """Edit-mode keystrokes go to the form, not the view actions."""
        _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("e")  # straight into edit
                await pilot.pause()
                assert app.screen._mode == "edit"
                # 'c' types into the title input - it must not open CommentScreen.
                await pilot.press("c")
                await pilot.pause()
                return isinstance(app.screen, CardScreen), app.screen._mode

        still_card, mode = _run(scenario)
        assert still_card is True  # never bounced to a CommentScreen
        assert mode == "edit"


class TestCardScreenFooter:
    """#15 - the contextual keybinding footer (check_action gating)."""

    def test_view_mode_advertises_actions(self, board_path: Path) -> None:
        _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("enter")
                await pilot.pause()
                screen = app.screen
                view = {
                    a: screen.check_action(a, ())
                    for a in (
                        "edit",
                        "comment",
                        "tag",
                        "complete",
                        "move_left",
                        "move_right",
                    )
                }
                save = screen.check_action("save", ())
                # active_bindings is what the Footer renders.
                actions = {ab.binding.action for ab in screen.active_bindings.values()}
                return view, save, actions

        view, save, actions = _run(scenario)
        assert all(v is True for v in view.values())
        assert save is False  # Save is edit-only
        assert "comment" in actions and "save" not in actions

    def test_edit_mode_hides_view_actions_shows_save(self, board_path: Path) -> None:
        _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("e")
                await pilot.pause()
                screen = app.screen
                hidden = {
                    a: screen.check_action(a, ())
                    for a in ("comment", "complete", "edit")
                }
                save = screen.check_action("save", ())
                close = screen.check_action("close", ())
                actions = {ab.binding.action for ab in screen.active_bindings.values()}
                return hidden, save, close, actions

        hidden, save, close, actions = _run(scenario)
        assert all(v is False for v in hidden.values())
        assert save is True
        assert close is True
        assert "save" in actions
        assert "comment" not in actions and "complete" not in actions

    def test_block_unblock_mutual_exclusion(self, board_path: Path) -> None:
        _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("enter")
                await pilot.pause()
                screen = app.screen
                unblocked = (
                    screen.check_action("block", ()),
                    screen.check_action("unblock", ()),
                )
                # Block in place - the footer flips (refresh_bindings via show_card).
                await pilot.press("b")
                await pilot.pause()
                await pilot.pause()
                screen = app.screen
                blocked = (
                    screen.check_action("block", ()),
                    screen.check_action("unblock", ()),
                )
                return unblocked, blocked

        unblocked, blocked = _run(scenario)
        assert unblocked == (True, False)  # unblocked card offers Block
        assert blocked == (False, True)  # blocked card offers Unblock


class TestPaletteAndJumps:
    def test_system_commands_expose_actions(self, board_path: Path) -> None:
        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.pause()
                return [c.title for c in app.get_system_commands(app.screen)]

        titles = _run(scenario)
        assert "New card" in titles
        assert any(t.startswith("Jump to") for t in titles)

    def test_number_key_jumps_to_column(self, board_path: Path) -> None:
        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.pause()
                await pilot.press("3")
                await pilot.pause()
                return app._focused_col

        assert _run(scenario) == 2


class TestTheming:
    """Chips are Rich text (no CSS $-vars), so they must be re-derived from the
    active theme and repainted on a switch."""

    def test_chip_colours_track_active_theme(self, board_path: Path) -> None:
        from mait_code.tui import palette as p

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                default = app.chip_colours()
                # Switch to a built-in theme with a different palette.
                app.theme = "nord"
                await pilot.pause()
                switched = app.chip_colours()
                return default, switched, app.current_theme

        default, switched, theme = _run(scenario)
        # Under mait-dark the tag hue is the house secondary...
        assert default.tag == p.SECONDARY
        # ...and after the switch it tracks the new theme's secondary, not the old.
        assert switched.tag == (theme.secondary or theme.primary)
        assert switched.tag != default.tag

    def test_open_card_recolours_on_theme_switch(self, board_path: Path) -> None:
        _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("enter")
                await pilot.pause()
                screen = app.screen
                assert isinstance(screen, CardScreen)
                before = screen._chip_colours
                app.theme = "nord"
                await pilot.pause()
                return before, screen._chip_colours, app.chip_colours()

        before, after, expected = _run(scenario)
        # The open card screen picked up the new theme's chip palette.
        assert after == expected
        assert after != before

    def test_ansi_theme_renders_card_without_crashing(self, board_path: Path) -> None:
        """ANSI themes set colours to named tokens ('ansi_blue', 'ansi_default') -
        valid in CSS but not as Rich-text styles, which Textual re-parses when
        the card screen paints (MissingStyle). Chips must fall back to the hex
        palette, so opening a card under an ANSI theme renders instead of crashing.
        """
        _seed(board_path, [{"title": "card", "priority": "low", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                app.theme = "ansi-dark"
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("enter")  # open the card screen - the crash site
                await pilot.pause()
                return type(app.screen).__name__, app.chip_colours(), app._exception

        screen, colours, exc = _run(scenario)
        assert exc is None  # the card screen painted without MissingStyle
        assert screen == "CardScreen"
        assert colours == PALETTE_CHIPS  # chips fell back to the hex palette


class TestToasts:
    """The house notification styling layered on Textual's Toast."""

    def test_notify_prefixes_severity_glyph(self, board_path: Path) -> None:
        """MaitApp.notify() leads each toast title with its severity glyph."""
        from textual.widgets._toast import Toast

        from mait_code.tui.app import TOAST_GLYPHS

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(notifications=True) as pilot:
                await pilot.pause()
                app.notify("created", severity="information")
                app.notify("blocked", severity="warning")
                app.notify("failed", severity="error")
                await pilot.pause()
                return [t._notification.title for t in app.query(Toast)]

        titles = _run(scenario)
        assert {t[0] for t in titles} == set(TOAST_GLYPHS.values())

    def test_notify_renders_under_ansi_theme(self, board_path: Path) -> None:
        """Toasts paint (don't crash) under an ANSI theme, where colours resolve
        to named tokens rather than hex - the border/title roles must degrade
        gracefully."""
        from textual.widgets._toast import Toast

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(notifications=True) as pilot:
                await pilot.pause()
                app.theme = "ansi-dark"
                await pilot.pause()
                app.notify("created", severity="information")
                app.notify("blocked", severity="warning")
                app.notify("failed", severity="error")
                await pilot.pause()
                return len(app.query(Toast)), app._exception

        count, exc = _run(scenario)
        assert exc is None
        assert count == 3


class TestCardFormEditing:
    """#16 - tags, references and status edited in the card's edit form as one
    working copy, applied on Save and discarded on Cancel."""

    async def _open_edit(self, pilot) -> None:
        pilot.app._focus_status(REFINED)
        await pilot.press("enter")  # open the card screen
        await pilot.pause()
        await pilot.press("e")  # view -> edit
        await pilot.pause()

    async def _add_tag(self, pilot, tag: str) -> None:
        field = pilot.app.screen.query_one("#edit-tag-input", Input)
        field.value = tag
        field.focus()
        await pilot.press("enter")
        await pilot.pause()

    async def _add_ref(self, pilot, label_: str, value: str) -> None:
        pilot.app.screen.query_one("#edit-ref-label", Input).value = label_
        field = pilot.app.screen.query_one("#edit-ref-value", Input)
        field.value = value
        field.focus()
        await pilot.press("enter")  # Enter in the value field adds the reference
        await pilot.pause()

    def test_form_exposes_status_select_and_editors(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                service.add_tag(app._conn, ids["card"], "tui")
                service.add_reference(app._conn, ids["card"], "PR", "https://x/1")
                app._reload()
                await self._open_edit(pilot)
                screen = app.screen
                status = screen.query_one("#edit-status", Select).value
                # The current tag shows as a removable chip; the ref as a row.
                chips = [str(b.label) for b in screen.query("#edit-tag-chips Button")]
                rows = [str(b.label) for b in screen.query("#edit-ref-rows Button")]
                return status, chips, rows

        status, chips, rows = _run(scenario)
        assert status == REFINED
        assert chips == ["✕ tui"]
        assert rows == ["✕ PR: https://x/1"]

    def test_form_save_applies_status_tags_refs_together(
        self, board_path: Path
    ) -> None:
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                await self._open_edit(pilot)
                app.screen.query_one("#edit-status", Select).value = IN_PROGRESS
                await self._add_tag(pilot, "urgent")
                await self._add_ref(pilot, "PR", "https://x/2")
                await pilot.press("ctrl+s")
                await pilot.pause()
                await pilot.pause()
                card = service.get_card(app._conn, ids["card"])
                return (
                    card["status"],
                    service.list_tags(app._conn, ids["card"]),
                    service.list_references(app._conn, ids["card"]),
                    isinstance(app.screen, CardScreen),
                    app.screen._mode,
                )

        status, tags, refs, still_card, mode = _run(scenario)
        assert status == IN_PROGRESS
        assert tags == ["urgent"]
        assert refs == [{"label": "PR", "value": "https://x/2"}]
        # Save lands in place: back on the card screen, view mode.
        assert still_card is True
        assert mode == "view"

    def test_form_cancel_discards_working_copy(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                service.add_tag(app._conn, ids["card"], "keep")
                app._reload()
                await self._open_edit(pilot)
                app.screen.query_one("#edit-status", Select).value = DONE
                await self._add_tag(pilot, "throwaway")
                await self._add_ref(pilot, "PR", "https://x/3")
                await pilot.press("escape")  # cancel edit -> view, discard
                await pilot.pause()
                card = service.get_card(app._conn, ids["card"])
                return (
                    card["status"],
                    service.list_tags(app._conn, ids["card"]),
                    service.list_references(app._conn, ids["card"]),
                )

        status, tags, refs = _run(scenario)
        assert status == REFINED  # status move discarded
        assert tags == ["keep"]  # added tag discarded
        assert refs == []  # added ref discarded

    def test_form_status_done_sets_completed_at(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                await self._open_edit(pilot)
                app.screen.query_one("#edit-status", Select).value = DONE
                await pilot.press("ctrl+s")
                await pilot.pause()
                await pilot.pause()
                return service.get_card(app._conn, ids["card"])

        card = _run(scenario)
        assert card["status"] == DONE
        assert card["completed_at"] is not None  # done-invariant via move_card

    def test_form_tag_input_rejects_blocked(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                await self._open_edit(pilot)
                await self._add_tag(pilot, BLOCKED_TAG)  # reserved for b/u
                # Not added to the working copy, so no chip and a clean save.
                chips = [
                    str(b.label) for b in app.screen.query("#edit-tag-chips Button")
                ]
                await pilot.press("ctrl+s")
                await pilot.pause()
                await pilot.pause()
                return chips, service.list_tags(app._conn, ids["card"])

        chips, tags = _run(scenario)
        assert chips == []
        assert BLOCKED_TAG not in tags

    def test_form_blocked_tag_survives_save(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                service.block_card(app._conn, ids["card"])
                app._reload()
                await self._open_edit(pilot)
                # blocked isn't shown as an editable chip...
                chips = [
                    str(b.label) for b in app.screen.query("#edit-tag-chips Button")
                ]
                await self._add_tag(pilot, "extra")
                await pilot.press("ctrl+s")
                await pilot.pause()
                await pilot.pause()
                return chips, service.list_tags(app._conn, ids["card"])

        chips, tags = _run(scenario)
        assert chips == []  # blocked not rendered as a removable chip
        assert BLOCKED_TAG in tags  # ...but carried through the save
        assert "extra" in tags

    def test_form_chip_removes_tag_from_working_copy(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                service.add_tag(app._conn, ids["card"], "drop")
                app._reload()
                await self._open_edit(pilot)
                # The chip sits below the fold of the scrolling form; bring it
                # into view so the click lands whatever the form's height.
                app.screen.query_one("#edit-tag-rm-0").scroll_visible(animate=False)
                await pilot.pause()
                await pilot.click("#edit-tag-rm-0")  # ✕ on the only chip
                await pilot.pause()
                await pilot.press("ctrl+s")
                await pilot.pause()
                await pilot.pause()
                return service.list_tags(app._conn, ids["card"])

        assert _run(scenario) == []


class TestCardFormProject:
    """The edit form's Project field: reassigning a card between projects."""

    async def _open_edit(self, pilot) -> None:
        pilot.app._focus_status(REFINED)
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("e")
        await pilot.pause()

    def test_field_prefilled_with_known_projects_suggested(
        self, board_path: Path
    ) -> None:
        _seed(
            board_path,
            [
                {"title": "card", "project": "alpha", "status": REFINED},
                {"title": "other", "project": "beta"},
            ],
        )

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                await self._open_edit(pilot)
                field = app.screen.query_one("#edit-project", Input)
                suggestion = await field.suggester.get_suggestion("be")
                return field.value, suggestion

        value, suggestion = _run(scenario)
        assert value == "alpha"
        assert suggestion == "beta"

    def test_save_moves_card_to_another_project(self, board_path: Path) -> None:
        ids = _seed(
            board_path, [{"title": "card", "project": "alpha", "status": REFINED}]
        )

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                await self._open_edit(pilot)
                app.screen.query_one("#edit-project", Input).value = "gamma"
                await pilot.press("ctrl+s")
                await pilot.pause()
                await pilot.pause()
                meta = str(app.screen.query_one(".detail-meta", Static).render())
                return service.get_card(app._conn, ids["card"]), meta, app._projects

        card, meta, projects = _run(scenario)
        assert card["project"] == "gamma"
        assert meta.startswith("gamma")
        # The new name is picked up for the filter picker straight away.
        assert "gamma" in projects

    def test_blank_project_keeps_form_open(self, board_path: Path) -> None:
        ids = _seed(
            board_path, [{"title": "card", "project": "alpha", "status": REFINED}]
        )

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                await self._open_edit(pilot)
                app.screen.query_one("#edit-project", Input).value = "  "
                await pilot.press("ctrl+s")
                await pilot.pause()
                mode = app.screen._mode if isinstance(app.screen, CardScreen) else None
                return service.get_card(app._conn, ids["card"]), mode

        card, mode = _run(scenario)
        assert card["project"] == "alpha"
        assert mode == "edit"

    def test_leaving_the_filter_toasts_and_drops_from_view(
        self, board_path: Path
    ) -> None:
        ids = _seed(
            board_path, [{"title": "card", "project": "alpha", "status": REFINED}]
        )
        messages: list[str] = []

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                app._project_filter = "alpha"
                app._reload()
                original_notify = app.notify

                def spy(message, *args, **kwargs):
                    messages.append(str(message))
                    return original_notify(message, *args, **kwargs)

                app.notify = spy  # type: ignore[method-assign]
                await self._open_edit(pilot)
                app.screen.query_one("#edit-project", Input).value = "beta"
                await pilot.press("ctrl+s")
                await pilot.pause()
                await pilot.pause()
                await pilot.press("escape")  # close the card screen
                await pilot.pause()
                await pilot.pause()
                return app._select_card(ids["card"])

        still_visible = _run(scenario)
        assert still_visible is False
        assert any(
            f"#{ids['card']} to beta" in m and "alpha filter" in m for m in messages
        )


class TestExport:
    def test_x_prompts_with_suggestion_and_writes_on_accept(
        self, board_path: Path, tmp_path: Path, monkeypatch
    ) -> None:
        # The suggestion is under ~, not the launch directory.
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.chdir(tmp_path)
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])
        conn = get_connection(board_path)
        service.add_comment(conn, ids["card"], "note", author="claude")
        conn.close()

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("enter")
                await pilot.pause()
                assert isinstance(app.screen, CardScreen)
                await pilot.press("x")
                await pilot.pause()
                assert isinstance(app.screen, ExportScreen)
                suggested = app.screen.query_one("#export-path", Input).value
                await pilot.press("enter")  # accept the pre-filled suggestion
                await pilot.pause()
                await pilot.pause()
                return suggested

        suggested = _run(scenario)
        exported = home / f"card-{ids['card']}.md"
        assert suggested == str(exported)
        assert not (tmp_path / f"card-{ids['card']}.md").exists()
        content = exported.read_text(encoding="utf-8")
        assert content.startswith("# card\n")
        assert "> note" in content

    def test_x_writes_to_an_edited_path(
        self, board_path: Path, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])
        target = tmp_path / "elsewhere.md"

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("x")
                await pilot.pause()
                app.screen.query_one("#export-path", Input).value = str(target)
                await pilot.press("enter")
                await pilot.pause()
                await pilot.pause()

        _run(scenario)
        assert target.read_text(encoding="utf-8").startswith("# card\n")
        assert not (tmp_path / f"card-{ids['card']}.md").exists()

    def test_x_suggests_the_last_export_directory(
        self, board_path: Path, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        ids = _seed(
            board_path,
            [
                {"title": "first", "status": REFINED},
                {"title": "second", "status": BACKLOG},
            ],
        )
        target_dir = tmp_path / "exports"
        target_dir.mkdir()

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("x")
                await pilot.pause()
                app.screen.query_one("#export-path", Input).value = str(
                    target_dir / "first.md"
                )
                await pilot.press("enter")
                await pilot.pause()
                await pilot.pause()
                await pilot.press("escape")  # close the first card
                await pilot.pause()
                app._focus_status(BACKLOG)
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("x")
                await pilot.pause()
                return app.screen.query_one("#export-path", Input).value

        suggested = _run(scenario)
        assert suggested == str(target_dir / f"card-{ids['second']}.md")

    def test_relative_export_keeps_next_suggestion_absolute(
        self, board_path: Path, tmp_path: Path, monkeypatch
    ) -> None:
        launch = tmp_path / "launch"
        launch.mkdir()
        monkeypatch.chdir(launch)
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("x")
                await pilot.pause()
                app.screen.query_one("#export-path", Input).value = "notes.md"
                await pilot.press("enter")
                await pilot.pause()
                await pilot.pause()
                await pilot.press("x")
                await pilot.pause()
                return app.screen.query_one("#export-path", Input).value

        suggested = _run(scenario)
        # The relative export is remembered by its absolute directory, not
        # as "." - which would re-bind the next export to the launch dir.
        assert suggested == str(launch.resolve() / f"card-{ids['card']}.md")

    def test_x_cancel_writes_nothing(
        self, board_path: Path, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("x")
                await pilot.pause()
                assert isinstance(app.screen, ExportScreen)
                await pilot.press("escape")
                await pilot.pause()
                await pilot.pause()
                # Back on the card screen, still in view mode.
                assert isinstance(app.screen, CardScreen)

        _run(scenario)
        assert not (tmp_path / f"card-{ids['card']}.md").exists()

    def test_x_inert_in_edit_mode(
        self, board_path: Path, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("e")  # edit mode - x must stay with the form
                await pilot.pause()
                await pilot.press("x")
                await pilot.pause()

        _run(scenario)
        assert not (tmp_path / f"card-{ids['card']}.md").exists()


class TestAutonomy:
    """``A`` on the card screen: auto goes through a confirm and approves."""

    def _pick(self, board_path: Path, level: str, *, confirm: bool | None):
        ids = _seed(board_path, [{"title": "card", "status": REFINED}])

        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                app._focus_status(REFINED)
                await pilot.press("enter")
                await pilot.pause()
                await pilot.press("A")
                await pilot.pause()
                app.screen.query_one("#autonomy-select", Select).value = level
                await pilot.click("#autonomy-set")
                await pilot.pause()
                if confirm is not None:
                    await pilot.click("#yes" if confirm else "#no")
                    await pilot.pause()

        _run(scenario)
        conn = get_connection(board_path)
        try:
            return service.get_card(conn, ids["card"])
        finally:
            conn.close()

    def test_confirmed_auto_is_approved_via_tui(self, board_path: Path) -> None:
        card = self._pick(board_path, "auto", confirm=True)
        assert card["autonomy"] == "auto"
        assert card["autonomy_approved_via"] == "tui"

    def test_declined_auto_changes_nothing(self, board_path: Path) -> None:
        card = self._pick(board_path, "auto", confirm=False)
        assert card["autonomy"] is None
        assert card["autonomy_approved_at"] is None

    def test_other_levels_need_no_confirm(self, board_path: Path) -> None:
        card = self._pick(board_path, "manual", confirm=None)
        assert card["autonomy"] == "manual"


class TestJump:
    def _open(self, board_path: Path, *keys: str):
        async def scenario():
            app = BoardApp(db_path=board_path)
            async with app.run_test() as pilot:
                await pilot.pause()
                await pilot.press("number_sign")
                await pilot.pause()
                await pilot.press(*keys)
                await pilot.press("enter")
                await pilot.pause()
                screen = app.screen
                return (
                    screen._card["id"] if isinstance(screen, CardScreen) else None,
                    type(screen).__name__,
                )

        return _run(scenario)

    def test_hash_opens_the_numbered_card(self, board_path: Path) -> None:
        ids = _seed(
            board_path,
            [
                {"title": "alpha", "status": REFINED},
                {"title": "beta", "status": REFINED},
            ],
        )
        opened, _ = self._open(board_path, *str(ids["beta"]))
        assert opened == ids["beta"]

    def test_leading_hash_in_the_entry_is_accepted(self, board_path: Path) -> None:
        ids = _seed(board_path, [{"title": "alpha", "status": REFINED}])
        opened, _ = self._open(board_path, "number_sign", *str(ids["alpha"]))
        assert opened == ids["alpha"]

    def test_unknown_number_stays_on_the_board(self, board_path: Path) -> None:
        _seed(board_path, [{"title": "alpha", "status": REFINED}])
        opened, screen = self._open(board_path, *"999")
        assert opened is None
        assert screen != "JumpScreen"
