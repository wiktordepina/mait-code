"""``mait-code`` &mdash; the install lifecycle CLI.

The ``mait-code`` binary owns the install lifecycle:

* ``mait-code install`` &mdash; first-time setup (symlinks, settings merge,
  data directories, install record).
* ``mait-code update`` &mdash; pull latest source + reinstall + refresh symlinks.
* ``mait-code uninstall`` &mdash; remove symlinks, strip settings entries,
  optionally purge data.
* ``mait-code status`` &mdash; read-only summary of the current install.
* ``mait-code doctor`` &mdash; diagnose silent breakage; ``--fix`` for safe fixes.
* ``mait-code settings`` &mdash; read-only view of the active configuration.
* ``mait-code version`` &mdash; print the installed version.

The bash shims under ``scripts/`` handle the chicken-and-egg of
installing the CLI itself (``uv tool install``) before delegating
to ``mait-code install``.

The public surface of this package is the helpers used by those
subcommands &mdash; :class:`~mait_code.cli._record.InstallRecord`,
the path helpers, the symlink and settings-merge functions. The
Typer command callables themselves are private (their docs live in
``mait-code <cmd> --help``).
"""

from __future__ import annotations

import importlib.metadata
import os
import subprocess
import sys
from pathlib import Path
from typing import Annotated

import typer

from mait_code.cli._doctor import (
    Check,
    DoctorReport,
    render as _doctor_render,
    render_json as _doctor_render_json,
    run_doctor as _doctor_impl,
)
from mait_code.cli._install import (
    EMBEDDING_PROVIDERS,
    InstallSummary,
    install as _install_impl,
)
from mait_code.cli._status import (
    Status,
    collect_status as _status_impl,
    render as _status_render,
    render_json as _status_render_json,
)
from mait_code.cli._uninstall import (
    UninstallSummary,
    uninstall as _uninstall_impl,
)
from mait_code.cli._update import (
    UpdateSummary,
    advance as _advance_impl,
    installed_binary as _installed_binary,
    refresh as _refresh_impl,
)
from mait_code.cli._paths import (
    claude_dir,
    data_dir,
    install_record_path,
    mait_code_config_dir,
    mait_code_log_dir,
    mait_code_state_dir,
    settings_path,
    xdg_config_home,
    xdg_data_home,
    xdg_state_home,
)
from mait_code.cli._record import (
    SCHEMA_VERSION,
    InstallRecord,
    RecordError,
    read_record,
    write_record,
)
from mait_code.cli._settings import (
    merge_settings,
    read_settings_file,
    unmerge_settings,
    write_settings_file,
)
from mait_code.cli._symlinks import (
    SymlinkResult,
    remove_agent_symlinks,
    remove_claude_md_symlink,
    remove_skill_symlinks,
    symlink_agents,
    symlink_claude_md,
    symlink_skills,
)
from mait_code.cli._settings_edit import (
    ApplyOutcome,
    SettingError as _SettingError,
    apply_setting,
    set_env_var as _set_env_var,
    unset_env_var as _unset_env_var,
)
from mait_code.config import (
    SETTINGS as _SETTINGS,
    apply_env as _apply_env,
    collect_settings as _collect_settings,
    render as _settings_render,
    render_json as _settings_render_json,
    resolve as _resolve_setting,
)
from mait_code.console import (
    console,
    err_console,
    print_error,
    print_success,
    print_warning,
)

__all__ = [
    # State paths
    "claude_dir",
    "data_dir",
    "install_record_path",
    "mait_code_config_dir",
    "mait_code_log_dir",
    "mait_code_state_dir",
    "settings_path",
    "xdg_config_home",
    "xdg_data_home",
    "xdg_state_home",
    # Install record
    "SCHEMA_VERSION",
    "InstallRecord",
    "RecordError",
    "read_record",
    "write_record",
    # Install flow
    "EMBEDDING_PROVIDERS",
    "InstallSummary",
    # Update flow
    "UpdateSummary",
    # Uninstall flow
    "UninstallSummary",
    # Status & doctor
    "Check",
    "DoctorReport",
    "Status",
    # Symlinks
    "SymlinkResult",
    "remove_agent_symlinks",
    "remove_claude_md_symlink",
    "remove_skill_symlinks",
    "symlink_agents",
    "symlink_claude_md",
    "symlink_skills",
    # Settings
    "merge_settings",
    "read_settings_file",
    "unmerge_settings",
    "write_settings_file",
    # Editable settings
    "ApplyOutcome",
    "apply_setting",
    # Entry point
    "app",
    "main",
]


app = typer.Typer(
    name="mait-code",
    help="mait-code install-lifecycle CLI.",
    pretty_exceptions_enable=False,
    add_completion=False,
)


def _tui_available() -> bool:
    """Whether to open a Textual TUI rather than the plain-text fallback.

    True on an interactive terminal, and whenever ``TEXTUAL_DRIVER`` names a
    driver: a host such as textual-serve sets it and talks to the app over
    pipes, so the TTY test alone would print the fallback into a browser that
    is waiting for the app to start.
    """
    if os.environ.get("TEXTUAL_DRIVER"):
        return True
    return sys.stdin.isatty() and sys.stdout.isatty()


