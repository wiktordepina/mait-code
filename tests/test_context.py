"""Tests for shared project/branch context detection."""

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

import mait_code.context as context_mod
from mait_code.context import (
    DEFAULT_BRANCHES,
    canonical_project,
    get_branch,
    get_context,
    get_project,
    load_project_aliases,
    munge_path,
    project_for_path,
)


@pytest.fixture(autouse=True)
def _isolate_aliases(tmp_path, monkeypatch):
    """Point the alias map at an empty temp data dir; clear the cache each test."""
    monkeypatch.setenv("MAIT_CODE_DATA_DIR", str(tmp_path))
    context_mod._alias_cache.clear()
    yield
    context_mod._alias_cache.clear()


def _mock_run(returncode=0, stdout="", side_effect=None):
    """Create a mock subprocess.run result or side effect."""
    if side_effect:
        return patch("mait_code.context.subprocess.run", side_effect=side_effect)
    result = subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout)
    return patch("mait_code.context.subprocess.run", return_value=result)


def _git(*args, cwd):
    """Run git in ``cwd`` with a throwaway identity; fail the test on error."""
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path):
    """A real repository named ``main-repo`` with one commit."""
    path = tmp_path / "main-repo"
    path.mkdir()
    _git("init", "-q", cwd=path)
    _git("commit", "-q", "--allow-empty", "-m", "init", cwd=path)
    return path


class TestProjectForPath:
    def test_main_checkout(self, repo):
        assert project_for_path(repo) == "main-repo"

    def test_subdirectory(self, repo):
        sub = repo / "src" / "pkg"
        sub.mkdir(parents=True)
        assert project_for_path(sub) == "main-repo"

    def test_linked_worktree_resolves_to_main_repo(self, repo):
        wt = repo / ".claude" / "worktrees" / "card-493"
        _git("worktree", "add", "-q", str(wt), cwd=repo)
        assert project_for_path(wt) == "main-repo"

    def test_subdirectory_of_linked_worktree(self, repo, tmp_path):
        wt = tmp_path / "elsewhere"
        _git("worktree", "add", "-q", str(wt), cwd=repo)
        sub = wt / "docs"
        sub.mkdir()
        assert project_for_path(sub) == "main-repo"

    def test_worktree_of_bare_repo_drops_git_suffix(self, repo, tmp_path):
        bare = tmp_path / "store.git"
        _git("clone", "-q", "--bare", str(repo), str(bare), cwd=tmp_path)
        wt = tmp_path / "bare-wt"
        _git("worktree", "add", "-q", str(wt), cwd=bare)
        assert project_for_path(wt) == "store"

    def test_bare_clone_layout_resolves_to_the_holding_folder(self, repo, tmp_path):
        # proj/.bare holds the store, proj/.git points at it, worktrees sit
        # beside it; each project keeps its own name
        for name in ("alpha", "beta"):
            proj = tmp_path / name
            proj.mkdir()
            _git("clone", "-q", "--bare", str(repo), str(proj / ".bare"), cwd=tmp_path)
            (proj / ".git").write_text("gitdir: ./.bare\n")
            _git("worktree", "add", "-q", str(proj / "main"), cwd=proj)
            assert project_for_path(proj / "main") == name

    def test_submodule_is_its_own_project(self, repo, tmp_path):
        inner = tmp_path / "inner-repo"
        inner.mkdir()
        _git("init", "-q", cwd=inner)
        _git("commit", "-q", "--allow-empty", "-m", "init", cwd=inner)
        _git(
            "-c", "protocol.file.allow=always",
            "submodule", "add", "-q", str(inner), "vendor/inner",
            cwd=repo,
        )  # fmt: skip
        assert project_for_path(repo / "vendor" / "inner") == "inner"

    def test_outside_a_repository_is_the_folder_name(self, tmp_path):
        plain = tmp_path / "plain-dir"
        plain.mkdir()
        assert project_for_path(plain) == "plain-dir"

    def test_removed_worktree_resolves_through_existing_ancestor(self, repo):
        gone = repo / ".claude" / "worktrees" / "removed"
        assert not gone.exists()
        assert project_for_path(gone) == "main-repo"

    def test_missing_path_outside_a_repository_keeps_its_name(self, tmp_path):
        assert project_for_path(tmp_path / "never" / "my-app") == "my-app"

    def test_aliases_apply(self, repo, tmp_path):
        (tmp_path / "project-aliases.json").write_text('{"main-repo": "canonical"}')
        assert project_for_path(repo) == "canonical"

    def test_retries_plain_toplevel_when_path_format_is_echoed(self, tmp_path):
        # git before 2.31 echoes an unknown option back and still exits 0
        echoed = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="--path-format=absolute\n/home/user/GIT/old-git-repo\n.git\n.git\n",
        )
        plain = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="/home/user/GIT/old-git-repo\n"
        )
        with patch(
            "mait_code.context.subprocess.run", side_effect=[echoed, plain]
        ) as mock_run:
            assert project_for_path(tmp_path) == "old-git-repo"
        assert mock_run.call_args[0][0][-1] == "--show-toplevel"

    def test_outside_a_repository_runs_git_once(self, tmp_path):
        with _mock_run(returncode=128, stdout="") as mock_run:
            assert project_for_path(tmp_path) == tmp_path.name
        mock_run.assert_called_once()

    def test_missing_git_falls_back_to_folder_name(self, tmp_path):
        with _mock_run(side_effect=FileNotFoundError):
            assert project_for_path(tmp_path) == tmp_path.name

    def test_timeout_falls_back_to_folder_name(self, tmp_path):
        timeout = subprocess.TimeoutExpired(cmd="git", timeout=5)
        with _mock_run(side_effect=timeout) as mock_run:
            assert project_for_path(tmp_path) == tmp_path.name
        mock_run.assert_called_once()


