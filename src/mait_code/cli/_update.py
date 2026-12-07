"""``mait-code update`` &mdash; fetch the latest source and reinstall.

Reads the install record to find the source tree, advances it to the
right ref, and &mdash; **only if the source actually moved** &mdash; runs
``uv tool install`` against the source dir with the configured embedding
extra. It then re-runs the symlink and settings-merge steps in case the
new source ships changes (new skills, updated settings.json) and bumps
the install record's ``updated_at`` (preserving ``first_installed_at``).

How the source is advanced depends on its current state, because a
bootstrap install pins to a release **tag** (detached HEAD) while a
local-clone dev install sits on a **branch**:

* ``--ref <X>`` given &rarr; checkout ``X`` (after a fetch).
* On a branch &rarr; fast-forward it (``git merge --ff-only``).
* Detached HEAD (typical post-bootstrap) &rarr; **force**-checkout the
  latest ``v*`` tag.

The detached-HEAD checkout is forced (``git checkout --force``) because
the bootstrap clone is tool-managed and its skills are symlinked into
``~/.claude`` &mdash; editing a skill in place writes *through* the
symlink into this working tree, leaving tracked files modified. A plain
checkout would then abort with "local changes would be overwritten",
wedging every subsequent update. Those write-through edits are not user
work (the committed release is authoritative), so they are discarded. The
branch (dev) path is *not* forced: local edits there are intentional.

This is the fix for the bug where ``git pull`` was run unconditionally
and failed on a tag-pinned (detached HEAD) install with "You are not
currently on a branch".

Idempotency: the reinstall is the expensive part, so it runs only when
the commit the install record says is installed differs from ``HEAD``. A
repeated ``mait-code update`` with nothing new upstream is therefore a
cheap no-op, while an install that failed after the checkout is retried by
the next update instead of being skipped forever. ``--force`` reinstalls
regardless (e.g. to pick up uncommitted working-tree edits on a dev
checkout). A reinstall uses ``--reinstall-package mait-code`` so only the
local source package is rebuilt; unchanged third-party dependencies stay.

Two phases: :func:`advance` (fetch, checkout, reinstall) runs on the code
that was installed when the command started. :func:`refresh` (links,
settings, templates, record) is everything after; when a reinstall
happened the CLI runs it from the new binary, so an update that changes
those steps takes effect in the same run. A change to :func:`advance`
itself still applies from the following update.

The subprocess calls are kept narrow and explicit so tests can replace
them with stubs without having to patch the heavier orchestrator.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Protocol

from mait_code.cli._install import (
    EMBEDDING_PROVIDERS,
    sync_identity_templates,
    verify_source,
)
from mait_code.cli._paths import claude_dir as default_claude_dir
from mait_code.cli._paths import data_dir as default_data_dir
from mait_code.console import console
from mait_code.cli._record import InstallRecord, read_record, write_record
from mait_code.cli._settings import (
    merge_settings,
    mod_dir,
    mods_enabled,
    sync_mod_dir,
    read_settings_file as read_claude_settings,
    write_settings_file as write_claude_settings,
)
from mait_code.config import read_settings_file as read_mait_settings
from mait_code.cli._symlinks import (
    SymlinkResult,
    symlink_agents,
    symlink_claude_md,
    symlink_skills,
)

__all__ = [
    "Capture",
    "Runner",
    "UpdateSummary",
    "Advance",
    "advance",
    "refresh",
    "installed_binary",
    "default_capture",
    "default_runner",
    "update",
]


class Runner(Protocol):
    """Protocol for a function that runs a mutating subprocess and raises on failure.

    The default implementation calls ``subprocess.run(..., check=True)``;
    tests replace this with a recording stub so they can exercise
    :func:`update` without invoking actual ``git`` or ``uv``.
    """

    def __call__(self, cmd: list[str], *, cwd: Path | None = None) -> None: ...


class Capture(Protocol):
    """Protocol for a function that runs a read-only command and returns stdout.

    Used for the git queries (current branch, latest tag) that
    :func:`update` needs to decide how to advance the source tree.
    Tests replace this with a stub returning canned output.
    """

    def __call__(self, cmd: list[str], *, cwd: Path | None = None) -> str: ...


def default_runner(cmd: list[str], *, cwd: Path | None = None) -> None:
    """Default :class:`Runner` &mdash; ``subprocess.run`` with ``check=True``."""
    subprocess.run(cmd, cwd=cwd, check=True)


def default_capture(cmd: list[str], *, cwd: Path | None = None) -> str:
    """Default :class:`Capture` &mdash; return stripped stdout, raise on failure."""
    result = subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def _current_branch(capture: Capture, source_dir: Path) -> str:
    """Return the current branch name, or ``""`` if in detached HEAD.

    ``git branch --show-current`` prints the branch name on a normal
    checkout and an empty string (exit 0) when HEAD is detached, so it
    doubles as a detached-HEAD probe.
    """
    return capture(["git", "branch", "--show-current"], cwd=source_dir).strip()


def _head(capture: Capture, source_dir: Path) -> str:
    """Return the current ``HEAD`` commit sha, used to detect whether an
    advance actually moved the source tree."""
    return capture(["git", "rev-parse", "HEAD"], cwd=source_dir).strip()


def _source_version(source_dir: Path) -> str | None:
    """Read ``__version__`` from the checked-out source tree.

    Read from disk, *not* the running process's ``mait_code.__version__``:
    during an update the live interpreter still holds the old version it
    imported at startup, so reporting that always names the *pre-update*
    version. The freshly-checked-out source is the authoritative record of
    what was just installed. Returns ``None`` if it can't be read.
    """
    init_py = source_dir / "src" / "mait_code" / "__init__.py"
    try:
        text = init_py.read_text(encoding="utf-8")
    except OSError:
        return None
    match = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
    return match.group(1) if match else None


def _latest_tag(capture: Capture, source_dir: Path) -> str | None:
    """Return the highest ``v*`` tag by version sort, or ``None`` if none exist."""
    out = capture(
        ["git", "tag", "--list", "--sort=-v:refname", "v*"],
        cwd=source_dir,
    )
    tags = [line.strip() for line in out.splitlines() if line.strip()]
    return tags[0] if tags else None


class UpdateSummary:
    """What :func:`update` produces &mdash; used by the CLI for output."""

    def __init__(
        self,
        *,
        record: InstallRecord,
        fetched: bool,
        landed_on: str,
        reinstalled: bool,
        installed_version: str | None,
        claude_md: SymlinkResult,
        skills: SymlinkResult,
        agents: SymlinkResult,
        templates_copied: list[str],
        templates_upgraded: list[str],
        settings_path: Path,
    ) -> None:
        self.record = record
        self.fetched = fetched
        self.landed_on = landed_on
        self.reinstalled = reinstalled
        self.installed_version = installed_version
        self.claude_md = claude_md
        self.skills = skills
        self.agents = agents
        self.templates_copied = templates_copied
        self.templates_upgraded = templates_upgraded
        self.settings_path = settings_path


class Advance:
    """What phase 1 of an update did: the source move and the reinstall."""

    def __init__(
        self,
        *,
        record: InstallRecord,
        fetched: bool,
        landed_on: str,
        reinstalled: bool,
    ) -> None:
        self.record = record
        self.fetched = fetched
        self.landed_on = landed_on
        self.reinstalled = reinstalled


def update(
    *,
    no_pull: bool = False,
    ref: str | None = None,
    force: bool = False,
    claude_dir: Path | None = None,
    data_dir: Path | None = None,
    runner: Runner | None = None,
    capture: Capture | None = None,
) -> UpdateSummary:
    """Run both phases of the update in this process.

    The CLI runs phase 2 from the freshly installed binary instead when
    phase 1 reinstalled (see :func:`advance` and :func:`refresh`); this
    in-process form is what tests and a no-reinstall update use.

    Args:
        no_pull: See :func:`advance`.
        ref: See :func:`advance`.
        force: See :func:`advance`.
        claude_dir: See :func:`refresh`.
        data_dir: See :func:`refresh`.
        runner: Mutating subprocess runner for tests to stub out.
        capture: Read-only command runner for tests to stub out.

    Returns:
        An :class:`UpdateSummary`.

    Raises:
        ValueError: As :func:`advance` and :func:`refresh` raise it.
    """
    moved = advance(
        no_pull=no_pull, ref=ref, force=force, runner=runner, capture=capture
    )
    return refresh(
        fetched=moved.fetched,
        landed_on=moved.landed_on,
        reinstalled=moved.reinstalled,
        claude_dir=claude_dir,
        data_dir=data_dir,
    )


def _embedding_provider(user_settings: dict) -> str:
    # The embedding provider is read from the centralised settings file,
    # which `mait-code install` writes on every install (0.19.0+). A missing
    # provider means the install predates centralised settings - fail with a
    # pointer to `install` rather than silently defaulting, which would drop
    # the bedrock extra from the reinstall.
    embedding_provider = user_settings.get("embedding-provider")
    if embedding_provider is None:
        raise ValueError(
            "no embedding-provider in the mait-code settings file; "
            "run `mait-code install` to create it."
        )
    if embedding_provider not in EMBEDDING_PROVIDERS:
        raise ValueError(
            f"embedding-provider is {embedding_provider!r}; "
            f"expected one of {EMBEDDING_PROVIDERS}"
        )
    return embedding_provider


def advance(
    *,
    no_pull: bool = False,
    ref: str | None = None,
    force: bool = False,
    runner: Runner | None = None,
    capture: Capture | None = None,
) -> Advance:
    """Phase 1: move the source to the right ref and reinstall if needed.

    This phase always runs on the code that was installed when the command
    started, so it is kept to the fetch, the checkout and ``uv tool
    install``. Everything else is :func:`refresh`, which the CLI runs from
    the new binary.

    Args:
        no_pull: Skip the network fetch and any branch fast-forward;
            reinstall from whatever is currently checked out. ``--ref``
            still checks out (a local) ref.
        ref: If set, ``git checkout <ref>`` (after a fetch unless
            ``no_pull``). Pins to a tag/branch/sha.
        force: Reinstall even when the installed commit matches the source
            ``HEAD``. Useful to rebuild from uncommitted working-tree edits
            on a dev checkout, where the commit is unchanged but files differ.
        runner: Mutating subprocess runner for tests to stub out.
        capture: Read-only command runner for tests to stub out.

    Returns:
        An :class:`Advance`.

    Raises:
        ValueError: If the install record's source directory no longer
            exists, doesn't look like a mait-code clone, is in detached
            HEAD with no ``v*`` tag to advance to, or the settings file
            has no ``embedding-provider`` (run ``mait-code install``).
    """
    # Lazy resolution so tests can monkeypatch the module attributes.
    if runner is None:
        runner = default_runner
    if capture is None:
        capture = default_capture

    record = read_record()
    source_dir = Path(record.source_dir)
    verify_source(source_dir)
    embedding_provider = _embedding_provider(read_mait_settings())

    # 1. Advance the source tree to the right ref.
    #
    #    Every git invocation is `--quiet`: the fetch progress, the
    #    "Previous HEAD position was.../HEAD is now at..." checkout chatter and
    #    the fast-forward summary are all noise the user can't act on, and
    #    the `UpdateSummary` reports the meaningful outcome afterwards. A
    #    `console.status` spinner covers the network round-trip so the now-
    #    silent stretch doesn't read as a hang. Errors still reach stderr -
    #    `--quiet` suppresses progress, not failures.
    fetched = False
    with console.status("Fetching latest source…"):
        if not no_pull:
            runner(
                ["git", "fetch", "origin", "--tags", "--prune", "--quiet"],
                cwd=source_dir,
            )
            fetched = True

        if ref is not None:
            runner(["git", "checkout", "--quiet", ref], cwd=source_dir)
            landed_on = ref
        else:
            branch = _current_branch(capture, source_dir)
            if branch:
                if not no_pull:
                    runner(["git", "merge", "--ff-only", "--quiet"], cwd=source_dir)
                landed_on = f"branch {branch}"
            else:
                latest = _latest_tag(capture, source_dir)
                if latest is None:
                    raise ValueError(
                        f"{source_dir} is in detached HEAD and has no v* tags to "
                        f"update to. Check out a branch, or pass --ref."
                    )
                # `--force` so the checkout succeeds even when the working tree
                # has locally-modified tracked files. This is the tool-managed
                # bootstrap clone, and its skills are symlinked into ~/.claude
                # (e.g. ~/.claude/skills/board -> source/skills/board), so editing
                # a skill in place writes *through* the symlink into this working
                # tree. Those write-through edits are not user work - the committed
                # release is authoritative - so discard them rather than letting
                # git abort with "local changes would be overwritten by checkout".
                runner(
                    ["git", "checkout", "--force", "--quiet", latest],
                    cwd=source_dir,
                )
                landed_on = latest

    head = _head(capture, source_dir)

    # 2. uv tool install - whenever the installed commit isn't HEAD (or
    #    --force). Comparing against the recorded install rather than "did
    #    HEAD move this run" is what retries an install that failed after
    #    the checkout. uv keys its build cache on the package version, which
    #    does not bump between commits, so `--reinstall-package mait-code`
    #    forces a rebuild of just the local source; unchanged deps stay put.
    reinstalled = force or record.installed_sha != head
    if reinstalled:
        extra = "[bedrock]" if embedding_provider == "bedrock" else ""
        # `--quiet` drops uv's "Resolved N packages" line and the full
        # `+ package==version` install listing - dozens of lines the user
        # didn't ask for. The spinner stands in for the (often multi-second)
        # rebuild so the wait is legible. `cwd` matters: uv refuses to start
        # when the caller's directory has been deleted.
        with console.status("Reinstalling mait-code…"):
            runner(
                [
                    "uv",
                    "tool",
                    "install",
                    f"{source_dir}{extra}",
                    "--force",
                    "--reinstall-package",
                    "mait-code",
                    "--python",
                    "3.13",
                    "--quiet",
                ],
                cwd=source_dir,
            )
        # Recorded only once uv has succeeded: if it raised, the old sha
        # stays and the next update tries again.
        record = InstallRecord.new(
            source_dir=source_dir,
            first_installed_at=record.first_installed_at,
            installed_sha=head,
        )
        write_record(record)

    return Advance(
        record=record, fetched=fetched, landed_on=landed_on, reinstalled=reinstalled
    )


def refresh(
    *,
    fetched: bool,
    landed_on: str,
    reinstalled: bool,
    claude_dir: Path | None = None,
    data_dir: Path | None = None,
) -> UpdateSummary:
    """Phase 2: refresh links, settings, templates and the install record.

    After a reinstall the CLI runs this from the new binary
    (``mait-code update --finish``), so a change here takes effect in the
    same update that ships it. *fetched*, *landed_on* and *reinstalled* are
    phase 1's results, carried over for the summary.

    Args:
        fetched: Whether phase 1 fetched from the remote.
        landed_on: What phase 1 checked out, for the summary.
        reinstalled: Whether phase 1 reinstalled the package.
        claude_dir: Override the Claude Code config dir (defaults to
            :func:`~mait_code.cli._paths.claude_dir`).
        data_dir: Override the mait-code data dir (defaults to
            :func:`~mait_code.cli._paths.data_dir`).

    Returns:
        An :class:`UpdateSummary`.
    """
    record = read_record()
    source_dir = Path(record.source_dir)
    verify_source(source_dir)
    user_settings = read_mait_settings()

    # 3. Refresh symlinks + settings.
    cdir = (claude_dir if claude_dir is not None else default_claude_dir()).resolve()
    claude_md_result = symlink_claude_md(source_dir, cdir)
    skills_result = symlink_skills(source_dir, cdir)
    agents_result = symlink_agents(source_dir, cdir)

    settings_path = cdir / "settings.json"
    src_settings = read_claude_settings(source_dir / "config" / "settings.json")
    dst_settings = read_claude_settings(settings_path)
    merged = merge_settings(
        src_settings,
        dst_settings,
        user_settings=user_settings,
    )
    merged = sync_mod_dir(merged, mod_dir(source_dir) if mods_enabled() else None)
    write_claude_settings(settings_path, merged)

    # 4. Identity templates: create any the install predates (e.g.
    #    communication_style.md, new in 0.77.0) and refresh untouched old
    #    copies. Edited files are never overwritten.
    ddir = (data_dir if data_dir is not None else default_data_dir()).resolve()
    ddir.mkdir(parents=True, exist_ok=True)
    templates_copied, templates_upgraded = sync_identity_templates(source_dir, ddir)

    # 5. Bump the install record, preserving the original first-install date
    #    and the commit phase 1 recorded as installed.
    refreshed = InstallRecord.new(
        source_dir=source_dir,
        first_installed_at=record.first_installed_at,
        installed_sha=record.installed_sha,
    )
    write_record(refreshed)

    return UpdateSummary(
        record=refreshed,
        fetched=fetched,
        landed_on=landed_on,
        reinstalled=reinstalled,
        installed_version=_source_version(source_dir),
        claude_md=claude_md_result,
        skills=skills_result,
        agents=agents_result,
        templates_copied=templates_copied,
        templates_upgraded=templates_upgraded,
        settings_path=settings_path,
    )


def installed_binary(capture: Capture | None = None) -> Path | None:
    """The ``mait-code`` executable ``uv tool install`` put in place.

    Asked of uv rather than ``PATH``: under ``uv run`` or another venv,
    ``PATH`` finds a different ``mait-code`` than the one just installed.
    Returns ``None`` when uv can't say or the file isn't there.
    """
    if capture is None:
        capture = default_capture
    try:
        bin_dir = capture(["uv", "tool", "dir", "--bin"])
    except (OSError, subprocess.CalledProcessError):
        return None
    binary = Path(bin_dir) / "mait-code"
    return binary if binary.is_file() else None
