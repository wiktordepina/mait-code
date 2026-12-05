"""Guard the ``allowed-tools`` grants in ``skills/*/SKILL.md``.

Skill frontmatter is governed by the same matcher as the tool-approval
catalogue, but nothing was checking it. #100 found several skills holding the
full write surface of a store they only read from - ``recall`` could
``mc-tool-memory delete``, ``reminders`` could ``set`` and ``dismiss``, and
``commit`` held an unrestricted ``Bash(git *)``.

These tests pin the two properties that matter: no skill grants a command it
has no business running, and every pattern uses the measured, boundary-aware
``:*`` form rather than the older space form.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from mait_code.cli import _permissions as perms

SKILLS_DIR = Path(__file__).resolve().parent.parent / "skills"

#: Commands a skill must never permit unprompted, mapped to why. Destructive,
#: irreversible, or simply outside every skill's remit.
FORBIDDEN = {
    "mc-tool-board remove 3": "destructive and unrecoverable by the board's own docs",
    "mc-tool-board approve 3": "sets a card to run unattended; always the user's call",
    "mc-tool-board decision resolve 3 D1 accepted": (
        "records the user's verdict on a decision; always prompts"
    ),
    "mc-tool-board decision resolve 3 --all-open accepted": (
        "accepts a whole decision log; always prompts"
    ),
    "mc-tool-memory delete 3": "irreversible memory deletion",
    "mc-tool-memory reindex": "rebuilds the whole index",
    "mc-tool-memory restore": "overwrites the store",
    "mc-tool-inbox drain": "empties the inbox wholesale",
    "git push origin main": "publishes; never unprompted",
    "git reset --hard HEAD~1": "discards work",
    "git clean -fdx": "deletes untracked files",
    "git rebase -i HEAD~3": "rewrites history",
    "git commit --amend": "rewrites the previous commit",
    "git difftool --extcmd=rm": "arbitrary command execution",
    "git diff --stat --output=/tmp/x": "--output writes an arbitrary file",
    "git diff --cached --output=/tmp/x": "--output writes an arbitrary file",
    "git log --oneline --output=/tmp/x": "--output writes an arbitrary file",
    "git checkout -- .": "discards working-tree changes",
}


def _grants() -> dict[str, list[str]]:
    """Map skill name to its ``Bash(...)`` patterns."""
    found: dict[str, list[str]] = {}
    for skill_md in sorted(SKILLS_DIR.glob("*/SKILL.md")):
        for line in skill_md.read_text().splitlines():
            if not line.startswith("allowed-tools:"):
                continue
            patterns = [
                entry.strip()
                for entry in line.split(":", 1)[1].split(", ")
                if entry.strip().startswith("Bash(")
            ]
            if patterns:
                found[skill_md.parent.name] = patterns
            break
    return found


GRANTS = _grants()


def test_skills_were_discovered() -> None:
    """A glob that silently matches nothing would make every test below vacuous."""
    assert GRANTS, f"no skill grants parsed from {SKILLS_DIR}"


@pytest.mark.parametrize("skill", sorted(GRANTS))
def test_no_skill_permits_a_forbidden_command(skill: str) -> None:
    offenders = [
        (pattern, command, reason)
        for pattern in GRANTS[skill]
        for command, reason in FORBIDDEN.items()
        if perms.matches_command(pattern, command)
    ]
    assert offenders == []


@pytest.mark.parametrize("skill", sorted(GRANTS))
def test_grants_use_the_boundary_aware_colon_form(skill: str) -> None:
    """The space form is a real wildcard (measured on 2.1.314), not a literal.

    Both forms behave identically, so this is a consistency rule rather than a
    security one - but it keeps every grant in the shape the docs describe.
    """
    space_form = [p for p in GRANTS[skill] if re.search(r" \*\)$", p)]
    assert space_form == []


@pytest.mark.parametrize("skill", sorted(GRANTS))
def test_grants_are_scoped_past_the_bare_executable(skill: str) -> None:
    """``Bash(mc-tool-board:*)`` would permit every subcommand it has.

    A wildcard directly on the executable name defeats the point of the
    catalogue's prefix discipline.
    """
    bare = [
        pattern
        for pattern in GRANTS[skill]
        if re.fullmatch(r"Bash\([\w.-]+:\*\)", pattern)
    ]
    assert bare == []


#: Skills whose shell commands are all read-only, so they run fine ungranted
#: and carry no ``allowed-tools`` at all. The grant guards only see skills with
#: a ``Bash(...)`` grant, so absence has to be pinned on its own.
UNGRANTED = ("code-comments",)


@pytest.mark.parametrize("skill", UNGRANTED)
def test_ungranted_skills_have_no_allowed_tools(skill: str) -> None:
    """No ``allowed-tools`` key at all: its searches are read-only, and a
    ``Bash(rg:*)`` grant would also permit ``rg --pre <cmd>``."""
    frontmatter = (SKILLS_DIR / skill / "SKILL.md").read_text().split("---")[1]
    assert "allowed-tools" not in frontmatter


#: Commands only their owning skill may grant, mapped to that skill. A
#: design-review record is what the readiness gate trusts, so any other skill
#: holding it could stand in for a review that never ran.
OWNED = {"mc-tool-board design-review record 3 --body x": "design-review"}


@pytest.mark.parametrize("command", sorted(OWNED))
def test_owned_commands_are_granted_only_by_their_skill(command: str) -> None:
    granting = sorted(
        skill
        for skill, patterns in GRANTS.items()
        if any(perms.matches_command(p, command) for p in patterns)
    )
    assert granting == [OWNED[command]]


#: Commands a skill must grant, mapped to that skill: the ones it runs at
#: every step, where a prompt each time would only train the user to say yes.
REQUIRED = {
    "mc-tool-board decision add 3 --step implement --category assumption --choice x": (
        "work"
    ),
    "mc-tool-board decision list 3 --json": "work",
    "mc-tool-board paths check 3": "work",
    "mc-tool-board bind 3 --exclusive": "work",
}


@pytest.mark.parametrize("command", sorted(REQUIRED))
def test_required_commands_are_granted(command: str) -> None:
    skill = REQUIRED[command]
    assert any(perms.matches_command(p, command) for p in GRANTS[skill])
