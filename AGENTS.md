# Google Ads MCP Server

Python MCP server for Google Ads API release 25.2. Minor releases use the
`v25` namespace. Python 3.12, uv, google-ads>=33.0.0,<34.0.0, and
FastMCP>=3.4.8,<3.5 (private coordinator APIs; upgrade deliberately).

Keep FastMCP 3.4 / MCP 1 bounds until per-client mutation unlocking is
migrated and tested with modern protocol sessions. Black and pydantic-core
follow their parents' exact pins. Cryptography's platform markers preserve
Windows and Intel Mac support; retain those markers when updating it.

## Commands

```bash
uv sync --locked
uv run pyink --check .
uv run pylint ads_mcp tests --fail-under=9.5
uv run pytest -q
uv run -m ads_mcp.stdio
uv run -m ads_mcp.legacy
run-mcp-server-http
```

CI is the deploy gate: users can install directly from Git with uvx.
Do not claim deployment readiness without a green locked install and checks.

## Structure and tools

- ads_mcp/stdio.py and ads_mcp/server.py (HTTP) serve the five tools in
  ads_mcp/compact. ads_mcp/legacy.py is the former default, which lists every
  registered tool; it is only a fallback, so new features go to the five tools.
- ads_mcp/registry.py is the single registry of ready-made tool modules, used
  by all servers. Register new modules there and in
  tests/test_server_integrity.py.
- ads_mcp/api_version.py deliberately selects API major namespace and minor
  release. SDK 33 provides the v25.2 additions.
- ads_mcp/tooling.py defines read, remote mutation, local write, local read,
  and session-control decorators; do not use a bare @mcp.tool decorator.
- ads_mcp/tools/_gaql.py handles quoting, input validation, query preflight,
  dates, pagination and native field compatibility.
- ads_mcp/tools/_service.py parses strict native protobuf JSON and exposes
  installed service schemas. Validate requests before creating a client.
- ads_mcp/tools/api.py owns account-scoped clients, centralized errors,
  paging, exports and bounded exact-result delivery.
- ads_mcp/compact: its call tool runs every registered tool by name
  (library.py), so a new tool needs no work there.
  tests/compact/test_library.py fails if one becomes unreachable or could
  change something before apply. A check-only argument other than
  validate_only or dry_run has to be added to tools.py.
  Its stdio loop, server.py, loads the SDK only on the first call; keep heavy
  imports out of it and definitions.py. Over HTTP, ads_mcp/server.py keeps one
  tools.Session per client.
- ads_mcp/context contains generated field/view compatibility metadata.
  Regenerate after changing views.yaml, API version or MCP package version.
  Commit successful markers and .views-manifest only after all fetches pass.
- tests/tools mirrors public modules. Every behavior change needs focused
  offline regression coverage; mock get_ads_client, no credentials/network.

Wrap each API call and any result-stream iteration tightly in
`with handle_google_ads_errors():`. Do not wrap the entire tool or copy old
manual GoogleAdsException handlers. Never retry a mutation. Read retries
remain exclusively in run_gaql_query. Validate IDs, lists, enums, limits and
final fields before service calls. Use run_gaql_query_page and
build_paginated_list_response for paginated reads, retaining snapshot_token.
Bound new variable-sized responses while preserving an exact export path.
Tools require Args/Returns docstrings and the correct effect decorator.

## Style and credentials

Google Python style:2 spaces,79 characters,double quotes,pyink. Keep changes
focused. Live tests are opt-in with GOOGLE_ADS_RUN_LIVE_TESTS=1.
GOOGLE_ADS_CREDENTIALS chooses the YAML file (default project google-ads.yaml).
Required:client_id,client_secret,refresh_token,developer_token; optional
login_customer_id. USE_GOOGLE_OAUTH_ACCESS_TOKEN enables access-token auth.
GOOGLE_ADS_MCP_EXPORT_DIR constrains explicit exports (default OS tempdir).
Keep credentials out of source, logs and reports.
