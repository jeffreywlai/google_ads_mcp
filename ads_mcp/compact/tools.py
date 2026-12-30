"""The five tools. Importing this module loads the Google Ads SDK."""

from collections.abc import Callable
from collections.abc import Iterable
from concurrent import futures
import contextvars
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
from fastmcp.tools.tool import Tool
from google.ads.googleads.v25.services.types.google_ads_service import MutateGoogleAdsRequest
from google.api_core import exceptions as google_exceptions
import proto

from ads_mcp.compact import definitions
from ads_mcp.compact import library
from ads_mcp.compact import native
from ads_mcp.compact import results
from ads_mcp.compact.describe import describe
from ads_mcp.tooling import CONTROL_TAG
from ads_mcp.tools import _gaql
from ads_mcp.tools import _service
from ads_mcp.tools import api

_QUERY_WORKERS = 4
_PENDING_SECONDS = 30 * 60
_SUMMARY_OPERATIONS = 20
_SUMMARY_CHARS = 300
_LIMIT = re.compile(r"\bLIMIT\s+(\d+)", re.I)

# Shared messages of gaql suggest what is longer or named differently here.
_HINTS = (
    (r"get_reporting_view_doc\('(\w+)'\)", r'describe(["\1"])'),
    (r"get_resource_metadata or search_google_ads_fields", "describe"),
    (
        r"get_resource_metadata|get_reporting_view_doc"
        r"|search_google_ads_fields",
        "describe",
    ),
    (r"aggregate the result client-side", "aggregate them with sql"),
    (
        r"output_path already exists; pass overwrite=True to replace it",
        "That file already exists. Use another name, or replace it with the"
        " tool export_gaql_csv",
    ),
    (r"Omit output_path to", "Pass csv: true to"),
    (r"output_path", "csv"),
)


@dataclasses.dataclass(frozen=True)
class _Pending:
  """A change waiting for apply."""

  line: str
  make: Callable[[], str]
  expires: float


@dataclasses.dataclass(frozen=True)
class Session:
  """What one client has fetched, and the changes it can still make."""

  store: results.Results = dataclasses.field(default_factory=results.Results)
  pending: dict[str, _Pending] = dataclasses.field(default_factory=dict)


def _is_cut_short(query: str, row_count: int) -> bool:
  """Returns whether a change history filled the LIMIT Google makes it set."""
  resource = _gaql._query_from_resource(query)  # pylint: disable=protected-access
  if resource not in ("change_event", "change_status"):
    return False
  limit = _LIMIT.search(_gaql._query_without_string_literals(query))  # pylint: disable=protected-access
  return limit is not None and row_count >= int(limit[1])


