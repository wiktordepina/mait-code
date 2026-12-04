"""CLI tool for the board - create, refine, pick up, move, and complete cards.

A single cross-project kanban board stored in ``board.db``. Cards carry a
``project`` field and move through a fixed workflow: backlog -> refined ->
in_progress -> in_review -> done, with a hidden ``archived`` side-state. ``blocked`` is a tag
carried in place (via ``block``/``unblock``), not a column.

Cards relate to each other two ways. An *epic* (``add --epic``, ``epic ...``) is
an umbrella over member cards in any project, named by each member's
``--parent``; epics stay off ``list`` and ``next``. ``link A blocks B`` records
that B can't start until A is done - ``next`` and ``list --ready`` skip a card
while it waits.

Long text fields (description, acceptance criteria, completion summary,
comment body) also take a ``--*-file PATH`` form, which reads only from the
system temp directory - see text_file_root().

Run from inside a Claude Code session, ``move N in_progress`` and
``next --claim`` also bind the card to that session (``bind``/``unbind`` do it
explicitly, in any open column), so parallel sessions can each tell their own
card from the rest; ``next`` and ``list --ready`` pass over a card another live
session holds.

The handlers here are thin: argument parsing, the not-found/exit helper, and
presentation (text vs ``--json``). Every query and mutation - including the
done-invariant - lives in :mod:`mait_code.tools.board.service`, the shared core
the interactive TUI sits on too.
"""

import argparse
import json
import logging
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NoReturn

from mait_code.logging import log_invocation, setup_logging
from mait_code.tools.board import export, paths, readiness, service
from mait_code.tools.board.columns import (
    ALL_STATUSES,
    APPROVAL_CLI,
    ARCHIVED,
    AUTONOMY_LEVELS,
    BOARD_ORDER,
    DECIDER_CLAUDE,
    DECIDERS,
    DECISION_ACCEPTED,
    DECISION_CATEGORIES,
    DECISION_OPEN,
    DECISION_RESOLUTIONS,
    DONE,
    EPIC,
    IN_REVIEW,
    LINK_TYPES,
    REFINED,
    STEP_PAUSED,
    STEP_SKIPPED,
    STEP_STATUSES,
    label,
)
from mait_code.tools.board.db import connection, get_project
from mait_code.tools.board.sessions import (
    PID_ENV,
    SESSION_ENV,
    SessionRef,
    current_session,
)

logger = logging.getLogger(__name__)

PRIORITIES = ("low", "medium", "high")
#: ``edit --parent`` value that clears a card's epic.
NO_PARENT = "none"
#: ``--autonomy`` value that clears a card's autonomy level.
NO_AUTONOMY = "none"
AUTHORS = ("me", "claude")
#: ``gate``'s exit status for a card that isn't eligible. Errors exit 1 and
#: argparse exits 2, so a caller can tell "not ready" from "went wrong".
GATE_INELIGIBLE = 3


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _fail(message: str) -> NoReturn:
    """Print an error to stderr and exit(1)."""
    logger.warning("%s", message)
    print(f"Error: {message}", file=sys.stderr)
    sys.exit(1)


#: The only directory a ``--*-file`` option may read from. Fixed rather than
#: taken from ``tempfile.gettempdir()``: ``$TMPDIR`` is set by the caller, so
#: ``TMPDIR=$HOME`` in front of a granted call would widen the boundary to
#: the whole home directory.
TEXT_FILE_ROOT = Path("/tmp")


def text_file_root() -> Path:
    """The resolved directory a ``--*-file`` option may read from.

    A granted board call runs unsandboxed and unprompted, so the file options
    read only from the system temp directory, where long text is drafted,
    rather than any file the user can read: anything else (credentials,
    ``.env`` files, ``/proc/self/environ``) would land in the board, which
    the remote API can read.
    """
    return TEXT_FILE_ROOT.resolve()


def _read_text_file(path: str) -> str:
    """Read a ``--*-file`` option's content, minus one trailing newline.

    The path must resolve, after ``~`` expansion and symlink resolution, to a
    regular file under text_file_root(), so a link in the temp
    directory can't reach a file outside it and a device file can't block
    the read. ``newline=""`` keeps internal ``\\r\\n`` as written; only the
    single trailing newline an editor adds is dropped.
    """
    resolved = Path(path).expanduser().resolve()
    root = text_file_root()
    if not resolved.is_relative_to(root):
        _fail(
            f"refusing to read {path}: file options only read from {root}. "
            "Write the text there first."
        )
    if resolved.exists() and not resolved.is_file():
        _fail(f"can't read {path}: not a regular file.")
    try:
        with open(resolved, encoding="utf-8", newline="") as fh:
            text = fh.read()
    except UnicodeDecodeError:
        _fail(f"{path} is not valid UTF-8.")
    except OSError as exc:
        _fail(f"can't read {path}: {exc.strerror or exc}.")
    if text.endswith("\r\n"):
        return text[:-2]
    if text.endswith("\n"):
        return text[:-1]
    return text


def _resolve_text_files(args, *fields: str) -> None:
    """Load each ``<field>_file`` option into ``args.<field>``.

    Runs before any other check in the handler, so a check that reads the
    inline attribute (``edit``'s "nothing to edit", ``refine``'s missing
    acceptance warning) sees file input too. A ``nargs`` field gets a
    one-item list, so the handler's join leaves the content untouched.
    """
    for field in fields:
        path = getattr(args, f"{field}_file", None)
        if path is None:
            continue
        text = _read_text_file(path)
        setattr(args, field, [text] if isinstance(getattr(args, field), list) else text)


def _session_label(binding: dict) -> str:
    """A compact ``<id prefix> (pid N)`` label for one session binding."""
    return f"{binding['session_id'][:8]} (pid {binding['pid']})"


def _not_found(card_id: int) -> NoReturn:
    """Print a not-found error to stderr and exit(1)."""
    logger.warning("card #%d not found", card_id)
    print(f"Error: card #{card_id} not found.", file=sys.stderr)
    sys.exit(1)


def _relation_failed(exc: Exception) -> NoReturn:
    """Exit(1) on a refused relationship change or a missing related card.

    ``CardNotFound`` here may name a card other than the one the command was
    about (a ``--parent`` or the far end of a link), so its own id is used.
    """
    if isinstance(exc, service.CardNotFound):
        _not_found(exc.card_id)
    _fail(f"{exc}.")


def _autonomy_value(value: str) -> str | None:
    """Map a parsed ``--autonomy`` value to the column's: ``none`` clears it."""
    return None if value == NO_AUTONOMY else value


def _add_autonomy_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--autonomy",
        choices=(*AUTONOMY_LEVELS, NO_AUTONOMY),
        help=(
            "How far the card may run unattended ('none' clears it); "
            "'auto' is set only by 'approve'"
        ),
    )


def _parent_arg(value: str) -> int | str:
    """argparse type for ``edit --parent``: an epic id, or ``none`` to clear it."""
    if value.strip().lower() == NO_PARENT:
        return NO_PARENT
    try:
        return int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"expected an epic id or 'none', got {value!r}"
        ) from None


def _add_text_option(
    parser: argparse.ArgumentParser, field: str, help_text: str, **inline: Any
) -> None:
    """Add ``--<field>`` and its mutually exclusive ``--<field>-file PATH``.

    The file form keeps the command line free of shell expansion, so a long
    markdown body can be passed by a call that a prefix permission grant
    still matches.
    """
    group = parser.add_mutually_exclusive_group()
    group.add_argument(f"--{field}", help=help_text, **inline)
    group.add_argument(
        f"--{field}-file",
        metavar="PATH",
        help=f"{help_text}, read from a file under /tmp (one trailing newline dropped)",
    )


def _require_epic_arg(conn, epic_id: int) -> None:
    """Exit(1) unless *epic_id* names an epic."""
    try:
        service.epic_members(conn, epic_id)
    except (service.CardNotFound, service.RelationError) as exc:
        _relation_failed(exc)


