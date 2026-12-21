"""Path identity for the two paper ledgers (#364).

The canonical execution ledger and the legacy synthetic ledger are separate
accounts. They must never share one SQLite file: co-mingling would make the
legacy-import decision record's inventory hash ambiguous, let a backup of one
account silently carry the other, and blur which balances belong to which
account. Path comparison therefore resolves symlinks and, when both files
exist, hard links as well.
"""
from __future__ import annotations

import os
from pathlib import Path

EXECUTION_DB_ENV = "OSIRIS_PAPER_EXECUTION_DB"
LEGACY_DB_ENV = "OSIRIS_PAPER_LEDGER_DB"
RESEARCH_DB_ENV = "OSIRIS_DB_PATH"
DEFAULT_LEGACY_DB = "data/osiris_research.sqlite3"

LEGACY_TABLES = frozenset({"paper_account", "paper_positions", "paper_fills"})
CANONICAL_TABLES = frozenset({
    "paper_exec_meta", "paper_exec_positions", "paper_exec_orders",
    "paper_exec_fills", "paper_exec_audit",
})


def legacy_database_path() -> str:
    """Configured legacy path, falling back to the shared research store."""
    return (
        os.getenv(LEGACY_DB_ENV)
        or os.getenv(RESEARCH_DB_ENV, DEFAULT_LEGACY_DB)
    )


def execution_database_path() -> str:
    return os.getenv(EXECUTION_DB_ENV, "")


def _resolved(path: str) -> Path:
    return Path(path).expanduser().resolve()


def same_database_file(first: str, second: str) -> bool:
    """True when two configured paths name the same file (or would)."""
    if not first or not second or first == ":memory:" or second == ":memory:":
        return False
    first_path, second_path = _resolved(first), _resolved(second)
    if first_path == second_path:
        return True
    try:
        return (
            first_path.is_file()
            and second_path.is_file()
            and os.path.samefile(first_path, second_path)
        )
    except OSError:
        return False


def assert_ledgers_distinct() -> None:
    """Refuse any operation while both ledgers point at one file.

    The legacy path is always resolvable (it has a default), so pointing the
    canonical ledger at the default research/legacy file is refused too.
    """
    execution = execution_database_path().strip()
    if execution and same_database_file(execution, legacy_database_path()):
        raise ValueError("paper_ledgers_alias_same_file")


def table_names(conn) -> set[str]:
    return {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