def _fetch(
    session: Session,
    name: str,
    query: str,
    customer_id: str,
    login_customer_id: str | None,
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
      return session.store.save(name, selected, [])
    return session.store.save(
        name,
        first.field_mask.paths or selected,
        (
            api.iter_batch_values(
                batch, native.read_field, missing_numbers_as_none=True
            )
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
        " returns at most 10,000 rows per query. To read all of it, use call"
        " with export_change_history_csv."
    )
  return result, notes


def gaql(
    session: Session,
    customer_id: str | None = None,
    query: str | list[str] | None = None,
    sql: str | None = None,
    csv: bool | str = False,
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
  # A path that cannot be used should fail before Google is asked.
  path = api._resolve_export_path(  # pylint: disable=protected-access
      csv if isinstance(csv, str) else None, overwrite=False
  )
  if queries:
    customer_id = _service.normalized_account_id(customer_id)

  names = [session.store.new_name() for _ in queries]
  with futures.ThreadPoolExecutor(_QUERY_WORKERS) as pool:
    reads = [
        pool.submit(
            # The caller's context holds its credentials.
            contextvars.copy_context().run,
            _fetch,
            session,
            name,
            text,
            customer_id,
            login_customer_id,
        )
        for name, text in zip(names, queries)
    ]
    fetched = [read.result() for read in reads]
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
      final = [session.store.run_sql(sql, tables)]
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
    written, _, _ = api._write_csv_rows(  # pylint: disable=protected-access
        results.exact_rows(final[0]), path, columns=final[0].columns
    )
    parts.append(f"All rows: {written}")
  return "\n".join(parts)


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


def _plain(value: Any) -> str:
  """Writes details without JSON's quotes and braces, but texts as they are."""
  if isinstance(value, dict):
    return ", ".join(f"{name}: {_plain(item)}" for name, item in value.items())
  if isinstance(value, list):
    return f"[{', '.join(map(_plain, value))}]"
  return value if isinstance(value, str) else json.dumps(value)


def _hold(
    session: Session, title: str, details: Any, make: Callable[[], str]
) -> str:
  """Stores a change and returns the line that makes it.

  Whoever approves apply sees only its argument. The line therefore says what
  would change, and apply takes no other wording.
  """
  if isinstance(details, dict):
    # The end of a long line is cut, so a query must not hide a file's path.
    details = dict(
        sorted(details.items(), key=lambda item: len(_plain(item[1])))
    )
  token = secrets.token_hex(4)
  line = " ".join(f"{token} {title} {_plain(details)}".split())
  if len(line) > _SUMMARY_CHARS:
    line = f"{line[:_SUMMARY_CHARS].rstrip()}..."
  session.pending[token] = _Pending(
      line, make, time.monotonic() + _PENDING_SECONDS
  )
  return (
      "Nothing has changed yet. To make exactly this change, call apply with"
      f" change:\n{line}"
  )


def _counted(title: str, details: dict[str, Any]) -> str:
  """Adds how many items a change covers, because a long line is cut."""
  counts = [
      f"{len(value)} {name}"
      for name, value in details.items()
      if isinstance(value, list) and len(value) > 1
  ]
  return f"{title} ({', '.join(counts)})" if counts else title


def _flat(value: dict[str, Any], prefix: str = "") -> dict[str, Any]:
  """Joins nested message fields into dotted column names."""
  row = {}
  for name, item in value.items():
    if isinstance(item, dict):
      row.update(_flat(item, f"{prefix}{name}."))
    else:
      row[prefix + name] = item
  return row


def _render_response(session: Session, pages: Iterable[proto.Message]) -> str:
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
      parts.append(f"Besides {lists[0]}: {text[: results.INLINE_CHARS]}")
  rows = [_flat(row) for row in rows]
  columns = list(dict.fromkeys(name for row in rows for name in row))
  if not columns:
    # Rejected items have empty results.
    parts.append(
        f"{lists[0]}: {len(rows)}, all empty."
        if lists
        else "Google returned an empty response."
    )
    return "\n".join(parts)
  table = [tuple(row.get(name) for name in columns) for row in rows]
  result = session.store.save(session.store.new_name(), columns, [table])
  parts.append(results.render(result))
  return "\n".join(parts)


def _call_tool(
    session: Session,
    tool: Tool,
    request: dict[str, Any],
    customer_id: str | None,
    login_customer_id: str | None,
) -> str:
  """Runs a ready-made tool, or holds one that changes something."""
  if CONTROL_TAG in tool.tags:
    return "There is nothing to unlock here. Every change waits for apply."
  accepted = tool.parameters["properties"]
  arguments = dict(request)
  for name, account in (
      ("customer_id", customer_id),
      ("login_customer_id", login_customer_id),
  ):
    if account is None or name not in accepted:
      continue
    account = _service.normalized_account_id(account, name)
    if arguments.get(name) is None:
      arguments[name] = account
    elif _service.normalized_account_id(arguments[name], name) != account:
      raise ToolError(f"request.{name} must match {name}.")
  if not library.changes_something(tool, arguments):
    return library.run(tool.name, arguments)
  check = next(
      (x for x in ("validate_only", "dry_run") if x in accepted), None
  )
  if check:
    reply = library.run(tool.name, {**arguments, check: True})
    checked = f"The check returned:\n{reply}"
    arguments[check] = False
  else:
    library.check_arguments(tool, arguments)
    checked = f"{tool.name} cannot check this without doing it."
  title = _counted(tool.name, arguments)
  make = functools.partial(library.run, tool.name, arguments)
  return f"{checked}\n{_hold(session, title, arguments, make)}"


def call(
    session: Session,
    method: str,
    request: dict[str, Any] | None = None,
    customer_id: str | None = None,
    login_customer_id: str | None = None,
) -> str:
  """Runs a ready-made tool or API method, or holds one that writes."""
  request = _service._request_object(request or {})  # pylint: disable=protected-access
  if tool := library.find(method):
    return _call_tool(session, tool, request, customer_id, login_customer_id)
  if "." not in method:
    raise ToolError(
        f"There is no tool {method}. Pass describe a few words about what you"
        " need to find one."
    )
  service, attribute, request_type = native.resolve_method(method)
  fields = request_type.pb().DESCRIPTOR.fields_by_name
  if "customer_id" in fields:
    _, message = _service.scoped_service_request(
        customer_id, request, request_type
    )
  else:
    message = _service.parse_service_request(request, request_type)

  def send() -> str:
    return _render_response(
        session, _send(service, attribute, message, login_customer_id)
    )

  if method not in native.WRITE_METHODS:
    return send()
  if "validate_only" not in fields:
    checked = "Google has no way to check this method without running it."
  else:
    message.validate_only = True
    checked = f"Google's check returned:\n{send()}"
    message.validate_only = False
  details = native.plain_message(proto.Message.pb(message))
  title = _counted(method, details)
  held = _hold(session, title, details, lambda: f"Applied.\n{send()}")
  return f"{checked}\n{held}"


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


def _rejections(response: proto.Message) -> dict[int, str]:
  """Returns why Google rejects operations, by operation number."""
  error = native.plain_message(proto.Message.pb(response)).get(
      "partial_failure_error", {}
  )
  reasons = {}
  for detail in error.get("details", []):
    for item in detail.get("errors", []):
      path = item.get("location", {}).get("field_path_elements", [])
      # The first index is the operation's. Later ones are inside of it.
      number = next((step["index"] + 1 for step in path if "index" in step), 0)
      reasons.setdefault(number, []).append(item["message"])
  return {number: "; ".join(reasons[number]) for number in sorted(reasons)}


def _verdict(count: int, rejections: dict[int, str]) -> str:
  """Says how many operations Google accepted, and why not the others."""
  accepted = "all" if not rejections else f"{count - len(rejections)} of"
  lines = [f"Google accepted {accepted} {count} operations."]
  for number, reason in rejections.items():
    lines.append(f"Operation {number or '(unnamed)'} was rejected: {reason}")
  return "\n".join(lines)


def mutate(
    session: Session,
    customer_id: str,
    operations: list[dict[str, Any]],
    partial_failure: bool = False,
    login_customer_id: str | None = None,
) -> str:
  """Has Google check resource changes without applying them."""
  if not operations:
    raise ToolError("operations must contain at least one operation.")
  customer_id = _service.normalized_account_id(customer_id)
  request = _service.parse_service_request(
      {
          "customer_id": customer_id,
          "mutate_operations": operations,
          "partial_failure": partial_failure,
          "validate_only": True,
      },
      MutateGoogleAdsRequest,
  )
  count = len(operations)

  def send() -> tuple[list[proto.Message], dict[int, str]]:
    pages = _send("GoogleAdsService", "mutate", request, login_customer_id)
    return pages, _rejections(pages[0])

  _, rejections = send()
  if len(rejections) == count:
    raise ToolError(_verdict(count, rejections))
  request.validate_only = False

  def make() -> str:
    pages, rejections = send()
    reply = _render_response(session, pages)
    return f"Applied. {_verdict(count, rejections)}\n{reply}"

  extent = ", only those Google accepts" if partial_failure else ""
  title = f"{count} operation{'s' * (count > 1)} in {customer_id}{extent}:"
  details = operations[:_SUMMARY_OPERATIONS]
  return (
      f"{_verdict(count, rejections)}\n{_summary(request)}"
      f"\n{_hold(session, title, details, make)}"
  )


def apply(session: Session, change: str) -> str:
  """Makes a held change, which is forgotten before anything is sent."""
  words = change.split()
  token = words[0] if words else ""
  pending = session.pending.get(token)
  if pending and words != pending.line.split():
    raise ToolError(
        f"Pass change exactly as the check returned it:\n{pending.line}"
    )
  if (
      not session.pending.pop(token, None)
      or time.monotonic() > pending.expires
  ):
    raise ToolError(
        "This change is unknown, already made or expired. Run the check again."
    )
  try:
    return pending.make()
  except ToolError as exc:
    if isinstance(exc.__cause__, google_exceptions.GoogleAPICallError):
      raise ToolError(
          f"{exc}\nThe connection failed, so the change may or may not have"
          " been made. Check the account before trying again."
      ) from exc
    raise


_TOOLS = {
    "gaql": gaql,
    "describe": lambda _, **arguments: describe(**arguments),
    "call": call,
    "mutate": mutate,
    "apply": apply,
}
_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in definitions.TOOLS}


def _check_arguments(name: str, arguments: dict[str, Any]) -> None:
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


def run(
    name: str, arguments: dict[str, Any], session: Session
) -> tuple[str, bool]:
  """Runs one tool. Returns its text and whether it failed."""
  results.make_room()
  try:
    _check_arguments(name, arguments)
    return _TOOLS[name](session, **arguments), False
  except ToolError as exc:
    hints = _HINTS if name == "gaql" else ()
    return (
        functools.reduce(
            lambda text, hint: re.sub(*hint, text), hints, str(exc)
        ),
        True,
    )
  except Exception as exc:  # pylint: disable=broad-exception-caught
    # The client waits for an answer, so a bug must still produce one.
    traceback.print_exc()
    return f"{type(exc).__name__}: {exc}", True