def _remind_epic(conn, card_id: int) -> None:
    """Note on stderr when *card_id*'s epic has no open members left.

    stderr so a ``--json`` caller's stdout stays one parseable document. The
    epic itself is never moved - its status is set by hand.
    """
    epic_id = service.epic_without_open_members(conn, card_id)
    if epic_id is None:
        return
    # All members dropped rather than finished suggests archiving, not completing.
    finished = any(m["status"] == DONE for m in service.epic_members(conn, epic_id))
    verb, why = (
        ("complete", "it's finished") if finished else ("archive", "it's dropped")
    )
    print(
        f"Note: epic #{epic_id} has no open members — "
        f"{verb} it with 'mc-tool-board {verb} {epic_id}' if {why}.",
        file=sys.stderr,
    )


def _note_closed_epic(conn, card_id: int) -> None:
    """Note on stderr when *card_id* inherited an epic that is done or archived.

    ``--from`` joins the origin's epic unasked, and an open card under a closed
    initiative is easy to miss - redirect it with ``edit --parent``.
    """
    card = service.get_card(conn, card_id)
    epic = card and card["parent"] and service.get_card(conn, card["parent"]["id"])
    if not epic or epic["status"] not in (DONE, ARCHIVED):
        return
    print(
        f"Note: #{card_id} joined epic #{epic['id']}, which is "
        f"{label(epic['status'])} — move it with "
        f"'mc-tool-board edit {card_id} --parent <epic|none>' if it belongs elsewhere.",
        file=sys.stderr,
    )


def _card_payload(conn, card_id: int) -> dict:
    """Return a card in the ``show --json`` shape (comments and reviews included)."""
    card = service.get_card(conn, card_id)
    if card is None:
        _not_found(card_id)
    card["comments"] = service.get_comments(conn, card_id)
    card["design_reviews"] = service.get_design_reviews(conn, card_id)
    card["decisions"] = service.get_decisions(conn, card_id)
    return card


def _print_card(conn, args, card_id: int, message: str) -> None:
    """Print *message*, or with ``--json`` the affected card instead.

    Mutating subcommands route their success output through here so scripted
    callers get the card back (same shape as ``show --json``) instead of
    having to parse ids out of prose.
    """
    if args.json:
        print(json.dumps(_card_payload(conn, card_id), indent=2))
    else:
        print(message)


# --- Card CRUD ---


def cmd_add(args):
    _resolve_text_files(args, "description")
    title = " ".join(args.title).strip()
    if not title:
        _fail("card title cannot be empty.")

    if args.epic:
        if args.project:
            _fail("an epic belongs to no project; drop --project.")
        if args.parent is not None:
            _fail("an epic can't have a parent; drop --parent.")
        if args.origin is not None:
            _fail("an epic can't come from a card; drop --from.")
        project, kind, noun = None, EPIC, "Epic"
    else:
        project, kind, noun = args.project or get_project(), "card", "Card"
    # Left out, the epic is --from's to inherit (and none without it).
    parent = {}
    if args.parent is not None:
        parent["parent_id"] = None if args.parent == NO_PARENT else args.parent
    with connection() as conn:
        try:
            card_id = service.add_card(
                conn,
                project=project,
                title=title,
                description=args.description,
                priority=args.priority,
                kind=kind,
                origin_id=args.origin,
                **parent,
            )
        except (service.CardNotFound, service.RelationError) as exc:
            _relation_failed(exc)
        _print_card(
            conn, args, card_id, f"{noun} #{card_id} added ({args.priority}): {title}"
        )
        if args.origin is not None and args.parent is None:
            _note_closed_epic(conn, card_id)


def cmd_list(args):
    statuses = [args.status] if args.status else None
    session = args.session
    if args.mine:
        current = current_session()
        if current is None:
            _fail(
                f"--mine needs ${SESSION_ENV} and ${PID_ENV} (run inside Claude Code)."
            )
        session = current.session_id
    # A session's cards are its cards whichever directory it was asked from,
    # and an epic's members are its members whichever project they sit in.
    spans = bool(args.all or session or args.epic is not None)
    project = None if spans else get_project()
    with connection() as conn:
        if args.epic is not None:
            _require_epic_arg(conn, args.epic)
        cards = service.list_cards(
            conn,
            project=project,
            statuses=statuses,
            include_archived=args.archived,
            search=args.search,
            session=session,
            parent_id=args.epic,
            ready=args.ready,
            claimant=current.session_id if (current := current_session()) else None,
        )

    if args.json:
        print(json.dumps(cards, indent=2))
        return

    if not cards:
        print("No cards." if not args.all else "No cards on the board.")
        return

    _print_grouped(
        cards,
        show_project=spans,
        show_archived=args.archived or args.status == ARCHIVED,
    )


def _print_grouped(
    cards: list[dict], *, show_project: bool, show_archived: bool
) -> None:
    """Print cards grouped by column, one row each, in board order."""
    order = list(BOARD_ORDER) + ([ARCHIVED] if show_archived else [])
    by_status: dict[str, list[dict]] = {}
    for card in cards:
        by_status.setdefault(card["status"], []).append(card)

    for status in order:
        group = by_status.get(status)
        if not group:
            continue
        print(f"{label(status)} ({len(group)}):")
        for card in group:
            project = f" [{card['project']}]" if show_project else ""
            tags = "".join(f"  #{t}" for t in card["tags"])
            waiting = (
                "  waiting on " + ", ".join(f"#{i}" for i in card["waiting_on"])
                if card["waiting_on"]
                else ""
            )
            print(
                f"  [#{card['id']}] ({card['priority']}) {card['title']}"
                f"{project}{tags}{waiting}"
            )
        print()


def cmd_show(args):
    with connection() as conn:
        card = service.get_card(conn, args.id)
        if card is None:
            _not_found(args.id)
        comments = service.get_comments(conn, args.id)
        reviews = service.get_design_reviews(conn, args.id)
        decisions = service.get_decisions(conn, args.id)
        progress = (
            service.get_epic(conn, args.id)["progress"]
            if card["kind"] == EPIC
            else None
        )

    if args.json:
        card["comments"] = comments
        card["design_reviews"] = reviews
        card["decisions"] = decisions
        print(json.dumps(card, indent=2))
        return

    print(f"#{card['id']} ({card['priority']}) {card['title']}")
    if progress is not None:
        print(
            f"  epic   status: {label(card['status'])}   {export.progress_text(progress)}"
        )
    else:
        print(f"  project: {card['project']}   status: {label(card['status'])}")
    if card["autonomy"]:
        print(f"  autonomy: {export.autonomy_text(card)}")
    if card["parent"]:
        print(f"  epic: #{card['parent']['id']} {card['parent']['title']}")
    if card["blocked_by"]:
        # Every blocker, each with its status, so a link to a finished one
        # stays visible; an archived one gets a nudge to look again.
        nudge = (
            " — archived ones are worth another look"
            if card["archived_blockers"]
            else ""
        )
        print(f"  blocked by: {export.related_text(card['blocked_by'])}{nudge}")
    if card["blocks"]:
        print(f"  blocks: {export.related_text(card['blocks'])}")
    if card["created_by"]:
        print(f"  created by: {card['created_by']}")
    if card["tags"]:
        print(f"  tags: {', '.join(card['tags'])}")
    if card["sessions"]:
        labels = ", ".join(_session_label(b) for b in card["sessions"])
        print(f"  sessions: {labels}")
    if card["description"]:
        print(f"\nDescription:\n{card['description']}")
    if card["acceptance_criteria"]:
        print(f"\nAcceptance criteria:\n{card['acceptance_criteria']}")
    if card["completion_summary"]:
        print(f"\nCompletion summary:\n{card['completion_summary']}")
    if card["run"]:
        print("")
        print("\n".join(export.run_lines(card["run"])))
    if decisions and decisions["decisions"]:
        # Choices only; 'decision list' carries the reasoning.
        print("")
        print("\n".join(export.decision_lines(decisions, full=False)))
    if card["references"]:
        print(f"\nReferences ({len(card['references'])}):")
        for position, ref in enumerate(card["references"], 1):
            print(f"  {position}. {ref['label']}: {ref['value']}")
    if reviews:
        # Bodies are whole review reports; --json and export carry them.
        print(f"\nDesign reviews ({len(reviews)}):")
        for review in reviews:
            print(f"  {export.when(review['created_at'])}  [{review['author']}]")
    if comments:
        print(f"\nComments ({len(comments)}):")
        for comment in comments:
            print(f"  [{comment['author']}] {comment['body']}")


