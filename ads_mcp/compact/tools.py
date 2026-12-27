"""The five tools. Importing this module loads the Google Ads SDK."""

from collections.abc import Iterable
from concurrent import futures
import dataclasses
import functools
import itertools
import json
import re
import secrets
import time
import traceback
from typing import Any

from fastmcp.exceptions import ToolError
from google.ads.googleads.v25.services.types.google_ads_service import MutateGoogleAdsRequest
from google.api_core import exceptions as google_exceptions
import proto

from ads_mcp.compact import definitions
from ads_mcp.compact import native
from ads_mcp.compact import results
from ads_mcp.compact.describe import describe
from ads_mcp.tools import _gaql
from ads_mcp.tools import _service
from ads_mcp.tools import api

_QUERY_WORKERS = 4
_TOKEN_SECONDS = 30 * 60
_SUMMARY_OPERATIONS = 20
_SUMMARY_CHARS = 300
_LIMIT = re.compile(r"\bLIMIT\s+(\d+)", re.I)

# Shared validation messages name tools that only the full server has.
_HINTS = (
    (r"get_reporting_view_doc\('(\w+)'\)", r'describe(["\1"])'),
    (r"get_resource_metadata or search_google_ads_fields", "describe"),
    (
        r"get_resource_metadata|get_reporting_view_doc"
        r"|search_google_ads_fields",
        "describe",
    ),
    (r"list_accessible_accounts", "CustomerService.ListAccessibleCustomers"),
    (r", or call get_campaign_settings", ""),
    (
        r" Alternatively call list_change_events with explicit"
        r" start_date/end_date or lookback_days\.",
        "",
    ),
    (r"aggregate the result client-side", "aggregate them with sql"),
)


def _is_cut_short(query: str, row_count: int) -> bool:
  """Returns whether a change history filled the LIMIT Google makes it set."""
  resource = _gaql._query_from_resource(query)  # pylint: disable=protected-access
  if resource not in ("change_event", "change_status"):
    return False
  limit = _LIMIT.search(_gaql._query_without_string_literals(query))  # pylint: disable=protected-access
  return limit is not None and row_count >= int(limit[1])


def _fetch(
    name: str, query: str, customer_id: str, login_customer_id: str | None
) -> tuple[results.Result, list[str]]:
  """Stores one query's rows and returns notes about what was changed."""
  prepared, metadata = api._prepare_public_gaql(  # pylint: disable=protected-access
      query, customer_id, login_customer_id, "clamp"
  )
  selected = _gaql._selected_fields(prepared or query)  # pylint: disable=protected-access

  def read() -> results.Result:
    batches = iter(
        api.iter_gaql_batches(prepared, customer_id, login_customer_id)
        if prepared
        else ()
    )
    first = next(batches, None)
    if first is None:
      return results.save(name, selected, [])
    return results.save(
        name,
        first.field_mask.paths or selected,
        (
            api.iter_batch_values(batch, native.read_field)
            for batch in itertools.chain([first], batches)
        ),
    )

  result = api.with_read_retries(read)
  notes = [
      f"{adjustment['field']} was added to SELECT, which GAQL requires. Rows"
      " are split by it."
      for adjustment in metadata.get("query_adjustments", [])
      if adjustment["rule"] == "required_select_field"
  ]
  retention = metadata.get("retention", {})
  if retention.get("clamped"):
    applied = retention["applied_range"]
    notes.append(
        "change_event only keeps 30 days, so"
        f" {applied['start']} to {applied['end']} was read."
        if applied
        else "change_event only keeps 30 days, and the requested dates are"
        " older. Nothing was read. change_status keeps 90 days."
    )
  if _is_cut_short(query, result.row_count):
    notes.append(
        "The LIMIT was reached, so this history is probably incomplete. Google"
        " returns at most 10,000 rows per query. Pass a list of queries with"
        " shorter date ranges to read the rest."
    )
  return result, notes


