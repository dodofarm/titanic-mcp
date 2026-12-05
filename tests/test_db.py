"""Tests for the guarded SQLite access."""

import hashlib

import pytest

from titanic_mcp import db

TITANIC_DB_SHA256 = "aa9cf7683387fefae3759a6d51fd03c917836fdc9c61299ffea15de5bf5f327d"


def test_database_file_is_unchanged() -> None:
    assert hashlib.sha256(db.DB_PATH.read_bytes()).hexdigest() == TITANIC_DB_SHA256


def test_select_with_join() -> None:
    rows = db.query(
        "SELECT s.sex, COUNT(*) AS n FROM Observation o JOIN Sex s ON s.sex_id = o.sex_id GROUP BY 1 ORDER BY 1",
        max_rows=10,
    )
    assert rows.columns == ["sex", "n"]
    assert rows.rows == [["female", 314], ["male", 577]]
    assert not rows.truncated


def test_truncates_to_max_rows() -> None:
    rows = db.query("SELECT survived FROM Observation", max_rows=5)
    assert len(rows.rows) == 5
    assert rows.truncated


def test_exact_row_count_is_not_truncated() -> None:
    rows = db.query("SELECT sex FROM Sex", max_rows=2)
    assert len(rows.rows) == 2
    assert not rows.truncated


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO Sex VALUES (2, 'x')",
        "UPDATE Sex SET sex = 'x'",
        "DELETE FROM Sex",
        "DROP TABLE Sex",
        "CREATE TEMP TABLE t (a)",
        "ATTACH DATABASE ':memory:' AS other",
        "PRAGMA table_info(Sex)",
        "SELECT * FROM pragma_table_info('Sex')",
        "VACUUM INTO 'copy.db'",
        "BEGIN",
    ],
)
def test_rejects_everything_but_reads(sql: str) -> None:
    with pytest.raises(db.QueryError, match="Only read-only SELECT"):
        db.query(sql, max_rows=10)


def test_rejects_multiple_statements() -> None:
    with pytest.raises(db.QueryError, match="one statement at a time"):
        db.query("SELECT 1; SELECT 2", max_rows=10)


def test_rejects_statement_without_rows() -> None:
    with pytest.raises(db.QueryError, match="returned no rows"):
        db.query("-- only a comment", max_rows=10)


def test_rejects_sql_over_length_limit() -> None:
    with pytest.raises(db.QueryError, match="too large"):
        db.query("SELECT " + "1+" * db.MAX_SQL_LENGTH + "1", max_rows=10)


def test_rejects_result_over_length_limit() -> None:
    with pytest.raises(db.QueryError, match="result is larger than"):
        db.query("SELECT printf('%.*c', 100000, 'x') FROM Observation", max_rows=100)


def test_stops_slow_query() -> None:
    cross_join = "SELECT COUNT(*) FROM Observation a, Observation b, Observation c"  # 891^3 rows
    with pytest.raises(db.QueryError, match=r"longer than 0\.2 seconds"):
        db.query(cross_join, max_rows=10, timeout=0.2)


def test_reports_unknown_column() -> None:
    with pytest.raises(db.QueryError, match="no such column: nope"):
        db.query("SELECT nope FROM Observation", max_rows=10)