def cmd_export(args):
    if args.id is not None and args.epic is not None:
        _fail("pass a card id or --epic, not both.")
    if args.epic is not None:
        board_filters = {
            "--all": args.all,
            "--project": args.project,
            "--status": args.status,
            "--archived": args.archived,
            "--search": args.search,
        }
        used = [flag for flag, value in board_filters.items() if value]
        if used:
            _fail(
                f"--epic exports the whole epic; {', '.join(used)} filter a board export."
            )
    with connection() as conn:
        if args.epic is not None:
            try:
                document = export.export_epic(conn, args.epic, fmt=args.format)
            except (service.CardNotFound, service.RelationError) as exc:
                _relation_failed(exc)
        elif args.id is not None:
            try:
                document = export.export_card(conn, args.id, fmt=args.format)
            except service.CardNotFound:
                _not_found(args.id)
        else:
            project = None if args.all else (args.project or get_project())
            statuses = [args.status] if args.status else None
            document = export.export_board(
                conn,
                fmt=args.format,
                project=project,
                statuses=statuses,
                include_archived=args.archived,
                search=args.search,
            )

    if args.out:
        out_path = Path(args.out).expanduser()
        out_path.write_text(document + "\n", encoding="utf-8")
        print(f"Exported to {out_path}")
    else:
        print(document)


def cmd_edit(args):
    _resolve_text_files(args, "description", "acceptance")
    # Any, not str: unpacked beside parent_id=, which a str-valued dict could shadow.
    fields: dict[str, Any] = {}
    if args.title is not None:
        fields["title"] = args.title
    if args.description is not None:
        fields["description"] = args.description
    if args.priority is not None:
        fields["priority"] = args.priority
    if args.acceptance is not None:
        fields["acceptance_criteria"] = args.acceptance
    if args.project is not None:
        project = args.project.strip()
        if not project:
            _fail("--project cannot be blank.")
        fields["project"] = project
    if args.autonomy is not None:
        fields["autonomy"] = _autonomy_value(args.autonomy)

    set_parent = args.parent is not None
    if not fields and not set_parent:
        _fail("nothing to edit (pass at least one field).")

    with connection() as conn:
        if service.get_card(conn, args.id) is None:
            _not_found(args.id)
        try:
            if set_parent:
                epic_id = None if args.parent == NO_PARENT else args.parent
                service.edit_card(conn, args.id, parent_id=epic_id, **fields)
            else:
                service.edit_card(conn, args.id, **fields)
        except (
            service.CardNotFound,
            service.RelationError,
            service.ApprovalRequired,
        ) as exc:
            _relation_failed(exc)
        _print_card(conn, args, args.id, f"Card #{args.id} updated.")


def cmd_remove(args):
    with connection() as conn:
        # With --json the card is emitted as it was, so snapshot it first.
        payload = _card_payload(conn, args.id) if args.json else None
        try:
            service.remove_card(conn, args.id)
        except service.CardNotFound:
            _not_found(args.id)

    if payload is not None:
        print(json.dumps(payload, indent=2))
    else:
        print(f"Card #{args.id} removed.")


def cmd_comment(args):
    _resolve_text_files(args, "body")
    body = " ".join(args.body).strip()
    if not body:
        _fail("comment body cannot be empty.")

    with connection() as conn:
        try:
            service.add_comment(conn, args.id, body, author=args.author)
        except service.CardNotFound:
            _not_found(args.id)
        _print_card(conn, args, args.id, f"Comment added to card #{args.id}.")


# --- Workflow verbs ---


def cmd_move(args):
    new_status = args.status  # argparse choices=ALL_STATUSES guarantees validity
    with connection() as conn:
        try:
            service.move_card(conn, args.id, new_status, session=current_session())
        except service.CardNotFound:
            _not_found(args.id)
        _print_card(conn, args, args.id, f"Card #{args.id} → {label(new_status)}.")
        _remind_epic(conn, args.id)


def cmd_refine(args):
    _resolve_text_files(args, "description", "acceptance")
    with connection() as conn:
        card = service.get_card(conn, args.id)
        if card is None:
            _not_found(args.id)
        had_acceptance = bool(card["acceptance_criteria"])
        # Any, not str | None: unpacked beside acceptance=, which a narrower
        # dict could shadow; leaving autonomy out keeps the current level.
        extra: dict[str, Any] = {}
        if args.autonomy is not None:
            extra["autonomy"] = _autonomy_value(args.autonomy)
        try:
            service.refine_card(
                conn,
                args.id,
                description=args.description,
                acceptance=args.acceptance,
                **extra,
            )
        except service.ApprovalRequired as exc:
            _fail(f"{exc}.")

        # Warn if the card lands in Refined with no acceptance criteria at all.
        # An epic's criteria are optional: its members carry the contracts.
        if args.acceptance is None and not had_acceptance and card["kind"] != EPIC:
            print(
                f"Warning: card #{args.id} has no acceptance criteria.",
                file=sys.stderr,
            )
        _print_card(conn, args, args.id, f"Card #{args.id} → {label(REFINED)}.")


def cmd_approve(args):
    """Set a card's autonomy to auto on the user's approval."""
    with connection() as conn:
        try:
            service.approve_card(conn, args.id, via=APPROVAL_CLI)
        except (service.CardNotFound, service.RelationError) as exc:
            _relation_failed(exc)
        except service.CardClosed as exc:
            _fail(f"card #{exc.card_id} is {label(exc.status)}; only open cards run.")
        _print_card(conn, args, args.id, f"Card #{args.id} approved for auto.")


def cmd_design_review_record(args):
    """Record a design review of a card, with its report as the body."""
    _resolve_text_files(args, "body")
    body = (args.body or "").strip()
    if not body:
        _fail("a design review record needs a body.")
    with connection() as conn:
        try:
            service.record_design_review(conn, args.id, body, author=args.author)
        except (service.CardNotFound, service.RelationError) as exc:
            _relation_failed(exc)
        _print_card(conn, args, args.id, f"Design review recorded on card #{args.id}.")


def cmd_gate(args):
    """Report whether a card may run unattended; exit 3 if it may not."""
    with connection() as conn:
        try:
            result = readiness.check_card(conn, args.id)
        except service.CardNotFound:
            _not_found(args.id)
    if args.json:
        print(json.dumps(result, indent=2))
    elif result["eligible"]:
        print(f"Card #{args.id} is eligible for an unattended run.")
    else:
        print(f"Card #{args.id} is not eligible for an unattended run:")
        for reason in result["reasons"]:
            print(f"  - {reason['message']} ({reason['code']})")
    if not result["eligible"]:
        sys.exit(GATE_INELIGIBLE)


def cmd_paths_check(args):
    """Check the current branch's changes against a card's Paths; exit 3 if not."""
    with connection() as conn:
        try:
            result = paths.check_branch(conn, args.id, Path.cwd(), args.base)
        except service.CardNotFound:
            _not_found(args.id)
        except paths.PathsError as exc:
            _fail(f"{exc}.")
    if args.json:
        print(json.dumps(result, indent=2))
    elif result["ok"]:
        print(
            f"Card #{args.id}: all {len(result['files'])} changed files are "
            f"inside its Paths."
        )
    else:
        print(f"Card #{args.id}: changes outside its Paths:")
        for name in result["forbidden"]:
            print(f"  - {name} (forbidden)")
        for name in result["outside"]:
            print(f"  - {name} (not allowed)")
    if not result["ok"]:
        sys.exit(GATE_INELIGIBLE)


