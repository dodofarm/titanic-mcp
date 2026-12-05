"""
Reference client: list the tools and call describe_schema.

Against a local server, run it with no configuration:

    uv run scripts/example_client.py

Against a deployed server, set the URL and your team's Cognito app client credentials:

    MCP_URL=https://titanic-mcp.dodofarm.net/mcp \
    TOKEN_URL=https://<cognito-domain>.auth.eu-central-1.amazoncognito.com/oauth2/token \
    CLIENT_ID=<client id> CLIENT_SECRET=<client secret> \
    uv run scripts/example_client.py
"""

import asyncio
import os

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

SCOPE = "titanic-mcp/read"


async def get_token(http: httpx2.AsyncClient, token_url: str, client_id: str, client_secret: str) -> str:
    """Get an access token with the OAuth 2.0 client-credentials grant."""
    response = await http.post(
        token_url, data={"grant_type": "client_credentials", "scope": SCOPE}, auth=(client_id, client_secret)
    )
    response.raise_for_status()
    return response.json()["access_token"]


async def main() -> None:
    """Connect, list the tools and print the tables from describe_schema."""
    url = os.environ.get("MCP_URL", "http://localhost:8000/mcp")
    # The SDK's own timeouts: tool calls may take longer than httpx2's 5-second default.
    async with httpx2.AsyncClient(timeout=httpx2.Timeout(30.0, read=300.0)) as http:
        if token_url := os.environ.get("TOKEN_URL"):
            token = await get_token(http, token_url, os.environ["CLIENT_ID"], os.environ["CLIENT_SECRET"])
            http.headers["Authorization"] = f"Bearer {token}"

        async with Client(streamable_http_client(url, http_client=http)) as client:
            print(f"Connected to {url} (protocol {client.protocol_version})")

            for tool in (await client.list_tools()).tools:
                print(f"\n{tool.name}: {tool.description}")

            result = await client.call_tool("describe_schema", {})
            if result.is_error or result.structured_content is None:
                msg = f"describe_schema failed: {result.content}"
                raise SystemExit(msg)
            print("\nTables:")
            for table in result.structured_content["tables"]:
                print(f"  {table['name']} ({table['row_count']} rows): {table['description']}")


if __name__ == "__main__":
    asyncio.run(main())
