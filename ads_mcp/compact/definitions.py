"""What clients and models see. Plain data, so listing it loads no SDK."""

# Claude Code drops everything past 2,048 characters.
INSTRUCTIONS = """\
Google Ads API v25 through five tools.

- gaql reads anything GAQL can. Pass `sql` in the same call to total, rank, \
bucket or join the rows, instead of exporting them and writing a script.
- describe looks up field names, enum values and request shapes, offline. \
Given a few words, it finds a ready-made tool.
- call runs those ready-made tools, about 140, and other API methods, such as \
keyword ideas, search volumes, forecasts and conversion uploads.
- mutate checks a change with Google without applying it. apply then makes \
that exact change; show the user what was checked first.

Use gaql for reporting. Look for a ready-made tool when queries alone will \
not do: complete change history, comparing periods, campaign settings with \
their goals, uploading a local video to YouTube, copying audiences.

Facts that save a failed query:
- *_micros fields are millionths of the account currency.
- GAQL already totals rows over every segment you leave out. It has no OR, \
GROUP BY or functions.
- Impression share and other ratios cannot be summed or averaged across rows. \
Query them at the level you report.
- change_event covers 30 days and needs a change_date_time range and LIMIT \
(at most 10000). change_status covers 90 days with less detail. \
export_change_history_csv reads both completely.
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
fields) all work. A number that Google has no value for, such as a missing \
quality score or target, is NULL, not 0.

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
                "anyOf": [{"type": "boolean"}, {"type": "string"}],
                "description": (
                    "Also save the complete final result as a CSV file and"
                    " return its path. true creates a file in the temp folder."
                    " A path creates that file; it must be in the temp folder"
                    " or in GOOGLE_ADS_MCP_EXPORT_DIR."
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
Look up Google Ads names and ready-made tools offline. Each entry in names \
can be:
- a few words, such as "compare two periods": the ready-made tools that fit
- a ready-made tool, such as get_campaign_settings: its arguments
- a GAQL resource, such as campaign: its fields, segments and metrics
- a GAQL field, such as segments.device: type, enum values, where it works
- a pattern, such as segments.product_% or %budget%: the matching fields
- a mutate operation, such as campaign_operation
- a service or method for call, such as KeywordPlanIdeaService or \
KeywordPlanIdeaService.GenerateKeywordIdeas
- an API type, such as Campaign or MaximizeConversionValue: its JSON fields
Leave names out to list every tool, resource, operation and method.""",
        {"names": {"type": "array", "items": {"type": "string"}}},
        [],
        True,
    ),
    _tool(
        "call",
        """\
Run a ready-made tool by its name, for example export_change_history_csv, \
compare_performance_periods, get_campaign_settings, \
list_campaign_simulations or upload_youtube_video. Use describe to find \
others and their arguments. When a reply names another tool to call next, \
pass that name here.

Or run a Google Ads method that is not a GAQL query or a resource change, for \
example KeywordPlanIdeaService.GenerateKeywordIdeas, \
KeywordPlanIdeaService.GenerateKeywordHistoricalMetrics, \
GeoTargetConstantService.SuggestGeoTargetConstants or \
CustomerService.ListAccessibleCustomers. Use describe for the request fields. \
A list in the response becomes a table that gaql's sql can query.

Anything that changes the account or replaces a file is only checked here, \
and returns a line for apply.""",
        {
            "method": {
                "type": "string",
                "description": "Name of a ready-made tool, or Service.Method",
            },
            "request": {
                "type": "object",
                "description": (
                    "Arguments of the tool, or the native request, as JSON."
                    " customer_id is filled in."
                ),
            },
            "customer_id": _CUSTOMER_ID,
            "login_customer_id": _LOGIN_CUSTOMER_ID,
        },
        ["method"],
        True,
    ),
    _tool(
        "mutate",
        """\
Check resource changes with Google without applying them. Returns a line for \
apply; nothing changes until apply is called with it. Each operation is a \
native MutateOperation, for example:
{"campaign_operation": {"update": {"resource_name": \
"customers/123/campaigns/456", "status": "PAUSED"}, "update_mask": "status"}}
Updates need update_mask. Use negative IDs in resource names to refer to \
something created earlier in the same list. Use describe for the fields.""",
        {
            "customer_id": _CUSTOMER_ID,
            "operations": {"type": "array", "items": {"type": "object"}},
            "partial_failure": {
                "type": "boolean",
                "description": (
                    "Apply the valid operations even if others are rejected."
                    " By default, all succeed or fail together."
                ),
            },
            "login_customer_id": _LOGIN_CUSTOMER_ID,
        },
        ["customer_id", "operations"],
        True,
    ),
    _tool(
        "apply",
        """\
Make a change that mutate or call returned a line for. This changes the live \
account. Each line works once and expires after 30 minutes.""",
        {
            "change": {
                "type": "string",
                "description": "The whole line, copied exactly.",
            }
        },
        ["change"],
        False,
    ),
]

RESOURCES = [
    {
        "name": "get_gaql_doc_resource",
        "uri": "resource://Google_Ads_Query_Language",
        "description": "Get Google Ads Query Language (GAQL) guides.",
        "mimeType": "text/plain",
    },
    {
        "name": "get_reporting_doc",
        "uri": "resource://Google_Ads_API_Reporting_Views",
        "description": "Get Google Ads API reporting view docs.",
        "mimeType": "text/plain",
    },
    {
        "name": "get_tool_guide_resource",
        "uri": "resource://Google_Ads_MCP_Tool_Guide",
        "description": (
            "Get a compact map of Google Ads MCP tools and selection hints."
        ),
        "mimeType": "text/plain",
    },
    {
        "name": "get_release_notes",
        "uri": "resource://Google_Ads_API_Release_Notes",
        "description": "Get live Google Ads API release notes.",
        "mimeType": "text/html",
        "annotations": {"readOnlyHint": True, "idempotentHint": True},
    },
]
RESOURCE_TEMPLATES = [
    {
        "name": "get_view_doc",
        "uriTemplate": "resource://views/{view}",
        "description": (
            "Get resource view docs for a given Google Ads API view resource."
        ),
        "mimeType": "text/plain",
    },
]