def cmd_next(args):
    """Print the next ready card; with --claim, move it to in_progress."""
    if args.epic is not None and args.project:
        _fail("pass --project or --epic, not both.")
    project = None if args.epic is not None else (args.project or get_project())
    with connection() as conn:
        try:
            card = service.next_refined(
                conn,
                project,
                claim=args.claim,
                session=current_session(),
                epic_id=args.epic,
            )
        except (service.CardNotFound, service.RelationError) as exc:
            _relation_failed(exc)

    if card is None:
        if args.json:
            print("null")
        else:
            scope = (
                f"in epic #{args.epic}" if args.epic is not None else f"for {project}"
            )
            print(
                f"No ready cards {scope} — none refined, or every refined "
                f"card is tagged blocked, waiting on an unfinished blocker, "
                f"or held by another session."
            )
        return

    if args.json:
        print(json.dumps(card, indent=2))
        return

    verb = "Picked up" if args.claim else "Next"
    print(f"{verb}: #{card['id']} ({card['priority']}) {card['title']}")
    if card["acceptance_criteria"]:
        print(f"\nAcceptance criteria:\n{card['acceptance_criteria']}")


def cmd_complete(args):
    _resolve_text_files(args, "summary")
    summary = " ".join(args.summary).strip()
    with connection() as conn:
        try:
            service.complete_card(conn, args.id, summary=summary or None)
        except service.CardNotFound:
            _not_found(args.id)
        _print_card(conn, args, args.id, f"Card #{args.id} completed.")
        _remind_epic(conn, args.id)


def cmd_review(args):
    pr = (args.pr or "").strip()
    with connection() as conn:
        try:
            service.review_card(conn, args.id, pr=pr or None)
        except service.CardNotFound:
            _not_found(args.id)
        _print_card(conn, args, args.id, f"Card #{args.id} → {label(IN_REVIEW)}.")


def cmd_block(args):
    reason = " ".join(args.reason).strip()
    with connection() as conn:
        try:
            service.block_card(conn, args.id, reason=reason or None)
        except service.CardNotFound:
            _not_found(args.id)
        _print_card(conn, args, args.id, f"Card #{args.id} tagged 'blocked'.")


def cmd_unblock(args):
    with connection() as conn:
        try:
            service.unblock_card(conn, args.id)
        except service.CardNotFound:
            _not_found(args.id)
        _print_card(conn, args, args.id, f"Card #{args.id}: 'blocked' tag removed.")


def cmd_tag(args):
    tag = args.tag.strip()
    if not tag:
        logger.warning("tag cannot be empty")
        print("Error: tag cannot be empty.", file=sys.stderr)
        sys.exit(1)

    with connection() as conn:
        try:
            service.add_tag(conn, args.id, tag)
        except service.CardNotFound:
            _not_found(args.id)
        _print_card(conn, args, args.id, f"Card #{args.id} tagged '{tag}'.")


def cmd_untag(args):
    tag = args.tag.strip()
    with connection() as conn:
        try:
            service.remove_tag(conn, args.id, tag)
        except service.CardNotFound:
            _not_found(args.id)
        _print_card(conn, args, args.id, f"Card #{args.id}: '{tag}' tag removed.")


def cmd_ref_add(args):
    ref_label = args.label.strip()
    value = " ".join(args.value).strip()
    if not ref_label:
        print("Error: reference label cannot be empty.", file=sys.stderr)
        sys.exit(1)
    if not value:
        print("Error: reference value cannot be empty.", file=sys.stderr)
        sys.exit(1)

    with connection() as conn:
        try:
            service.add_reference(conn, args.id, ref_label, value)
        except service.CardNotFound:
            _not_found(args.id)
        _print_card(
            conn, args, args.id, f"Card #{args.id}: added reference '{ref_label}'."
        )


def cmd_ref_remove(args):
    with connection() as conn:
        try:
            removed = service.remove_reference(conn, args.id, args.position)
        except service.CardNotFound:
            _not_found(args.id)

        if not removed:
            print(
                f"Error: card #{args.id} has no reference at position {args.position}.",
                file=sys.stderr,
            )
            sys.exit(1)
        _print_card(
            conn, args, args.id, f"Card #{args.id}: removed reference {args.position}."
        )


def cmd_ref_list(args):
    with connection() as conn:
        card = service.get_card(conn, args.id)
        if card is None:
            _not_found(args.id)
        refs = card["references"]

    if args.json:
        print(json.dumps(refs, indent=2))
        return

    if not refs:
        print(f"Card #{args.id} has no references.")
        return

    print(f"References for card #{args.id}:")
    for position, ref in enumerate(refs, 1):
        print(f"  {position}. {ref['label']}: {ref['value']}")


# --- Playbook runs ---


def cmd_run_start(args):
    with connection() as conn:
        try:
            service.start_run(
                conn, args.id, args.playbook, args.steps, replace=args.replace
            )
        except service.CardNotFound:
            _not_found(args.id)
        except service.RunRefused as exc:
            _fail(f"{exc}.")
        _print_card(
            conn,
            args,
            args.id,
            f"Card #{args.id}: started run '{args.playbook.strip()}' "
            f"({len(args.steps)} steps).",
        )


def cmd_run_step(args):
    reason = " ".join(args.reason).strip() if args.reason else None
    with connection() as conn:
        try:
            position, name = service.set_step(
                conn, args.id, args.step, args.status, reason=reason
            )
        except service.CardNotFound:
            _not_found(args.id)
        except service.RunRefused as exc:
            _fail(f"{exc}.")
        _print_card(
            conn,
            args,
            args.id,
            f"Card #{args.id}: step {position} ({name}) → "
            f"{args.status.replace('_', ' ')}.",
        )


def cmd_run_end(args):
    with connection() as conn:
        try:
            service.end_run(conn, args.id)
        except service.CardNotFound:
            _not_found(args.id)
        except service.RunRefused as exc:
            _fail(f"{exc}.")
        _print_card(conn, args, args.id, f"Card #{args.id}: run ended.")


def cmd_run_show(args):
    if args.all:
        _run_show_all(args)
        return
    with connection() as conn:
        try:
            run = service.get_run(conn, args.id)
        except service.CardNotFound:
            _not_found(args.id)

    if args.json:
        print(json.dumps(run, indent=2))
    elif run is None:
        print(f"Card #{args.id} has no open run.")
    else:
        print("\n".join(export.run_lines(run)))


def _run_show_all(args):
    with connection() as conn:
        try:
            runs = service.list_runs(conn, args.id)
        except service.CardNotFound:
            _not_found(args.id)

    if args.json:
        print(json.dumps(runs, indent=2))
    elif not runs:
        print(f"Card #{args.id} has no runs.")
    else:
        print("\n\n".join("\n".join(export.run_lines(run)) for run in runs))


# --- Decisions ---

#: ``decision add`` text options that also take a ``--*-file`` form.
_DECISION_TEXT = ("choice", "context", "alternatives", "reasoning", "depends_on")


def cmd_decision_add(args):
    _resolve_text_files(args, *_DECISION_TEXT)
    with connection() as conn:
        try:
            seq = service.add_decision(
                conn,
                args.id,
                step=args.step,
                category=args.category,
                choice=args.choice or "",
                context=args.context,
                alternatives=args.alternatives,
                reasoning=args.reasoning,
                depends_on=args.depends_on,
                decided_by=args.decided_by,
                status=args.status,
            )
        except service.CardNotFound:
            _not_found(args.id)
        except (service.DecisionRefused, ValueError) as exc:
            _fail(f"{exc}.")
        _print_card(conn, args, args.id, f"Card #{args.id}: logged D{seq}.")