def gaql(
    customer_id: str | None = None,
    query: str | list[str] | None = None,
    sql: str | None = None,
    csv: bool = False,
    login_customer_id: str | None = None,
) -> str:
  """Runs GAQL queries, SQL over their rows, or both."""
  queries = [query] if isinstance(query, str) else query or []
  if not queries and not sql:
    raise ToolError("Pass query, sql, or both.")
  if queries and not customer_id:
    raise ToolError("customer_id is required with query.")
  if csv and len(queries) > 1 and not sql:
    raise ToolError("csv writes one result. Pass one query, or add sql.")
  if queries:
    customer_id = _service.normalized_account_id(customer_id)

  names = [results.new_name() for _ in queries]
  with futures.ThreadPoolExecutor(_QUERY_WORKERS) as pool:
    fetched = list(
        pool.map(
            lambda name, text: _fetch(
                name, text, customer_id, login_customer_id
            ),
            names,
            queries,
        )
    )
  parts = [f"Note: {note}" for _, notes in fetched for note in notes]
  final = [result for result, _ in fetched]
  if sql:
    tables = {f"t{number}": result for number, result in enumerate(final, 1)}
    if len(final) == 1:
      tables["t"] = final[0]
    parts.extend(
        f"{result.name}: {result.row_count:,} rows from Google Ads"
        for result in final
    )
    try:
      final = [results.run_sql(sql, tables)]
    except ToolError as exc:
      if not names:
        raise
      raise ToolError(
          f"{exc}\nThe rows are kept as {', '.join(names)}. Correct the sql"
          " and pass it without query."
      ) from exc
  limit = results.PREVIEW_CHARS if csv else results.INLINE_CHARS
  parts.extend(results.render(result, limit // len(final)) for result in final)
  if csv:
    parts.append(f"All rows: {results.write_csv(final[0])}")
  return "\n".join(parts)


@dataclasses.dataclass(frozen=True)
class _Pending:
  """A checked change waiting for apply."""

  service: str
  method: str
  request: proto.Message
  login_customer_id: str | None
  expires: float


_PENDING: dict[str, _Pending] = {}


def _send(
    service: str,
    method: str,
    request: proto.Message,
    login_customer_id: str | None,
) -> list[proto.Message]:
  """Sends one request and returns every page of the response."""
  client = api.get_ads_client(login_customer_id)
  send = getattr(client.get_service(service), method)
  with api.handle_google_ads_errors():
    response = send(request=request)
    return list(response.pages) if hasattr(response, "pages") else [response]


def _hold(
    service: str,
    method: str,
    request: proto.Message,
    login_customer_id: str | None,
) -> str:
  """Stores a checked change and says how to apply it."""
  token = secrets.token_hex(4)
  _PENDING[token] = _Pending(
      service,
      method,
      request,
      login_customer_id,
      time.monotonic() + _TOKEN_SECONDS,
  )
  return (
      "Nothing has changed yet. To make exactly this change, call apply with"
      f" token {token}."
  )


def _flat(value: dict[str, Any], prefix: str = "") -> dict[str, Any]:
  """Joins nested message fields into dotted column names."""
  row = {}
  for name, item in value.items():
    if isinstance(item, dict):
      row.update(_flat(item, f"{prefix}{name}."))
    else:
      row[prefix + name] = item
  return row


def _render_response(pages: Iterable[proto.Message]) -> str:
  """Shows a response as a table, with one row per item of its only list."""
  whole = {}
  for page in pages:
    for name, value in native.plain_message(proto.Message.pb(page)).items():
      if isinstance(value, list):
        whole.setdefault(name, []).extend(value)
      else:
        whole[name] = value
  whole.pop("next_page_token", None)
  if not whole:
    return "Google returned an empty response."
  lists = [name for name, value in whole.items() if isinstance(value, list)]
  parts = []
  rows = [whole]
  if len(lists) == 1:
    items = whole.pop(lists[0])
    rows = [
        item if isinstance(item, dict) else {lists[0]: item} for item in items
    ]
    if whole:
      text = json.dumps(whole, ensure_ascii=False)
      parts.append(f"Besides {lists[0]}: {text[: results.PREVIEW_CHARS]}")
  rows = [_flat(row) for row in rows]
  columns = list(dict.fromkeys(name for row in rows for name in row))
  table = [tuple(row.get(name) for name in columns) for row in rows]
  result = results.save(results.new_name(), columns, [table])
  parts.append(results.render(result))
  return "\n".join(parts)


def call(
    method: str,
    request: dict[str, Any],
    customer_id: str | None = None,
    login_customer_id: str | None = None,
) -> str:
  """Runs a read method, or checks a method that changes something."""
  service, attribute, request_type = native.resolve_method(method)
  fields = request_type.pb().DESCRIPTOR.fields_by_name
  if "customer_id" in fields:
    _, message = _service.scoped_service_request(
        customer_id, request, request_type
    )
  else:
    message = _service.parse_service_request(request, request_type)
  if method not in native.WRITE_METHODS:
    return _render_response(
        _send(service, attribute, message, login_customer_id)
    )
  if "validate_only" not in fields:
    checked = "Google has no way to check this method without running it."
  else:
    message.validate_only = True
    checked = "Google's check returned:\n" + _render_response(
        _send(service, attribute, message, login_customer_id)
    )
    message.validate_only = False
  return f"{checked}\n{_hold(service, attribute, message, login_customer_id)}"


def _summary(request: proto.Message) -> str:
  """Lists what a mutate request would do, one operation per line."""
  lines = []
  operations = MutateGoogleAdsRequest.pb(request).mutate_operations
  for number, operation in enumerate(operations[:_SUMMARY_OPERATIONS], 1):
    for kind, change in native.plain_message(operation).items():
      text = json.dumps(change, ensure_ascii=False)
      if len(text) > _SUMMARY_CHARS:
        text = text[:_SUMMARY_CHARS] + "..."
      lines.append(f"{number}. {kind} {text}")
  if len(operations) > _SUMMARY_OPERATIONS:
    lines.append(f"... and {len(operations) - _SUMMARY_OPERATIONS} more")
  return "\n".join(lines)


def mutate(
    customer_id: str,
    operations: list[dict[str, Any]],
    login_customer_id: str | None = None,
) -> str:
  """Has Google check resource changes without applying them."""
  if not operations:
    raise ToolError("operations must contain at least one operation.")
  request = _service.parse_service_request(
      {
          "customer_id": _service.normalized_account_id(customer_id),
          "mutate_operations": operations,
          "validate_only": True,
      },
      MutateGoogleAdsRequest,
  )
  _send("GoogleAdsService", "mutate", request, login_customer_id)
  request.validate_only = False
  return (
      f"Google accepted all {len(operations)} operations:\n{_summary(request)}"
      f"\n{_hold('GoogleAdsService', 'mutate', request, login_customer_id)}"
  )


def apply(token: str) -> str:
  """Makes a checked change. The token is spent before anything is sent."""
  pending = _PENDING.pop(token, None)
  if pending is None or time.monotonic() > pending.expires:
    raise ToolError(
        "This token is unknown, already used or expired. Run the check again."
    )
  try:
    pages = _send(
        pending.service,
        pending.method,
        pending.request,
        pending.login_customer_id,
    )
  except ToolError as exc:
    if isinstance(exc.__cause__, google_exceptions.GoogleAPICallError):
      raise ToolError(
          f"{exc}\nThe connection failed, so the change may or may not have"
          " been made. Check the account before trying again."
      ) from exc
    raise
  return f"Applied.\n{_render_response(pages)}"


_TOOLS = {
    "gaql": gaql,
    "describe": describe,
    "call": call,
    "mutate": mutate,
    "apply": apply,
}
_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in definitions.TOOLS}


def _check_arguments(name: str, arguments: dict[str, Any]) -> None:
  if name not in _TOOLS:
    raise ToolError(f"Unknown tool {name}. Tools: {', '.join(_TOOLS)}.")
  accepted = _SCHEMAS[name]["properties"]
  unknown = ", ".join(sorted(arguments.keys() - accepted.keys()))
  missing = ", ".join(
      key for key in _SCHEMAS[name]["required"] if key not in arguments
  )
  if unknown or missing:
    raise ToolError(
        f"{name} takes {', '.join(accepted)}."
        + (f" Unknown: {unknown}." if unknown else "")
        + (f" Missing: {missing}." if missing else "")
    )


def run(name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
  """Runs one tool. Returns its text and whether it failed."""
  try:
    _check_arguments(name, arguments)
    return _TOOLS[name](**arguments), False
  except ToolError as exc:
    return (
        functools.reduce(
            lambda text, hint: re.sub(*hint, text), _HINTS, str(exc)
        ),
        True,
    )
  except Exception as exc:  # pylint: disable=broad-exception-caught
    # The client waits for an answer, so a bug must still produce one.
    traceback.print_exc()
    return f"{type(exc).__name__}: {exc}", True
