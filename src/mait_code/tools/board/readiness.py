"""The readiness gate: may a card run to a pull request unattended?

A card is eligible when the user has refined it fully, it has a design-review
record newer than its current text, and the user approved ``auto`` after both
the last text change and the last review. The facts an unattended run depends on live in the card's
description as bold-headed sections, which :func:`parse_sections` reads:

* ``**Rubric**`` - one bullet per axis, ``Oracle: N - why``,
  ``Blast radius: N - why`` and ``Reversibility: N - why``, N from 0 to 2.
* ``**Paths**`` - ``Allowed:`` (required) and ``Forbidden:`` (optional)
  bullets of comma-separated, backticked, repo-relative globs. An absolute
  glob, one with a ``..`` part, or one ending in ``/`` is malformed.
  :mod:`~mait_code.tools.board.paths` matches them against a branch.
* ``**Stop rules**`` - at least one bullet.
* ``**Testing strategy**`` - at least one bullet.

Format rules: a section runs from a paragraph reading exactly its bold heading
to the next bold-only paragraph, the next ``#`` heading or the end of the
text. Bullets start with ``-`` or ``*``. The rubric separator is a hyphen, en
dash or em dash. Axis names and the ``Allowed:``/``Forbidden:`` labels ignore
case. A duplicated section is malformed. Section order isn't enforced, and
lines inside fenced code blocks are ignored.

:func:`check_card` applies every rule and reports each failing one, with a
stable code, so a caller can relay all of them at once.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath

from mait_code.tools.board import service
from mait_code.tools.board.columns import (
    AUTONOMY_AUTO,
    BLOCKED_TAG,
    EPIC,
    REFINED,
)

__all__ = [
    # Gate
    "Reason",
    "check_card",
    # Sections
    "RUBRIC_AXES",
    "SECTIONS",
    "Rubric",
    "parse_paths",
    "parse_rubric",
    "parse_sections",
]

#: The bold headings the gate reads.
RUBRIC = "Rubric"
PATHS = "Paths"
STOP_RULES = "Stop rules"
TESTING_STRATEGY = "Testing strategy"
SECTIONS: tuple[str, ...] = (RUBRIC, PATHS, STOP_RULES, TESTING_STRATEGY)

#: The rubric's axes, in their written order.
RUBRIC_AXES: tuple[str, ...] = ("Oracle", "Blast radius", "Reversibility")

_BOLD_ONLY = re.compile(r"^\*\*(.+?)\*\*$")
_HEADING = re.compile(r"^#{1,6}\s")
_FENCE = re.compile(r"^(```|~~~)")
_BULLET = re.compile(r"^\s*[-*]\s+(.*\S)\s*$")
_AXIS = re.compile(
    r"^(?P<axis>[a-z ]+?)\s*:\s*(?P<score>\d+)\s+[-\u2013\u2014]\s+(?P<why>\S.*)$",
    re.IGNORECASE,
)
_PATH_LINE = re.compile(r"^(?P<label>allowed|forbidden)\s*:\s*(?P<value>.*)$", re.I)
_GLOB = re.compile(r"`([^`]+)`")


@dataclass(frozen=True)
class Reason:
    """One way a card fails the gate.

    Attributes:
        code: Stable identifier, e.g. ``"not_auto"``.
        message: Human-readable explanation.
    """

    code: str
    message: str


@dataclass(frozen=True)
class Rubric:
    """A parsed ``**Rubric**`` section.

    Attributes:
        scores: Score per axis, keyed by the names in :data:`RUBRIC_AXES`.
    """

    scores: dict[str, int]


def parse_sections(text: str | None) -> dict[str, list[list[str]]]:
    """Collect the bullets of each gate section in *text*.

    Args:
        text: A card description (``None`` reads as empty).

    Returns:
        For each heading in :data:`SECTIONS` that occurs, one list of bullet
        texts per occurrence, so a duplicated section has two entries.
    """
    found: dict[str, list[list[str]]] = {}
    current: list[str] | None = None
    in_fence = False
    for line in (text or "").splitlines():
        stripped = line.strip()
        if _FENCE.match(stripped):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        bold = _BOLD_ONLY.match(stripped)
        if bold or _HEADING.match(stripped):
            current = None
            if bold and bold.group(1) in SECTIONS:
                current = []
                found.setdefault(bold.group(1), []).append(current)
            continue
        if current is not None:
            bullet = _BULLET.match(line)
            if bullet:
                current.append(bullet.group(1))
    return found


def parse_rubric(bullets: list[str]) -> Rubric | None:
    """Parse a rubric section's bullets, or return ``None`` if malformed.

    Every bullet must be an axis line, each axis must appear exactly once,
    and each score must lie between 0 and 2.
    """
    canonical = {axis.lower(): axis for axis in RUBRIC_AXES}
    scores: dict[str, int] = {}
    for bullet in bullets:
        match = _AXIS.match(bullet)
        if match is None:
            return None
        axis = canonical.get(" ".join(match["axis"].lower().split()))
        score = int(match["score"])
        if axis is None or axis in scores or score > 2:
            return None
        scores[axis] = score
    if len(scores) != len(RUBRIC_AXES):
        return None
    return Rubric(scores)


def parse_paths(bullets: list[str]) -> dict[str, list[str]] | None:
    """Parse a paths section into ``{"allowed": [...], "forbidden": [...]}``.

    Returns ``None`` if a bullet isn't an ``Allowed:`` or ``Forbidden:`` line,
    a label appears twice, a line holds text outside its backticked globs
    (an unquoted glob would otherwise be dropped), a glob isn't
    repo-relative (absolute, or with a ``..`` part), or a glob ends in ``/``
    (it matches no file inside the directory, whose contents are ``dir/**``). Globs are the
    backticked spans of each line. Format only: a glob as broad as ``**``
    passes, since its breadth is a refinement choice.
    """
    paths: dict[str, list[str]] = {}
    for bullet in bullets:
        match = _PATH_LINE.match(bullet)
        if match is None:
            return None
        key = match["label"].lower()
        if key in paths:
            return None
        globs = _GLOB.findall(match["value"])
        if _GLOB.sub("", match["value"]).replace(",", "").strip():
            return None
        if not all(
            _repo_relative(glob) and not glob.strip().endswith("/") for glob in globs
        ):
            return None
        paths[key] = globs
    return {
        "allowed": paths.get("allowed", []),
        "forbidden": paths.get("forbidden", []),
    }


def _repo_relative(glob: str) -> bool:
    """Whether *glob* stays inside the repository: not absolute, no ``..``."""
    path = PurePosixPath(glob.strip())
    return not (
        path.is_absolute() or glob.strip().startswith("~") or ".." in path.parts
    )


def _after(later: str | None, earlier: str | None) -> bool:
    """Whether timestamp *later* is strictly after *earlier* (``None``: never)."""
    if later is None or earlier is None:
        return False
    return datetime.fromisoformat(later) > datetime.fromisoformat(earlier)


def _check_review(card: dict, reviewed: str | None, reasons: list[Reason]) -> None:
    if reviewed is None:
        reasons.append(
            Reason("design_review_missing", "the card has no design-review record")
        )
    elif _after(card["content_updated_at"], reviewed):
        reasons.append(
            Reason(
                "changed_after_review",
                "the project, title, description or acceptance criteria "
                "changed after the latest design review",
            )
        )


def _check_approval(card: dict, reviewed: str | None, reasons: list[Reason]) -> None:
    if card["autonomy"] != AUTONOMY_AUTO:
        level = card["autonomy"] or "not set"
        reasons.append(Reason("not_auto", f"autonomy is {level}, not auto"))
        return
    approved = card["autonomy_approved_at"]
    if approved is None:
        reasons.append(
            Reason("auto_unapproved", "autonomy is auto but was never approved")
        )
        return
    if _after(card["content_updated_at"], approved):
        reasons.append(
            Reason(
                "changed_after_approval",
                "the project, title, description or acceptance criteria "
                "changed after auto was approved",
            )
        )
    if _after(reviewed, approved):
        reasons.append(
            Reason(
                "approved_before_review",
                "auto was approved before the latest design review",
            )
        )


def _check_sections(description: str | None, reasons: list[Reason]) -> None:
    """Record a reason for each gate section that is missing or malformed."""
    sections = parse_sections(description)

    def one(name: str, code: str) -> list[str] | None:
        """The section's bullets; ``None`` (with a reason) if duplicated."""
        occurrences = sections.get(name, [])
        if len(occurrences) > 1:
            reasons.append(
                Reason(f"{code}_malformed", f"**{name}** appears more than once")
            )
            return None
        return occurrences[0] if occurrences else []

    testing = one(TESTING_STRATEGY, "testing_strategy")
    if testing == []:
        reasons.append(
            Reason(
                "testing_strategy_missing",
                "no **Testing strategy** section with at least one bullet",
            )
        )

    rubric_bullets = one(RUBRIC, "rubric")
    if RUBRIC not in sections:
        reasons.append(Reason("rubric_missing", "no **Rubric** section"))
    elif rubric_bullets is not None:
        rubric = parse_rubric(rubric_bullets)
        if rubric is None:
            reasons.append(
                Reason(
                    "rubric_malformed",
                    "the **Rubric** needs exactly one 'Axis: N - why' bullet for "
                    f"each of {', '.join(RUBRIC_AXES)}, N from 0 to 2",
                )
            )
        else:
            zeros = [axis for axis, score in rubric.scores.items() if score == 0]
            if zeros:
                reasons.append(
                    Reason("rubric_zero", f"the rubric scores 0 on {', '.join(zeros)}")
                )

    path_bullets = one(PATHS, "paths")
    if path_bullets is not None:
        paths = parse_paths(path_bullets)
        if paths is None:
            reasons.append(
                Reason(
                    "paths_malformed",
                    "**Paths** takes one 'Allowed:' and at most one 'Forbidden:' "
                    "bullet, of repo-relative globs (a directory is "
                    "`dir/**`, not `dir/`)",
                )
            )
        elif not paths["allowed"]:
            reasons.append(
                Reason(
                    "paths_missing",
                    "no **Paths** section with a backticked glob under 'Allowed:'",
                )
            )

    stop_rules = one(STOP_RULES, "stop_rules")
    if stop_rules == []:
        reasons.append(
            Reason("stop_rules_missing", "no **Stop rules** section with a bullet")
        )


def check_card(conn: sqlite3.Connection, card_id: int) -> dict:
    """Decide whether card *card_id* may run unattended.

    An epic fails with the ``epic`` reason alone; any other card is checked
    against every rule, and each failing one is reported.

    Args:
        conn: Open board database connection.
        card_id: The card to check.

    Returns:
        ``{"id", "eligible", "reasons"}``, where ``reasons`` is a list of
        ``{"code", "message"}`` dicts, empty when the card is eligible.

    Raises:
        CardNotFound: If no card has that id.
    """
    card = service.get_card(conn, card_id)
    if card is None:
        raise service.CardNotFound(card_id)
    reasons: list[Reason] = []
    if card["kind"] == EPIC:
        reasons.append(Reason("epic", "an epic is never worked directly"))
    else:
        if card["status"] != REFINED:
            reasons.append(
                Reason("not_refined", f"the card is {card['status']}, not refined")
            )
        if not (card["acceptance_criteria"] or "").strip():
            reasons.append(Reason("acceptance_missing", "no acceptance criteria"))
        records = service.get_design_reviews(conn, card_id)
        reviewed = max((r["created_at"] for r in records), default=None)
        _check_review(card, reviewed, reasons)
        _check_approval(card, reviewed, reasons)
        _check_sections(card["description"], reasons)
        if BLOCKED_TAG in card["tags"]:
            reasons.append(Reason("blocked", "the card is tagged blocked"))
        if card["waiting_on"]:
            ids = ", ".join(f"#{i}" for i in card["waiting_on"])
            reasons.append(Reason("waiting", f"waits on unfinished {ids}"))
        if card["archived_blockers"]:
            ids = ", ".join(f"#{i}" for i in card["archived_blockers"])
            reasons.append(
                Reason("archived_blocker", f"blocked by archived {ids}; look again")
            )
    return {
        "id": card_id,
        "eligible": not reasons,
        "reasons": [{"code": r.code, "message": r.message} for r in reasons],
    }
