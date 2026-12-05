"""The MCP server: tools, HTTP routes and the container entry point."""

import json
import os
import time
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.metadata import version
from typing import Annotated, Any, Literal

import structlog
import uvicorn
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from titanic_mcp import db
from titanic_mcp.schema import Schema, describe

MAX_ROWS_LIMIT = 1000

logger = structlog.get_logger()

mcp = MCPServer(
    "titanic-mcp",
    title="Titanic passengers",
    version=version("titanic-mcp"),
    instructions=(
        "Read-only access to the Titanic passenger dataset (891 passengers) in SQLite. "
        "Call describe_schema first: it explains the tables, how to join them, and what each column means. "
        "Use survival_rate for survival breakdowns and run_query for anything else."
    ),
    # Nothing ever changes, and a subscriptions/listen stream never closes, Lambda will time out.
    subscriptions=False,
)

# The server never changes data, so every tool is read-only and safe to retry.
# in the future if we want to add these options we wouldn't use SQLite anyway.
READ_ONLY = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)


@dataclass
class ToolCall:
    """What a tool reports about its own call."""

    rows: int = 0


@contextmanager
def log_tool_call(tool: str, headers: Mapping[str, str] | None) -> Generator[ToolCall]:
    """Write one log line per tool call, also when the tool raises."""
    call = ToolCall()
    client_id, request_id = _caller(headers)
    outcome = "error"
    start = time.perf_counter()
    try:
        yield call
        outcome = "ok"
    finally:
        logger.info(
            "tool call",
            tool=tool,
            client_id=client_id,
            duration_ms=round((time.perf_counter() - start) * 1000, 2),
            rows=call.rows,
            outcome=outcome,
            request_id=request_id,
        )


def _caller(headers: Mapping[str, str] | None) -> tuple[str | None, str | None]:
    """
    Return the client ID and the API Gateway request ID.

    Lambda Web Adapter puts the API Gateway request context into this header and overwrites any value the
    client sent. Outside Lambda the header is absent.
    """
    raw = (headers or {}).get("x-amzn-request-context")
    if raw is None:
        return None, None
    try:
        context: dict[str, Any] = json.loads(raw)
        authorizer: dict[str, Any] = context.get("authorizer") or {}
        claims: dict[str, Any] = authorizer.get("claims") or {}
        client_id, request_id = claims.get("client_id"), context.get("requestId")
    except ValueError, AttributeError:
        # Only a client outside Lambda can send a malformed header. Log the call without a caller.
        return None, None
    return client_id, request_id


@mcp.tool(
    annotations=READ_ONLY,
    description=(
        "Describe the Titanic database: every table with its columns, types, row counts and a data dictionary "
        "that explains codes and unknown values. Call this before writing SQL for run_query."
    ),
)
def describe_schema(ctx: Context) -> Schema:
    """Return the schema and data dictionary."""
    with log_tool_call("describe_schema", ctx.headers) as call:
        schema = describe()
        call.rows = len(schema.tables)
        return schema


class QueryResult(BaseModel):
    """Rows returned by run_query."""

    columns: list[str]
    rows: list[list[db.Value]] = Field(description="One list of values per row, in column order.")
    row_count: int = Field(description="Number of rows in this result.")
    truncated: bool = Field(
        description="True when the query matched more than max_rows rows. Aggregate or add filters to see all."
    )


@mcp.tool(
    annotations=READ_ONLY,
    description=(
        "Run one read-only SQLite SELECT statement against the Titanic database and return the rows. "
        "WITH clauses and joins are allowed. Writes, ATTACH, PRAGMA and multiple statements are rejected, "
        f"and a query stops after {db.QUERY_TIMEOUT_SECONDS:g} seconds. "
        "Call describe_schema first to learn the tables and how the lookup ids join."
    ),
)
def run_query(
    sql: Annotated[str, Field(description="One SQLite SELECT statement.", max_length=db.MAX_SQL_LENGTH)],
    max_rows: Annotated[
        int, Field(ge=1, le=MAX_ROWS_LIMIT, description="Return at most this many rows. Extra rows are dropped.")
    ] = 100,
    *,
    ctx: Context,
) -> QueryResult:
    """Run a guarded query."""
    with log_tool_call("run_query", ctx.headers) as call:
        try:
            result = db.query(sql, max_rows)
        except db.QueryError as e:
            raise ToolError(str(e)) from e
        call.rows = len(result.rows)
        return QueryResult(
            columns=result.columns, rows=result.rows, row_count=len(result.rows), truncated=result.truncated
        )


type Dimension = Literal["sex", "class", "who", "embark_town", "deck", "alone"]

