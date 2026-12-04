"""Schema migration for the board database.

Forward-only, idempotent migrations for ``board.db``. Call
``ensure_schema(conn)`` after opening any connection to guarantee the schema is
current.
"""

import logging
import sqlite3
from collections.abc import Callable

logger = logging.getLogger(__name__)

type MigrationBody = list[str] | Callable[[sqlite3.Connection], None]

MIGRATIONS: list[tuple[int, str, MigrationBody]] = [
    (
        1,
        "Create cards and card_comments tables with indexes",
        [
            """CREATE TABLE IF NOT EXISTS cards (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT,
                acceptance_criteria TEXT,
                status TEXT NOT NULL DEFAULT 'backlog',
                priority TEXT NOT NULL DEFAULT 'medium',
                completion_summary TEXT,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                completed_at TEXT
            )""",
            "CREATE INDEX IF NOT EXISTS idx_cards_project_status ON cards(project, status)",
            """CREATE TABLE IF NOT EXISTS card_comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                card_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
                author TEXT NOT NULL DEFAULT 'me',
                body TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
            )""",
            "CREATE INDEX IF NOT EXISTS idx_card_comments_card ON card_comments(card_id)",
        ],
    ),
    (
        2,
        "Add card_tags; migrate blocked cards to refined + a 'blocked' tag",
        [
            """CREATE TABLE IF NOT EXISTS card_tags (
                card_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
                tag TEXT NOT NULL,
                UNIQUE(card_id, tag)
            )""",
            "CREATE INDEX IF NOT EXISTS idx_card_tags_tag ON card_tags(tag)",
            # Data migration: 'blocked' is no longer a valid status. Tag each
            # blocked card, then move it to refined (its pre-block column was
            # never stored, so refined matches the old unblock behaviour). The
            # 'blocked' literal is hardcoded, not imported from columns - a
            # migration is a frozen snapshot and must not drift when the
            # constants later change.
            "INSERT OR IGNORE INTO card_tags (card_id, tag) "
            "SELECT id, 'blocked' FROM cards WHERE status = 'blocked'",
            "UPDATE cards SET status = 'refined' WHERE status = 'blocked'",
        ],
    ),
    (
        3,
        "Add card_references for ordered label→value links on cards",
        [
            """CREATE TABLE IF NOT EXISTS card_references (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                card_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
                position INTEGER NOT NULL,
                label TEXT NOT NULL,
                value TEXT NOT NULL
            )""",
            "CREATE INDEX IF NOT EXISTS idx_card_references_card "
            "ON card_references(card_id)",
        ],
    ),
    (
        4,
        "Add cards.created_by for card provenance (NULL = created locally)",
        ["ALTER TABLE cards ADD COLUMN created_by TEXT"],
    ),
    (
        5,
        "Add card_sessions binding In Progress cards to Claude Code sessions",
        [
            """CREATE TABLE IF NOT EXISTS card_sessions (
                card_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
                session_id TEXT NOT NULL,
                pid INTEGER NOT NULL,
                bound_at TEXT NOT NULL,
                UNIQUE(card_id, session_id)
            )""",
            "CREATE INDEX IF NOT EXISTS idx_card_sessions_session "
            "ON card_sessions(session_id)",
            "CREATE INDEX IF NOT EXISTS idx_card_sessions_pid ON card_sessions(pid)",
        ],
    ),
    (
        6,
        "Add cards.kind and cards.parent_id (epics) and card_links (blocks)",
        [
            # Literals, not columns constants - a migration is a frozen snapshot.
            "ALTER TABLE cards ADD COLUMN kind TEXT NOT NULL DEFAULT 'card' "
            "CHECK (kind IN ('card', 'epic'))",
            # With foreign keys on, an added REFERENCES column must default to
            # NULL - which is what an unparented card is.
            "ALTER TABLE cards ADD COLUMN parent_id INTEGER "
            "REFERENCES cards(id) ON DELETE SET NULL",
            "CREATE INDEX IF NOT EXISTS idx_cards_parent ON cards(parent_id)",
            """CREATE TABLE IF NOT EXISTS card_links (
                from_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
                type TEXT NOT NULL CHECK (type IN ('blocks')),
                to_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL
                    DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                PRIMARY KEY (from_id, type, to_id),
                CHECK (from_id != to_id)
            )""",
            "CREATE INDEX IF NOT EXISTS idx_card_links_to ON card_links(to_id, type)",
        ],
    ),
    (
        7,
        "Add card_runs and card_run_steps (a playbook run's per-step log)",
        [
            # Literals, not columns constants - a migration is a frozen snapshot.
            """CREATE TABLE IF NOT EXISTS card_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                card_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
                playbook TEXT NOT NULL,
                started_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                ended_at TEXT
            )""",
            "CREATE INDEX IF NOT EXISTS idx_card_runs_card ON card_runs(card_id)",
            # At most one open run per card; ended runs are kept as history.
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_card_runs_open "
            "ON card_runs(card_id) WHERE ended_at IS NULL",
            """CREATE TABLE IF NOT EXISTS card_run_steps (
                run_id INTEGER NOT NULL REFERENCES card_runs(id) ON DELETE CASCADE,
                position INTEGER NOT NULL,
                name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN (
                    'pending', 'in_progress', 'done', 'skipped', 'paused'
                )),
                reason TEXT,
                started_at TEXT,
                finished_at TEXT,
                PRIMARY KEY (run_id, position)
            )""",
            # At most one step in progress per run.
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_card_run_steps_active "
            "ON card_run_steps(run_id) WHERE status = 'in_progress'",
        ],
    ),
    (
        8,
        "Add cards.autonomy and cards.content_updated_at (the readiness gate)",
        [
            "ALTER TABLE cards ADD COLUMN autonomy TEXT "
            "CHECK (autonomy IN ('auto', 'assisted', 'manual'))",
            "ALTER TABLE cards ADD COLUMN content_updated_at TEXT",
        ],
    ),
    (
        9,
        "Add the auto approval stamp and card_design_reviews (gate provenance)",
        [
            "ALTER TABLE cards ADD COLUMN autonomy_approved_at TEXT",
            "ALTER TABLE cards ADD COLUMN autonomy_approved_via TEXT "
            "CHECK (autonomy_approved_via IN ('cli', 'tui'))",
            """CREATE TABLE IF NOT EXISTS card_design_reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                card_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
                author TEXT NOT NULL,
                body TEXT NOT NULL CHECK (length(trim(body)) > 0),
                created_at TEXT NOT NULL
            )""",
            "CREATE INDEX IF NOT EXISTS idx_card_design_reviews_card "
            "ON card_design_reviews(card_id)",
        ],
    ),
    (
        10,
        "Add card_decisions (a playbook run's decision log)",
        [
            """CREATE TABLE IF NOT EXISTS card_decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                card_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
                run_id INTEGER NOT NULL REFERENCES card_runs(id) ON DELETE CASCADE,
                seq INTEGER NOT NULL,
                step TEXT NOT NULL,
                category TEXT NOT NULL CHECK (category IN (
                    'assumption', 'finding-fixed', 'finding-rejected',
                    'scope', 'naming', 'proposed-card'
                )),
                choice TEXT NOT NULL CHECK (length(trim(choice)) > 0),
                context TEXT,
                alternatives TEXT,
                reasoning TEXT,
                depends_on TEXT,
                decided_by TEXT NOT NULL CHECK (decided_by IN ('claude', 'user')),
                status TEXT NOT NULL DEFAULT 'open' CHECK (status IN (
                    'open', 'accepted', 'overridden', 'amended'
                )),
                resolution TEXT,
                created_at TEXT NOT NULL,
                resolved_at TEXT,
                UNIQUE (run_id, seq)
            )""",
            "CREATE INDEX IF NOT EXISTS idx_card_decisions_card "
            "ON card_decisions(card_id)",
        ],
    ),
]


