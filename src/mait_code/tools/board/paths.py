"""Path scope: are a branch's changes inside its card's ``**Paths**``?

An unattended run may touch only the files its card allows. This module
collects the files a branch changes and matches them against the card's
``Allowed:`` and ``Forbidden:`` globs, so the check is made by code, not by
judgement.

The file set, relative to the repository root:

* every path that differs between the merge-base with the base ref
  (``origin/HEAD`` by default, where a fresh worktree branches from) and the
  working tree: committed, staged and unstaged changes alike. Renames are not
  detected, so a rename counts as its old path (deleted) and its new path
  (added), and a deleted file counts like any other;
* untracked files, as ``git ls-files --others --exclude-standard`` lists
  them, so gitignored files never count.

Matching uses :meth:`pathlib.PurePosixPath.full_match`: ``*`` stays within one
path segment and ``**`` spans any number of them. A file is in scope when it
matches at least one ``Allowed:`` glob and no ``Forbidden:`` glob.
"""

from __future__ import annotations

import subprocess
import sqlite3
from pathlib import Path, PurePosixPath

from mait_code.tools.board import service
from mait_code.tools.board.readiness import PATHS, parse_paths, parse_sections

__all__ = [
    "DEFAULT_BASE",
    "PathsError",
    "changed_files",
    "check_branch",
    "match_paths",
]

#: The ref whose merge-base with ``HEAD`` the changes are measured from.
DEFAULT_BASE = "origin/HEAD"


class PathsError(Exception):
    """The check could not be made: no valid Paths section, or git failed."""


def match_paths(files: list[str], allowed: list[str], forbidden: list[str]) -> dict:
    """Sort *files* against the allowed and forbidden globs.

    Args:
        files: Repo-relative POSIX paths.
        allowed: Globs a file must match at least one of.
        forbidden: Globs a file must match none of; they win over *allowed*.

    Returns:
        ``{"forbidden": [...], "outside": [...]}``: files matching a forbidden
        glob, and the remaining files matching no allowed glob. Both empty
        when every file is in scope.
    """
    hits: dict[str, list[str]] = {"forbidden": [], "outside": []}
    for name in files:
        path = PurePosixPath(name)
        if any(path.full_match(glob) for glob in forbidden):
            hits["forbidden"].append(name)
        elif not any(path.full_match(glob) for glob in allowed):
            hits["outside"].append(name)
    return hits


def _git(cwd: Path, *args: str) -> str:
    """Run git in *cwd* and return its stdout; any failure is a PathsError."""
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise PathsError(f"git {args[0]} failed: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit {result.returncode}"
        raise PathsError(f"git {args[0]} failed: {detail}")
    return result.stdout


def changed_files(cwd: Path, base: str = DEFAULT_BASE) -> tuple[str, list[str]]:
    """List the files the branch checked out at *cwd* changes against *base*.

    Args:
        cwd: Any directory inside the working tree (a worktree included).
        base: The ref to take the merge-base with ``HEAD`` against.

    Returns:
        The merge-base commit, and the sorted, de-duplicated repo-relative
        paths described in the module docstring.

    Raises:
        PathsError: If *base* does not resolve or a git command fails.
    """
    root = Path(_git(cwd, "rev-parse", "--show-toplevel").strip())
    merge_base = _git(root, "merge-base", base, "HEAD").strip()
    tracked = _git(root, "diff", "--name-only", "--no-renames", "-z", merge_base)
    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z")
    names = {n for n in (tracked + untracked).split("\0") if n}
    return merge_base, sorted(names)


def check_branch(
    conn: sqlite3.Connection,
    card_id: int,
    cwd: Path,
    base: str = DEFAULT_BASE,
) -> dict:
    """Check the branch at *cwd* against card *card_id*'s ``**Paths**``.

    Args:
        conn: Open board database connection.
        card_id: The card whose Paths section applies.
        cwd: Any directory inside the branch's working tree.
        base: The ref to take the merge-base with ``HEAD`` against.

    Returns:
        ``{"id", "ok", "base", "merge_base", "files", "forbidden", "outside"}``;
        ``ok`` is true when ``forbidden`` and ``outside`` are both empty.

    Raises:
        CardNotFound: If no card has that id.
        PathsError: If the card has no single, well-formed Paths section with
            an allowed glob, or git fails.
    """
    card = service.get_card(conn, card_id)
    if card is None:
        raise service.CardNotFound(card_id)
    sections = parse_sections(card["description"]).get(PATHS, [])
    if not sections:
        raise PathsError(f"card #{card_id} has no **Paths** section")
    if len(sections) > 1:
        raise PathsError(f"card #{card_id} has more than one **Paths** section")
    paths = parse_paths(sections[0])
    if paths is None or not paths["allowed"]:
        raise PathsError(
            f"card #{card_id} has a malformed **Paths** section; "
            f"run 'mc-tool-board gate {card_id}' for details"
        )
    merge_base, files = changed_files(cwd, base)
    hits = match_paths(files, paths["allowed"], paths["forbidden"])
    return {
        "id": card_id,
        "ok": not (hits["forbidden"] or hits["outside"]),
        "base": base,
        "merge_base": merge_base,
        "files": files,
        **hits,
    }