# The callback forces Typer into multi-command mode even when only one
# subcommand is registered. Without this, `mait-code version` would be
# parsed as `mait-code` with `version` as an unexpected positional argument.
@app.callback(invoke_without_command=True)
def _root(
    ctx: typer.Context,
    no_color: Annotated[
        bool,
        typer.Option("--no-color", help="Disable coloured output."),
    ] = False,
) -> None:
    """mait-code install-lifecycle CLI."""
    # rich already honours NO_COLOR / non-TTY / TERM=dumb; this is the
    # explicit manual override. Assigning the bool each invocation keeps
    # the process-wide consoles' state predictable - both stdout and the
    # stderr twin, so `--no-color` reaches error/warning output too.
    console.no_color = no_color
    err_console.no_color = no_color
    if ctx.invoked_subcommand is not None:
        return
    # Bare `mait-code` on a terminal opens the companion's home hub - the front
    # door. Piped or redirected it keeps printing help, so scripts and muscle
    # memory like `mait-code | grep` see what they always did.
    if _tui_available():
        _run_home_loop()
    else:
        typer.echo(ctx.get_help())


@app.command()
def version() -> None:
    """Print the installed mait-code version."""
    try:
        typer.echo(importlib.metadata.version("mait-code"))
    except importlib.metadata.PackageNotFoundError:
        # Running from a checkout without `uv tool install`: fall back
        # to the in-tree __version__ if importable.
        try:
            from mait_code import __version__

            typer.echo(__version__)
        except ImportError:
            typer.echo("unknown")
            raise typer.Exit(code=1) from None


@app.command(name="install")
def install_cmd(
    from_: Annotated[
        Path,
        typer.Option(
            "--from",
            help="Absolute path to the cloned mait-code source tree.",
        ),
    ],
    embedding_provider: Annotated[
        str | None,
        typer.Option(
            "--embedding-provider",
            help=(
                "Which embedding backend to configure ('local' or 'bedrock'). "
                "Defaults to the one already configured, else 'local'."
            ),
        ),
    ] = None,
    data_dir_override: Annotated[
        Path | None,
        typer.Option(
            "--data-dir",
            help="Override the mait-code data directory.",
        ),
    ] = None,
    claude_dir_override: Annotated[
        Path | None,
        typer.Option(
            "--claude-dir",
            help="Override the Claude Code config directory.",
        ),
    ] = None,
) -> None:
    """Set up data directories, symlinks, and settings for a mait-code clone."""
    try:
        summary = _install_impl(
            source_dir=from_,
            embedding_provider=embedding_provider,
            data_dir=data_dir_override,
            claude_dir=claude_dir_override,
        )
    except ValueError as exc:
        print_error(str(exc))
        raise typer.Exit(code=1) from None

    _render_install_summary(summary)


def _print_pruned(*results: SymlinkResult) -> None:
    """Name the dangling links an install or update pruned, if any."""
    names = [link.name for result in results for link in result.pruned]
    if names:
        console.print(
            f"  Pruned stale links: {', '.join(names)}",
            markup=False,
            soft_wrap=True,
        )


def _render_install_summary(summary: InstallSummary) -> None:
    """Print a short human-readable summary of an install."""
    import mait_code

    record = summary.record
    print_success(
        f"Installed mait-code {mait_code.__version__} from {record.source_dir}."
    )
    if summary.templates_copied:
        console.print(
            f"  Templates copied: {', '.join(summary.templates_copied)}",
            markup=False,
            soft_wrap=True,
        )
    if summary.templates_upgraded:
        console.print(
            f"  Templates updated: {', '.join(summary.templates_upgraded)}",
            markup=False,
            soft_wrap=True,
        )
    if summary.memory_md_created:
        console.print("  Created MEMORY.md stub")
    if summary.claude_md.backed_up:
        console.print(
            f"  Backed up existing CLAUDE.md to {summary.claude_md.backed_up[0]}",
            markup=False,
            soft_wrap=True,
        )
    console.print(
        f"  Symlinks: {len(summary.skills.created) + len(summary.skills.already_linked)} skills, "
        f"{len(summary.agents.created) + len(summary.agents.already_linked)} agents"
    )
    _print_pruned(summary.skills, summary.agents)
    console.print(
        f"  Settings merged into {summary.settings_path}",
        markup=False,
        soft_wrap=True,
    )
    console.print("")
    console.print(
        "Next: personalise the soul_document and user_context.", style="muted"
    )


