"""Tests for the HTTP routes, sent as raw requests to the ASGI app."""

import json
from collections.abc import AsyncIterator
from typing import Any

import anyio
import httpx2
import pytest
from structlog.testing import capture_logs

from titanic_mcp.server import create_app

pytestmark = pytest.mark.anyio

DESCRIBE_SCHEMA: dict[str, Any] = {"name": "describe_schema", "arguments": {}}


@pytest.fixture
async def http() -> AsyncIterator[httpx2.AsyncClient]:
    app = create_app()
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://localhost:8000") as client,
    ):
        yield client


def _call(params: dict[str, Any], **meta: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {**params, "_meta": meta} if meta else params}


async def test_ping(http: httpx2.AsyncClient) -> None:
    response = await http.get("/ping")
    assert response.status_code == 200
    assert response.json() == {"status": "Healthy"}


async def test_get_mcp_is_not_an_event_stream(http: httpx2.AsyncClient) -> None:
    """A 2025-11-25 client may open a GET stream. Answer at once so it never holds a Lambda instance."""
    with anyio.fail_after(5):
        response = await http.get("/mcp", headers={"Accept": "text/event-stream", "MCP-Protocol-Version": "2025-11-25"})
    assert response.status_code == 405


async def test_modern_request(http: httpx2.AsyncClient) -> None:
    """The smoke request from the interface contract, at protocol version 2026-07-28."""
    response = await http.post(
        "/mcp",
        headers={
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2026-07-28",
            "Mcp-Method": "tools/call",
            "Mcp-Name": "describe_schema",
        },
        json=_call(
            DESCRIBE_SCHEMA,
            **{
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientCapabilities": {},
            },
        ),
    )
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert "mcp-session-id" not in response.headers
    assert response.json()["result"]["isError"] is False


async def test_legacy_stateless_request(http: httpx2.AsyncClient) -> None:
    """A 2025-11-25 client needs no session: each POST stands alone."""
    initialize = {
        "jsonrpc": "2.0",
        "id": 0,
        "method": "initialize",
        "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
    }
    accept = {"Accept": "application/json, text/event-stream"}
    response = await http.post("/mcp", headers=accept, json=initialize)
    assert response.status_code == 200
    assert response.json()["result"]["protocolVersion"] == "2025-11-25"
    assert "mcp-session-id" not in response.headers

    response = await http.post(
        "/mcp", headers={**accept, "MCP-Protocol-Version": "2025-11-25"}, json=_call(DESCRIBE_SCHEMA)
    )
    assert response.status_code == 200
    assert response.json()["result"]["isError"] is False


async def test_logs_caller_from_api_gateway_context(http: httpx2.AsyncClient) -> None:
    context = {"requestId": "req-1", "authorizer": {"claims": {"client_id": "team-a", "scope": "titanic-mcp/read"}}}
    with capture_logs() as logs:
        await http.post(
            "/mcp",
            headers={
                "Accept": "application/json",
                "MCP-Protocol-Version": "2025-11-25",
                "x-amzn-request-context": json.dumps(context),
            },
            json=_call(DESCRIBE_SCHEMA),
        )
    line = next(log for log in logs if log["event"] == "tool call")
    assert line.pop("duration_ms") >= 0
    assert line == {
        "event": "tool call",
        "log_level": "info",
        "tool": "describe_schema",
        "client_id": "team-a",
        "rows": 8,
        "outcome": "ok",
        "request_id": "req-1",
    }


async def test_lambda_accepts_public_hostname(monkeypatch: pytest.MonkeyPatch) -> None:
    """Outside Lambda the SDK accepts only localhost. In Lambda, API Gateway forwards its own hostname."""
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "titanic-mcp")
    app = create_app()
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="https://titanic-mcp.example.com"
        ) as client,
    ):
        response = await client.post(
            "/mcp",
            headers={"Accept": "application/json", "MCP-Protocol-Version": "2025-11-25"},
            json=_call(DESCRIBE_SCHEMA),
        )
    assert response.status_code == 200