# Dimension -> (label expression, join). Only these constants reach the SQL text.
_DIMENSIONS: dict[str, tuple[str, str]] = {
    "sex": ("Sex.sex", "JOIN Sex ON Sex.sex_id = o.sex_id"),
    "class": ("Class.class", "JOIN Class ON Class.class_id = o.class_id"),
    "who": ("Who.who", "JOIN Who ON Who.who_id = o.who_id"),
    "embark_town": (
        "COALESCE(EmbarkTown.embark_town, 'unknown')",
        "JOIN EmbarkTown ON EmbarkTown.embark_town_id = o.embark_town_id",
    ),
    "deck": ("COALESCE(Deck.deck, 'unknown')", "JOIN Deck ON Deck.deck_id = o.deck_id"),
    "alone": ("CASE o.alone WHEN 1 THEN 'alone' ELSE 'with family' END", ""),
}


class SurvivalGroup(BaseModel):
    """Survival numbers for one combination of dimension values."""

    group: dict[str, str] = Field(description="The value of each group_by dimension for this group.")
    passengers: int
    survivors: int
    survival_rate: float = Field(description="survivors / passengers, from 0 to 1.")


class SurvivalRates(BaseModel):
    """Survival rates per group."""

    group_by: list[Dimension]
    groups: list[SurvivalGroup]


@mcp.tool(
    annotations=READ_ONLY,
    description=(
        "Survival rate of Titanic passengers, grouped by one to three dimensions, for example "
        '["sex", "class"]. who is child (age below 16), man or woman. alone means no family aboard. '
        "Unknown embark_town and deck values are grouped as unknown."
    ),
)
def survival_rate(
    group_by: Annotated[
        list[Dimension], Field(min_length=1, max_length=3, description="Dimensions to group passengers by.")
    ],
    *,
    ctx: Context,
) -> SurvivalRates:
    """Compute survival rates per group."""
    with log_tool_call("survival_rate", ctx.headers) as call:
        dimensions = list(dict.fromkeys(group_by))
        labels = ", ".join(_DIMENSIONS[d][0] for d in dimensions)
        joins = " ".join(_DIMENSIONS[d][1] for d in dimensions)
        positions = ", ".join(str(i + 1) for i in range(len(dimensions)))
        sql = (
            f"SELECT {labels}, COUNT(*), SUM(o.survived), ROUND(AVG(o.survived), 4) FROM Observation o {joins} "  # noqa: S608  # constants only
            f"GROUP BY {positions} ORDER BY {positions}"
        )
        result = db.query(sql, MAX_ROWS_LIMIT)
        groups = [
            SurvivalGroup.model_validate(
                {
                    "group": dict(zip(dimensions, labels, strict=True)),
                    "passengers": passengers,
                    "survivors": survivors,
                    "survival_rate": survival_rate,
                }
            )
            # Each row is the group labels followed by the three numbers selected above.
            for *labels, passengers, survivors, survival_rate in result.rows
        ]
        call.rows = len(groups)
        return SurvivalRates(group_by=dimensions, groups=groups)


@mcp.custom_route("/ping", methods=["GET"])
async def ping(_: Request) -> JSONResponse:
    """Health check for Lambda Web Adapter's readiness check and for load balancers."""
    return JSONResponse({"status": "Healthy"})


async def _no_event_stream(_: Request) -> Response:
    return Response(status_code=405, headers={"Allow": "POST"})


def create_app() -> Starlette:
    """Build the ASGI app with `POST /mcp` and `GET /ping`."""
    # The SDK's default Host check accepts only localhost. In Lambda only API Gateway reaches the server and it
    # serves only its own hostnames, so the check would reject every request. The SDK docs recommend turning it off.
    in_lambda = "AWS_LAMBDA_FUNCTION_NAME" in os.environ
    security = TransportSecuritySettings(enable_dns_rebinding_protection=False) if in_lambda else None
    # We are fully stateless, this flag makes 2025-11-25 clients stateless too.
    app = mcp.streamable_http_app(json_response=True, stateless_http=True, transport_security=security)
    # For a 2025-11-25 GET, the SDK opens an event stream that never sends or closes, which would hold a Lambda
    # instance until it times out. The spec lets a server without that stream answer 405 instead.
    app.router.routes.insert(0, Route("/mcp", _no_event_stream, methods=["GET"]))
    return app


def main() -> None:
    """Serve on port 8000, which Lambda Web Adapter forwards to."""
    # JSON lines for CloudWatch. Without this call, as in `mise run dev`, structlog prints readable lines.
    structlog.configure(
        processors=[
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(os.environ.get("LOG_LEVEL", "INFO")),
    )
    # API Gateway writes the access log.
    uvicorn.run(create_app(), host="0.0.0.0", port=8000, access_log=False)  # noqa: S104
