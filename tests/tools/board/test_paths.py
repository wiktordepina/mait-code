"""Tests for ``paths check``: a branch's changed files against a card's Paths.

Covers glob matching, the file set collected from a real git repository (a
clone of a bare ``origin``, so ``origin/HEAD`` resolves), the errors, and the
CLI's exit codes and JSON.
"""

import json
import subprocess
from pathlib import Path

import pytest

from mait_code.tools.board import paths, service
from mait_code.tools.board.cli import GATE_INELIGIBLE

from tests.tools.board.conftest import TEST_PROJECT

DESCRIPTION = """\
Change the widget.

**Paths**

- Allowed: `src/widget/**`, `tests/**`, `README.md`
- Forbidden: `src/widget/secret.py`

**Testing strategy**

- unit
"""


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A clone whose ``origin/HEAD`` is ``main``, on a topic branch."""
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    _git(seed, "config", "user.email", "t@example.com")
    _git(seed, "config", "user.name", "t")
    for name in ("src/widget/a.py", "src/widget/secret.py", "docs/x.md", "README.md"):
        (seed / name).parent.mkdir(parents=True, exist_ok=True)
        (seed / name).write_text("x\n")
    (seed / ".gitignore").write_text(".venv/\n")
    _git(seed, "add", ".")
    _git(seed, "commit", "-q", "-m", "seed")
    _git(tmp_path, "clone", "-q", "--bare", str(seed), "origin.git")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(tmp_path / "origin.git"), str(clone))
    _git(clone, "config", "user.email", "t@example.com")
    _git(clone, "config", "user.name", "t")
    _git(clone, "switch", "-q", "-c", "feat/x")
    return clone


def _commit(repo: Path, message: str = "change") -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


def _card(conn, description: str = DESCRIPTION) -> int:
    return service.add_card(
        conn, project=TEST_PROJECT, title="t", description=description
    )


# --- Matching ---


@pytest.mark.parametrize(
    ("name", "bucket"),
    [
        ("src/widget/a.py", None),
        ("src/widget/deep/b.py", None),
        ("tests/x/test_y.py", None),
        ("README.md", None),
        ("src/widget/secret.py", "forbidden"),
        ("src/other.py", "outside"),
        ("docs/README.md", "outside"),
    ],
)
def test_match_paths(name, bucket):
    hits = paths.match_paths(
        [name], ["src/widget/**", "tests/**", "README.md"], ["src/widget/secret.py"]
    )
    expected = {"forbidden": [], "outside": []}
    if bucket:
        expected[bucket] = [name]
    assert hits == expected


def test_forbidden_wins_over_allowed():
    hits = paths.match_paths(["src/a.py"], ["src/**"], ["src/a.py"])
    assert hits == {"forbidden": ["src/a.py"], "outside": []}


def test_double_star_matches_top_level_files():
    assert paths.match_paths(["a.py"], ["**/*.py"], []) == {
        "forbidden": [],
        "outside": [],
    }


def test_a_literal_bracket_name_needs_escaping():
    """Globs read ``[1]`` as a character class, so the docs' escape must hold."""
    name = ["x[1].py"]
    assert paths.match_paths(name, ["x[1].py"], [])["outside"] == name
    assert paths.match_paths(name, ["x[[]1[]].py"], [])["outside"] == []


# --- The file set ---


def test_an_untouched_branch_changes_nothing(repo):
    merge_base, files = paths.changed_files(repo)
    assert files == []
    assert merge_base == _git(repo, "rev-parse", "origin/HEAD").strip()


def test_committed_staged_unstaged_and_untracked_all_count(repo):
    (repo / "src/widget/a.py").write_text("committed\n")
    _commit(repo)
    (repo / "README.md").write_text("staged\n")
    _git(repo, "add", "README.md")
    (repo / "docs/x.md").write_text("unstaged\n")
    (repo / "tests").mkdir()
    (repo / "tests/new.py").write_text("untracked\n")
    _, files = paths.changed_files(repo)
    assert files == ["README.md", "docs/x.md", "src/widget/a.py", "tests/new.py"]


def test_ignored_files_never_count(repo):
    (repo / ".venv").mkdir()
    (repo / ".venv/junk").write_text("x\n")
    assert paths.changed_files(repo)[1] == []


def test_a_deletion_counts(repo):
    (repo / "src/widget/secret.py").unlink()
    _commit(repo)
    assert paths.changed_files(repo)[1] == ["src/widget/secret.py"]


def test_a_rename_counts_both_paths(repo):
    _git(repo, "mv", "src/widget/secret.py", "src/widget/public.py")
    _commit(repo)
    assert paths.changed_files(repo)[1] == [
        "src/widget/public.py",
        "src/widget/secret.py",
    ]


def test_changes_on_the_base_after_branching_do_not_count(repo, tmp_path):
    """The merge-base, not the base's tip: upstream work isn't the branch's."""
    upstream = tmp_path / "upstream"
    _git(tmp_path, "clone", "-q", str(tmp_path / "origin.git"), str(upstream))
    _git(upstream, "config", "user.email", "t@example.com")
    _git(upstream, "config", "user.name", "t")
    (upstream / "docs/x.md").write_text("upstream\n")
    _commit(upstream)
    _git(upstream, "push", "-q", "origin", "main")
    _git(repo, "fetch", "-q", "origin")
    (repo / "src/widget/a.py").write_text("mine\n")
    _commit(repo)
    assert paths.changed_files(repo)[1] == ["src/widget/a.py"]


