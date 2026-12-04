"""Fixed kanban column definitions for the board tool.

The board's columns are hardcoded (not user-configurable): a single, fixed
workflow shared by every project. The constants here are the single source of
truth for status validation, board ordering, and display labels.
"""

BACKLOG = "backlog"
REFINED = "refined"
IN_PROGRESS = "in_progress"
IN_REVIEW = "in_review"
DONE = "done"
ARCHIVED = "archived"

#: The tag value that marks a card blocked. ``blocked`` is no longer a status -
#: it is carried as a tag alongside a card's real flow position, so a blocked
#: card keeps its column. The ``block``/``unblock`` verbs are thin aliases over
#: this tag.
BLOCKED_TAG = "blocked"

#: ``cards.kind`` values. A card is a unit of work on the kanban; an epic is an
#: umbrella over member cards (via ``cards.parent_id``) that lives off the
#: kanban, in the initiatives view.
CARD = "card"
EPIC = "epic"
KINDS: tuple[str, ...] = (CARD, EPIC)

#: The reserved project every epic carries - an initiative can span several
#: repos, so it belongs to none of them. Never a real project: the service
#: refuses it for a card, and ``list_projects`` leaves it out. No leading dash,
#: so ``--project @epic`` isn't mistaken for a flag.
EPIC_PROJECT = "@epic"

#: ``card_links.type`` values. ``blocks`` (``from`` must be done before ``to``
#: can start) is the only one, and the only one that affects ordering.
BLOCKS = "blocks"
LINK_TYPES: tuple[str, ...] = (BLOCKS,)

#: Reference label recording the card a new one was split from or raised as a
#: follow-up of (``add --from N``), valued ``#N``. A reference, not a link: it
#: carries provenance and never affects ordering.
ORIGIN_LABEL = "from"

#: ``cards.autonomy`` values: how far a card may run without the user. NULL
#: means undecided. Only ``auto`` passes the readiness gate.
AUTONOMY_AUTO = "auto"
AUTONOMY_ASSISTED = "assisted"
AUTONOMY_MANUAL = "manual"
AUTONOMY_LEVELS: tuple[str, ...] = (AUTONOMY_AUTO, AUTONOMY_ASSISTED, AUTONOMY_MANUAL)

#: ``cards.autonomy_approved_via`` values: the surface through which the user
#: approved ``auto``.
APPROVAL_CLI = "cli"
APPROVAL_TUI = "tui"
APPROVAL_SURFACES: tuple[str, ...] = (APPROVAL_CLI, APPROVAL_TUI)

#: Columns in left-to-right board order. ``archived`` is a hidden state and is
#: deliberately excluded.
BOARD_ORDER: tuple[str, ...] = (BACKLOG, REFINED, IN_PROGRESS, IN_REVIEW, DONE)

#: Every valid ``cards.status`` value, including the hidden ``archived``.
ALL_STATUSES: tuple[str, ...] = (*BOARD_ORDER, ARCHIVED)

#: Human-facing labels for each status.
LABELS: dict[str, str] = {
    BACKLOG: "Backlog",
    REFINED: "Refined",
    IN_PROGRESS: "In Progress",
    IN_REVIEW: "In Review",
    DONE: "Done",
    ARCHIVED: "Archived",
}


#: A playbook run's step statuses (``card_run_steps.status``). Step names come
#: from the playbook; the board only records where each one stands.
STEP_PENDING = "pending"
STEP_IN_PROGRESS = "in_progress"
STEP_DONE = "done"
STEP_SKIPPED = "skipped"
STEP_PAUSED = "paused"
STEP_STATUSES: tuple[str, ...] = (
    STEP_PENDING,
    STEP_IN_PROGRESS,
    STEP_DONE,
    STEP_SKIPPED,
    STEP_PAUSED,
)


#: ``card_decisions.category`` values: what kind of choice a playbook run made
#: in place of asking.
DECISION_ASSUMPTION = "assumption"
DECISION_FINDING_FIXED = "finding-fixed"
DECISION_FINDING_REJECTED = "finding-rejected"
DECISION_SCOPE = "scope"
DECISION_NAMING = "naming"
DECISION_PROPOSED_CARD = "proposed-card"
DECISION_CATEGORIES: tuple[str, ...] = (
    DECISION_ASSUMPTION,
    DECISION_FINDING_FIXED,
    DECISION_FINDING_REJECTED,
    DECISION_SCOPE,
    DECISION_NAMING,
    DECISION_PROPOSED_CARD,
)

#: ``card_decisions.status`` values. ``open`` awaits the user's review;
#: ``overridden`` means the user chose something else, ``amended`` that the
#: choice stands with an adjustment.
DECISION_OPEN = "open"
DECISION_ACCEPTED = "accepted"
DECISION_OVERRIDDEN = "overridden"
DECISION_AMENDED = "amended"
DECISION_STATUSES: tuple[str, ...] = (
    DECISION_OPEN,
    DECISION_ACCEPTED,
    DECISION_OVERRIDDEN,
    DECISION_AMENDED,
)
#: Statuses a resolution may set. ``overridden`` and ``amended`` change the
#: choice, so they need a note saying how.
DECISION_RESOLUTIONS: tuple[str, ...] = (
    DECISION_ACCEPTED,
    DECISION_OVERRIDDEN,
    DECISION_AMENDED,
)

#: ``card_decisions.decided_by`` values: the run deciding alone, or the user
#: choosing at the time (a review finding picked live).
DECIDER_CLAUDE = "claude"
DECIDER_USER = "user"
DECIDERS: tuple[str, ...] = (DECIDER_CLAUDE, DECIDER_USER)


def is_valid_status(status: str) -> bool:
    """Return True if ``status`` is one of the fixed columns."""
    return status in ALL_STATUSES


def label(status: str) -> str:
    """Return the display label for a status (falls back to the raw value)."""
    return LABELS.get(status, status)


__all__ = [
    "ALL_STATUSES",
    "APPROVAL_CLI",
    "APPROVAL_SURFACES",
    "APPROVAL_TUI",
    "ARCHIVED",
    "AUTONOMY_ASSISTED",
    "AUTONOMY_AUTO",
    "AUTONOMY_LEVELS",
    "AUTONOMY_MANUAL",
    "BACKLOG",
    "BLOCKED_TAG",
    "BLOCKS",
    "BOARD_ORDER",
    "CARD",
    "DECIDERS",
    "DECIDER_CLAUDE",
    "DECIDER_USER",
    "DECISION_ACCEPTED",
    "DECISION_AMENDED",
    "DECISION_ASSUMPTION",
    "DECISION_CATEGORIES",
    "DECISION_FINDING_FIXED",
    "DECISION_FINDING_REJECTED",
    "DECISION_NAMING",
    "DECISION_OPEN",
    "DECISION_OVERRIDDEN",
    "DECISION_PROPOSED_CARD",
    "DECISION_RESOLUTIONS",
    "DECISION_SCOPE",
    "DECISION_STATUSES",
    "DONE",
    "EPIC",
    "EPIC_PROJECT",
    "IN_PROGRESS",
    "IN_REVIEW",
    "KINDS",
    "LABELS",
    "LINK_TYPES",
    "ORIGIN_LABEL",
    "REFINED",
    "STEP_DONE",
    "STEP_IN_PROGRESS",
    "STEP_PAUSED",
    "STEP_PENDING",
    "STEP_SKIPPED",
    "STEP_STATUSES",
    "is_valid_status",
    "label",
]