def cmd_decision_list(args):
    with connection() as conn:
        try:
            groups = (
                service.list_decisions(conn, args.id)
                if args.all
                else [g for g in [service.get_decisions(conn, args.id)] if g]
            )
        except service.CardNotFound:
            _not_found(args.id)
    filtered = args.step is not None or args.open
    shown = [
        [
            d
            for d in group["decisions"]
            if (args.step is None or d["step"] == args.step)
            and (not args.open or d["status"] == DECISION_OPEN)
        ]
        for group in groups
    ]

    if args.json:
        for group, kept in zip(groups, shown):
            group["decisions"] = kept
        payload = groups if args.all else (groups[0] if groups else None)
        print(json.dumps(payload, indent=2))
    elif not groups:
        print(f"Card #{args.id} has no runs, so no decisions.")
    else:
        print(
            "\n\n".join(
                "\n".join(export.decision_lines(g, shown=kept if filtered else None))
                for g, kept in zip(groups, shown)
            )
        )


def cmd_decision_resolve(args):
    _resolve_text_files(args, "note")
    targets = args.targets
    seq, status = 0, DECISION_ACCEPTED
    if args.all_open:
        if targets != [DECISION_ACCEPTED]:
            _fail(
                f"--all-open takes one status, {DECISION_ACCEPTED}: "
                f"'decision resolve {args.id} --all-open {DECISION_ACCEPTED}'."
            )
        if args.note:
            _fail("--all-open takes no note.")
    elif len(targets) != 2:
        _fail("give a decision and a status, e.g. 'decision resolve N D3 accepted'.")
    else:
        decision, status = targets
        if status not in DECISION_RESOLUTIONS:
            _fail(f"status must be one of: {', '.join(DECISION_RESOLUTIONS)}.")
        try:
            seq = service.parse_decision_id(decision)
        except ValueError as exc:
            _fail(f"{exc}.")
    with connection() as conn:
        try:
            if args.all_open:
                count = service.accept_open_decisions(conn, args.id, run_id=args.run)
                message = f"Card #{args.id}: accepted {count} open decision(s)."
            else:
                service.resolve_decision(
                    conn, args.id, seq, status, note=args.note, run_id=args.run
                )
                message = f"Card #{args.id}: D{seq} → {status}."
        except service.CardNotFound:
            _not_found(args.id)
        except service.DecisionRefused as exc:
            _fail(f"{exc}.")
        _print_card(conn, args, args.id, message)


def cmd_archive(args):
    with connection() as conn:
        try:
            service.archive_card(conn, args.id)
        except service.CardNotFound:
            _not_found(args.id)
        _print_card(conn, args, args.id, f"Card #{args.id} → {label(ARCHIVED)}.")
        _remind_epic(conn, args.id)


def cmd_bind(args):
    """Bind a Claude Code session (default: the current one) to an open card."""
    if args.session and args.pid is None:
        # Never pair another session's id with this process's pid: the binding
        # would live, die and follow a /clear with the wrong process.
        _fail("--session needs --pid (the pid of the Claude Code process serving it).")
    current = current_session()
    session_id = args.session or (current.session_id if current else None)
    pid = args.pid if args.pid is not None else (current.pid if current else None)
    if not session_id or pid is None:
        _fail(
            f"bind needs a session id and a pid: run inside Claude Code "
            f"(${SESSION_ENV}, ${PID_ENV}) or pass --session and --pid."
        )
    if pid <= 0:
        _fail("--pid must be a positive integer.")

    with connection() as conn:
        try:
            service.bind_session(
                conn, args.id, SessionRef(session_id, pid), exclusive=args.exclusive
            )
        except service.CardNotFound:
            _not_found(args.id)
        except service.CardClosed as exc:
            _fail(f"card #{args.id} is {label(exc.status)}; only open cards bind.")
        except service.SessionConflict as exc:
            _fail(f"{exc}; not bound.")
        except service.RelationError as exc:
            _fail(f"{exc}.")
        _print_card(
            conn, args, args.id, f"Card #{args.id} bound to session {session_id[:8]}."
        )


def cmd_unbind(args):
    """Remove a session's binding (default: the current one) from a card."""
    current = current_session()
    session_id = args.session or (current.session_id if current else None)
    if not session_id:
        _fail(
            f"unbind needs a session id: run inside Claude Code (${SESSION_ENV}) "
            f"or pass --session."
        )

    with connection() as conn:
        try:
            removed = service.unbind_session(conn, args.id, session_id)
        except service.CardNotFound:
            _not_found(args.id)
        message = (
            f"Card #{args.id} unbound from session {session_id[:8]}."
            if removed
            else f"Card #{args.id} was not bound to session {session_id[:8]}."
        )
        _print_card(conn, args, args.id, message)


# --- Relationships ---


def cmd_link(args):
    with connection() as conn:
        try:
            service.add_link(conn, args.from_id, args.to_id, args.type)
        except (service.CardNotFound, service.RelationError) as exc:
            _relation_failed(exc)
        _print_card(
            conn, args, args.to_id, f"#{args.from_id} {args.type} #{args.to_id}."
        )


def cmd_unlink(args):
    with connection() as conn:
        if not service.remove_link(conn, args.from_id, args.to_id, args.type):
            _fail(f"#{args.from_id} doesn't {args.type.rstrip('s')} #{args.to_id}.")
        _print_card(
            conn,
            args,
            args.to_id,
            f"#{args.from_id} no longer {args.type} #{args.to_id}.",
        )


def cmd_epic_list(args):
    with connection() as conn:
        epics = service.list_epics(conn, include_done=args.done)

    if args.json:
        print(json.dumps(epics, indent=2))
        return
    if not epics:
        print("No epics.")
        return
    for epic in epics:
        print(
            f"[#{epic['id']}] ({epic['priority']}) {epic['title']} — "
            f"{label(epic['status'])} — {export.progress_text(epic['progress'])}"
        )


def cmd_epic_show(args):
    with connection() as conn:
        try:
            epic = service.get_epic(conn, args.id)
        except (service.CardNotFound, service.RelationError) as exc:
            _relation_failed(exc)
        epic["comments"] = service.get_comments(conn, args.id)

    if args.json:
        print(json.dumps(epic, indent=2))
        return
    print(f"#{epic['id']} ({epic['priority']}) {epic['title']}")
    print(
        f"  status: {label(epic['status'])}   {export.progress_text(epic['progress'])}"
    )
    if epic["description"]:
        print(f"\nDescription:\n{epic['description']}")
    print()
    if epic["members"]:
        _print_grouped(epic["members"], show_project=True, show_archived=False)
    else:
        print(
            "No members yet — add one with 'mc-tool-board edit N --parent "
            f"{epic['id']}'."
        )


def cmd_epic_promote(args):
    with connection() as conn:
        card = service.get_card(conn, args.id)
        if card is None:
            _not_found(args.id)
        try:
            service.promote_epic(conn, args.id)
        except service.RelationError as exc:
            _relation_failed(exc)
        _print_card(
            conn,
            args,
            args.id,
            f"Card #{args.id} is now an epic (was in project {card['project']}).",
        )


def _brief(cards: list[dict]) -> list[dict]:
    return [{"id": c["id"], "title": c["title"]} for c in cards]


_JIRA_KEY = re.compile(r"[A-Z][A-Z0-9]+-\d+")


def _jira_links(references: list[dict]) -> list[dict]:
    """A card's ``JIRA`` references as ``{"key", "url"}`` for the status bar.

    A full ``https://`` value is linked as it stands, keyed by the issue key
    in it. A bare key is linked under the ``jira-base-url`` setting, or gets
    ``url: None`` while that is unset (the bar shows it unlinked). Anything
    else under the label is skipped.
    """
    from mait_code import config

    base = config.get("jira-base-url").strip().rstrip("/")
    if not base.startswith("https://"):
        base = ""
    links: list[dict] = []
    for ref in references:
        if ref["label"].strip().lower() != "jira":
            continue
        value = ref["value"].strip()
        if value.startswith("https://"):
            found = _JIRA_KEY.search(value)
            links.append({"key": found.group() if found else value, "url": value})
        elif _JIRA_KEY.fullmatch(value):
            links.append(
                {"key": value, "url": f"{base}/browse/{value}" if base else None}
            )
    return links


