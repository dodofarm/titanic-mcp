"""Tests for the MCP tools, called through the SDK's in-memory client."""

from collections.abc import AsyncIterator
from contextlib import closing

import pytest
from mcp import Client
from mcp.types import TextContent

from titanic_mcp import db
from titanic_mcp.schema import DICTIONARY
from titanic_mcp.server import mcp

pytestmark = pytest.mark.anyio


@pytest.fixture
async def client() -> AsyncIterator[Client]:
    async with Client(mcp, raise_exceptions=True) as c:
        yield c


async def test_every_tool_is_read_only(client: Client) -> None:
    tools = (await client.list_tools()).tools
    assert {t.name for t in tools} == {"describe_schema", "run_query", "survival_rate"}
    for tool in tools:
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is True
        assert tool.output_schema is not None


def test_dictionary_covers_every_table_and_column() -> None:
    with closing(db.connect()) as conn:
        tables = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert tables == set(DICTIONARY)
        for table, (_, columns) in DICTIONARY.items():
            actual = {name for (name,) in conn.execute("SELECT name FROM pragma_table_info(?)", (table,))}
            assert actual == set(columns), table


async def test_describe_schema(client: Client) -> None:
    result = await client.call_tool("describe_schema", {})
    assert not result.is_error
    assert result.structured_content is not None
    tables = {t["name"]: t for t in result.structured_content["tables"]}
    assert tables["Observation"]["row_count"] == 891
    age = next(c for c in tables["Observation"]["columns"] if c["name"] == "age")
    assert age["type"] == "FLOAT"
    assert "unknown" in age["description"]


async def test_run_query(client: Client) -> None:
    result = await client.call_tool("run_query", {"sql": "SELECT COUNT(*) AS n FROM Observation WHERE age IS NULL"})
    assert not result.is_error
    assert result.structured_content == {"columns": ["n"], "rows": [[177]], "row_count": 1, "truncated": False}


async def test_run_query_returns_sql_errors_to_the_model(client: Client) -> None:
    result = await client.call_tool("run_query", {"sql": "DELETE FROM Observation"})
    assert result.is_error
    assert isinstance(content := result.content[0], TextContent)
    assert "Only read-only SELECT" in content.text


async def test_survival_rate_by_sex_and_class(client: Client) -> None:
    result = await client.call_tool("survival_rate", {"group_by": ["sex", "class"]})
    assert not result.is_error
    assert result.structured_content is not None
    groups = result.structured_content["groups"]
    assert len(groups) == 6
    assert groups[0] == {
        "group": {"sex": "female", "class": "First"},
        "passengers": 94,
        "survivors": 91,
        "survival_rate": 0.9681,
    }
    assert sum(g["passengers"] for g in groups) == 891


async def test_survival_rate_groups_unknown_values(client: Client) -> None:
    result = await client.call_tool("survival_rate", {"group_by": ["embark_town"]})
    assert result.structured_content is not None
    towns = {g["group"]["embark_town"]: g["passengers"] for g in result.structured_content["groups"]}
    assert towns == {"Cherbourg": 168, "Queenstown": 77, "Southampton": 644, "unknown": 2}
