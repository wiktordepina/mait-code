"""Tests for ``mait-code update``."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from mait_code.cli import app
from mait_code.cli._install import install
from mait_code.cli._record import read_record, write_record
from mait_code.cli._update import update

runner = CliRunner()


class _FakeGit:
    """Stub for update's injected runner + capture.

    Records mutating commands and answers the two read-only git queries
    (`git branch --show-current` and the tag list) from a configured
    state, so tests can simulate "on a branch" vs "detached HEAD at a
    tag" without a real git repo.
    """

    def __init__(
        self,
        *,
        branch: str = "",
        tags: list[str] | None = None,
        heads: list[str] | None = None,
    ) -> None:
        self.branch = branch
        self.tags = tags if tags is not None else []
        # Successive `git rev-parse HEAD` answers: the first is captured
        # before the advance, the second after. Defaulting to two distinct
        # shas means an advance is treated as "moved" -> reinstall, which is
        # what most tests expect. Pass equal values to simulate a no-op.
        self.heads = heads if heads is not None else ["HEAD_BEFORE", "HEAD_AFTER"]
        self._head_idx = 0
        self.run_calls: list[tuple[list[str], Path | None]] = []

    def run(self, cmd: list[str], *, cwd: Path | None = None) -> None:
        self.run_calls.append((cmd, cwd))

    def capture(self, cmd: list[str], *, cwd: Path | None = None) -> str:
        if cmd == ["git", "branch", "--show-current"]:
            return self.branch
        if cmd == ["git", "tag", "--list", "--sort=-v:refname", "v*"]:
            return "\n".join(self.tags)
        if cmd == ["git", "rev-parse", "HEAD"]:
            val = self.heads[min(self._head_idx, len(self.heads) - 1)]
            self._head_idx += 1
            return val
        return ""

    def ran(self, prefix: list[str]) -> bool:
        return any(cmd[: len(prefix)] == prefix for cmd, _ in self.run_calls)


def _install_first(
    fake_source: Path, provider: str = "local", *, installed_sha: str | None = None
) -> None:
    install(source_dir=fake_source, embedding_provider=provider)
    if installed_sha is not None:
        record = read_record()
        record.installed_sha = installed_sha
        write_record(record)


class TestUpdateDetachedHead:
    """Regression tests for the bug where `git pull` ran in detached HEAD."""

    def test_detached_head_checks_out_latest_tag(
        self, fake_home: Path, fake_source: Path
    ) -> None:
        _install_first(fake_source)
        git = _FakeGit(branch="", tags=["v0.15.1", "v0.15.0", "v0.14.1"])

        summary = update(runner=git.run, capture=git.capture)

        # Must NOT run a bare `git pull` (the original bug).
        assert not git.ran(["git", "pull"])
        # Should fetch then force-checkout the latest tag. The checkout is
        # forced because the tool-managed clone's symlinked skills can be
        # edited in place (write-through), dirtying tracked files; a plain
        # checkout would abort with "local changes would be overwritten".
        assert git.ran(["git", "fetch", "origin", "--tags"])
        assert (
            ["git", "checkout", "--force", "--quiet", "v0.15.1"],
            fake_source.resolve(),
        ) in git.run_calls
        assert summary.landed_on == "v0.15.1"

    def test_detached_head_no_tags_raises(
        self, fake_home: Path, fake_source: Path
    ) -> None:
        _install_first(fake_source)
        git = _FakeGit(branch="", tags=[])

        with pytest.raises(ValueError, match="detached HEAD and has no v\\* tags"):
            update(runner=git.run, capture=git.capture)


class TestUpdateOnBranch:
    def test_branch_fast_forwards(self, fake_home: Path, fake_source: Path) -> None:
        _install_first(fake_source)
        git = _FakeGit(branch="main", tags=["v0.15.1"])

        summary = update(runner=git.run, capture=git.capture)

        assert git.ran(["git", "fetch", "origin", "--tags"])
        assert git.ran(["git", "merge", "--ff-only"])
        # No tag checkout when on a branch.
        assert not git.ran(["git", "checkout"])
        assert summary.landed_on == "branch main"

    def test_no_pull_on_branch_skips_fetch_and_merge(
        self, fake_home: Path, fake_source: Path
    ) -> None:
        _install_first(fake_source)
        git = _FakeGit(branch="main", tags=["v0.15.1"])

        summary = update(no_pull=True, runner=git.run, capture=git.capture)

        assert not git.ran(["git", "fetch"])
        assert not git.ran(["git", "merge"])
        assert summary.fetched is False
        assert summary.landed_on == "branch main"


class TestUpdateRef:
    def test_ref_checks_out_after_fetch(
        self, fake_home: Path, fake_source: Path
    ) -> None:
        _install_first(fake_source)
        git = _FakeGit(branch="", tags=["v0.15.1"])

        summary = update(ref="v0.14.1", runner=git.run, capture=git.capture)

        assert git.ran(["git", "fetch", "origin", "--tags"])
        assert (
            ["git", "checkout", "--quiet", "v0.14.1"],
            fake_source.resolve(),
        ) in git.run_calls
        assert summary.landed_on == "v0.14.1"

    def test_ref_with_no_pull_skips_fetch(
        self, fake_home: Path, fake_source: Path
    ) -> None:
        _install_first(fake_source)
        git = _FakeGit(branch="", tags=["v0.15.1"])

        update(ref="v0.14.1", no_pull=True, runner=git.run, capture=git.capture)

        assert not git.ran(["git", "fetch"])
        assert (
            ["git", "checkout", "--quiet", "v0.14.1"],
            fake_source.resolve(),
        ) in git.run_calls


class TestUpdateReinstall:
    def test_uv_tool_install_invoked(self, fake_home: Path, fake_source: Path) -> None:
        _install_first(fake_source)
        git = _FakeGit(branch="main", tags=[])

        update(no_pull=True, runner=git.run, capture=git.capture)

        assert git.ran(["uv", "tool", "install"])

    def test_reinstall_narrowed_to_mait_code(
        self, fake_home: Path, fake_source: Path
    ) -> None:
        # The reinstall must target only the local package so unchanged deps
        # are not needlessly rebuilt - never a blanket `--reinstall`.
        _install_first(fake_source)
        git = _FakeGit(branch="main", tags=[])

        update(no_pull=True, runner=git.run, capture=git.capture)

        uv_call = next(
            cmd for cmd, _ in git.run_calls if cmd[:3] == ["uv", "tool", "install"]
        )
        assert "--reinstall-package" in uv_call
        assert uv_call[uv_call.index("--reinstall-package") + 1] == "mait-code"
        assert "--reinstall" not in uv_call

    def test_bedrock_provider_passes_extra(
        self, fake_home: Path, fake_source: Path
    ) -> None:
        _install_first(fake_source, provider="bedrock")
        git = _FakeGit(branch="main", tags=[])

        update(no_pull=True, runner=git.run, capture=git.capture)

        uv_call = next(
            cmd for cmd, _ in git.run_calls if cmd[:3] == ["uv", "tool", "install"]
        )
        assert uv_call[3].endswith("[bedrock]")

    def test_bumps_record(self, fake_home: Path, fake_source: Path) -> None:
        _install_first(fake_source)
        before = read_record()
        git = _FakeGit(branch="main", tags=[])

        update(no_pull=True, runner=git.run, capture=git.capture)

        after = read_record()
        assert after.updated_at >= before.updated_at
        # The original first-install date must survive the update.
        assert after.first_installed_at == before.first_installed_at

    def test_refreshes_symlinks(self, fake_home: Path, fake_source: Path) -> None:
        _install_first(fake_source)
        new_skill = fake_source / "skills" / "fresh"
        new_skill.mkdir()
        (new_skill / "SKILL.md").write_text("fresh skill\n")

        git = _FakeGit(branch="main", tags=[])
        update(no_pull=True, runner=git.run, capture=git.capture)

        link = fake_home / ".claude" / "skills" / "fresh"
        assert link.is_symlink()

    def test_installed_version_read_from_source_not_process(
        self, fake_home: Path, fake_source: Path
    ) -> None:
        # The summary must report the version of the freshly-checked-out
        # source (0.0.0 in the fixture), not this test process's own
        # mait_code.__version__ - during a real update the running
        # interpreter still holds the pre-update version.
        import mait_code

        _install_first(fake_source)
        git = _FakeGit(branch="main", tags=[])

        summary = update(no_pull=True, runner=git.run, capture=git.capture)

        assert summary.installed_version == "0.0.0"
        assert summary.installed_version != mait_code.__version__

    def test_installed_version_none_when_source_unreadable(
        self, fake_home: Path, fake_source: Path
    ) -> None:
        _install_first(fake_source)
        (fake_source / "src" / "mait_code" / "__init__.py").unlink()
        git = _FakeGit(branch="main", tags=[])

        summary = update(no_pull=True, runner=git.run, capture=git.capture)

        assert summary.installed_version is None


class TestUpdateIdempotency:
    """A repeated update with nothing new upstream must be a cheap no-op:
    no reinstall when HEAD did not move, unless --force is given."""

    def test_unchanged_head_skips_reinstall(
        self, fake_home: Path, fake_source: Path
    ) -> None:
        _install_first(fake_source, installed_sha="same")
        # Same sha before and after the advance -> nothing moved.
        git = _FakeGit(branch="main", tags=[], heads=["same", "same"])

        summary = update(no_pull=True, runner=git.run, capture=git.capture)

        assert not git.ran(["uv", "tool", "install"])
        assert summary.reinstalled is False

    def test_changed_head_reinstalls(self, fake_home: Path, fake_source: Path) -> None:
        _install_first(fake_source)
        git = _FakeGit(branch="main", tags=[], heads=["old", "new"])

        summary = update(no_pull=True, runner=git.run, capture=git.capture)

        assert git.ran(["uv", "tool", "install"])
        assert summary.reinstalled is True

    def test_force_reinstalls_when_unchanged(
        self, fake_home: Path, fake_source: Path
    ) -> None:
        _install_first(fake_source)
        git = _FakeGit(branch="main", tags=[], heads=["same", "same"])

        summary = update(no_pull=True, force=True, runner=git.run, capture=git.capture)

        assert git.ran(["uv", "tool", "install"])
        assert summary.reinstalled is True

    def test_skip_still_refreshes_symlinks_and_settings(
        self, fake_home: Path, fake_source: Path
    ) -> None:
        # Even on a no-op reinstall, the cheap config-refresh steps run so a
        # new skill shipped without a commit bump still gets linked.
        _install_first(fake_source, installed_sha="same")
        new_skill = fake_source / "skills" / "fresh"
        new_skill.mkdir()
        (new_skill / "SKILL.md").write_text("fresh skill\n")
        git = _FakeGit(branch="main", tags=[], heads=["same", "same"])

        summary = update(no_pull=True, runner=git.run, capture=git.capture)

        assert summary.reinstalled is False
        assert (fake_home / ".claude" / "skills" / "fresh").is_symlink()
        assert any(p.name == "fresh" for p in summary.skills.created)

    def test_unknown_installed_sha_reinstalls(
        self, fake_home: Path, fake_source: Path
    ) -> None:
        # A record from before installed_sha existed: reinstall once.
        _install_first(fake_source)
        git = _FakeGit(branch="main", tags=[], heads=["same", "same"])

        summary = update(no_pull=True, runner=git.run, capture=git.capture)

        assert summary.reinstalled is True
        assert read_record().installed_sha == "same"

    def test_uv_runs_from_the_source_dir(
        self, fake_home: Path, fake_source: Path
    ) -> None:
        # uv refuses to start from a deleted cwd, so it must not inherit ours.
        _install_first(fake_source)
        git = _FakeGit(branch="main", tags=[])

        update(no_pull=True, runner=git.run, capture=git.capture)

        uv_cwds = [
            cwd for cmd, cwd in git.run_calls if cmd[:3] == ["uv", "tool", "install"]
        ]
        assert uv_cwds == [Path(read_record().source_dir)]

    def test_failed_install_is_retried_when_head_has_not_moved(
        self, fake_home: Path, fake_source: Path
    ) -> None:
        import subprocess

        _install_first(fake_source, installed_sha="old")
        failing = _FakeGit(branch="main", tags=[], heads=["new"])

        def run(cmd: list[str], *, cwd: Path | None = None) -> None:
            failing.run(cmd, cwd=cwd)
            if cmd[:3] == ["uv", "tool", "install"]:
                raise subprocess.CalledProcessError(1, cmd)

        with pytest.raises(subprocess.CalledProcessError):
            update(no_pull=True, runner=run, capture=failing.capture)
        assert read_record().installed_sha == "old"

        retry = _FakeGit(branch="main", tags=[], heads=["new"])
        summary = update(no_pull=True, runner=retry.run, capture=retry.capture)

        assert retry.ran(["uv", "tool", "install"])
        assert summary.reinstalled is True
        assert read_record().installed_sha == "new"

    def test_no_record_raises(self, fake_home: Path) -> None:
        from mait_code.cli._record import RecordError

        git = _FakeGit()
        with pytest.raises(RecordError, match="No install record"):
            update(no_pull=True, runner=git.run, capture=git.capture)


class TestUpdateReadsProviderFromSettings:
    """The embedding provider comes from the centralised settings file that
    `mait-code install` writes (0.19.0+). Update reads it to pick the
    reinstall extra, and fails clearly when the file is missing rather than
    silently defaulting (which would drop the bedrock extra).
    """

    @staticmethod
    def _settings_toml(fake_home: Path) -> Path:
        return fake_home / ".config" / "mait-code" / "settings.toml"

    @staticmethod
    def _uv_target(git: _FakeGit) -> str:
        cmd = next(c for c, _ in git.run_calls if c[:3] == ["uv", "tool", "install"])
        return cmd[3]

    def test_local_provider_omits_bedrock_extra(
        self, fake_home: Path, fake_source: Path
    ) -> None:
        _install_first(fake_source, provider="local")
        git = _FakeGit(branch="main", tags=[])

        update(no_pull=True, runner=git.run, capture=git.capture)

        assert not self._uv_target(git).endswith("[bedrock]")

    def test_bedrock_provider_keeps_extra_across_update(
        self, fake_home: Path, fake_source: Path
    ) -> None:
        _install_first(fake_source, provider="bedrock")
        git = _FakeGit(branch="main", tags=[])

        update(no_pull=True, runner=git.run, capture=git.capture)

        assert self._uv_target(git).endswith("[bedrock]")

    def test_missing_settings_file_raises(
        self, fake_home: Path, fake_source: Path
    ) -> None:
        _install_first(fake_source, provider="bedrock")
        self._settings_toml(fake_home).unlink()  # simulate a pre-0.19.0 install
        git = _FakeGit(branch="main", tags=[])

        with pytest.raises(ValueError, match="mait-code install"):
            update(no_pull=True, runner=git.run, capture=git.capture)

        # Bailed before reinstalling - no chance to drop the bedrock extra.
        assert not git.ran(["uv", "tool", "install"])

    def test_unknown_provider_value_raises(
        self, fake_home: Path, fake_source: Path
    ) -> None:
        # A settings file present but carrying an unrecognised provider (e.g.
        # hand-edited or from a future build) is rejected before reinstall.
        from mait_code import config

        _install_first(fake_source, provider="local")
        config.write_settings_file(
            {"embedding-provider": "openai"}, path=self._settings_toml(fake_home)
        )
        git = _FakeGit(branch="main", tags=[])

        with pytest.raises(ValueError, match="expected one of"):
            update(no_pull=True, runner=git.run, capture=git.capture)
        assert not git.ran(["uv", "tool", "install"])


class TestUpdateDefaultSubprocessHelpers:
    """The default runner/capture wrap ``subprocess.run``; exercise them
    directly with the subprocess call mocked so the real ``update`` path can
    still inject stubs."""

    def test_default_runner_checks_for_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from mait_code.cli import _update

        calls: list[dict[str, object]] = []

        def fake_run(cmd: list[str], **kwargs: object) -> None:
            calls.append({"cmd": cmd, **kwargs})

        monkeypatch.setattr(_update.subprocess, "run", fake_run)
        _update.default_runner(["git", "status"], cwd=Path("/tmp"))
        assert calls[0]["cmd"] == ["git", "status"]
        assert calls[0]["check"] is True
        assert calls[0]["cwd"] == Path("/tmp")

    def test_default_capture_returns_stripped_stdout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from mait_code.cli import _update

        class _Result:
            stdout = "  main \n"

        monkeypatch.setattr(_update.subprocess, "run", lambda *a, **k: _Result())
        out = _update.default_capture(["git", "branch", "--show-current"])
        assert out == "main"


class TestUpdateCommand:
    def test_cli_invokes_update(
        self, fake_home: Path, fake_source: Path, monkeypatch
    ) -> None:
        _install_first(fake_source)

        git = _FakeGit(branch="main", tags=[])
        monkeypatch.setattr("mait_code.cli._update.default_runner", git.run)
        monkeypatch.setattr("mait_code.cli._update.default_capture", git.capture)

        result = runner.invoke(app, ["update", "--no-pull"])
        assert result.exit_code == 0, result.output
        assert "Updated mait-code" in result.output

    def test_cli_no_record_exits_1(self, fake_home: Path) -> None:
        result = runner.invoke(app, ["update", "--no-pull"])
        assert result.exit_code == 1
        assert "No install record" in result.output

    def test_cli_missing_settings_exits_1(
        self, fake_home: Path, fake_source: Path, monkeypatch
    ) -> None:
        _install_first(fake_source)
        (fake_home / ".config" / "mait-code" / "settings.toml").unlink()
        git = _FakeGit(branch="main", tags=[])
        monkeypatch.setattr("mait_code.cli._update.default_runner", git.run)
        monkeypatch.setattr("mait_code.cli._update.default_capture", git.capture)

        result = runner.invoke(app, ["update", "--no-pull"])
        assert result.exit_code == 1
        assert "mait-code install" in result.output

    def test_cli_subprocess_failure_exits_1_without_traceback(
        self, fake_home: Path, fake_source: Path, monkeypatch
    ) -> None:
        # A failing git/uv subprocess must produce a clean error line and
        # exit 1, not a Python traceback (the symptom of the wedged-update
        # bug, where a forbidden checkout raised CalledProcessError uncaught).
        import subprocess

        _install_first(fake_source)

        def boom(cmd: list[str], *, cwd: Path | None = None) -> None:
            raise subprocess.CalledProcessError(1, cmd)

        git = _FakeGit(branch="main", tags=[])
        monkeypatch.setattr("mait_code.cli._update.default_runner", boom)
        monkeypatch.setattr("mait_code.cli._update.default_capture", git.capture)

        result = runner.invoke(app, ["update", "--no-pull"])
        assert result.exit_code == 1
        # Names the failed command and exit code, not the CalledProcessError
        # list repr, and never a traceback.
        assert "failed (exit 1)" in result.output
        assert "Traceback" not in result.output


class TestUpdateHandOff:
    """After a reinstall, phase 2 runs in the newly installed binary."""

    def _patch(self, monkeypatch, git: _FakeGit, binary: Path | None, rc: int = 0):
        calls: list[list[str]] = []

        class _Done:
            returncode = rc

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return _Done()

        monkeypatch.setattr("mait_code.cli._update.default_runner", git.run)
        monkeypatch.setattr("mait_code.cli._update.default_capture", git.capture)
        monkeypatch.setattr("mait_code.cli._installed_binary", lambda: binary)
        monkeypatch.setattr("mait_code.cli.subprocess.run", fake_run)
        return calls

    def test_reinstall_hands_phase_two_to_the_new_binary(
        self, fake_home: Path, fake_source: Path, monkeypatch, tmp_path: Path
    ) -> None:
        _install_first(fake_source)
        binary = tmp_path / "mait-code"
        calls = self._patch(monkeypatch, _FakeGit(branch="main"), binary, rc=0)

        result = runner.invoke(app, ["update"])

        assert result.exit_code == 0, result.output
        assert calls == [
            [
                str(binary),
                "update",
                "--finish",
                "--landed-on",
                "branch main",
                "--fetched",
                "--reinstalled",
            ]
        ]
        # The child renders the summary, not this process.
        assert "Updated mait-code" not in result.output

    def test_hand_off_exit_code_propagates(
        self, fake_home: Path, fake_source: Path, monkeypatch, tmp_path: Path
    ) -> None:
        _install_first(fake_source)
        self._patch(monkeypatch, _FakeGit(branch="main"), tmp_path / "m", rc=1)

        result = runner.invoke(app, ["update", "--no-pull"])

        assert result.exit_code == 1

    def test_binary_without_finish_falls_back_in_process(
        self, fake_home: Path, fake_source: Path, monkeypatch, tmp_path: Path
    ) -> None:
        # A --ref back to a release that predates --finish: usage error (2).
        _install_first(fake_source)
        self._patch(monkeypatch, _FakeGit(branch="main"), tmp_path / "m", rc=2)

        result = runner.invoke(app, ["update", "--no-pull"])

        assert result.exit_code == 0, result.output
        assert "Updated mait-code" in result.output

    def test_no_reinstall_stays_in_process(
        self, fake_home: Path, fake_source: Path, monkeypatch, tmp_path: Path
    ) -> None:
        _install_first(fake_source, installed_sha="same")
        git = _FakeGit(branch="main", heads=["same"])
        calls = self._patch(monkeypatch, git, tmp_path / "m")

        result = runner.invoke(app, ["update", "--no-pull"])

        assert result.exit_code == 0, result.output
        assert calls == []
        assert "source unchanged since last install" in result.output

    def test_finish_runs_only_phase_two(
        self, fake_home: Path, fake_source: Path, monkeypatch
    ) -> None:
        _install_first(fake_source, installed_sha="abc")
        git = _FakeGit(branch="main")
        monkeypatch.setattr("mait_code.cli._update.default_runner", git.run)
        monkeypatch.setattr("mait_code.cli._update.default_capture", git.capture)

        result = runner.invoke(
            app,
            [
                "update",
                "--finish",
                "--landed-on",
                "v9.9.9",
                "--fetched",
                "--reinstalled",
            ],
        )

        assert result.exit_code == 0, result.output
        assert git.run_calls == []
        assert "now on v9.9.9" in result.output
        assert "reinstalled" in result.output
        assert read_record().installed_sha == "abc"


class TestUpdateIdentityTemplates:
    """`update` creates identity files an older install predates and refreshes
    untouched old copies, but never overwrites one the user has edited."""

    def test_creates_missing_communication_style(
        self, fake_home: Path, fake_source: Path
    ) -> None:
        _install_first(fake_source)
        style = fake_home / ".claude" / "mait-code-data" / "communication_style.md"
        style.unlink()
        git = _FakeGit(branch="main", tags=[])

        summary = update(runner=git.run, capture=git.capture)

        assert (
            style.read_text()
            == (
                fake_source / "templates" / "communication_styles" / "default.md"
            ).read_text()
        )
        assert summary.templates_copied == ["communication_style.md"]
        assert summary.templates_upgraded == []

    def test_upgrades_untouched_old_template(
        self, fake_home: Path, fake_source: Path, monkeypatch
    ) -> None:
        import hashlib

        import mait_code.cli._install as _install

        _install_first(fake_source)
        style = fake_home / ".claude" / "mait-code-data" / "communication_style.md"
        old = b"# the 0.77.0 style\n"
        style.write_bytes(old)
        monkeypatch.setattr(
            _install,
            "_SUPERSEDED_TEMPLATES",
            {"communication_style.md": frozenset({hashlib.sha256(old).hexdigest()})},
        )
        git = _FakeGit(branch="main", tags=[])

        summary = update(runner=git.run, capture=git.capture)

        assert style.read_bytes() != old
        assert summary.templates_upgraded == ["communication_style.md"]
        assert summary.templates_copied == []

    def test_leaves_edited_file_alone(self, fake_home: Path, fake_source: Path) -> None:
        _install_first(fake_source)
        style = fake_home / ".claude" / "mait-code-data" / "communication_style.md"
        style.write_text("# my own style\n")
        git = _FakeGit(branch="main", tags=[])

        summary = update(runner=git.run, capture=git.capture)

        assert style.read_text() == "# my own style\n"
        assert summary.templates_copied == []
        assert summary.templates_upgraded == []

    @pytest.mark.parametrize("name", ["writing_style.md", "testing_strategies.md"])
    def test_leaves_edited_seeded_file_alone(
        self, name: str, fake_home: Path, fake_source: Path
    ) -> None:
        _install_first(fake_source)
        seeded = fake_home / ".claude" / "mait-code-data" / name
        seeded.write_text("# my own rules\n")
        git = _FakeGit(branch="main", tags=[])

        summary = update(runner=git.run, capture=git.capture)

        assert seeded.read_text() == "# my own rules\n"
        assert name not in summary.templates_upgraded

    def test_creates_missing_data_dir(
        self, fake_home: Path, fake_source: Path, tmp_path: Path
    ) -> None:
        _install_first(fake_source)
        moved = tmp_path / "moved-data"
        git = _FakeGit(branch="main", tags=[])

        summary = update(runner=git.run, capture=git.capture, data_dir=moved)

        assert (moved / "communication_style.md").is_file()
        assert "communication_style.md" in summary.templates_copied

    def test_cli_reports_copied_template(
        self, fake_home: Path, fake_source: Path, monkeypatch
    ) -> None:
        _install_first(fake_source)
        (fake_home / ".claude" / "mait-code-data" / "communication_style.md").unlink()
        git = _FakeGit(branch="main", tags=[])
        monkeypatch.setattr("mait_code.cli._update.default_runner", git.run)
        monkeypatch.setattr("mait_code.cli._update.default_capture", git.capture)

        result = runner.invoke(app, ["update", "--no-pull"])

        assert result.exit_code == 0
        assert "Templates copied: communication_style.md" in result.output


def test_superseded_digests_exclude_current_template() -> None:
    """The current template must not be listed as an old version of itself,
    or every update would rewrite the file and report it as updated."""
    import hashlib

    from mait_code.cli._install import (
        _IDENTITY_TEMPLATES,
        _SEEDED_TEMPLATES,
        _SUPERSEDED_TEMPLATES,
    )

    repo = Path(__file__).resolve().parents[2]
    for template, name in (*_IDENTITY_TEMPLATES, *_SEEDED_TEMPLATES):
        current = hashlib.sha256((repo / "templates" / template).read_bytes())
        assert current.hexdigest() not in _SUPERSEDED_TEMPLATES.get(name, frozenset())