@app.command(name="update")
def update_cmd(
    no_pull: Annotated[
        bool,
        typer.Option(
            "--no-pull",
            help="Skip `git pull` (useful if you pull manually).",
        ),
    ] = False,
    ref: Annotated[
        str | None,
        typer.Option(
            "--ref",
            help="Checkout this ref (tag/branch/sha) before reinstalling.",
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Reinstall even when the source is unchanged "
            "(e.g. to rebuild uncommitted dev edits).",
        ),
    ] = False,
    claude_dir_override: Annotated[
        Path | None,
        typer.Option(
            "--claude-dir",
            help="Override the Claude Code config directory.",
        ),
    ] = None,
    # The hand-off from phase 1 to the newly installed binary. An older
    # binary's phase 1 passes exactly these, so they must keep working.
    finish: Annotated[bool, typer.Option("--finish", hidden=True)] = False,
    landed_on: Annotated[str, typer.Option("--landed-on", hidden=True)] = "",
    fetched: Annotated[bool, typer.Option("--fetched", hidden=True)] = False,
    reinstalled: Annotated[bool, typer.Option("--reinstalled", hidden=True)] = False,
) -> None:
    """Pull latest source, reinstall via uv tool, refresh symlinks and settings."""
    try:
        if finish:
            summary = _refresh_impl(
                fetched=fetched,
                landed_on=landed_on,
                reinstalled=reinstalled,
                claude_dir=claude_dir_override,
            )
        else:
            moved = _advance_impl(no_pull=no_pull, ref=ref, force=force)
            if moved.reinstalled:
                _hand_off_refresh(moved, claude_dir_override)
            summary = _refresh_impl(
                fetched=moved.fetched,
                landed_on=moved.landed_on,
                reinstalled=moved.reinstalled,
                claude_dir=claude_dir_override,
            )
    except (RecordError, ValueError) as exc:
        print_error(str(exc))
        raise typer.Exit(code=1) from None
    except subprocess.CalledProcessError as exc:
        # A git/uv subprocess failed (its own stderr has already printed).
        # Name the command and exit code, and point at that output, instead
        # of echoing CalledProcessError's `['git', 'fetch', ...]` list repr.
        cmd = exc.cmd[0] if isinstance(exc.cmd, list) and exc.cmd else "command"
        print_error(f"`{cmd}` failed (exit {exc.returncode}) — see its output above.")
        raise typer.Exit(code=1) from None

    _render_update_summary(summary)


#: Click's exit code for a usage error: the binary has no ``--finish``.
_USAGE_ERROR = 2


def _hand_off_refresh(moved, claude_dir_override: Path | None) -> None:
    """Run phase 2 in the binary phase 1 just installed, and exit with it.

    Returns only when that can't happen - uv can't name the binary, or it
    predates ``--finish`` (a ``--ref`` back to an older release) - so the
    caller falls back to running phase 2 itself.
    """
    binary = _installed_binary()
    if binary is None:
        return
    cmd = [str(binary), "update", "--finish", "--landed-on", moved.landed_on]
    if moved.fetched:
        cmd.append("--fetched")
    if moved.reinstalled:
        cmd.append("--reinstalled")
    if claude_dir_override is not None:
        cmd += ["--claude-dir", str(claude_dir_override)]
    result = subprocess.run(cmd, check=False)
    if result.returncode == _USAGE_ERROR:
        return
    raise typer.Exit(code=result.returncode)


def _render_update_summary(summary: UpdateSummary) -> None:
    import mait_code

    record = summary.record
    # Read the version from the freshly-installed source, not this running
    # process - mid-update the live interpreter still reports the *old*
    # version it imported at startup. Fall back to it only if the source
    # read failed.
    version = summary.installed_version or mait_code.__version__
    pieces = []
    if summary.fetched:
        pieces.append("fetched")
    pieces.append(f"now on {summary.landed_on}")
    if summary.reinstalled:
        pieces.append(f"reinstalled {version}")
    else:
        pieces.append(f"source unchanged since last install ({version})")
    print_success(f"Updated mait-code: {', '.join(pieces)}.")
    console.print(f"  Source: {record.source_dir}", markup=False, soft_wrap=True)
    console.print(
        f"  Symlinks refreshed: {len(summary.skills.created) + len(summary.skills.updated)} new, "
        f"{len(summary.skills.already_linked)} unchanged"
    )
    _print_pruned(summary.skills, summary.agents)
    if summary.templates_copied:
        console.print(
            f"  Templates copied: {', '.join(summary.templates_copied)}",
            markup=False,
            soft_wrap=True,
        )
    if summary.templates_upgraded:
        console.print(
            f"  Templates updated: {', '.join(summary.templates_upgraded)}",
            markup=False,
            soft_wrap=True,
        )
    console.print(f"  Settings: {summary.settings_path}", markup=False, soft_wrap=True)


