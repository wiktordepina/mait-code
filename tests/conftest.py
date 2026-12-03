"""Root test configuration. Fixtures live in tool-specific conftest files."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_mait_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Isolate every test from the developer's real mait-code config, data, and logs.

    First, **every** inherited ``MAIT_CODE_*`` env var is cleared. ``config.resolve``
    checks env before settings file before default, so any knob a developer exports
    in their shell (``MAIT_CODE_THEME``, ``MAIT_CODE_EMBEDDING_PROVIDER``,
    ``MAIT_CODE_LOG_LEVEL``, ...) would otherwise bleed straight into the suite -
    a local "red" that's actually green on a clean CI runner. Clearing them up front
    pins every setting to its default regardless of the dev's shell. Tests that need
    a specific value set it via their own ``monkeypatch``, which runs after this
    autouse setup, so clear-all-first is safe. Claude Code's own session variables
    (``CLAUDE_CODE_SESSION_ID``, ``CLAUDE_PID``) are cleared too, so a suite run
    from inside a session never binds cards to it.

    Three things are then pointed at throwaway dirs under ``tmp_path``:

    * ``XDG_CONFIG_HOME`` - ``config.resolve`` / ``collect_settings`` read
      ``$XDG_CONFIG_HOME/mait-code/settings.toml`` (cached at module level).
      Without isolation a real settings file on the dev's machine bleeds in, so
      "unset -> default" assertions flip to ``source == "settings"``.
    * ``XDG_STATE_HOME`` - where logs land. ``@log_invocation`` calls
      ``setup_logging()``, which adds a ``TimedRotatingFileHandler`` to the
      global ``mait_code`` logger. Without isolation every test that drives a
      decorated ``main()`` writes into the dev's real ``mait-code.log`` (with
      pytest's argv logged as the "command"). ``_setup_done`` is reset and the
      handlers swapped so logging re-initialises against the temp dir per test
      and never leaks a handler pointing at the real log.
    * ``MAIT_CODE_DATA_DIR`` - the data dir (DBs, model cache). Belt-and-braces
      so a test that reaches ``get_data_dir()`` without a tool fixture can't
      touch the real stores. The dev's own ``MAIT_CODE_DATA_DIR`` is otherwise
      inherited by the pytest process.

    Tests that need a real settings file or a specific data dir override these
    afterwards (their ``monkeypatch`` calls run after this autouse setup).
    """
    import mait_code.config as _config
    import mait_code.logging as _logging

    # Snapshot the process environment and restore it wholesale afterwards:
    # the code under test mutates os.environ directly (config.apply_env,
    # set_env_var), which monkeypatch can't see - without this, an injected
    # variable leaks into later tests as a phantom "shell export".
    saved_environ = os.environ.copy()

    for key in list(os.environ):
        if key.startswith("MAIT_CODE_"):
            monkeypatch.delenv(key, raising=False)
    # Running the suite from inside a Claude Code session would otherwise bind
    # every card a CLI test moves into In Progress to that live session.
    for key in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_PID"):
        monkeypatch.delenv(key, raising=False)

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setenv("MAIT_CODE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(_config, "_settings_cache", None)
    monkeypatch.setattr(_config, "_injected_env", set())

    logger = logging.getLogger("mait_code")
    saved_handlers = logger.handlers[:]
    # setup_logging() turns propagation off; restore it so one test's main()
    # can't change what a later test's caplog receives.
    saved_propagate = logger.propagate
    logger.handlers = []
    _logging._setup_done = False
    yield
    for handler in logger.handlers[:]:
        handler.close()
    logger.handlers = saved_handlers
    logger.propagate = saved_propagate
    _logging._setup_done = False
    os.environ.clear()
    os.environ.update(saved_environ)


class _BlockedTextEmbedding:
    """Stands in for fastembed's model, refusing to load it."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        raise RuntimeError("the real embedding model is blocked in tests")


@pytest.fixture(autouse=True)
def _block_real_embedding_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every test off the real fastembed model.

    Loading it means a download from HuggingFace into the test's throwaway
    data dir - on every run, and once per worker under xdist - and the
    provider singleton would then leak real vectors into later tests. With
    the model refused, the provider fails and search degrades to keyword-only,
    which is what tests that don't stub embeddings expect. Tests of the
    provider path patch ``fastembed.TextEmbedding`` themselves, after this.
    """
    import mait_code.tools.memory.embeddings as _embeddings

    monkeypatch.setattr("fastembed.TextEmbedding", _BlockedTextEmbedding)
    monkeypatch.setattr(_embeddings, "_provider", None)
    monkeypatch.setattr(_embeddings, "_provider_failed", False)


@pytest.fixture(autouse=True)
def _block_real_nested_claude(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every test off a real nested ``claude`` call.

    ``mait-code doctor --llm`` probes one, which would cost a model call and
    depend on the developer's login, and reads ``claude --version`` first.
    The stubs report an unknown version and a call that never ran, so a
    doctor run in a test sees a failing ``nested-llm`` check rather than a
    fake pass. Tests of ``probe_claude`` itself import it before this runs
    and patch ``subprocess.run`` instead.
    """
    from mait_code import llm
    from mait_code.cli import _doctor

    monkeypatch.setattr(_doctor, "_claude_version", lambda: None)

    monkeypatch.setattr(
        llm,
        "probe_claude",
        lambda **_kw: llm.ProbeResult(
            None, [], [], "the real nested claude is blocked in tests"
        ),
    )
