# titanic-mcp

An MCP server that gives AI agents read-only SQL access to the Titanic passenger dataset: 891 passengers in a 68 KB SQLite database ([source](https://github.com/davidjamesknight/SQLite_databases_for_learning_data_science/blob/main/titanic.db)).

Agents connect over Streamable HTTP. The server speaks MCP 2026-07-28 and also serves 2025-11-25 clients. In production it runs as an AWS Lambda function behind API Gateway, and API Gateway checks an OAuth 2.0 access token from Amazon Cognito before any request reaches the server. The infrastructure lives in [titanic-mcp-infra](https://github.com/dodofarm/titanic-mcp-infra).

## Run it locally

You need [uv](https://docs.astral.sh/uv/). This one command installs the dependencies and starts the server on `http://localhost:8000/mcp`:

```bash
uv run titanic-mcp
```

To run the production container image instead, use Docker and [mise](https://mise.jdx.dev/):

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

Against a deployed server, first get an access token with your team's Cognito app client. The platform team gives you the client ID, the client secret, and the token URL. The [infrastructure README](https://github.com/dodofarm/titanic-mcp-infra) explains how to create them.

```bash
TOKEN=$(curl -sS -X POST "$TOKEN_URL" \
	-u "$CLIENT_ID:$CLIENT_SECRET" \
	-d grant_type=client_credentials \
	-d scope=titanic-mcp/read | jq -r .access_token)
```

```bash
claude mcp add --transport http titanic-mcp https://titanic-mcp.dodofarm.net/mcp --header "Authorization: Bearer $TOKEN"
```

The token expires after 60 minutes. To renew it, run `claude mcp remove titanic-mcp`, get a new token, and add the server again.

### From your own agent

[`scripts/example_client.py`](scripts/example_client.py) is the reference client. It uses the MCP Python SDK, gets a token with the client-credentials grant, and sends it as a bearer token:

```bash
MCP_URL=https://titanic-mcp.dodofarm.net/mcp \
	TOKEN_URL="$TOKEN_URL" CLIENT_ID="$CLIENT_ID" CLIENT_SECRET="$CLIENT_SECRET" \
	uv run scripts/example_client.py
```

Without `TOKEN_URL` it connects to `http://localhost:8000/mcp` with no token.

To check a deployment without an SDK, send one raw 2026-07-28 request. At this protocol version every request carries its protocol version and the client capabilities in `params._meta`, and the `MCP-Protocol-Version`, `Mcp-Method`, and `Mcp-Name` headers must match the body:

```bash
curl -sS -X POST https://titanic-mcp.dodofarm.net/mcp \
	-H "Authorization: Bearer $TOKEN" \
	-H "Content-Type: application/json" \
	-H "Accept: application/json, text/event-stream" \
	-H "MCP-Protocol-Version: 2026-07-28" \
	-H "Mcp-Method: tools/call" \
	-H "Mcp-Name: describe_schema" \
	-d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"describe_schema","arguments":{},"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{}}}}'
```

## Security model

The server can only read, and API Gateway decides who gets in.

- **Authentication happens at API Gateway.** A Cognito authorizer checks the token's signature, its expiry, and the scope `titanic-mcp/read` before Lambda runs. The Lambda function's resource policy allows only API Gateway to invoke it, so the server does not validate the token a second time. A request without a valid token gets `401` from API Gateway and never reaches Lambda.
- **The database file cannot change.** The server opens `titanic.db` with `mode=ro&immutable=1` and sets `PRAGMA query_only=ON`. A test pins the file's SHA-256.
- **An allowlist guards agent-written SQL.** A SQLite authorizer allows only `SELECT`, table reads, and function calls. It denies every write, `ATTACH`, `PRAGMA`, transaction, schema change, and `WITH RECURSIVE`. Python's `sqlite3` refuses more than one statement per call.
- **Limits stop expensive queries.** The table below lists them.
- **The container runs as a non-root user** and writes nothing to disk.

These limits apply to every `run_query` call:

| Limit | Value |
| --- | --- |
| Run time | 5 seconds. A progress handler stops the query. |
| Returned rows | 1000. The default is 100. |
| SQL text | 3,000 characters. A longer request would hit the 8 KB body limit of the WAF in front of the deployed server. |
| Any string or blob a query builds | 1,000,000 bytes |
| All returned values together | 1,000,000 characters |

## Configuration

The server reads one variable. Locally, leave it unset.

| Variable | Default | Effect |
| --- | --- | --- |
| `LOG_LEVEL` | `INFO` | Lowest level of the app's own log lines in the container. |

Lambda sets `AWS_LAMBDA_FUNCTION_NAME` itself. When it is set, the server accepts any `Host` header, because API Gateway forwards its own hostname. The image sets `AWS_LWA_PORT=8000` and `AWS_LWA_READINESS_CHECK_PATH=/ping` for Lambda Web Adapter.

### HTTP routes

| Route | Purpose |
| --- | --- |
| `POST /mcp` | MCP Streamable HTTP endpoint. Stateless, answers with `application/json`. |
| `GET /mcp` | Returns `405`. The server sends no messages of its own, so it offers no event stream. |
| `GET /ping` | Returns `{"status": "Healthy"}`. Lambda Web Adapter waits for it before it sends traffic. |

## Logs

The app logs with [structlog](https://www.structlog.org/). In the container, each line is one JSON object on stdout, so CloudWatch Logs Insights can query it by field. `mise run dev` prints the same lines in a readable format.

Each tool call writes one line with `tool`, `client_id`, `duration_ms`, `rows`, `outcome` (`ok` or `error`), and `request_id`. `client_id` and `request_id` come from the API Gateway request context, which Lambda Web Adapter passes in the `x-amzn-request-context` header. Outside Lambda both fields are `null`. uvicorn and the MCP SDK log through the standard `logging` module, in plain text.

The app sends no metrics or traces yet. We will add OpenTelemetry later, with metrics and traces exported to CloudWatch. Until then, the API Gateway and Lambda metrics show request counts, errors, and latency.

## Design decisions

| Decision | Reason |
| --- | --- |
| MCP Python SDK 2.x, `MCPServer` | The official SDK serves 2026-07-28 and 2025-11-25 clients from one app, and builds input and output schemas from type hints. |
| Stateless with JSON responses | Any Lambda instance can answer any request, and no tool needs to stream progress. |
| SQLite file inside the image | The data is 68 KB and read-only, so there is no database server to run, pay for, or secure. Writes would need a managed database such as Aurora or Aurora DSQL. |
| A new connection per query | Each query gets its own deadline and no connection crosses threads. Opening and closing a guarded connection takes about 60 microseconds. |
| Synchronous tool functions | The SDK runs them on a worker thread, so SQLite never blocks the event loop. |
| A typed `survival_rate` tool next to `run_query` | Agents ask survival questions most, and a fixed enum of dimensions removes the chance of a wrong join. |
| Lambda Web Adapter | The app stays a plain uvicorn server, so the same image runs with `docker run` and in Lambda. |
| `python:3.14-slim` base image | Lambda Web Adapter includes the runtime interface client, so the image needs no Lambda base image. |
| Dependencies installed from `uv.lock` | The image gets the versions that the tests ran against, with hashes. |
| Port 8000, `POST /mcp`, `GET /ping` | These are the port and paths that Amazon Bedrock AgentCore Runtime expects, which keeps that move open. |
| Token checks only at API Gateway | API Gateway rejects bad tokens before Lambda runs, which saves invocations and keeps auth code out of the app. |
| Host header check only locally | The SDK accepts only `localhost` by default, which protects a local server against DNS rebinding. In Lambda only API Gateway reaches the server and it serves only its own hostnames, so the server turns the check off there, as the SDK docs recommend. |
| structlog for logs | It writes each line as one JSON object with named fields, and its `capture_logs` helper lets tests check those fields. |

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

The pipeline is adapted from the author's open-source repositories [seilbahn](https://github.com/feuerstein-org/seilbahn) and [bergschacht-public](https://github.com/feuerstein-org/bergschacht-public). Both workflows in this repository call the public seilbahn reusable workflows at `@v2`.

- `.github/workflows/test.yml` runs on every pull request and every push to `master`. It runs the pre-commit hooks and `mise run test-ci`.
- `.github/workflows/deploy.yml` runs on every push to `master`. It compares the version in `pyproject.toml` with the release tags. For a new version it creates the tag `titanic-mcp/v<version>`, builds the image for `linux/arm64`, and pushes it to the ECR repository `artifacts` as `titanic-mcp.titanic-mcp.titanic-mcp.<version>`. Then it commits the new version to `version-manifests/latest.json` in [titanic-mcp-infra](https://github.com/dodofarm/titanic-mcp-infra). That commit starts the production pipeline, which deploys `Stage`, runs a smoke test, waits for approval, and deploys `Prod`.

To release, raise `version` in `pyproject.toml` and push to `master`. A push without a version change deploys nothing. Pinning and rollback happen in the infrastructure repository.

To rebuild an image that ECR has deleted, run **Actions > Deploy > Run workflow** with `redeploy_package_version` set to the release tag, for example `titanic-mcp/v0.1.0`. The rebuild leaves the version manifest and the running service unchanged.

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

The app has only public dependencies, so seilbahn needs no `DEPS_CLIENT_ID` or `DEPS_APP_PRIVATE_KEY`. It publishes only an image, so it needs no `LAMBDA_S3_BUCKET_NAME`.