def _session_brief(conn, session: str, project: str | None) -> dict:
    """What a status surface (the Claude Code mod) shows, in one payload.

    The session's bound cards (any project or open column) with their status,
    Jira links and open playbook run, the In
    Review cards (scoped like the counts) and the global inbox count.
    """
    from mait_code.tools.inbox import service as inbox_service
    from mait_code.tools.inbox.db import connection as inbox_connection

    with inbox_connection() as inbox_conn:
        inbox = inbox_service.count_items(inbox_conn)
    return {
        "bound": [
            {
                "id": card["id"],
                "title": card["title"],
                "status": card["status"],
                "jira": _jira_links(card["references"]),
                "run": card["run"],
            }
            for card in service.list_cards(conn, session=session)
        ],
        "in_review": _brief(
            service.list_cards(conn, project=project, statuses=[IN_REVIEW])
        ),
        "inbox": inbox,
    }


def cmd_summary(args):
    if args.session and not args.json:
        _fail("--session needs --json (it adds fields to the JSON summary).")
    project = args.project or (None if args.all else get_project())
    with connection() as conn:
        counts = service.summary_counts(conn, project=project)
        payload: dict = {"project": project, "counts": counts}
        if args.json and args.session:
            payload |= _session_brief(conn, args.session, project)

    if args.json:
        print(json.dumps(payload, indent=2))
        return

    if sum(counts.values()) == 0:
        print("No cards." if project is None else f"No cards for {project}.")
        return

    parts = " · ".join(f"{label(s)}: {counts[s]}" for s in BOARD_ORDER)
    header = "All projects" if project is None else project
    print(f"{header} — {parts}")


