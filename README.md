# titanic-mcp

An MCP server that gives AI agents read-only SQL access to the Titanic passenger dataset: 891 passengers in a 68 KB SQLite database ([source](https://github.com/davidjamesknight/SQLite_databases_for_learning_data_science/blob/main/titanic.db)).

Agents can connect over Streamable HTTP. The server speaks MCP 2026-07-28 and also serves 2025-11-25 clients. In production it runs on AWS. You can check out the infra here: [titanic-mcp-infra](https://github.com/dodofarm/titanic-mcp-infra).

## Run it locally

You need [mise](https://mise.jdx.dev/). Mise will manage all the dependencies, including `uv` for Python. This command installs the dependencies and starts the server on `http://localhost:8000/mcp`:

```bash
mise run dev
```

To run the production container image instead:

```bash
mise run docker-run
```

Then call the server with the reference client. It lists the tools and calls `describe_schema`:

```bash
uv run scripts/example_client.py
```

To click through the tools in a browser, start the [MCP Inspector](https://github.com/modelcontextprotocol/inspector) in a second terminal. It needs Node.js, which `mise install` provides:

```bash
mise run inspector
```

Locally the server needs no token and no configuration.

## Tools

Every tool is read-only and safe to retry. Each one has the annotations `readOnlyHint: true`, `idempotentHint: true`, and `openWorldHint: false`, and an output schema. Errors that the agent can fix, such as invalid SQL, come back as a tool result with `isError: true` and a message that says what to change.

### describe_schema

Takes no arguments and returns every table with its columns, declared types, row counts, and a data dictionary. Agents need the dictionary, because the database is a star schema without declared keys: `Observation` holds one row per passenger, and its `*_id` columns join seven lookup tables (`Sex`, `Class`, `Who`, `Deck`, `Embarked`, `EmbarkTown`, `Alive`). The id `-1` means unknown. An abbreviated result:

```json
{"notes": "Star schema. Observation has one row per passenger. ...",
 "tables": [{"name": "Observation", "description": "One row per passenger.", "row_count": 891,
             "columns": [{"name": "survived", "type": "BIGINT", "description": "1 if the passenger survived, 0 if not."}, ...]}, ...]}
```

### run_query

Runs one SQLite `SELECT` statement. `max_rows` defaults to 100 and goes up to 1000.

```json
{"sql": "SELECT c.class, ROUND(AVG(o.fare), 2) AS avg_fare FROM Observation o JOIN Class c ON c.class_id = o.class_id GROUP BY c.class"}
```

```json
{"columns": ["class", "avg_fare"], "rows": [["First", 84.15], ["Second", 20.66], ["Third", 13.68]], "row_count": 3, "truncated": false}
```

`truncated` is `true` when the query matched more rows than `max_rows`. A query against a column that does not exist returns `isError: true` with `SQLite error: no such column: nope.`

### survival_rate

Groups passengers by one to three of `sex`, `class`, `who`, `embark_town`, `deck`, and `alone`, and returns the survival rate per group. It answers the most common question without SQL, and the agent cannot get the joins wrong.

```json
{"group_by": ["who"]}
```

```json
{"group_by": ["who"],
 "groups": [{"group": {"who": "child"}, "passengers": 83, "survivors": 49, "survival_rate": 0.5904},
            {"group": {"who": "man"}, "passengers": 537, "survivors": 88, "survival_rate": 0.1639},
            {"group": {"who": "woman"}, "passengers": 271, "survivors": 205, "survival_rate": 0.7565}]}
```

## Connect an agent

### From Claude Code

Against the local server:

```bash
claude mcp add --transport http titanic-mcp http://localhost:8000/mcp
```

Against a deployed server, first get an access token from Cognito. The [infrastructure README](https://github.com/dodofarm/titanic-mcp-infra) explains how to create them.

```bash
TOKEN=$(curl -sS -X POST "$TOKEN_URL" \
 -u "$CLIENT_ID:$CLIENT_SECRET" \
 -d grant_type=client_credentials \
 -d scope=titanic-mcp/read | jq -r .access_token)
```

```bash
claude mcp add --transport http titanic-mcp https://titanic-mcp.dodofarm.net/mcp --header "Authorization: Bearer $TOKEN"
```

### HTTP routes

| Route | Purpose |
| --- | --- |
| `POST /mcp` | MCP Streamable HTTP endpoint. Stateless, answers with `application/json`. |
| `GET /mcp` | Returns `405`. The server sends no messages of its own, so it offers no event stream. |
| `GET /ping` | Returns `{"status": "Healthy"}`. Lambda Web Adapter waits for it before it sends traffic. |

## Known limitations

- The SDK rejects tool arguments that do not match the input schema before the tool runs. Those calls write no tool-call log line.
- Outside Lambda, a client can send its own `x-amzn-request-context` header and set the logged `client_id`. In Lambda, Lambda Web Adapter overwrites the header.
- 2025-11-25 clients run stateless, so the server cannot send them requests or notifications. No tool needs that.

## Development

```bash
mise trust
mise run install       # Install dependencies and the pre-commit hooks
mise run dev           # Serve on http://localhost:8000/mcp and reload on code changes
mise run test          # Run the tests with an 80 percent coverage gate
mise run lint          # Show ruff findings
mise run lint-fix      # Fix what ruff can fix
mise run pre-commit    # Run the pre-commit hooks: ruff, pyright strict, deptry
mise run docker-build  # Build the image
mise run docker-run    # Build and run the image on port 8000
mise run inspector     # Open the MCP Inspector against the local server
```

The tests call the tools through the SDK's in-memory client and send raw HTTP requests to the ASGI app.

```text
titanic-mcp/
├── src/titanic_mcp/
│   ├── server.py          # Tools, HTTP routes, entry point
│   ├── db.py              # Read-only SQLite access and the SQL guard
│   ├── schema.py          # Data dictionary for describe_schema
│   └── data/titanic.db
├── scripts/example_client.py
├── tests/
├── Dockerfile
├── seilbahn.toml          # What the deploy pipeline builds
├── mise.toml              # Development tasks
└── mise.ci.toml           # Tasks the CI workflows call
```

## Deployment

The pipeline is using [seilbahn](https://github.com/feuerstein-org/seilbahn) and [bergschacht-public](https://github.com/feuerstein-org/bergschacht-public).

- `.github/workflows/test.yml` runs on every pull request and every push to `master`. It runs the pre-commit hooks and `mise run test-ci`.
- `.github/workflows/deploy.yml` runs on every push to `master`. It compares the version in `pyproject.toml` with the release tags. For a new version it creates the tag `titanic-mcp/v<version>`, builds the image for `linux/arm64`, and pushes it to the ECR repository `artifacts` as `titanic-mcp.titanic-mcp.titanic-mcp.<version>`. Then it commits the new version to `version-manifests/latest.json` in [titanic-mcp-infra](https://github.com/dodofarm/titanic-mcp-infra). That commit starts the production pipeline, which deploys `Stage`, runs a smoke test, waits for approval, and deploys `Prod`.

To release, raise `version` in `pyproject.toml` and push to `master`. A push without a version change deploys nothing.

### GitHub settings

Create the environments `prod` and `dev`. The deploy jobs run in `prod`, and the test jobs run in `dev`. The deploy workflow signs in to AWS through GitHub OIDC with the role `titanic-mcp-prod-github-actions-role`, which the infrastructure repository creates.

| Name | Kind | Scope | Value |
| --- | --- | --- | --- |
| `CICD_ACCOUNT_ID` | Variable | Repository | AWS account that holds ECR and the OIDC role |
| `AWS_REGION` | Variable | Repository | `eu-central-1` |
| `ECR_REPOSITORY_NAME` | Variable | Repository | `artifacts` |
| `CDK_REPO_OWNER` | Variable | Repository | Owner of the infrastructure repository |
| `CDK_REPO_NAME` | Variable | Repository | `titanic-mcp-infra` |
| `CDK_REPO_CLIENT_ID` | Variable | `prod` environment | Client ID of the GitHub App that commits the version manifest |
| `CDK_REPO_APP_PRIVATE_KEY` | Secret | `prod` environment | Private key of that GitHub App |