def test_runs_from_a_subdirectory(repo):
    (repo / "README.md").write_text("changed\n")
    assert paths.changed_files(repo / "src")[1] == ["README.md"]


def test_an_unresolvable_base_is_an_error(repo):
    with pytest.raises(paths.PathsError, match="merge-base failed"):
        paths.changed_files(repo, "origin/nope")


def test_outside_a_repository_is_an_error(tmp_path):
    with pytest.raises(paths.PathsError, match="rev-parse failed"):
        paths.changed_files(tmp_path)


# --- check_branch ---


def test_check_branch_in_scope(board_db, repo):
    cid = _card(board_db)
    (repo / "src/widget/a.py").write_text("changed\n")
    result = paths.check_branch(board_db, cid, repo)
    assert result["ok"] is True
    assert result["files"] == ["src/widget/a.py"]
    assert result["base"] == "origin/HEAD"


def test_check_branch_reports_each_offending_file(board_db, repo):
    cid = _card(board_db)
    (repo / "src/widget/secret.py").write_text("changed\n")
    (repo / "docs/x.md").write_text("changed\n")
    result = paths.check_branch(board_db, cid, repo)
    assert result["ok"] is False
    assert result["forbidden"] == ["src/widget/secret.py"]
    assert result["outside"] == ["docs/x.md"]


def test_moving_a_forbidden_file_fails(board_db, repo):
    cid = _card(board_db)
    _git(repo, "mv", "src/widget/secret.py", "src/widget/b.py")
    _commit(repo)
    assert paths.check_branch(board_db, cid, repo)["forbidden"] == [
        "src/widget/secret.py"
    ]


@pytest.mark.parametrize(
    ("description", "message"),
    [
        pytest.param("No sections.", "has no **Paths** section", id="missing"),
        pytest.param(
            "**Paths**\n\n- Allowed: `a/**`\n\n**Paths**\n\n- Allowed: `b/**`",
            "more than one **Paths** section",
            id="duplicate",
        ),
        pytest.param(
            "**Paths**\n\n- Allowed: `src/`", "malformed **Paths**", id="slash"
        ),
        pytest.param(
            "**Paths**\n\n- Forbidden: `src/**`", "malformed **Paths**", id="no-allowed"
        ),
    ],
)
def test_check_branch_needs_a_valid_paths_section(board_db, repo, description, message):
    cid = _card(board_db, description)
    with pytest.raises(paths.PathsError, match=message.replace("*", r"\*")):
        paths.check_branch(board_db, cid, repo)


def test_check_branch_unknown_card(board_db, repo):
    with pytest.raises(service.CardNotFound):
        paths.check_branch(board_db, 999, repo)


# --- CLI ---


def _main(monkeypatch, repo: Path, *argv: str) -> None:
    from mait_code.tools.board.cli import main

    monkeypatch.chdir(repo)
    monkeypatch.setattr("sys.argv", ["mc-tool-board", *argv])
    main()


def _cli_card(description: str = DESCRIPTION) -> int:
    from mait_code.tools.board.db import connection

    with connection() as conn:
        return _card(conn, description)


def test_cli_in_scope_exits_zero(monkeypatch, capsys, repo):
    cid = _cli_card()
    (repo / "src/widget/a.py").write_text("changed\n")
    _main(monkeypatch, repo, "paths", "check", str(cid))
    assert "all 1 changed files are inside its Paths" in capsys.readouterr().out


def test_cli_out_of_scope_exits_three(monkeypatch, capsys, repo):
    cid = _cli_card()
    (repo / "src/widget/secret.py").write_text("changed\n")
    (repo / "docs/x.md").write_text("changed\n")
    with pytest.raises(SystemExit) as exc:
        _main(monkeypatch, repo, "paths", "check", str(cid))
    assert exc.value.code == GATE_INELIGIBLE
    out = capsys.readouterr().out
    assert "src/widget/secret.py (forbidden)" in out
    assert "docs/x.md (not allowed)" in out


def test_cli_json(monkeypatch, capsys, repo):
    cid = _cli_card()
    (repo / "docs/x.md").write_text("changed\n")
    with pytest.raises(SystemExit):
        _main(monkeypatch, repo, "paths", "check", str(cid), "--json")
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is False
    assert result["outside"] == ["docs/x.md"]


def test_cli_takes_no_base(monkeypatch, capsys, repo):
    """A caller can't move the base: an earlier one would hide its own commits."""
    cid = _cli_card()
    with pytest.raises(SystemExit) as exc:
        _main(monkeypatch, repo, "paths", "check", str(cid), "--base", "HEAD")
    assert exc.value.code == 2


def test_cli_unknown_card_exits_one(monkeypatch, capsys, repo):
    with pytest.raises(SystemExit) as exc:
        _main(monkeypatch, repo, "paths", "check", "999")
    assert exc.value.code == 1
    assert "not found" in capsys.readouterr().err


def test_cli_without_origin_head_exits_one(monkeypatch, capsys, repo):
    cid = _cli_card()
    _git(repo, "remote", "set-head", "origin", "--delete")
    with pytest.raises(SystemExit) as exc:
        _main(monkeypatch, repo, "paths", "check", str(cid))
    assert exc.value.code == 1
    assert "merge-base failed" in capsys.readouterr().err