@log_invocation(name="mc-tool-board")
def main():
    setup_logging()
    parser = argparse.ArgumentParser(
        prog="mc-tool-board", description="Project kanban board CLI"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_add = sub.add_parser("add", help="Add a card to the backlog")
    _add_text_option(p_add, "description", "Card description")
    p_add.add_argument("--priority", choices=PRIORITIES, default="medium")
    p_add.add_argument("--project", help="Project (defaults to git root or cwd)")
    p_add.add_argument(
        "--epic", action="store_true", help="Add an epic (spans projects; no --project)"
    )
    p_add.add_argument(
        "--parent",
        type=_parent_arg,
        metavar="EPIC",
        help="Epic the card is in ('none' to drop the one --from would inherit)",
    )
    p_add.add_argument(
        "--from",
        dest="origin",
        type=int,
        metavar="N",
        help="Card this one was split from or follows up; inherits its epic",
    )
    p_add.add_argument("title", nargs="+", help="Card title")
    p_add.add_argument("--json", action="store_true", help="Emit the new card as JSON")
    p_add.set_defaults(func=cmd_add)

    p_list = sub.add_parser("list", help="List cards grouped by column")
    p_list.add_argument("--all", action="store_true", help="Span all projects")
    p_list.add_argument("--status", choices=ALL_STATUSES, help="Filter to one column")
    p_list.add_argument("--archived", action="store_true", help="Include archived")
    p_list.add_argument(
        "--search",
        "-q",
        metavar="TEXT",
        help="Filter by title substring (case-insensitive)",
    )
    p_list_session = p_list.add_mutually_exclusive_group()
    p_list_session.add_argument(
        "--session", metavar="ID", help="Only cards bound to this Claude Code session"
    )
    p_list_session.add_argument(
        "--mine", action="store_true", help="Only cards bound to the current session"
    )
    p_list.add_argument(
        "--epic", type=int, metavar="ID", help="Only this epic's members (any project)"
    )
    p_list.add_argument(
        "--ready",
        action="store_true",
        help="Only ready cards (refined, not blocked, not waiting)",
    )
    p_list.add_argument("--json", action="store_true", help="Emit JSON")
    p_list.set_defaults(func=cmd_list)

    p_show = sub.add_parser("show", help="Show a card and its comments")
    p_show.add_argument("id", type=int, help="Card ID")
    p_show.add_argument("--json", action="store_true", help="Emit JSON")
    p_show.set_defaults(func=cmd_show)

    p_export = sub.add_parser(
        "export", help="Export a card or the board to markdown/JSON"
    )
    p_export.add_argument(
        "id", type=int, nargs="?", help="Card ID (omit to export the board)"
    )
    p_export.add_argument("--format", choices=export.FORMATS, default=export.MARKDOWN)
    p_export.add_argument("--out", help="Write to a file instead of stdout")
    p_export.add_argument(
        "--all", action="store_true", help="Span all projects (board export)"
    )
    p_export.add_argument("--project", help="Project (defaults to git root or cwd)")
    p_export.add_argument(
        "--status", choices=ALL_STATUSES, help="Filter to one column (board export)"
    )
    p_export.add_argument(
        "--archived", action="store_true", help="Include archived (board export)"
    )
    p_export.add_argument(
        "--search",
        "-q",
        metavar="TEXT",
        help="Filter by title substring (board export)",
    )
    p_export.add_argument(
        "--epic", type=int, metavar="ID", help="Export an epic and its members"
    )
    p_export.set_defaults(func=cmd_export)

    p_move = sub.add_parser("move", help="Move a card to a column")
    p_move.add_argument("id", type=int, help="Card ID")
    p_move.add_argument("status", choices=ALL_STATUSES, help="Target column")
    p_move.add_argument("--json", action="store_true", help="Emit the card as JSON")
    p_move.set_defaults(func=cmd_move)

    p_refine = sub.add_parser(
        "refine", help="Set description/acceptance and move to refined"
    )
    p_refine.add_argument("id", type=int, help="Card ID")
    _add_text_option(p_refine, "description", "Card description")
    _add_text_option(p_refine, "acceptance", "Acceptance criteria")
    _add_autonomy_option(p_refine)
    p_refine.add_argument("--json", action="store_true", help="Emit the card as JSON")
    p_refine.set_defaults(func=cmd_refine)

    p_gate = sub.add_parser(
        "gate",
        help="Check a card may run unattended (exit 0 eligible, 3 not)",
    )
    p_gate.add_argument("id", type=int, help="Card ID")
    p_gate.add_argument("--json", action="store_true", help="Emit JSON")
    p_gate.set_defaults(func=cmd_gate)

    p_paths = sub.add_parser("paths", help="Check a branch against a card's Paths")
    paths_sub = p_paths.add_subparsers(dest="paths_command", required=True)
    p_paths_check = paths_sub.add_parser(
        "check",
        help="Check the branch's changed files are inside the card's Paths "
        "(exit 0 inside, 3 not)",
    )
    p_paths_check.add_argument("id", type=int, help="Card ID")
    p_paths_check.add_argument(
        "--base",
        default=paths.DEFAULT_BASE,
        help=f"Ref to measure changes from (default: {paths.DEFAULT_BASE})",
    )
    p_paths_check.add_argument("--json", action="store_true", help="Emit JSON")
    p_paths_check.set_defaults(func=cmd_paths_check)

    p_approve = sub.add_parser(
        "approve",
        help="Approve a card for auto (the only way to set it); always ask the user",
    )
    p_approve.add_argument("id", type=int, help="Card ID")
    p_approve.add_argument("--json", action="store_true", help="Emit the card as JSON")
    p_approve.set_defaults(func=cmd_approve)

    p_dr = sub.add_parser("design-review", help="Record a card's design reviews")
    dr_sub = p_dr.add_subparsers(dest="dr_command", required=True)
    p_dr_record = dr_sub.add_parser(
        "record", help="Record a design review, its report as the body"
    )
    p_dr_record.add_argument("id", type=int, help="Card ID")
    p_dr_record.add_argument(
        "--author",
        choices=AUTHORS,
        required=True,
        help="Who is recording the review; no default, as it is provenance",
    )
    p_dr_body = p_dr_record.add_mutually_exclusive_group(required=True)
    p_dr_body.add_argument("--body", help="The review report")
    p_dr_body.add_argument(
        "--body-file",
        metavar="PATH",
        help="Read the review report from a file under /tmp",
    )
    p_dr_record.add_argument(
        "--json", action="store_true", help="Emit the card as JSON"
    )
    p_dr_record.set_defaults(func=cmd_design_review_record)

    p_next = sub.add_parser("next", help="Show (or --claim) the next ready card")
    p_next.add_argument("--project", help="Project (defaults to git root or cwd)")
    p_next.add_argument(
        "--epic", type=int, metavar="ID", help="Search this epic's members instead"
    )
    p_next.add_argument("--claim", action="store_true", help="Move it to in_progress")
    p_next.add_argument("--json", action="store_true", help="Emit JSON")
    p_next.set_defaults(func=cmd_next)

    p_complete = sub.add_parser("complete", help="Complete a card with a summary")
    p_complete.add_argument("id", type=int, help="Card ID")
    _add_text_option(p_complete, "summary", "Handoff summary", nargs="+", default=[])
    p_complete.add_argument("--json", action="store_true", help="Emit the card as JSON")
    p_complete.set_defaults(func=cmd_complete)

    p_review = sub.add_parser(
        "review", help="Move a card to in_review, optionally recording its PR"
    )
    p_review.add_argument("id", type=int, help="Card ID")
    p_review.add_argument("--pr", help="Pull request URL (added as a 'PR' reference)")
    p_review.add_argument("--json", action="store_true", help="Emit the card as JSON")
    p_review.set_defaults(func=cmd_review)

    p_block = sub.add_parser(
        "block", help="Tag a card 'blocked' in place, optionally with a reason"
    )
    p_block.add_argument("id", type=int, help="Card ID")
    p_block.add_argument("reason", nargs="*", help="Reason (recorded as a comment)")
    p_block.add_argument("--json", action="store_true", help="Emit the card as JSON")
    p_block.set_defaults(func=cmd_block)

    p_unblock = sub.add_parser("unblock", help="Remove the 'blocked' tag from a card")
    p_unblock.add_argument("id", type=int, help="Card ID")
    p_unblock.add_argument("--json", action="store_true", help="Emit the card as JSON")
    p_unblock.set_defaults(func=cmd_unblock)

    p_tag = sub.add_parser("tag", help="Add a tag to a card")
    p_tag.add_argument("id", type=int, help="Card ID")
    p_tag.add_argument("tag", help="Tag to add")
    p_tag.add_argument("--json", action="store_true", help="Emit the card as JSON")
    p_tag.set_defaults(func=cmd_tag)

    p_untag = sub.add_parser("untag", help="Remove a tag from a card")
    p_untag.add_argument("id", type=int, help="Card ID")
    p_untag.add_argument("tag", help="Tag to remove")
    p_untag.add_argument("--json", action="store_true", help="Emit the card as JSON")
    p_untag.set_defaults(func=cmd_untag)

    p_ref = sub.add_parser("ref", help="Manage a card's references (label→value links)")
    ref_sub = p_ref.add_subparsers(dest="ref_command", required=True)

    p_ref_add = ref_sub.add_parser("add", help="Add a reference to a card")
    p_ref_add.add_argument("id", type=int, help="Card ID")
    p_ref_add.add_argument("label", help="Reference label (e.g. JIRA, PR)")
    p_ref_add.add_argument(
        "value", nargs="+", help="Reference value (URL, file:// path, or bare ID)"
    )
    p_ref_add.add_argument("--json", action="store_true", help="Emit the card as JSON")
    p_ref_add.set_defaults(func=cmd_ref_add)

    p_ref_remove = ref_sub.add_parser("remove", help="Remove a reference by position")
    p_ref_remove.add_argument("id", type=int, help="Card ID")
    p_ref_remove.add_argument(
        "position", type=int, help="1-based position (see 'ref list')"
    )
    p_ref_remove.add_argument(
        "--json", action="store_true", help="Emit the card as JSON"
    )
    p_ref_remove.set_defaults(func=cmd_ref_remove)

    p_ref_list = ref_sub.add_parser("list", help="List a card's references")
    p_ref_list.add_argument("id", type=int, help="Card ID")
    p_ref_list.add_argument("--json", action="store_true", help="Emit JSON")
    p_ref_list.set_defaults(func=cmd_ref_list)

    p_run = sub.add_parser("run", help="Record a playbook run's steps on a card")
    run_sub = p_run.add_subparsers(dest="run_command", required=True)

    p_run_start = run_sub.add_parser(
        "start", help="Start a run: its ordered steps, all pending"
    )
    p_run_start.add_argument("id", type=int, help="Card ID")
    p_run_start.add_argument(
        "--playbook", required=True, help="The playbook's name (e.g. work)"
    )
    p_run_start.add_argument(
        "--steps", nargs="+", required=True, metavar="NAME", help="Step names, in order"
    )
    p_run_start.add_argument(
        "--replace", action="store_true", help="End the card's open run first"
    )
    p_run_start.add_argument(
        "--json", action="store_true", help="Emit the card as JSON"
    )
    p_run_start.set_defaults(func=cmd_run_start)

    p_run_step = run_sub.add_parser("step", help="Set one step's status")
    p_run_step.add_argument("id", type=int, help="Card ID")
    p_run_step.add_argument("step", help="1-based position or exact step name")
    p_run_step.add_argument("status", choices=STEP_STATUSES, help="New status")
    p_run_step.add_argument(
        "--reason",
        nargs="+",
        help=f"Why ({STEP_SKIPPED}: required; {STEP_PAUSED}: optional)",
    )
    p_run_step.add_argument("--json", action="store_true", help="Emit the card as JSON")
    p_run_step.set_defaults(func=cmd_run_step)

    p_run_end = run_sub.add_parser("end", help="End the card's open run")
    p_run_end.add_argument("id", type=int, help="Card ID")
    p_run_end.add_argument("--json", action="store_true", help="Emit the card as JSON")
    p_run_end.set_defaults(func=cmd_run_end)

    p_run_show = run_sub.add_parser(
        "show", help="Show the card's open run; ended runs are kept, see --all"
    )
    p_run_show.add_argument("id", type=int, help="Card ID")
    p_run_show.add_argument(
        "--all",
        action="store_true",
        help="Every run on the card, open and ended, newest first",
    )
    p_run_show.add_argument(
        "--json",
        action="store_true",
        help="Emit the run as JSON (null if none; a list with --all)",
    )
    p_run_show.set_defaults(func=cmd_run_show)

    p_dec = sub.add_parser(
        "decision", help="Log a playbook run's decisions and record their review"
    )
    dec_sub = p_dec.add_subparsers(dest="decision_command", required=True)

    p_dec_add = dec_sub.add_parser(
        "add", help="Log a decision in the card's open run; prints its D-number"
    )
    p_dec_add.add_argument("id", type=int, help="Card ID")
    p_dec_add.add_argument(
        "--step", required=True, help="The open run's step it was made in"
    )
    p_dec_add.add_argument(
        "--category", required=True, choices=DECISION_CATEGORIES, help="Its kind"
    )
    for name, help_text in (
        ("choice", "What was decided (required)"),
        ("context", "The situation that called for it"),
        ("alternatives", "What else was possible"),
        ("reasoning", "Why this choice"),
        ("depends-on", "The assumptions that must hold for it to stay right"),
    ):
        group = p_dec_add.add_mutually_exclusive_group(required=name == "choice")
        group.add_argument(f"--{name}", help=help_text)
        group.add_argument(
            f"--{name}-file", metavar="PATH", help="Read it from a file under /tmp"
        )
    p_dec_add.add_argument(
        "--decided-by",
        choices=DECIDERS,
        default=DECIDER_CLAUDE,
        help="claude (decided alone, the default) or user (chosen at the time)",
    )
    p_dec_add.add_argument(
        "--status",
        choices=(DECISION_OPEN, DECISION_ACCEPTED),
        default=DECISION_OPEN,
        help="open (awaits review, the default) or accepted (already settled)",
    )
    p_dec_add.add_argument("--json", action="store_true", help="Emit the card as JSON")
    p_dec_add.set_defaults(func=cmd_decision_add)

    p_dec_list = dec_sub.add_parser(
        "list",
        help="Show the decision log of the open run, else the latest run "
        "(unlike 'run show', which shows only an open run)",
    )
    p_dec_list.add_argument("id", type=int, help="Card ID")
    p_dec_list.add_argument("--step", help="Only decisions made in this step")
    p_dec_list.add_argument(
        "--open", action="store_true", help="Only decisions still awaiting review"
    )
    p_dec_list.add_argument(
        "--all", action="store_true", help="Every run's log, newest run first"
    )
    p_dec_list.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON (null if the card never ran; a list with --all)",
    )
    p_dec_list.set_defaults(func=cmd_decision_list)

    p_dec_resolve = dec_sub.add_parser(
        "resolve",
        help="Record the user's verdict on a decision (open run, else latest); "
        "always the user's call",
    )
    p_dec_resolve.add_argument("id", type=int, help="Card ID")
    p_dec_resolve.add_argument(
        "targets",
        nargs="+",
        metavar="[DECISION] STATUS",
        help=f"A decision (D3) and one of {', '.join(DECISION_RESOLUTIONS)}; "
        f"with --all-open, just {DECISION_ACCEPTED}",
    )
    p_dec_resolve.add_argument(
        "--all-open", action="store_true", help="Accept every open decision"
    )
    p_dec_resolve.add_argument(
        "--run",
        type=int,
        metavar="ID",
        help="Resolve in this run's log (see 'decision list --all'), "
        "not the open-else-latest one",
    )
    p_dec_note = p_dec_resolve.add_mutually_exclusive_group()
    p_dec_note.add_argument(
        "--note", help="How it changed (needed for overridden and amended)"
    )
    p_dec_note.add_argument(
        "--note-file", metavar="PATH", help="Read the note from a file under /tmp"
    )
    p_dec_resolve.add_argument(
        "--json", action="store_true", help="Emit the card as JSON"
    )
    p_dec_resolve.set_defaults(func=cmd_decision_resolve)

    p_bind = sub.add_parser("bind", help="Bind a Claude Code session to an open card")
    p_bind.add_argument("id", type=int, help="Card ID")
    p_bind.add_argument(
        "--session", metavar="ID", help=f"Session id (default: ${SESSION_ENV})"
    )
    p_bind.add_argument(
        "--pid", type=int, help=f"Claude Code process id (default: ${PID_ENV})"
    )
    p_bind.add_argument(
        "--exclusive",
        action="store_true",
        help="Refuse if another live session is bound to the card",
    )
    p_bind.add_argument("--json", action="store_true", help="Emit the card as JSON")
    p_bind.set_defaults(func=cmd_bind)

    p_unbind = sub.add_parser("unbind", help="Remove a session's binding from a card")
    p_unbind.add_argument("id", type=int, help="Card ID")
    p_unbind.add_argument(
        "--session", metavar="ID", help=f"Session id (default: ${SESSION_ENV})"
    )
    p_unbind.add_argument("--json", action="store_true", help="Emit the card as JSON")
    p_unbind.set_defaults(func=cmd_unbind)

    p_archive = sub.add_parser("archive", help="Archive a card (hide it)")
    p_archive.add_argument("id", type=int, help="Card ID")
    p_archive.add_argument("--json", action="store_true", help="Emit the card as JSON")
    p_archive.set_defaults(func=cmd_archive)

    p_comment = sub.add_parser("comment", help="Append a comment to a card")
    p_comment.add_argument("id", type=int, help="Card ID")
    p_comment.add_argument("--author", choices=AUTHORS, default="me")
    p_comment_body = p_comment.add_mutually_exclusive_group(required=True)
    p_comment_body.add_argument("body", nargs="*", default=[], help="Comment text")
    p_comment_body.add_argument(
        "--body-file",
        metavar="PATH",
        help="Read the comment text from a file under /tmp",
    )
    p_comment.add_argument("--json", action="store_true", help="Emit the card as JSON")
    p_comment.set_defaults(func=cmd_comment)

    p_edit = sub.add_parser("edit", help="Edit card fields")
    p_edit.add_argument("id", type=int, help="Card ID")
    p_edit.add_argument("--title", help="New title")
    _add_text_option(p_edit, "description", "New description")
    p_edit.add_argument("--priority", choices=PRIORITIES, help="New priority")
    _add_text_option(p_edit, "acceptance", "New acceptance criteria")
    p_edit.add_argument("--project", help="New project")
    _add_autonomy_option(p_edit)
    p_edit.add_argument(
        "--parent",
        type=_parent_arg,
        metavar="EPIC|none",
        help="Epic the card is in, or 'none' to clear it",
    )
    p_edit.add_argument("--json", action="store_true", help="Emit the card as JSON")
    p_edit.set_defaults(func=cmd_edit)

    p_link = sub.add_parser("link", help="Record that one card blocks another")
    p_link.add_argument("from_id", type=int, metavar="A", help="The blocking card")
    p_link.add_argument("type", choices=LINK_TYPES, help="Link type")
    p_link.add_argument("to_id", type=int, metavar="B", help="The card that waits")
    p_link.add_argument("--json", action="store_true", help="Emit card B as JSON")
    p_link.set_defaults(func=cmd_link)

    p_unlink = sub.add_parser("unlink", help="Remove a link between two cards")
    p_unlink.add_argument("from_id", type=int, metavar="A", help="The blocking card")
    p_unlink.add_argument("type", choices=LINK_TYPES, help="Link type")
    p_unlink.add_argument("to_id", type=int, metavar="B", help="The card that waits")
    p_unlink.add_argument("--json", action="store_true", help="Emit card B as JSON")
    p_unlink.set_defaults(func=cmd_unlink)

    p_epic = sub.add_parser("epic", help="List, show or promote epics")
    epic_sub = p_epic.add_subparsers(dest="epic_command", required=True)

    p_epic_list = epic_sub.add_parser("list", help="Epics with member progress")
    p_epic_list.add_argument("--done", action="store_true", help="Include done epics")
    p_epic_list.add_argument("--json", action="store_true", help="Emit JSON")
    p_epic_list.set_defaults(func=cmd_epic_list)

    p_epic_show = epic_sub.add_parser("show", help="An epic and its members")
    p_epic_show.add_argument("id", type=int, help="Epic ID")
    p_epic_show.add_argument("--json", action="store_true", help="Emit JSON")
    p_epic_show.set_defaults(func=cmd_epic_show)

    p_epic_promote = epic_sub.add_parser(
        "promote", help="Turn an existing card into an epic"
    )
    p_epic_promote.add_argument("id", type=int, help="Card ID")
    p_epic_promote.add_argument(
        "--json", action="store_true", help="Emit the epic as JSON"
    )
    p_epic_promote.set_defaults(func=cmd_epic_promote)

    p_remove = sub.add_parser("remove", help="Delete a card permanently")
    p_remove.add_argument("id", type=int, help="Card ID")
    p_remove.add_argument(
        "--json", action="store_true", help="Emit the removed card as JSON"
    )
    p_remove.set_defaults(func=cmd_remove)

    p_summary = sub.add_parser(
        "summary", help="Per-column counts (used by the session hook)"
    )
    p_summary.add_argument("--all", action="store_true", help="Span all projects")
    p_summary.add_argument("--project", help="Project (defaults to git root or cwd)")
    p_summary.add_argument(
        "--session",
        metavar="ID",
        help="Add this session's bound cards, the In Review cards and the inbox "
        "count (requires --json)",
    )
    p_summary.add_argument("--json", action="store_true", help="Emit JSON")
    p_summary.set_defaults(func=cmd_summary)

    args = parser.parse_args()
    args.func(args)