@app.command(name="uninstall")
def uninstall_cmd(
    purge_data: Annotated[
        bool,
        typer.Option(
            "--purge-data",
            help="Also delete the data directory (memories + personalised files).",
        ),
    ] = False,
    keep_uv_tool: Annotated[
        bool,
        typer.Option(
            "--keep-uv-tool",
            help="Skip `uv tool uninstall mait-code` (useful when downgrading).",
        ),
    ] = False,
    claude_dir_override: Annotated[
        Path | None,
        typer.Option(
            "--claude-dir",
            help="Override the Claude Code config directory.",
        ),
    ] = None,
    data_dir_override: Annotated[
        Path | None,
        typer.Option(
            "--data-dir",
            help="Override the mait-code data directory.",
        ),
    ] = None,
) -> None:
    """Remove symlinks, strip settings entries, optionally purge data."""
    summary = _uninstall_impl(
        purge_data=purge_data,
        keep_uv_tool=keep_uv_tool,
        claude_dir=claude_dir_override,
        data_dir=data_dir_override,
    )
    _render_uninstall_summary(summary)


def _render_uninstall_summary(summary: UninstallSummary) -> None:
    print_success("Uninstalled mait-code.")
    if not summary.had_record:
        console.print("  (No install record was present.)", style="muted")
    if summary.claude_md_removed:
        console.print("  Removed CLAUDE.md symlink (restored backup if any)")
    if summary.skills_removed:
        console.print(f"  Removed {len(summary.skills_removed)} skill symlinks")
    if summary.agents_removed:
        console.print(f"  Removed {len(summary.agents_removed)} agent symlinks")
    if summary.settings_cleaned:
        console.print("  Cleaned mait-code entries from settings.json")
    if summary.uv_tool_uninstalled:
        console.print("  Uninstalled `mait-code` from uv tool", markup=False)
    if summary.data_dir_removed:
        console.print("  Removed data directory")
    elif not summary.warnings:
        console.print("  Data directory preserved (use --purge-data to remove)")
    for warning in summary.warnings:
        print_warning(warning)


def _require_settings_file() -> None:
    """Abort with exit code 1 if the centralised settings file is absent.

    From 0.19.0 ``mait-code install`` always writes ``settings.toml``, so its
    absence means a broken or pre-0.19.0 install. The read-only reporting
    commands refuse to run rather than present defaults as configured values.
    """
    sp = settings_path()
    if not sp.exists():
        sp_display = str(sp).replace(str(Path.home()), "~")
        print_error(
            f"settings file not found at {sp_display} — "
            "run `mait-code install` to create it."
        )
        raise typer.Exit(code=1)


@app.command(name="status")
def status_cmd(
    as_json: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Emit a machine-readable JSON document instead of text.",
        ),
    ] = False,
    claude_dir_override: Annotated[
        Path | None,
        typer.Option(
            "--claude-dir",
            help="Override the Claude Code config directory.",
        ),
    ] = None,
    data_dir_override: Annotated[
        Path | None,
        typer.Option(
            "--data-dir",
            help="Override the mait-code data directory.",
        ),
    ] = None,
) -> None:
    """Print a read-only summary of the current install."""
    _require_settings_file()
    status = _status_impl(
        claude_dir=claude_dir_override,
        data_dir=data_dir_override,
    )
    if as_json:
        typer.echo(_status_render_json(status))
    else:
        _status_render(status)


@app.command(name="doctor")
def doctor_cmd(
    fix: Annotated[
        bool,
        typer.Option("--fix", help="Apply safe fixes for findings that support it."),
    ] = False,
    as_json: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Emit a machine-readable JSON document instead of text.",
        ),
    ] = False,
    claude_dir_override: Annotated[
        Path | None,
        typer.Option(
            "--claude-dir",
            help="Override the Claude Code config directory.",
        ),
    ] = None,
    data_dir_override: Annotated[
        Path | None,
        typer.Option(
            "--data-dir",
            help="Override the mait-code data directory.",
        ),
    ] = None,
    llm: Annotated[
        bool,
        typer.Option(
            "--llm/--no-llm",
            help="Also make one real nested claude call to check observe "
            "and reflect can run (reaches the network; costs a small model "
            "call).",
        ),
    ] = False,
) -> None:
    """Diagnose silent breakage in the install; exits 1 on any failure."""
    report = _doctor_impl(
        fix=fix,
        claude_dir=claude_dir_override,
        data_dir=data_dir_override,
        llm=llm,
    )
    if as_json:
        typer.echo(_doctor_render_json(report))
    else:
        _doctor_render(report)
    if report.has_fail:
        raise typer.Exit(code=1)


def _render_tool_approvals() -> None:
    """Append the tool-approval section to the read-only settings view.

    Kept out of :func:`mait_code.config.render` on purpose: that function is a
    stdlib-light leaf imported by every hook and tool process, and the preset
    machinery lives up here in the CLI layer.
    """
    from mait_code.cli import _permissions

    _permissions.render_presets()


def _settings_render_json_with_approvals(snapshot) -> str:
    """Render the settings snapshot as JSON, with tool approvals folded in.

    The registry half is produced by :func:`mait_code.config.render_json` so
    the two views can't drift; this only grafts the extra key on.
    """
    import json as _json

    from mait_code.cli import _permissions

    document = _json.loads(_settings_render_json(snapshot))
    document["tool_approvals"] = _permissions.presets_json()
    return _json.dumps(document, indent=2)