class TestGetProject:
    def test_resolves_the_cwd(self, repo, monkeypatch):
        wt = repo / ".claude" / "worktrees" / "w"
        _git("worktree", "add", "-q", str(wt), cwd=repo)
        monkeypatch.chdir(wt)
        assert get_project() == "main-repo"

    def test_falls_back_to_cwd_on_non_git(self):
        with _mock_run(returncode=128, stdout=""):
            assert get_project() == Path.cwd().name


class TestGetBranch:
    def test_returns_feature_branch(self):
        with _mock_run(returncode=0, stdout="feature/scoped-memory\n"):
            assert get_branch() == "feature/scoped-memory"

    def test_returns_none_for_main(self):
        with _mock_run(returncode=0, stdout="main\n"):
            assert get_branch() is None

    def test_returns_none_for_master(self):
        with _mock_run(returncode=0, stdout="master\n"):
            assert get_branch() is None

    def test_returns_none_for_detached_head(self):
        with _mock_run(returncode=0, stdout="HEAD\n"):
            assert get_branch() is None

    def test_returns_none_on_non_git(self):
        with _mock_run(returncode=128, stdout=""):
            assert get_branch() is None

    def test_returns_none_on_timeout(self):
        with _mock_run(side_effect=subprocess.TimeoutExpired(cmd="git", timeout=5)):
            assert get_branch() is None

    def test_returns_none_on_missing_git(self):
        with _mock_run(side_effect=FileNotFoundError):
            assert get_branch() is None


class TestGetContext:
    def test_returns_project_and_branch(self):
        with patch("mait_code.context.get_project", return_value="my-project"):
            with patch("mait_code.context.get_branch", return_value="feature/foo"):
                ctx = get_context()
                assert ctx == {"project": "my-project", "branch": "feature/foo"}

    def test_returns_none_branch_on_main(self):
        with patch("mait_code.context.get_project", return_value="my-project"):
            with patch("mait_code.context.get_branch", return_value=None):
                ctx = get_context()
                assert ctx == {"project": "my-project", "branch": None}


class TestDefaultBranches:
    def test_contains_main_and_master(self):
        assert "main" in DEFAULT_BRANCHES
        assert "master" in DEFAULT_BRANCHES


class TestProjectAliases:
    ALIASES = '{"h-cc-bridge": "hermes-cc-bridge"}'

    def test_no_file_returns_empty(self):
        assert load_project_aliases() == {}

    def test_malformed_file_is_empty(self, tmp_path):
        (tmp_path / "project-aliases.json").write_text("not json{{")
        assert load_project_aliases() == {}

    def test_canonical_resolves_alias(self, tmp_path):
        (tmp_path / "project-aliases.json").write_text(self.ALIASES)
        assert canonical_project("h-cc-bridge") == "hermes-cc-bridge"

    def test_canonical_passes_through_unknown(self, tmp_path):
        (tmp_path / "project-aliases.json").write_text(self.ALIASES)
        assert canonical_project("cairn") == "cairn"

    def test_canonical_none_passes_through(self):
        assert canonical_project(None) is None

    def test_get_project_canonicalises(self, tmp_path):
        (tmp_path / "project-aliases.json").write_text(self.ALIASES)
        with _mock_run(returncode=128, stdout=""):
            with patch(
                "mait_code.context.Path.cwd", return_value=Path("/x/h-cc-bridge")
            ):
                assert get_project() == "hermes-cc-bridge"


class TestMungePath:
    def test_replaces_every_non_alphanumeric(self):
        # Slash, dot, underscore and space all collapse to the same dash.
        assert munge_path("/home/w/my.app_v2 final") == "-home-w-my-app-v2-final"

    def test_preserves_literal_dash(self):
        assert munge_path("/home/w/mait-code") == "-home-w-mait-code"


class TestGitTimeoutSetting:
    def test_git_timeout_is_read_from_setting(self, monkeypatch):
        from mait_code import config

        monkeypatch.setattr(config, "_settings_cache", {})
        monkeypatch.setenv("MAIT_CODE_GIT_TIMEOUT", "7")
        with patch("mait_code.context.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout="/x/proj\n"
            )
            project_for_path("/x")
            assert mock_run.call_args[1]["timeout"] == 7
