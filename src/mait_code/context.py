"""Shared project/branch context detection.

Provides functions that detect the current git project and branch, used by
memory, tasks, and hooks for scope-aware operations.
"""

import json
import re
import subprocess
from pathlib import Path

from mait_code.config import data_dir, get_int

__all__ = [
    "DEFAULT_BRANCHES",
    "canonical_project",
    "get_branch",
    "get_context",
    "get_project",
    "load_project_aliases",
    "munge_path",
    "project_for_path",
]

# Branches that are considered "default" - work on these is project-scoped, not branch-scoped.
DEFAULT_BRANCHES = {"main", "master"}

#: Claude Code munges a path into a project-dir name by replacing every
#: character that is not an ASCII letter or digit with ``-``. A path separator,
#: a dot, an underscore and a space all collapse to the same ``-``.
_NON_ALNUM = re.compile(r"[^a-zA-Z0-9]")


def munge_path(path: str) -> str:
    """Apply Claude Code's path-to-slug sanitiser: every non-alphanumeric -> ``-``.

    Mirrors Claude Code's own ``cwd.replace(/[^a-zA-Z0-9]/g, "-")``. An absolute
    path's leading ``/`` therefore becomes the leading ``-`` of the slug. Used
    both to find a project's native-memory dir (forward) and to reverse a slug
    back to a path (see :func:`mait_code.tools.memory.native.resolve_slug`).

    The 200-char truncation-plus-hash that Claude Code applies to very long
    paths is **not** reproduced here - such projects are unresolvable and fall
    back to their raw slug.

    Args:
        path: An absolute filesystem path (or a single path component).

    Returns:
        The munged slug.
    """
    return _NON_ALNUM.sub("-", path)


def get_project() -> str:
    """Return the current project identifier, resolved from the cwd.

    See :func:`project_for_path` for how a directory maps to a project.

    Returns:
        The canonical project identifier.
    """
    return project_for_path(Path.cwd())


def project_for_path(path: str | Path) -> str:
    """Return the project a directory belongs to.

    The project is the name of the repository the directory sits in, so a
    subdirectory and every linked worktree of a repository share one
    project. A worktree resolves to its main repository: the folder holding
    a hidden common dir (``.git``, or ``.bare`` in a bare-clone layout), or
    else a bare repository's name without its ``.git`` suffix. A submodule
    is its own project. A directory outside any
    repository is its own folder name.

    A path that no longer exists (a removed worktree, say) is resolved
    through its nearest existing ancestor, but only when that ancestor lies
    inside a repository; otherwise the path's own folder name is used.

    The result passes through the project-alias map (see
    :func:`canonical_project`), so a renamed working directory maps back to
    its canonical project.

    Known limits: a worktree of a ``--separate-git-dir`` repository resolves
    to the name of the git store's directory; a directory inside ``.git/``
    resolves to its own folder name; and a removed repository nested in
    another (or in a home directory kept under git) resolves to the
    enclosing one.

    Args:
        path: The directory to resolve; need not exist.

    Returns:
        The canonical project identifier.
    """
    path = Path(path)
    probe = path
    while not probe.is_dir() and probe.parent != probe:
        probe = probe.parent
    raw = _repository_name(probe) or path.name
    return load_project_aliases().get(raw, raw)


def _repository_name(directory: Path) -> str | None:
    """Name of the repository ``directory`` sits in, or ``None`` outside one."""
    try:
        result = _rev_parse(
            directory,
            "--path-format=absolute",
            "--show-toplevel",
            "--git-dir",
            "--git-common-dir",
        )
        if result.returncode != 0:
            return None
        lines = result.stdout.splitlines()
        if len(lines) == 3:
            toplevel, git_dir, common_dir = (Path(line) for line in lines)
            if git_dir == common_dir:
                return toplevel.name
            # a hidden store (.git, or the .bare of a bare-clone layout) is
            # named after the folder that holds it
            if common_dir.name.startswith("."):
                return common_dir.parent.name
            return common_dir.name.removesuffix(".git")
        # git before 2.31 does not know --path-format and echoes it back as an
        # extra line; the plain toplevel still names every repository but a
        # linked worktree correctly
        result = _rev_parse(directory, "--show-toplevel")
        if result.returncode == 0 and result.stdout.strip():
            return Path(result.stdout.splitlines()[0]).name
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    return None


def _rev_parse(directory: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run ``git rev-parse`` in ``directory``."""
    return subprocess.run(
        ["git", "-C", str(directory), "rev-parse", *args],
        capture_output=True,
        text=True,
        timeout=get_int("git-timeout"),
    )


def get_branch() -> str | None:
    """Return the current git branch name, or ``None``.

    Returns:
        The branch name, or ``None`` when not in a git repo, on a detached
        HEAD, or on a default branch (``main``/``master``) - work on default
        branches is treated as project-scoped rather than branch-scoped.
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=get_int("git-timeout"),
        )
        if result.returncode == 0:
            branch = result.stdout.strip()
            if branch == "HEAD":
                return None  # Detached HEAD
            if branch in DEFAULT_BRANCHES:
                return None  # Default branch - project-scoped
            return branch
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    return None


def get_context() -> dict:
    """Return the current project and branch context.

    Returns:
        A dict with keys ``"project"`` and ``"branch"``, each mapping to a
        string or ``None``.
    """
    return {"project": get_project(), "branch": get_branch()}


_PROJECT_ALIASES_FILENAME = "project-aliases.json"
_alias_cache: dict[str, dict[str, str]] = {}


def load_project_aliases() -> dict[str, str]:
    """Load the project-alias map from the mait-code data directory.

    The map lives at ``project-aliases.json`` in the data directory and maps an
    old or alternate project slug to its canonical form, e.g.
    ``{"h-cc-bridge": "hermes-cc-bridge"}``. A missing or malformed file yields
    an empty map. The result is cached per data directory for the process
    lifetime.

    Returns:
        A mapping of alias slug to canonical slug (possibly empty).
    """
    data_path = data_dir()
    key = str(data_path)
    cached = _alias_cache.get(key)
    if cached is None:
        try:
            data = json.loads((data_path / _PROJECT_ALIASES_FILENAME).read_text())
            cached = (
                {str(k): str(v) for k, v in data.items()}
                if isinstance(data, dict)
                else {}
            )
        except (OSError, json.JSONDecodeError):
            cached = {}
        _alias_cache[key] = cached
    return cached


def canonical_project(project: str | None) -> str | None:
    """Resolve a project slug to its canonical form via the alias map.

    Args:
        project: A project slug, or ``None``.

    Returns:
        The canonical slug when ``project`` is a known alias, otherwise
        ``project`` unchanged. ``None`` passes through.
    """
    if project is None:
        return None
    return load_project_aliases().get(project, project)