identity_app = typer.Typer(
    help="Read the identity files in the data directory.",
    no_args_is_help=True,
)
app.add_typer(identity_app, name="identity")


@identity_app.command("show")
def identity_show(
    name: Annotated[
        str,
        typer.Argument(
            help="Which file, without .md: writing_style, soul_document, ..."
        ),
    ],
) -> None:
    """Print one identity file from the configured data directory.

    For skills that read a file at preprocessing time: a command with no
    path in it runs inline, where ``cat ~/.claude/...`` is deferred, and it
    follows a custom ``data-dir``. Only the shipped identity and seeded
    templates can be named, so it never prints an arbitrary path.
    """
    from mait_code.cli._install import _IDENTITY_TEMPLATES, _SEEDED_TEMPLATES
    from mait_code.config import data_dir

    known = sorted(
        file.removesuffix(".md")
        for _, file in (*_IDENTITY_TEMPLATES, *_SEEDED_TEMPLATES)
    )
    if name not in known:
        print_error(f"unknown identity file {name!r}; one of: {', '.join(known)}")
        raise typer.Exit(code=1)
    path = data_dir() / f"{name}.md"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        print_error(f"{path} doesn't exist; run mait-code update to install it")
        raise typer.Exit(code=1) from None
    typer.echo(text, nl=False)


settings_app = typer.Typer(
    help="View and edit mait-code configuration.",
    no_args_is_help=False,
)
app.add_typer(settings_app, name="settings")


@settings_app.callback(invoke_without_command=True)
def settings_root(ctx: typer.Context) -> None:
    """View and edit mait-code configuration.

    On a terminal this opens the interactive editor; when piped or
    redirected it falls back to the read-only configuration view (the same
    output as ``settings list``), so scripts are unaffected.
    """
    if ctx.invoked_subcommand is not None:
        return
    _require_settings_file()
    if _tui_available():
        from mait_code.cli._settings_tui import run_interactive_editor

        run_interactive_editor()
    else:
        _settings_render(_collect_settings())
        _render_tool_approvals()


@settings_app.command("list")
def settings_list(
    as_json: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Emit a machine-readable JSON document instead of text.",
        ),
    ] = False,
) -> None:
    """Show the active mait-code configuration (read-only)."""
    _require_settings_file()
    snapshot = _collect_settings()
    if as_json:
        typer.echo(_settings_render_json_with_approvals(snapshot))
    else:
        _settings_render(snapshot)
        _render_tool_approvals()


@settings_app.command("get")
def settings_get(
    key: str,
    as_json: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Emit the value and source as a JSON document.",
        ),
    ] = False,
    palette: Annotated[
        bool,
        typer.Option(
            "--palette",
            help="theme only: emit the resolved theme's colour roles as JSON.",
        ),
    ] = False,
) -> None:
    """Print one resolved setting value and its source (for scripting)."""
    _require_settings_file()
    if palette:
        _print_palette(key)
        return
    if key.startswith("env."):
        from mait_code import config as _config

        name = key.removeprefix("env.")
        env_table = _config.read_env_table()
        if name not in env_table:
            print_error(f"{key!r} is not in the [env] table")
            raise typer.Exit(code=1)
        value, source = _config._env_effective(name, env_table[name])
    else:
        by_key = {s.key: s for s in _SETTINGS}
        setting = by_key.get(key)
        if setting is None:
            print_error(f"unknown setting {key!r}")
            raise typer.Exit(code=1)
        value, source = _resolve_setting(setting)
    if as_json:
        import json

        typer.echo(json.dumps({"key": key, "value": value, "source": source}))
    else:
        typer.echo(f"{value}\t({source})")


def _print_palette(key: str) -> None:
    """Emit the resolved theme's colours for consumers outside Python."""
    import json

    if key != "theme":
        print_error("--palette only applies to the theme setting")
        raise typer.Exit(code=1)
    from mait_code.config import get as config_get
    from mait_code.tui.theme import theme_palette

    requested = config_get("theme")
    resolved, colours = theme_palette(requested)
    typer.echo(
        json.dumps({"theme": requested, "resolved": resolved, "palette": colours})
    )


