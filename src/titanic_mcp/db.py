"""Read-only access to the bundled Titanic database, hardened against agent-written SQL."""

import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

DB_PATH = Path(__file__).parent / "data" / "titanic.db"

QUERY_TIMEOUT_SECONDS = 5.0
# Keeps a run_query request below the 8 KB request body limit of the WAF in front of the deployed server,
# even when JSON escapes every character. Longer SQL gets a schema error instead of a bare 403.
MAX_SQL_LENGTH = 3_000
# Caps the size of any string or blob a query builds, such as zeroblob(10_000_000_000).
MAX_VALUE_LENGTH = 1_000_000
# Caps the characters of all returned values together. The SDK sends the rows twice, as structured content and as
# text, so this keeps a response well below Lambda's 6 MB limit.
MAX_RESULT_LENGTH = 1_000_000

# Everything else is denied: writes, ATTACH, PRAGMA, transactions, schema changes, WITH RECURSIVE.
_ALLOWED_ACTIONS = frozenset({sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION})
_PROGRESS_INTERVAL = 10_000  # SQLite VM instructions between deadline checks

type Value = str | int | float | None


class QueryError(Exception):
    """A query failed for a reason the caller can fix."""


@dataclass(frozen=True)
class Rows:
    """The result of one query."""

    columns: list[str]
    rows: list[list[Value]]
    truncated: bool


def _authorize(action: int, *_: str | None) -> int:
    return sqlite3.SQLITE_OK if action in _ALLOWED_ACTIONS else sqlite3.SQLITE_DENY


def connect() -> sqlite3.Connection:
    """Open the database read-only. `immutable=1` also skips locking and journal files."""
    return sqlite3.connect(f"{DB_PATH.as_uri()}?mode=ro&immutable=1", uri=True)


def _guarded_connect(timeout: float) -> sqlite3.Connection:
    conn = connect()
    conn.execute("PRAGMA query_only=ON")
    conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, MAX_SQL_LENGTH)
    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_VALUE_LENGTH)
    conn.set_authorizer(_authorize)
    deadline = time.monotonic() + timeout
    conn.set_progress_handler(lambda: time.monotonic() > deadline, _PROGRESS_INTERVAL)
    return conn


def _to_value(value: Value | bytes) -> Value:
    return value.hex() if isinstance(value, bytes) else value


def _fetch(cursor: sqlite3.Cursor, max_rows: int) -> tuple[list[list[Value]], bool]:
    """Fetch up to `max_rows` rows and report whether more rows matched."""
    rows: list[list[Value]] = []
    length = 0
    for row in cursor:
        if len(rows) == max_rows:
            return rows, True
        values = [_to_value(v) for v in row]
        length += sum(len(str(v)) for v in values)
        if length > MAX_RESULT_LENGTH:
            msg = f"The result is larger than {MAX_RESULT_LENGTH:,} characters. Select fewer rows or columns."
            raise QueryError(msg)
        rows.append(values)
    return rows, False


def query(sql: str, max_rows: int, timeout: float = QUERY_TIMEOUT_SECONDS) -> Rows:
    """
    Run one read-only statement and return at most `max_rows` rows.

    Raises:
        QueryError: The statement is not allowed, is invalid, ran past `timeout`, or returned too much data.

    """
    # A new connection per query keeps the deadline per query and is cheap for a 68 KB file.
    with closing(_guarded_connect(timeout)) as conn:
        try:
            cursor = conn.execute(sql)
            rows, truncated = _fetch(cursor, max_rows)
        except sqlite3.Error as e:
            raise QueryError(_explain(e, timeout)) from e
    if cursor.description is None:
        msg = "The statement returned no rows. Send one SELECT statement."
        raise QueryError(msg)
    return Rows(columns=[d[0] for d in cursor.description], rows=rows, truncated=truncated)


def _explain(error: sqlite3.Error, timeout: float) -> str:
    match getattr(error, "sqlite_errorname", None):
        case "SQLITE_AUTH":
            return "Only read-only SELECT statements are allowed. ATTACH, PRAGMA and writes are blocked."
        case "SQLITE_INTERRUPT":
            return f"The query ran longer than {timeout:g} seconds. Add filters or aggregate in SQL."
        case _:
            return f"SQLite error: {str(error).rstrip('.')}."
