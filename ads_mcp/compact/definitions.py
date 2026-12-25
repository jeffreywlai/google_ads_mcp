"""What clients and models see. Plain data, so listing tools loads no SDK."""

# Claude Code drops everything past 2,048 characters.
INSTRUCTIONS = """\
Google Ads API v25 through five tools.

- gaql reads anything GAQL can. Pass `sql` in the same call to total, rank, \
bucket or join the rows, instead of exporting them and writing a script.
- describe looks up field names, enum values and request shapes, offline.
- call runs other API methods: keyword ideas, search volumes, forecasts, \
audience insights, recommendations, conversion uploads.
- mutate checks a change with Google without applying it. apply then makes \
that exact change; show the user what was checked first.

Facts that save a failed query:
- *_micros fields are millionths of the account currency.
- GAQL already totals rows over every segment you leave out. It has no OR, \
GROUP BY or functions.
- Impression share and other ratios cannot be summed or averaged across rows. \
Query them at the level you report.
- change_event covers 30 days and needs a change_date_time range and LIMIT \
(at most 10000). change_status covers 90 days with less detail.
- Performance Max has no keywords; use campaign_search_term_view or \
asset_group views.
- Conversions for recent days keep growing for as long as the conversion \
window.
"""

_CUSTOMER_ID = {
    "type": "string",
    "description": "Google Ads account ID, for example 123-456-7890.",
}
_LOGIN_CUSTOMER_ID = {
    "type": "string",
    "description": (
        "Manager account ID. Only needed when it differs from the configured"
        " one."
    ),
}


def _tool(name, description, properties, required, read_only):
  return {
      "name": name,
      "description": description,
      "inputSchema": {
          "type": "object",
          "properties": properties,
          "required": required,
          "additionalProperties": False,
      },
      "annotations": {
          "readOnlyHint": read_only,
          "destructiveHint": not read_only,
          "openWorldHint": name != "describe",
      },
  }


TOOLS = [
    _tool(
        "gaql",
        """\
Run Google Ads queries and, optionally, SQL over the rows in the same call. \
Returns CSV whose header is the GAQL field names.

sql is a SQLite SELECT over the rows just fetched: table t for one query, or \
t1, t2, ... for a list. Columns keep their GAQL names, for example:
SELECT campaign.name, SUM(metrics.cost_micros)/1e6 AS cost FROM t GROUP BY 1 \
ORDER BY 2 DESC LIMIT 20
Joins, window functions, REGEXP, median() and json_each() (for repeated \
fields) all work.

Each result is also kept for this session under the name in the reply (r1, \
r2, ...). Ask a follow-up about the same rows by passing only sql. When a \
result is too long to show in full, the reply has a preview; use sql to get \
the part you need.""",
        {
            "customer_id": {
                **_CUSTOMER_ID,
                "description": (
                    "Google Ads account ID, for example 123-456-7890. Leave"
                    " out when passing only sql."
                ),
            },
            "query": {
                "anyOf": [
                    {"type": "string"},
                    {"type": "array", "items": {"type": "string"}},
                ],
                "description": (
                    "A GAQL query, or a list of queries to run in parallel."
                ),
            },
            "sql": {
                "type": "string",
                "description": "SQLite SELECT over t, t1, t2, ... or r1, ...",
            },
            "csv": {
                "type": "boolean",
                "description": (
                    "Also write the complete final result to a CSV file and"
                    " return its path, for work SQL cannot do. The file is"
                    " deleted when the session ends; copy it to keep it."
                ),
            },
            "login_customer_id": _LOGIN_CUSTOMER_ID,
        },
        [],
        True,
    ),
    _tool(
        "describe",
        """\
Look up Google Ads names offline. Each entry in names can be:
- a GAQL resource, such as campaign: its fields, segments and metrics
- a GAQL field, such as segments.device: type, enum values, where it works
- a pattern, such as segments.product_% or %budget%: the matching fields
- a mutate operation, such as campaign_operation
- a service or method for call, such as KeywordPlanIdeaService or \
KeywordPlanIdeaService.GenerateKeywordIdeas
- an API type, such as Campaign or MaximizeConversionValue: its JSON fields
Leave names out to list every resource, operation and service.""",
        {"names": {"type": "array", "items": {"type": "string"}}},
        [],
        True,
    ),
    _tool(
        "call",
        """\
Call a Google Ads method that is not a GAQL query or a resource change, for \
example KeywordPlanIdeaService.GenerateKeywordIdeas, \
KeywordPlanIdeaService.GenerateKeywordHistoricalMetrics, \
GeoTargetConstantService.SuggestGeoTargetConstants or \
CustomerService.ListAccessibleCustomers. Use describe for the request fields. \
A list in the response becomes a table that gaql's sql can query. Methods \
that change something are only checked here and return a token for apply.""",
        {
            "method": {
                "type": "string",
                "description": "Service.Method",
            },
            "request": {
                "type": "object",
                "description": (
                    "Native request as JSON. customer_id is filled in."
                ),
            },
            "customer_id": _CUSTOMER_ID,
            "login_customer_id": _LOGIN_CUSTOMER_ID,
        },
        ["method", "request"],
        True,
    ),
    _tool(
        "mutate",
        """\
Check resource changes with Google without applying them. Returns a token; \
nothing changes until apply is called with it. All operations succeed or fail \
together. Each one is a native MutateOperation, for example:
{"campaign_operation": {"update": {"resource_name": \
"customers/123/campaigns/456", "status": "PAUSED"}, "update_mask": "status"}}
Updates need update_mask. Use negative IDs in resource names to refer to \
something created earlier in the same list. Use describe for the fields.""",
        {
            "customer_id": _CUSTOMER_ID,
            "operations": {"type": "array", "items": {"type": "object"}},
            "login_customer_id": _LOGIN_CUSTOMER_ID,
        },
        ["customer_id", "operations"],
        True,
    ),
    _tool(
        "apply",
        """\
Make a change that mutate or call has already checked. This changes the live \
account. A token works once and expires after 30 minutes.""",
        {"token": {"type": "string"}},
        ["token"],
        False,
    ),
]