@settings_app.command("set")
def settings_set(
    key: str,
    value: str,
    reindex: Annotated[
        bool | None,
        typer.Option(
            "--reindex/--no-reindex",
            help="For a migration key: re-embed memories now, or defer.",
        ),
    ] = None,
    move_data: Annotated[
        bool | None,
        typer.Option(
            "--move-data/--no-move-data",
            help="For data-dir: relocate existing data, or leave it in place.",
        ),
    ] = None,
) -> None:
    """Validate and persist a setting, then run any required follow-up.

    ``env.<NAME>`` keys add or update a custom variable in the settings
    [env] table (injected into the environment at every startup).
    """
    _require_settings_file()
    if key.startswith("env."):
        try:
            env_outcome = _set_env_var(key.removeprefix("env."), value)
        except _SettingError as exc:
            print_error(str(exc))
            raise typer.Exit(code=1) from None
        console.print(
            f"env.{env_outcome.name}: "
            f"{env_outcome.old_value!r} → {env_outcome.new_value!r}",
            markup=False,
            soft_wrap=True,
        )
        for warning in env_outcome.warnings:
            print_warning(warning)
        return
    try:
        outcome = apply_setting(key, value, reindex=reindex, move_data=move_data)
    except _SettingError as exc:
        print_error(str(exc))
        raise typer.Exit(code=1) from None

    console.print(
        f"{outcome.key}: {outcome.old_value!r} → {outcome.new_value!r}",
        markup=False,
        soft_wrap=True,
    )
    for warning in outcome.warnings:
        print_warning(warning)
    if outcome.key == "mods":
        console.print("  applies to new Claude Code sessions.", markup=False)
    if outcome.followup == "reindex":
        console.print(
            "  re-embedded stored memories."
            if outcome.followup_done
            else "  deferred re-embed — run `mc-tool-memory reindex` when ready.",
            markup=False,
        )
    elif outcome.followup == "move-data":
        console.print(
            "  moved existing data to the new location."
            if outcome.followup_done
            else "  left existing data at the old location."
        )


@settings_app.command("unset")
def settings_unset(key: str) -> None:
    """Remove a custom [env] variable from settings.toml.

    Only ``env.<NAME>`` keys can be unset - registry settings always have
    a value (env -> settings file -> built-in default).
    """
    _require_settings_file()
    if not key.startswith("env."):
        print_error(
            f"only env.<NAME> keys can be unset, not {key!r} — "
            "registry settings fall back to their defaults instead"
        )
        raise typer.Exit(code=1)
    try:
        outcome = _unset_env_var(key.removeprefix("env."))
    except _SettingError as exc:
        print_error(str(exc))
        raise typer.Exit(code=1) from None
    console.print(
        f"env.{outcome.name} removed (was {outcome.old_value!r})",
        markup=False,
        soft_wrap=True,
    )


@app.command("board")
def board(
    initiatives: Annotated[
        bool,
        typer.Option(
            "--initiatives", help="Open on the Initiatives view (epics and members)."
        ),
    ] = False,
) -> None:
    """Open the interactive kanban board (read-only render when not on a TTY)."""
    if _tui_available():
        from mait_code.cli._board_tui import INITIATIVES, run_board_tui

        if initiatives:
            run_board_tui(initial_view=INITIATIVES)
        else:
            run_board_tui()
    elif initiatives:
        _initiatives_render()
    else:
        _board_render()


def _initiatives_render() -> None:
    """Print the open epics with their progress (the non-TTY fallback)."""
    from mait_code.tools.board import export, service
    from mait_code.tools.board.columns import label as col_label
    from mait_code.tools.board.db import connection

    with connection() as conn:
        epics = service.list_epics(conn)

    if not epics:
        typer.echo("No initiatives.")
        return
    for epic in epics:
        typer.echo(
            f"[#{epic['id']}] ({epic['priority']}) {epic['title']} — "
            f"{col_label(epic['status'])} — {export.progress_text(epic['progress'])}"
        )


def _board_render() -> None:
    """Print every project's board as grouped text (the non-TTY fallback)."""
    from mait_code.tools.board import service
    from mait_code.tools.board.columns import BOARD_ORDER, label as col_label
    from mait_code.tools.board.db import connection

    with connection() as conn:
        cards = service.list_cards(conn)

    if not cards:
        typer.echo("No cards on the board.")
        return

    by_status: dict[str, list[dict]] = {}
    for card in cards:
        by_status.setdefault(card["status"], []).append(card)

    for status in BOARD_ORDER:
        group = by_status.get(status)
        if not group:
            continue
        typer.echo(f"{col_label(status)} ({len(group)}):")
        for card in group:
            typer.echo(
                f"  [#{card['id']}] ({card['priority']}) {card['title']} "
                f"[{card['project']}]"
            )
        typer.echo("")


@app.command("home")
def home() -> None:
    """Open the companion's home hub (text summary when not on a TTY)."""
    if _tui_available():
        _run_home_loop()
    else:
        _home_render()