def _current_version(conn: sqlite3.Connection) -> int:
    return conn.execute(
        "SELECT COALESCE(MAX(version), 0) FROM schema_version"
    ).fetchone()[0]


def _is_applied(conn: sqlite3.Connection, version: int) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM schema_version WHERE version = ?", (version,)
        ).fetchone()
        is not None
    )


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Apply any pending migrations to the database.

    Safe to call on every connection open - checks a single integer and returns
    immediately if the schema is current.

    Safe to call from several processes at once, too: right after an upgrade the
    session-start hook, the CLI and the TUI can all open the board together. The
    unlocked version read only decides whether to look further; each pending
    migration then takes the write lock (``BEGIN IMMEDIATE``), re-checks that
    no other process applied it meanwhile, and applies it with its version row
    in one transaction. Without the re-check a non-idempotent body such as
    ``ADD COLUMN`` would run twice and fail with ``duplicate column``.

    Args:
        conn: Open board database connection.
    """
    conn.execute(
        """CREATE TABLE IF NOT EXISTS schema_version (
            version INTEGER PRIMARY KEY,
            applied_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            description TEXT
        )"""
    )
    conn.commit()

    current_version = _current_version(conn)

    for version, description, body in MIGRATIONS:
        if version <= current_version:
            continue

        conn.execute("BEGIN IMMEDIATE")
        try:
            if _is_applied(conn, version):
                conn.commit()
                continue
            if callable(body):
                body(conn)
            else:
                for sql in body:
                    conn.execute(sql)
            conn.execute(
                "INSERT INTO schema_version (version, description) VALUES (?, ?)",
                (version, description),
            )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        logger.info("Migration %d: %s", version, description)