def _run_home_loop() -> None:
    """Run the home hub, relaunching it after each sibling TUI it hands off to.

    Home exits with a :class:`~mait_code.cli._home_tui.HomeTarget` when the user
    opens the board, memory browser or settings editor; we launch that app
    (which blocks until it quits) and then re-enter a fresh home - so its tree
    badges reflect anything just changed. ``None`` means the user quit home.

    Each TUI runs in turn in this one process: home exits its event loop before
    the next app starts its own, so the loops never nest.
    """
    from mait_code.cli._home_tui import HomeTarget, run_home_tui

    def launch(target: HomeTarget) -> None:
        # Imported lazily, per target - keep the heavy Textual imports off the
        # path of every other `mait-code` subcommand.
        if target is HomeTarget.BOARD:
            from mait_code.cli._board_tui import run_board_tui

            run_board_tui()
        elif target is HomeTarget.INITIATIVES:
            from mait_code.cli._board_tui import INITIATIVES, run_board_tui

            run_board_tui(initial_view=INITIATIVES)
        elif target is HomeTarget.MEMORY:
            from mait_code.cli._memory_tui import run_memory_tui

            run_memory_tui()
        elif target is HomeTarget.REVIEW:
            from mait_code.cli._review_tui import run_review_tui

            run_review_tui()
        elif target is HomeTarget.OBSERVATIONS:
            from mait_code.cli._observations_tui import run_observations_tui

            run_observations_tui()
        elif target is HomeTarget.GRAPH:
            from mait_code.cli._graph_tui import run_graph_tui

            run_graph_tui()
        elif target is HomeTarget.SETTINGS:
            from mait_code.cli._settings_tui import run_interactive_editor

            run_interactive_editor()
        elif target is HomeTarget.LOGS:
            from mait_code.cli._logs_tui import run_logs_tui

            run_logs_tui()
        elif target is HomeTarget.BRIDGE:
            from mait_code.cli._bridge_tui import run_bridge_editor

            run_bridge_editor()
        elif target is HomeTarget.DASHBOARD:
            from mait_code.cli._dashboard_tui import run_dashboard_setup

            run_dashboard_setup()

    target = run_home_tui()
    while target is not None:
        launch(target)
        target = run_home_tui()


def _home_render() -> None:
    """Print the home summary as compact text (the non-TTY fallback)."""
    from mait_code.tools.board import service as board_service
    from mait_code.tools.board.db import connection as board_connection
    from mait_code.tools.inbox import service as inbox_service
    from mait_code.tools.inbox.db import connection as inbox_connection
    from mait_code.tools.memory.db import connection as memory_connection
    from mait_code.tools.memory.stats import collect_stats
    from mait_code.tools.reminders.db import connection as reminders_connection
    from mait_code.tools.reminders.service import active_reminders

    with board_connection() as conn:
        cards = board_service.list_cards(conn)
    by_project: dict[str, dict[str, int]] = {}
    for card in cards:
        counts = by_project.setdefault(card["project"], {})
        counts[card["status"]] = counts.get(card["status"], 0) + 1
    typer.echo("Board:")
    if not by_project:
        typer.echo("  no cards")
    for project in sorted(by_project):
        counts = by_project[project]
        live = " · ".join(
            f"{n} {status.replace('_', ' ')}"
            for status, n in counts.items()
            if status != "done" and n
        )
        typer.echo(f"  {project}: {live or 'all done'}")

    with reminders_connection() as conn:
        overdue, upcoming = active_reminders(conn)
    typer.echo(f"Reminders: {len(overdue)} overdue · {len(upcoming)} upcoming")

    with inbox_connection() as conn:
        inbox_count = inbox_service.count_items(conn)
    typer.echo(f"Inbox: {inbox_count}")

    with memory_connection() as conn:
        stats = collect_stats(conn)
    typer.echo(
        f"Memory: {stats.total} entries · {stats.unembedded} unembedded · "
        f"{stats.unreflected} unreflected"
    )


@app.command("memory")
def memory() -> None:
    """Browse stored memories read-only (grouped summary when not on a TTY)."""
    if _tui_available():
        from mait_code.cli._memory_tui import run_memory_tui

        run_memory_tui()
    else:
        _memory_render()


def _memory_render() -> None:
    """Print the store as a grouped summary (the non-TTY fallback)."""
    from mait_code.tools.memory.db import connection
    from mait_code.tools.memory.search import list_entries

    with connection() as conn:
        entries = list_entries(conn, limit=100_000)

    if not entries:
        typer.echo("No memories stored yet.")
        return

    by_type: dict[str, list[dict]] = {}
    for entry in entries:
        by_type.setdefault(entry["entry_type"], []).append(entry)

    for entry_type in sorted(by_type, key=lambda t: -len(by_type[t])):
        group = by_type[entry_type]
        typer.echo(f"{entry_type} ({len(group)}):")
        for entry in group[:5]:
            first_line = entry["content"].strip().splitlines()[0]
            typer.echo(f"  [#{entry['id']}] {entry['created_at'][:10]} {first_line}")
        if len(group) > 5:
            typer.echo(f"  … and {len(group) - 5} more")
        typer.echo("")


@app.command("review")
def review() -> None:
    """Work the memory review queue (text list when not on a TTY)."""
    if _tui_available():
        from mait_code.cli._review_tui import run_review_tui

        run_review_tui()
    else:
        _review_render()


def _review_render() -> None:
    """Print the due-for-review queue as text (the non-TTY fallback)."""
    from mait_code.tools.memory.db import connection
    from mait_code.tools.memory.review import due_for_review

    with connection() as conn:
        due = due_for_review(conn)

    if not due:
        typer.echo("Nothing due for review — curated memory is fresh.")
        return

    typer.echo(f"Due for review: {len(due)} (most-decayed first)")
    for entry in due:
        recall_pct = round(entry["recall"] * 100)
        first_line = (
            entry["content"].strip().splitlines()[0] if entry["content"] else ""
        )
        typer.echo(f"  [#{entry['id']}] {recall_pct:>3}%  {first_line}")


@app.command("graph")
def graph() -> None:
    """Explore the entity knowledge graph (text summary when not on a TTY)."""
    if _tui_available():
        from mait_code.cli._graph_tui import run_graph_tui

        run_graph_tui()
    else:
        _graph_render()


def _graph_render() -> None:
    """Print the graph's hubs as a text summary (the non-TTY fallback)."""
    from mait_code.tools.memory.db import connection
    from mait_code.tools.memory.entities import list_graph_entities

    with connection() as conn:
        entities = list_graph_entities(conn, min_mentions=2, require_relationship=True)

    if not entities:
        typer.echo("No connected entities yet — the graph grows as sessions run.")
        return

    typer.echo(f"Knowledge graph: {len(entities)} connected entities")
    for entity in entities[:30]:
        typer.echo(
            f"  {entity['entity_type']:<8} {entity['name']}"
            f" — {entity['mention_count']} mentions"
            f" · {entity['degree']} link{'s' if entity['degree'] != 1 else ''}"
        )
    if len(entities) > 30:
        typer.echo(f"  … and {len(entities) - 30} more")


@app.command("observations")
def observations() -> None:
    """Browse raw observations awaiting reflection (summary when not on a TTY)."""
    if _tui_available():
        from mait_code.cli._observations_tui import run_observations_tui

        run_observations_tui()
    else:
        _observations_render()


def _observations_render() -> None:
    """Print the tier as a day-grouped summary (the non-TTY fallback)."""
    from mait_code.tools.memory.db import connection
    from mait_code.tools.memory.observations import list_observations

    with connection() as conn:
        entries = list_observations(conn)

    if not entries:
        typer.echo("No observations yet.")
        return

    pending = sum(not e["reflected"] for e in entries)
    typer.echo(f"Observations: {pending} pending of {len(entries)}")
    typer.echo("")

    by_day: dict[str, list[dict]] = {}
    for entry in entries:
        by_day.setdefault(str(entry["created_at"])[:10], []).append(entry)

    for day in sorted(by_day, reverse=True):
        group = by_day[day]
        day_pending = sum(not e["reflected"] for e in group)
        typer.echo(f"{day} ({day_pending} pending of {len(group)}):")
        for entry in group[:5]:
            mark = "·" if entry["reflected"] else "●"
            first_line = entry["content"].strip().splitlines()[0]
            typer.echo(f"  {mark} [#{entry['id']}] {entry['entry_type']} {first_line}")
        if len(group) > 5:
            typer.echo(f"  … and {len(group) - 5} more")
        typer.echo("")


@app.command("logs")
def logs() -> None:
    """Explore the structured logs (day-grouped summary when not on a TTY)."""
    if _tui_available():
        from mait_code.cli._logs_tui import run_logs_tui

        run_logs_tui()
    else:
        _logs_render()


def _logs_render() -> None:
    """Print the logs as a day-grouped summary (the non-TTY fallback)."""
    from mait_code.cli._logs import (
        default_log_path,
        group_by_day,
        level_counts,
        log_files,
        read_log_entries,
    )

    entries, _ = read_log_entries(log_files(default_log_path()))
    if not entries:
        typer.echo("No logs yet.")
        return

    def plural(n: int, noun: str) -> str:
        return f"{n} {noun}{'s' if n != 1 else ''}"

    total_errors = level_counts(entries)["error"]
    typer.echo(
        f"Logs: {plural(len(entries), 'line')} · {plural(total_errors, 'error')}"
    )
    typer.echo("")

    for day, group in group_by_day(entries).items():
        counts = level_counts(group)
        typer.echo(
            f"{day}: {plural(len(group), 'line')} · "
            f"{plural(counts['warning'], 'warning')} · "
            f"{plural(counts['error'], 'error')}"
        )
        for entry in [e for e in group if e["level"] == "error"][:5]:
            first_line = entry["msg"].strip().splitlines()[0] if entry["msg"] else ""
            typer.echo(f"  ✗ {entry['tool']} {first_line}")
    typer.echo("")


def main() -> None:
    """Console-script entry point declared in ``pyproject.toml``."""
    # Imported here: mait_code.logging imports mait_code.cli._paths, which
    # loads this package, so a module-level import is circular.
    from mait_code.logging import log_invocation

    # log_invocation's setup_logging() injects the settings [env] table too,
    # but only once the wrapper runs; doing it here as well keeps it explicit
    # that doctor --fix needs e.g. AWS_PROFILE for Bedrock embedding.
    _apply_env()
    log_invocation(name="mait-code")(app)()


if __name__ == "__main__":
    main()
