# Copyright 2025 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Thin wrappers for change_status and change_event reporting views."""

from collections.abc import Callable
from concurrent import futures
import contextlib
from contextvars import ContextVar
from contextvars import copy_context
from dataclasses import dataclass
from datetime import date
from datetime import datetime
from datetime import timedelta
import threading
from typing import Annotated
from typing import Any
from typing import get_args
from typing import Literal

from fastmcp.exceptions import ToolError
from pydantic import BeforeValidator
from pydantic import WithJsonSchema
from pydantic import StrictInt
from pydantic.json_schema import SkipJsonSchema

from ads_mcp.coordinator import mcp_server as mcp
from ads_mcp.tooling import ads_read_tool
from ads_mcp.tooling import local_write_tool
from ads_mcp.tools import _history
from ads_mcp.tools._gaql import build_where_clause
from ads_mcp.tools._gaql import gaql_quote_string
from ads_mcp.tools._gaql import normalize_list_arg
from ads_mcp.tools._gaql import quote_enum_values
from ads_mcp.tools._gaql import quote_int_value
from ads_mcp.tools._gaql import validate_limit
from ads_mcp.tools.api import bound_inline_sections
from ads_mcp.tools.api import build_paginated_list_response
from ads_mcp.tools.api import get_account_calendar
from ads_mcp.tools.api import get_gaql_page_metadata
from ads_mcp.tools.api import finalize_bounded_response
from ads_mcp.tools.api import merge_temp_csv_files
from ads_mcp.tools.api import remove_temp_csv_file
from ads_mcp.tools.api import run_gaql_query
from ads_mcp.tools.api import run_gaql_query_page
from ads_mcp.tools.api import (
    write_rows_to_intermediate_csv as write_rows_to_temp_csv,
)

_CHANGE_STATUS_MAX_LOOKBACK_DAYS = 90
_CHANGE_EVENT_MAX_LOOKBACK_DAYS = _history.CHANGE_EVENT_LOOKBACK_DAYS
_CHANGE_HISTORY_RESULT_CAP = 10_000
_DEFAULT_EXPORT_QUERY_BUDGET = 200
# Google rate-limits each customer, and quota errors are never retried.
_EXPORT_QUERY_WORKERS = 4
_PREVIEW_CONVERGENCE_MAX_ATTEMPTS = 4
_ACCOUNT_TODAY_OVERRIDE: ContextVar[tuple[date, str] | None] = ContextVar(
    "change_history_account_today",
    default=None,
)


def _uppercase_resource_type(value: Any) -> Any:
  if isinstance(value, str):
    return value.upper()
  return value


_ChangeEventResourceTypeLiteral = Literal[
    "AD",
    "AD_GROUP",
    "AD_GROUP_AD",
    "AD_GROUP_ASSET",
    "AD_GROUP_BID_MODIFIER",
    "AD_GROUP_CRITERION",
    "AD_GROUP_FEED",
    "ASSET",
    "ASSET_SET",
    "ASSET_SET_ASSET",
    "CAMPAIGN",
    "CAMPAIGN_ASSET",
    "CAMPAIGN_ASSET_SET",
    "CAMPAIGN_BUDGET",
    "CAMPAIGN_CRITERION",
    "CAMPAIGN_FEED",
    "CUSTOMER_ASSET",
    "FEED",
    "FEED_ITEM",
    "UNKNOWN",
    "UNSPECIFIED",
]
ChangeEventResourceType = Annotated[
    str,
    BeforeValidator(_uppercase_resource_type),
    WithJsonSchema(
        {
            "type": "string",
            "enum": list(get_args(_ChangeEventResourceTypeLiteral)),
        }
    ),
]


class _ChangeHistoryQueryError(ToolError):
  """Preserves the query attempts consumed before a collection failure."""

  def __init__(self, message: str, queries_attempted: int):
    super().__init__(message)
    self.queries_attempted = queries_attempted


@dataclass(frozen=True)
class _AccountSnapshot:
  """One account-local calendar snapshot used to plan history reads."""

  today: date
  time_zone: str


@dataclass(frozen=True)
class _HistoryDateIntent:
  """Original date intent, including which bounds were omitted."""

  start_date: str | None
  end_date: str | None
  default_days_back: int

  def resolve(self, snapshot: _AccountSnapshot) -> "_ResolvedHistoryRequest":
    start_date, end_date = _resolve_date_range(
        self.start_date,
        self.end_date,
        self.default_days_back,
        snapshot.today,
    )
    return _ResolvedHistoryRequest(
        intent=self,
        start_date=start_date,
        end_date=end_date,
        snapshot=snapshot,
    )


@dataclass(frozen=True)
class _ResolvedHistoryRequest:
  """Resolved request bounds tied to the snapshot that produced them."""

  intent: _HistoryDateIntent
  start_date: str
  end_date: str
  snapshot: _AccountSnapshot

  def advance(self, snapshot: _AccountSnapshot) -> "_ResolvedHistoryRequest":
    """Moves only omitted bounds when the account calendar advances."""
    if snapshot.today <= self.snapshot.today:
      return self
    start_date = self.start_date
    end_date = self.end_date
    if self.intent.start_date is None:
      start_date = (
          snapshot.today - timedelta(days=self.intent.default_days_back)
      ).isoformat()
    if self.intent.end_date is None:
      end_date = snapshot.today.isoformat()
    if start_date > end_date:
      if self.intent.start_date is None and self.intent.end_date is not None:
        start_date = end_date
      elif self.intent.end_date is None and self.intent.start_date is not None:
        end_date = start_date
    return _ResolvedHistoryRequest(
        intent=self.intent,
        start_date=start_date,
        end_date=end_date,
        snapshot=snapshot,
    )


@dataclass(frozen=True)
class _HistorySourceSpec:
  """Static retention and response contract for one history resource."""

  name: str
  item_key: str
  lookback_days: int
  direct_tool: str


@dataclass(frozen=True)
class _SourcePagePlan:
  """One source window derived from a resolved history request."""

  source: _HistorySourceSpec
  request: _ResolvedHistoryRequest
  start_date: str
  end_date: str
  retention_mode: str


@dataclass(frozen=True)
class _SourcePageRead:
  """A page response plus the final plan used after optional recovery."""

  response: dict[str, Any]
  plan: _SourcePagePlan | None
  request: _ResolvedHistoryRequest
  retention_refreshed: bool


_CHANGE_STATUS_RESOURCE_TYPES = frozenset(
    {
        "AD_GROUP",
        "AD_GROUP_AD",
        "AD_GROUP_ASSET",
        "AD_GROUP_BID_MODIFIER",
        "AD_GROUP_CRITERION",
        "AD_GROUP_FEED",
        "ASSET",
        "ASSET_GROUP",
        "ASSET_SET",
        "CAMPAIGN",
        "CAMPAIGN_ASSET",
        "CAMPAIGN_ASSET_SET",
        "CAMPAIGN_BUDGET",
        "CAMPAIGN_CRITERION",
        "CAMPAIGN_FEED",
        "CAMPAIGN_SHARED_SET",
        "COMBINED_AUDIENCE",
        "CUSTOMER_ASSET",
        "FEED",
        "FEED_ITEM",
        "SHARED_SET",
        "UNKNOWN",
        "UNSPECIFIED",
    }
)
_CHANGE_EVENT_RESOURCE_TYPES = frozenset(
    get_args(_ChangeEventResourceTypeLiteral)
)
_CHANGE_STATUS_SOURCE = _HistorySourceSpec(
    name="change_status",
    item_key="change_statuses",
    lookback_days=_CHANGE_STATUS_MAX_LOOKBACK_DAYS,
    direct_tool="list_change_statuses",
)
_CHANGE_EVENT_SOURCE = _HistorySourceSpec(
    name="change_event",
    item_key="change_events",
    lookback_days=_CHANGE_EVENT_MAX_LOOKBACK_DAYS,
    direct_tool="list_change_events",
)
_DELEGATED_SOURCE_PLAN: ContextVar[_SourcePagePlan | None] = ContextVar(
    "change_history_delegated_source_plan",
    default=None,
)
_CHANGE_STATUS_EXPORT_FIELDS = [
    "change_status.resource_name",
    "change_status.resource_type",
    "change_status.resource_status",
    "change_status.last_change_date_time",
    "change_status.ad_group",
    "change_status.ad_group_ad",
    "change_status.ad_group_asset",
    "change_status.ad_group_bid_modifier",
    "change_status.ad_group_criterion",
    "change_status.asset",
    "change_status.asset_group",
    "change_status.asset_set",
    "change_status.campaign",
    "change_status.campaign_asset",
    "change_status.campaign_asset_set",
    "change_status.campaign_budget",
    "change_status.campaign_criterion",
    "change_status.campaign_shared_set",
    "change_status.combined_audience",
    "change_status.customer_asset",
    "change_status.shared_set",
]
_CHANGE_EVENT_EXPORT_FIELDS = [
    "change_event.change_date_time",
    "change_event.change_resource_type",
    "change_event.resource_change_operation",
    "change_event.resource_name",
    "change_event.change_resource_name",
    "change_event.campaign",
    "change_event.ad_group",
    "change_event.asset",
    "change_event.client_type",
    "change_event.user_email",
    "change_event.changed_fields",
    "change_event.old_resource",
    "change_event.new_resource",
]


def _scope_arguments(
    campaign_id: str | None,
    ad_group_id: str | None,
) -> dict[str, str]:
  """Validates optional entity IDs and preserves them in next-call hints."""
  arguments = {}
  for field, value in (
      ("campaign_id", campaign_id),
      ("ad_group_id", ad_group_id),
  ):
    if value is not None:
      normalized = quote_int_value(value, field)
      if int(normalized) <= 0:
        raise ToolError(f"{field} must be a positive integer ID.")
      arguments[field] = normalized
  return arguments


def _scope_conditions(
    source: str,
    customer_id: str,
    scope: dict[str, str],
) -> list[str]:
  """Filters only changes Google associates with the requested entities."""
  if not scope:
    return []
  customer_id = quote_int_value(customer_id.replace("-", ""), "customer_id")
  return [
      f"{source}.{field[:-3]} = "
      + gaql_quote_string(
          f"customers/{customer_id}/{collection}/{scope[field]}"
      )
      for field, collection in (
          ("campaign_id", "campaigns"),
          ("ad_group_id", "adGroups"),
      )
      if field in scope
  ]


def _entity_scope(scope: dict[str, str]) -> dict[str, str]:
  return {
      **scope,
      "coverage_note": (
          "Only changes with a Google-reported entity association are "
          "included; account-level shared resources may be unassociated."
      ),
  }


def _nested_change_value(resource: Any, path: str) -> tuple[Any, bool]:
  """Reads snake_case field-mask paths from snake_case or camelCase JSON."""
  value = resource
  for component in path.split("."):
    if not isinstance(value, dict):
      return None, False
    words = component.split("_")
    camel_component = words[0] + "".join(word.title() for word in words[1:])
    key = component if component in value else camel_component
    if key not in value:
      return None, False
    value = value[key]
  return value, True


def _compact_change_values(row: dict[str, Any]) -> dict[str, Any]:
  """Keeps an event atomic while displaying only fields in its field mask."""
  row = dict(row)
  old_resource = row.pop("change_event.old_resource", {})
  new_resource = row.pop("change_event.new_resource", {})
  resource_type = row.get("change_event.change_resource_type", "")
  resource_field = str(resource_type).lower()
  old_entity, _ = _nested_change_value(old_resource, resource_field)
  new_entity, _ = _nested_change_value(new_resource, resource_field)
  changed_fields = row.get("change_event.changed_fields", {})
  paths = (
      changed_fields.get("paths", [])
      if isinstance(changed_fields, dict)
      else []
  )
  values = []
  for path in paths:
    old_value, old_available = _nested_change_value(old_entity, path)
    new_value, new_available = _nested_change_value(new_entity, path)
    values.append(
        {
            "field": path,
            "old_value": old_value,
            "new_value": new_value,
            "old_value_available": old_available,
            "new_value_available": new_available,
        }
    )
  if "change_event.change_resource_type" in row:
    row["change_event.field_changes"] = values
  return row


def _account_today(
    customer_id: str,
    login_customer_id: str | None,
) -> tuple[date, str]:
  """Returns today's date in the Google Ads customer's timezone."""
  account_today_override = _ACCOUNT_TODAY_OVERRIDE.get()
  if account_today_override is not None:
    return account_today_override
  return get_account_calendar(customer_id, login_customer_id)


def _account_snapshot(
    customer_id: str,
    login_customer_id: str | None,
) -> _AccountSnapshot:
  """Captures one immutable account-local date and timezone pair."""
  account_today, account_time_zone = _account_today(
      customer_id,
      login_customer_id,
  )
  return _AccountSnapshot(account_today, account_time_zone)


def _default_date_range(
    days_back: int,
    today: date,
) -> tuple[str, str]:
  start_date = today - timedelta(days=days_back)
  end_date = today
  return start_date.isoformat(), end_date.isoformat()


def _parse_date(value: str, field_name: str) -> date:
  if not isinstance(value, str):
    raise ToolError(f"{field_name} must be a YYYY-MM-DD date.")
  try:
    return date.fromisoformat(value)
  except ValueError as exc:
    raise ToolError(f"{field_name} must be a YYYY-MM-DD date.") from exc


def _oldest_supported_start(lookback_days: int, today: date) -> str:
  """Returns the first date in an inclusive lookback window."""
  return _history.oldest_supported_start(lookback_days, today)


def _oldest_change_status_start(today: date) -> str:
  return _oldest_supported_start(_CHANGE_STATUS_MAX_LOOKBACK_DAYS, today)


def _oldest_change_event_start(today: date) -> str:
  return _oldest_supported_start(_CHANGE_EVENT_MAX_LOOKBACK_DAYS, today)


def _resolve_date_range(
    start_date: str | None,
    end_date: str | None,
    days_back: int,
    today: date,
) -> tuple[str, str]:
  default_start_date, default_end_date = _default_date_range(days_back, today)
  start_date = start_date or default_start_date
  end_date = end_date or default_end_date
  start_day = _parse_date(start_date, "start_date")
  end_day = _parse_date(end_date, "end_date")
  if start_day > end_day:
    raise ToolError("start_date must be on or before end_date.")
  return start_day.isoformat(), end_day.isoformat()


def _refresh_omitted_date_bounds(
    start_date: str,
    end_date: str,
    *,
    start_date_omitted: bool,
    end_date_omitted: bool,
    today: date,
) -> tuple[str, str]:
  """Moves defaulted maximum-history bounds with the account's current day."""
  if start_date_omitted:
    start_date = _oldest_change_status_start(today)
  if end_date_omitted:
    end_date = today.isoformat()
  if start_date > end_date:
    if start_date_omitted and not end_date_omitted:
      start_date = end_date
    elif end_date_omitted and not start_date_omitted:
      end_date = start_date
  return start_date, end_date


def _resolve_supported_date_range(
    start_date: str | None,
    end_date: str | None,
    days_back: int,
    resource_name: str,
    max_lookback_days: int,
    today: date,
) -> tuple[str, str]:
  """Resolves dates and enforces a Google Ads resource lookback."""
  start_date, end_date = _resolve_date_range(
      start_date,
      end_date,
      days_back,
      today,
  )
  oldest_supported_start = _oldest_supported_start(max_lookback_days, today)
  if start_date < oldest_supported_start:
    raise ToolError(
        f"{resource_name} only supports the last {max_lookback_days} days. "
        "Use start_date >= "
        f"{oldest_supported_start}."
    )
  today_text = today.isoformat()
  if end_date > today_text:
    raise ToolError(
        f"{resource_name} only supports dates through today. Use end_date <= "
        f"{today_text}."
    )
  return start_date, end_date


def _resolve_change_status_date_range(
    start_date: str | None,
    end_date: str | None,
    days_back: int,
    today: date,
) -> tuple[str, str]:
  return _resolve_supported_date_range(
      start_date,
      end_date,
      days_back,
      "change_status",
      _CHANGE_STATUS_MAX_LOOKBACK_DAYS,
      today,
  )


def _resolve_change_event_date_range(
    start_date: str | None,
    end_date: str | None,
    days_back: int,
    today: date,
) -> tuple[str, str]:
  return _resolve_supported_date_range(
      start_date,
      end_date,
      days_back,
      "change_event",
      _CHANGE_EVENT_MAX_LOOKBACK_DAYS,
      today,
  )


def _datetime_range_conditions(
    field_name: str,
    start_date: str,
    end_date: str,
) -> list[str]:
  end_exclusive = (
      date.fromisoformat(end_date) + timedelta(days=1)
  ).isoformat()
  return [
      f"{field_name} >= " + gaql_quote_string(start_date + " 00:00:00"),
      f"{field_name} < " + gaql_quote_string(end_exclusive + " 00:00:00"),
  ]


def _format_datetime(value: datetime) -> str:
  if value.microsecond:
    return value.strftime("%Y-%m-%d %H:%M:%S.%f")
  return value.strftime("%Y-%m-%d %H:%M:%S")


def _timedelta_microseconds(value: timedelta) -> int:
  """Returns an exact integer duration without float rounding."""
  return (
      value.days * 24 * 60 * 60 + value.seconds
  ) * 1_000_000 + value.microseconds


def _datetime_window_conditions(
    field_name: str,
    start_datetime: datetime,
    end_datetime_exclusive: datetime,
) -> list[str]:
  return [
      f"{field_name} >= "
      + gaql_quote_string(_format_datetime(start_datetime)),
      f"{field_name} < "
      + gaql_quote_string(_format_datetime(end_datetime_exclusive)),
  ]


def _date_range_datetimes(
    start_date: str,
    end_date: str,
) -> tuple[datetime, datetime]:
  return (
      datetime.combine(date.fromisoformat(start_date), datetime.min.time()),
      datetime.combine(
          date.fromisoformat(end_date) + timedelta(days=1),
          datetime.min.time(),
      ),
  )


def _status_partition_windows(
    start_datetime: datetime,
    end_datetime_exclusive: datetime,
    max_queries: int,
) -> tuple[list[tuple[datetime, datetime]], dict[str, Any]]:
  """Builds newest-first daily or budget-coarsened status windows."""
  total_days = (end_datetime_exclusive.date() - start_datetime.date()).days
  window_count = min(total_days, max_queries)
  base_days, larger_window_count = divmod(total_days, window_count)
  cursor = end_datetime_exclusive
  windows = []
  window_days = []
  for index in range(window_count):
    days = base_days + (1 if index < larger_window_count else 0)
    window_start = cursor - timedelta(days=days)
    windows.append((window_start, cursor))
    window_days.append(days)
    cursor = window_start
  return windows, {
      "strategy": (
          "daily"
          if window_count == total_days
          else "budget_coarsened_contiguous_windows"
      ),
      "requested_days": total_days,
      "window_count": window_count,
      "window_days": window_days,
      "daily_partitioning_complete": window_count == total_days,
      "semantic_limit": (
          "Each window exposes only the latest change_status row per resource. "
          "Daily partitioning maximizes manageable retained status detail but "
          "does not provide every field-level event."
      ),
  }


def _partition_resource_types(
    resource_types: list[str] | str | None,
) -> tuple[list[str], list[str], dict[str, Any]]:
  """Partitions a shared resource filter across the two Google enums."""
  requested_values = normalize_list_arg(resource_types, "resource_types")
  if not requested_values:
    return (
        [],
        [],
        {
            "filter_applied": False,
            "requested": [],
            "change_status": {
                "queried_resource_types": [],
                "unsupported_resource_types": [],
                "query_skipped": False,
            },
            "change_event": {
                "queried_resource_types": [],
                "unsupported_resource_types": [],
                "query_skipped": False,
            },
        },
    )

  normalized_values = []
  for value in requested_values:
    if not isinstance(value, str):
      raise ToolError("resource_types values must be strings.")
    normalized = value.upper()
    # Reuse the GAQL enum validator before comparing against the v25 sets.
    quote_enum_values([normalized])
    if normalized not in normalized_values:
      normalized_values.append(normalized)

  known_types = _CHANGE_STATUS_RESOURCE_TYPES | _CHANGE_EVENT_RESOURCE_TYPES
  unknown_types = [
      value for value in normalized_values if value not in known_types
  ]
  if unknown_types:
    raise ToolError(
        "Unsupported change-history resource_types: "
        + ", ".join(unknown_types)
        + ". Use resource types supported by change_status or change_event."
    )

  status_types = [
      value
      for value in normalized_values
      if value in _CHANGE_STATUS_RESOURCE_TYPES
  ]
  event_types = [
      value
      for value in normalized_values
      if value in _CHANGE_EVENT_RESOURCE_TYPES
  ]
  return (
      status_types,
      event_types,
      {
          "filter_applied": True,
          "requested": normalized_values,
          "change_status": {
              "queried_resource_types": status_types,
              "unsupported_resource_types": [
                  value
                  for value in normalized_values
                  if value not in status_types
              ],
              "query_skipped": not status_types,
          },
          "change_event": {
              "queried_resource_types": event_types,
              "unsupported_resource_types": [
                  value
                  for value in normalized_values
                  if value not in event_types
              ],
              "query_skipped": not event_types,
          },
      },
  )


def _normalize_change_event_resource_types(
    resource_types: list[ChangeEventResourceType] | str | None,
) -> list[str]:
  """Normalizes and validates direct change_event resource filters."""
  requested_values = normalize_list_arg(
      resource_types,
      "change_resource_types",
  )
  normalized_values = []
  for value in requested_values:
    if not isinstance(value, str):
      raise ToolError("change_resource_types values must be strings.")
    normalized_value = value.upper()
    quote_enum_values([normalized_value])
    if normalized_value not in normalized_values:
      normalized_values.append(normalized_value)

  unsupported_values = [
      value
      for value in normalized_values
      if value not in _CHANGE_EVENT_RESOURCE_TYPES
  ]
  if unsupported_values:
    status_only = [
        value
        for value in unsupported_values
        if value in _CHANGE_STATUS_RESOURCE_TYPES
    ]
    raise ToolError(
        "Unsupported change_resource_types: "
        + ", ".join(unsupported_values)
        + ". Use one of: "
        + ", ".join(sorted(_CHANGE_EVENT_RESOURCE_TYPES))
        + "."
        + (
            " For "
            + ", ".join(status_only)
            + ", use get_change_history_extended with resource_types; "
            "those types have change_status coverage without old/new values."
            if status_only
            else ""
        )
    )
  return normalized_values


def _applied_change_event_lookback_days(
    lookback_days: int | None,
    *,
    start_date: str | None,
    end_date: str | None,
) -> int | None:
  """Validates and clamps a relative inclusive change_event window."""
  if lookback_days is None:
    return None
  if isinstance(lookback_days, bool) or not isinstance(lookback_days, int):
    raise ToolError("lookback_days must be an integer.")
  if lookback_days <= 0:
    raise ToolError("lookback_days must be greater than 0.")
  if start_date is not None or end_date is not None:
    raise ToolError(
        "lookback_days cannot be combined with start_date or end_date."
    )
  return min(lookback_days, _CHANGE_EVENT_MAX_LOOKBACK_DAYS)


def _validate_change_event_lookback_page_token(
    applied_lookback_days: int | None,
    page_token: str | None,
    bound_start_date: str | None,
    bound_end_date: str | None,
) -> None:
  """Ensures a repeated lookback matches its bound pagination snapshot."""
  if applied_lookback_days is None or page_token is None:
    return
  if bound_start_date is None or bound_end_date is None:
    raise ToolError(
        "lookback_days with page_token requires a server-issued bound "
        "page_token. Use the next_page_token returned by list_change_events."
    )
  bound_lookback_days = (
      date.fromisoformat(bound_end_date) - date.fromisoformat(bound_start_date)
  ).days + 1
  if bound_lookback_days != applied_lookback_days:
    raise ToolError(
        f"page_token is bound to a {bound_lookback_days}-day window, which "
        "does not match applied "
        f"lookback_days={applied_lookback_days}. Reuse the original "
        "lookback_days or the continuation arguments from the previous "
        "response."
    )


def _available_date_window(
    start_date: str,
    end_date: str,
    oldest_supported_start: str,
    today: date,
) -> dict[str, str] | None:
  effective_start = max(start_date, oldest_supported_start)
  effective_end = min(end_date, today.isoformat())
  if effective_start > effective_end:
    return None
  return {
      "start_date": effective_start,
      "end_date": effective_end,
  }


def _source_page_plan(
    request: _ResolvedHistoryRequest,
    source: _HistorySourceSpec,
    retention_mode: str,
) -> _SourcePagePlan | None:
  """Plans a strict, clamped, or snapshot-continuation source window."""
  if retention_mode == "available":
    window = _available_date_window(
        request.start_date,
        request.end_date,
        _oldest_supported_start(source.lookback_days, request.snapshot.today),
        request.snapshot.today,
    )
    if window is None:
      return None
    start_date = window["start_date"]
    end_date = window["end_date"]
  elif retention_mode == "strict":
    start_date, end_date = _resolve_supported_date_range(
        request.start_date,
        request.end_date,
        request.intent.default_days_back,
        source.name,
        source.lookback_days,
        request.snapshot.today,
    )
  elif retention_mode == "continuation":
    start_date, end_date = request.start_date, request.end_date
  else:
    raise ValueError(f"Unsupported retention_mode: {retention_mode}")
  return _SourcePagePlan(
      source=source,
      request=request,
      start_date=start_date,
      end_date=end_date,
      retention_mode=retention_mode,
  )


def _status_window_after_retention_refresh(
    previous_window: dict[str, str] | None,
    retained_window: dict[str, str] | None,
    *,
    start_date_omitted: bool,
) -> dict[str, str] | None:
  """Builds the final status target after a later source sees a newer day."""
  if start_date_omitted:
    return retained_window
  if previous_window is None:
    return retained_window
  if retained_window is None:
    return previous_window
  return {
      "start_date": min(
          previous_window["start_date"],
          retained_window["start_date"],
      ),
      "end_date": max(
          previous_window["end_date"],
          retained_window["end_date"],
      ),
  }


def _validate_query_budget(max_queries_per_resource: int) -> None:
  if isinstance(max_queries_per_resource, bool) or not isinstance(
      max_queries_per_resource, int
  ):
    raise ToolError("max_queries_per_resource must be an integer.")
  if max_queries_per_resource <= 0:
    raise ToolError("max_queries_per_resource must be greater than 0.")


def _is_start_date_too_old_error(exc: ToolError) -> bool:
  """Returns whether a read failed because its retained start aged out."""
  return "START_DATE_TOO_OLD" in str(exc)


def _queries_attempted_before_error(exc: ToolError) -> int:
  """Returns the query budget consumed by a failed collection."""
  return getattr(exc, "queries_attempted", 1)


def _retention_retry_budget_error(
    source_name: str,
    queries_attempted: int,
    max_queries: int,
) -> ToolError:
  """Builds an actionable error when retention recovery has no budget."""
  return ToolError(
      f"{source_name} returned START_DATE_TOO_OLD after "
      f"{queries_attempted} query attempts, exhausting the configured "
      f"max_queries_per_resource={max_queries}. No recovery query was sent. "
      "Rerun export_change_history_csv with a higher "
      "max_queries_per_resource or a narrower date range."
  )


def _retention_refresh_unavailable_error(source_name: str) -> ToolError:
  """Builds an actionable export error when retention cannot be replanned."""
  return ToolError(
      f"{source_name} retention rejected the planned start date, but a fresh "
      "account-local date lookup did not expose a newer retention window. "
      "Rerun export_change_history_csv to create a new snapshot. If the "
      "condition persists, use a more recent explicit start_date; Google Ads "
      "does not expose rows older than the source retention window."
  )


def _source_retention_retry_error(
    source: _HistorySourceSpec,
    operation_name: str,
) -> ToolError:
  """Builds a contextual error after a source read cannot be refreshed."""
  return ToolError(
      f"{source.name} retention changed while {operation_name} was running and "
      "could not be refreshed safely. Call "
      f"{source.direct_tool} again without page_token; a new call recomputes "
      "the available account-local date window. For complete retained history, "
      "call export_change_history_csv."
  )


def _preview_retention_retry_error(source_name: str) -> ToolError:
  """Compatibility wrapper for contextual preview retention errors."""
  source = (
      _CHANGE_STATUS_SOURCE
      if source_name == "change_status"
      else _CHANGE_EVENT_SOURCE
  )
  return _source_retention_retry_error(
      source,
      "get_change_history_extended",
  )


def _build_export_query(
    select_fields: list[str],
    from_resource: str,
    datetime_field: str,
    resource_type_field: str,
    resource_types: list[str],
    start_datetime: datetime,
    end_datetime: datetime,
    extra_where_conditions: list[str] | None = None,
) -> str:
  where_conditions = _datetime_window_conditions(
      datetime_field,
      start_datetime,
      end_datetime,
  )
  if resource_types:
    where_conditions.append(
        f"{resource_type_field} IN ({quote_enum_values(resource_types)})"
    )
  if extra_where_conditions:
    where_conditions.extend(extra_where_conditions)
  return f"""
      SELECT
        {", ".join(select_fields)}
      FROM {from_resource}
      {build_where_clause(where_conditions)}
      ORDER BY {datetime_field} DESC
      LIMIT {_CHANGE_HISTORY_RESULT_CAP}
  """


def _remove_temp_file(file_path: str) -> None:
  """Removes a known temporary export file if it still exists."""
  remove_temp_csv_file(file_path)


def _collect_complete_change_rows(
    query_builder: Callable[[datetime, datetime], str],
    customer_id: str,
    start_datetime: datetime,
    end_datetime_exclusive: datetime,
    login_customer_id: str | None,
    max_queries: int,
    columns: list[str],
    initial_windows: list[tuple[datetime, datetime]] | None = None,
) -> dict[str, Any]:
  """Collects change rows into fragments while splitting capped windows."""
  with contextlib.ExitStack() as cleanup_stack:
    query_count = 0
    query_count_lock = threading.Lock()

    def _query_window(
        window_start: datetime,
        window_end_exclusive: datetime,
    ) -> dict[str, Any]:
      nonlocal query_count
      with query_count_lock:
        if query_count >= max_queries:
          raise ToolError(
              "Change-history query budget was exhausted before all planned "
              "windows could be queried."
          )
        query_count += 1
      try:
        rows = run_gaql_query(
            query=query_builder(window_start, window_end_exclusive),
            customer_id=customer_id,
            login_customer_id=login_customer_id,
        )
      except ToolError as exc:
        raise _ChangeHistoryQueryError(
            str(exc),
            query_count,
        ) from exc
      fragment_path, _, _ = write_rows_to_temp_csv(rows, columns=columns)
      cleanup_stack.callback(_remove_temp_file, fragment_path)
      return {
          "start": window_start,
          "end_exclusive": window_end_exclusive,
          "fragment_path": fragment_path,
          "row_count": len(rows),
      }

    windows = initial_windows or [(start_datetime, end_datetime_exclusive)]
    # Windows run oldest first. Reading the first one alone keeps a retention
    # rejection to a single query and warms the client before the fan-out.
    leaves = [_query_window(*windows[0])]
    with futures.ThreadPoolExecutor(_EXPORT_QUERY_WORKERS) as pool:
      # Workers need the caller's context to use its access token.
      reads = [
          pool.submit(copy_context().run, _query_window, *window)
          for window in windows[1:]
      ]
      futures.wait(reads, return_when=futures.FIRST_EXCEPTION)
      pool.shutdown(cancel_futures=True)
    try:
      leaves.extend(read.result() for read in reads)
    except _ChangeHistoryQueryError as exc:
      # Other reads may have started after the failing one was counted.
      exc.queries_attempted = query_count
      raise
    while query_count + 2 <= max_queries:
      splittable = [
          (index, leaf)
          for index, leaf in enumerate(leaves)
          if leaf["row_count"] >= _CHANGE_HISTORY_RESULT_CAP
          and _timedelta_microseconds(leaf["end_exclusive"] - leaf["start"])
          > 1
      ]
      if not splittable:
        break

      leaf_index, leaf = max(
          splittable,
          key=lambda item: (
              _timedelta_microseconds(
                  item[1]["end_exclusive"] - item[1]["start"]
              )
          ),
      )
      span_microseconds = _timedelta_microseconds(
          leaf["end_exclusive"] - leaf["start"]
      )
      midpoint = leaf["start"] + timedelta(microseconds=span_microseconds // 2)
      later = _query_window(midpoint, leaf["end_exclusive"])
      earlier = _query_window(leaf["start"], midpoint)
      remove_temp_csv_file(leaf["fragment_path"])
      leaves[leaf_index : leaf_index + 1] = [later, earlier]

    unresolved_windows = []
    for leaf in leaves:
      if leaf["row_count"] < _CHANGE_HISTORY_RESULT_CAP:
        continue
      reason = "query_budget_exhausted_before_split"
      if _timedelta_microseconds(leaf["end_exclusive"] - leaf["start"]) <= 1:
        reason = "api_cap_reached_within_one_microsecond"
      unresolved_windows.append(
          {
              "start_date_time": _format_datetime(leaf["start"]),
              "end_date_time_exclusive": _format_datetime(
                  leaf["end_exclusive"]
              ),
              "reason": reason,
              "returned_count": leaf["row_count"],
          }
      )

    result = {
        "fragment_paths": [leaf["fragment_path"] for leaf in leaves],
        "fragments": leaves,
        "row_count": sum(leaf["row_count"] for leaf in leaves),
        "query_count": query_count,
        "complete": not unresolved_windows,
        "unresolved_windows": unresolved_windows,
    }
    cleanup_stack.pop_all()
    return result


def _collect_after_retention_refresh(
    source_name: str,
    *args: Any,
    **kwargs: Any,
) -> dict[str, Any]:
  """Collects a replanned export without leaking a second retention error."""
  try:
    return _collect_complete_change_rows(*args, **kwargs)
  except ToolError as exc:
    if _is_start_date_too_old_error(exc):
      raise _retention_refresh_unavailable_error(source_name) from exc
    raise


def _remove_collection_fragments(collection: dict[str, Any]) -> None:
  """Removes fragment files still owned by an unmerged collection."""
  for fragment_path in collection["fragment_paths"]:
    _remove_temp_file(fragment_path)


def _missing_datetime_windows(
    start_datetime: datetime,
    end_datetime_exclusive: datetime,
    covered_fragments: list[dict[str, Any]],
) -> list[tuple[datetime, datetime]]:
  """Returns gaps left by non-overlapping retained fragments."""
  cursor = start_datetime
  missing_windows = []
  for fragment in sorted(covered_fragments, key=lambda item: item["start"]):
    if fragment["start"] > cursor:
      missing_windows.append((cursor, fragment["start"]))
    cursor = max(cursor, fragment["end_exclusive"])
  if cursor < end_datetime_exclusive:
    missing_windows.append((cursor, end_datetime_exclusive))
  return missing_windows


def _daily_windows(
    windows: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
  """Splits date-aligned windows into at-most-daily intervals."""
  daily_windows = []
  for window_start, window_end in windows:
    cursor = window_start
    while cursor < window_end:
      next_midnight = datetime.combine(
          cursor.date() + timedelta(days=1),
          datetime.min.time(),
      )
      next_cursor = min(window_end, next_midnight)
      daily_windows.append((cursor, next_cursor))
      cursor = next_cursor
  return daily_windows


def _realign_change_status_collection(
    collection: dict[str, Any],
    old_window: dict[str, str] | None,
    new_window: dict[str, str] | None,
    query_builder: Callable[[datetime, datetime], str],
    customer_id: str,
    login_customer_id: str | None,
    max_queries: int,
    columns: list[str],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
  """Realigns collected status fragments after account retention advances."""
  if old_window == new_window:
    return collection, collection["partitioning"]

  query_count = collection["query_count"]
  partitioning = collection["partitioning"]
  fragments = collection.get("fragments")
  if new_window is None:
    _remove_collection_fragments(collection)
    return (
        {
            "fragment_paths": [],
            "fragments": [],
            "row_count": 0,
            "query_count": query_count,
            "complete": True,
            "unresolved_windows": [],
            "partitioning": None,
        },
        None,
    )

  new_start, new_end = _date_range_datetimes(
      new_window["start_date"],
      new_window["end_date"],
  )
  if partitioning is None:
    _, partitioning = _status_partition_windows(
        new_start,
        new_end,
        max_queries,
    )
  retained_fragments = []
  if fragments is not None:
    for fragment in fragments:
      if (
          fragment["start"] >= new_start
          and fragment["end_exclusive"] <= new_end
      ):
        retained_fragments.append(fragment)
      else:
        _remove_temp_file(fragment["fragment_path"])
  else:
    _remove_collection_fragments(collection)

  missing_windows = _missing_datetime_windows(
      new_start,
      new_end,
      retained_fragments,
  )
  remaining_queries = max_queries - query_count
  old_unresolved_by_window = {
      (item["start_date_time"], item["end_date_time_exclusive"]): item
      for item in collection["unresolved_windows"]
  }
  unresolved_windows = []
  for fragment in retained_fragments:
    key = (
        _format_datetime(fragment["start"]),
        _format_datetime(fragment["end_exclusive"]),
    )
    if key in old_unresolved_by_window:
      unresolved_windows.append(old_unresolved_by_window[key])

  daily_missing_windows = _daily_windows(missing_windows)
  queried_daily_windows = True
  initial_windows = daily_missing_windows
  if len(initial_windows) > remaining_queries:
    queried_daily_windows = False
    initial_windows = missing_windows
  if len(initial_windows) > remaining_queries and remaining_queries > 0:
    for fragment in retained_fragments:
      _remove_temp_file(fragment["fragment_path"])
    retained_fragments = []
    unresolved_windows = []
    missing_windows = [(new_start, new_end)]
    initial_windows = missing_windows

  new_collection = None
  if initial_windows and remaining_queries > 0:
    try:
      new_collection = _collect_after_retention_refresh(
          "change_status",
          query_builder,
          customer_id,
          new_start,
          new_end,
          login_customer_id,
          remaining_queries,
          columns,
          initial_windows=initial_windows,
      )
    except Exception:
      for fragment in retained_fragments:
        _remove_temp_file(fragment["fragment_path"])
      raise
    query_count += new_collection["query_count"]
    retained_fragments.extend(new_collection["fragments"])
    unresolved_windows.extend(new_collection["unresolved_windows"])
  elif missing_windows:
    queried_daily_windows = False
    for window_start, window_end in missing_windows:
      unresolved_windows.append(
          {
              "start_date_time": _format_datetime(window_start),
              "end_date_time_exclusive": _format_datetime(window_end),
              "reason": "retention_advanced_after_query_budget_exhausted",
              "returned_count": 0,
          }
      )

  retained_fragments.sort(key=lambda item: item["start"])
  total_days = (new_end.date() - new_start.date()).days
  daily_partitioning_complete = bool(
      partitioning
      and partitioning["daily_partitioning_complete"]
      and queried_daily_windows
      and not any(
          item["reason"] == "retention_advanced_after_query_budget_exhausted"
          for item in unresolved_windows
      )
  )
  if partitioning is not None:
    partitioning = dict(partitioning)
    partitioning.update(
        {
            "strategy": (
                "retention_realigned_daily"
                if daily_partitioning_complete
                else "retention_realigned_with_remaining_budget"
            ),
            "requested_days": total_days,
            "window_count": (
                total_days
                if daily_partitioning_complete
                else len(retained_fragments)
            ),
            "window_days": [1] * total_days
            if daily_partitioning_complete
            else [],
            "daily_partitioning_complete": daily_partitioning_complete,
            "retention_realigned": True,
        }
    )

  result = {
      "fragment_paths": [
          fragment["fragment_path"] for fragment in retained_fragments
      ],
      "fragments": retained_fragments,
      "row_count": sum(
          fragment["row_count"] for fragment in retained_fragments
      ),
      "query_count": query_count,
      "complete": not unresolved_windows,
      "unresolved_windows": unresolved_windows,
      "partitioning": partitioning,
  }
  return result, partitioning


def _write_change_export(
    collection: dict[str, Any],
    window: dict[str, str] | None,
    columns: list[str],
) -> dict[str, Any]:
  file_path, output_columns, bytes_written = merge_temp_csv_files(
      collection["fragment_paths"],
      columns,
  )
  return {
      "file_path": file_path,
      "row_count": collection["row_count"],
      "bytes_written": bytes_written,
      "columns": output_columns,
      "window": window,
      "complete": collection["complete"],
      "query_count": collection["query_count"],
      "unresolved_windows": collection["unresolved_windows"],
  }


def _build_change_page_response(
    item_key: str,
    page: dict[str, Any],
    limit: int,
) -> dict[str, Any]:
  result = build_paginated_list_response(
      item_key,
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )
  if page["total_results_count"] >= _CHANGE_HISTORY_RESULT_CAP:
    result["truncated"] = True
    result["api_result_cap"] = _CHANGE_HISTORY_RESULT_CAP
    result["complete_inline"] = False
  return result


def _empty_source_page_response(
    source: _HistorySourceSpec,
    limit: int,
) -> dict[str, Any]:
  return build_paginated_list_response(
      source.item_key,
      [],
      total_count=0,
      page_size=limit,
      next_page_token=None,
  )


def _run_source_page_plan(
    plan: _SourcePagePlan,
    *,
    customer_id: str,
    login_customer_id: str | None,
    limit: int,
    operation_name: str,
    execute: Callable[[_SourcePagePlan], dict[str, Any]],
) -> _SourcePageRead:
  """Executes one source plan with one account-day refresh and replan."""
  try:
    response = execute(plan)
  except ToolError as exc:
    if not _is_start_date_too_old_error(exc):
      raise
    if plan.retention_mode == "continuation":
      raise _source_retention_retry_error(
          plan.source,
          operation_name,
      ) from exc

    retry_snapshot = _account_snapshot(customer_id, login_customer_id)
    if retry_snapshot.today <= plan.request.snapshot.today:
      raise _source_retention_retry_error(
          plan.source,
          operation_name,
      ) from exc
    retry_request = plan.request.advance(retry_snapshot)
    try:
      retry_plan = _source_page_plan(
          retry_request,
          plan.source,
          plan.retention_mode,
      )
    except ToolError as planning_exc:
      raise _source_retention_retry_error(
          plan.source,
          operation_name,
      ) from planning_exc
    if retry_plan is None:
      return _SourcePageRead(
          response=_empty_source_page_response(plan.source, limit),
          plan=None,
          request=retry_request,
          retention_refreshed=True,
      )
    try:
      response = execute(retry_plan)
    except ToolError as retry_exc:
      if _is_start_date_too_old_error(retry_exc):
        raise _source_retention_retry_error(
            plan.source,
            operation_name,
        ) from retry_exc
      raise
    return _SourcePageRead(
        response=response,
        plan=retry_plan,
        request=retry_request,
        retention_refreshed=True,
    )
  return _SourcePageRead(
      response=response,
      plan=plan,
      request=plan.request,
      retention_refreshed=False,
  )


def _decode_change_page_token(
    page_token: str | None,
) -> tuple[str | None, str | None, str | None]:
  """Extracts a snapshot token and its original resolved date bounds."""
  if page_token is None or "|" not in page_token:
    return page_token, None, None
  parts = page_token.split("|")
  if len(parts) != 3:
    raise ToolError("Invalid page_token.")
  raw_token, start_date, end_date = parts
  if not raw_token:
    raise ToolError("Invalid page_token.")
  start_day = _parse_date(start_date, "page_token")
  end_day = _parse_date(end_date, "page_token")
  if start_day > end_day:
    raise ToolError("Invalid page_token.")
  return raw_token, start_day.isoformat(), end_day.isoformat()


def _bind_change_page_token(
    page_token: str | None,
    start_date: str,
    end_date: str,
) -> str | None:
  """Binds a continuation token to the exact query date snapshot."""
  if page_token is None:
    return None
  return f"{page_token}|{start_date}|{end_date}"


def _resolve_bound_page_dates(
    start_date: str | None,
    end_date: str | None,
    bound_start_date: str | None,
    bound_end_date: str | None,
) -> tuple[str | None, str | None]:
  """Restores omitted continuation dates and rejects conflicting bounds."""
  if bound_start_date is None or bound_end_date is None:
    return start_date, end_date
  if start_date is not None and _parse_date(
      start_date, "start_date"
  ).isoformat() != (bound_start_date):
    raise ToolError(
        "page_token is bound to a different start_date. Use the resolved "
        "continuation arguments from the previous response."
    )
  if end_date is not None and _parse_date(
      end_date, "end_date"
  ).isoformat() != (bound_end_date):
    raise ToolError(
        "page_token is bound to a different end_date. Use the resolved "
        "continuation arguments from the previous response."
    )
  return bound_start_date, bound_end_date


def _empty_change_events_response(limit: int) -> dict[str, Any]:
  return build_paginated_list_response(
      "change_events",
      [],
      total_count=0,
      page_size=limit,
      next_page_token=None,
  )


def _empty_change_statuses_response(limit: int) -> dict[str, Any]:
  return build_paginated_list_response(
      "change_statuses",
      [],
      total_count=0,
      page_size=limit,
      next_page_token=None,
  )


def _preview_continuation_guidance(
    statuses: dict[str, Any],
    recent_events: dict[str, Any],
    *,
    customer_id: str,
    status_window: dict[str, str] | None,
    event_window: dict[str, str] | None,
    status_resource_types: list[str],
    event_resource_types: list[str],
    limit: int,
    login_customer_id: str | None,
    scope: dict[str, str] | None = None,
    include_values: bool = False,
) -> dict[str, Any]:
  """Builds explicit next-call guidance for bounded history previews."""
  scope = scope or {}
  guidance = {}
  status_token = statuses.get("next_page_token")
  status_shared_omission = bool(statuses.get("shared_inline_omitted_count"))
  status_at_cap = bool(statuses.get("api_result_cap")) or (
      statuses.get("truncated")
      and not status_token
      and not status_shared_omission
  )
  if status_shared_omission:
    export_call = statuses.get("bulk_export_call") or {
        "tool": "export_change_history_csv",
        "arguments": {
            "customer_id": customer_id,
            "resource_types": status_resource_types,
            "start_date": status_window["start_date"]
            if status_window
            else None,
            "end_date": status_window["end_date"] if status_window else None,
            "include_recent_events": False,
            "login_customer_id": login_customer_id,
        },
    }
    guidance["change_status"] = {
        **export_call,
        "instruction": (
            "The shared response budget omitted rows from this source page, "
            "so a later-page token would skip data. Call the exact export "
            "above instead."
        ),
    }
  elif status_at_cap:
    export_call = statuses.get("bulk_export_call") or {
        "tool": "export_change_history_csv",
        "arguments": {
            "customer_id": customer_id,
            "resource_types": status_resource_types,
            "start_date": status_window["start_date"]
            if status_window
            else None,
            "end_date": status_window["end_date"] if status_window else None,
            "include_recent_events": False,
            "login_customer_id": login_customer_id,
        },
    }
    guidance["change_status"] = {
        **export_call,
        "instruction": (
            "The preview reached Google's result cap; call "
            "export_change_history_csv with the arguments exactly as shown. "
            "Do not page through the known-incomplete capped snapshot."
        ),
    }
  elif status_token and status_window:
    arguments = {
        "customer_id": customer_id,
        "resource_types": status_resource_types,
        "start_date": status_window["start_date"],
        "end_date": status_window["end_date"],
        "limit": limit,
        "page_token": status_token,
        "login_customer_id": login_customer_id,
    }
    guidance["change_status"] = {
        "tool": "list_change_statuses",
        "page_token": status_token,
        "arguments": arguments,
        "instruction": (
            "Call list_change_statuses with the arguments exactly as shown."
        ),
    }

  event_token = recent_events.get("next_page_token")
  event_shared_omission = bool(
      recent_events.get("shared_inline_omitted_count")
  )
  event_at_cap = bool(recent_events.get("api_result_cap")) or (
      recent_events.get("truncated")
      and not event_token
      and not event_shared_omission
  )
  if event_shared_omission:
    export_call = recent_events.get("bulk_export_call") or {
        "tool": "export_change_history_csv",
        "arguments": {
            "customer_id": customer_id,
            "resource_types": event_resource_types,
            "start_date": event_window["start_date"] if event_window else None,
            "end_date": event_window["end_date"] if event_window else None,
            "include_recent_events": True,
            "login_customer_id": login_customer_id,
        },
    }
    guidance["change_event"] = {
        **export_call,
        "instruction": (
            "The shared response budget omitted rows from this source page, "
            "so a later-page token would skip data. Call the exact export "
            "above instead."
        ),
    }
  elif event_at_cap:
    export_call = recent_events.get("bulk_export_call") or {
        "tool": "export_change_history_csv",
        "arguments": {
            "customer_id": customer_id,
            "resource_types": event_resource_types,
            "start_date": event_window["start_date"] if event_window else None,
            "end_date": event_window["end_date"] if event_window else None,
            "include_recent_events": True,
            "login_customer_id": login_customer_id,
        },
    }
    guidance["change_event"] = {
        **export_call,
        "instruction": (
            "The preview reached Google's result cap; call "
            "export_change_history_csv with the arguments exactly as shown. "
            "Do not page through the known-incomplete capped snapshot."
        ),
    }
  elif event_token and event_window:
    arguments = {
        "customer_id": customer_id,
        "change_resource_types": event_resource_types,
        "start_date": event_window["start_date"],
        "end_date": event_window["end_date"],
        "limit": limit,
        "page_token": event_token,
        "login_customer_id": login_customer_id,
    }
    guidance["change_event"] = {
        "tool": "list_change_events",
        "page_token": event_token,
        "arguments": arguments,
        "instruction": (
            "Call list_change_events with the arguments exactly as shown."
        ),
    }
  for call in guidance.values():
    if call["tool"] in {
        "list_change_statuses",
        "list_change_events",
        "export_change_history_csv",
    }:
      call["arguments"].update(scope)
      if call["tool"] == "list_change_events" and include_values:
        call["arguments"]["include_values"] = True
  return guidance


def _change_status_coverage(
    start_date: str,
    end_date: str,
    status_window_used: dict[str, str] | None,
) -> dict[str, Any]:
  """Builds compact coverage metadata for change_status."""
  coverage = {
      "available": status_window_used is not None,
      "window": status_window_used,
      "full_requested_range_covered": status_window_used
      == {"start_date": start_date, "end_date": end_date},
      "lookback_days": _CHANGE_STATUS_MAX_LOOKBACK_DAYS,
      "api_result_cap": _CHANGE_HISTORY_RESULT_CAP,
  }
  if status_window_used is None:
    coverage["reason"] = (
        "The requested range does not overlap the Google Ads "
        "change_status lookback window."
    )
    return coverage

  if status_window_used["start_date"] > start_date:
    coverage.update(
        {
            "start_date_clamped": True,
            "requested_start_date": start_date,
            "effective_start_date": status_window_used["start_date"],
        }
    )
  if status_window_used["end_date"] < end_date:
    coverage.update(
        {
            "end_date_clamped": True,
            "requested_end_date": end_date,
            "effective_end_date": status_window_used["end_date"],
        }
    )
  if not coverage["full_requested_range_covered"]:
    coverage["reason"] = (
        "Change status is only available for the last "
        f"{_CHANGE_STATUS_MAX_LOOKBACK_DAYS} days."
    )
  return coverage


def _unavailable_change_event_window(
    start_date: str,
    end_date: str,
    event_start_date: str,
) -> dict[str, str] | None:
  """Returns the older requested range not exposed by change_event."""
  if start_date >= event_start_date:
    return None

  last_unavailable_day = (
      date.fromisoformat(event_start_date) - timedelta(days=1)
  ).isoformat()
  unavailable_end = min(end_date, last_unavailable_day)
  if start_date > unavailable_end:
    return None
  return {"start_date": start_date, "end_date": unavailable_end}


def _change_event_coverage(
    start_date: str,
    end_date: str,
    event_window_used: dict[str, str] | None,
    include_recent_events: bool,
    today: date,
) -> dict[str, Any]:
  """Builds compact coverage metadata for extended change history."""
  oldest_event_start = _oldest_change_event_start(today)
  coverage = {
      "available": event_window_used is not None,
      "window": event_window_used,
      "full_requested_range_covered": event_window_used
      == {"start_date": start_date, "end_date": end_date},
      "lookback_days": _CHANGE_EVENT_MAX_LOOKBACK_DAYS,
      "api_result_cap": _CHANGE_HISTORY_RESULT_CAP,
  }
  if event_window_used and event_window_used["start_date"] > start_date:
    coverage.update(
        {
            "start_date_clamped": True,
            "requested_start_date": start_date,
            "effective_start_date": event_window_used["start_date"],
        }
    )
  if event_window_used and event_window_used["end_date"] < end_date:
    coverage.update(
        {
            "end_date_clamped": True,
            "requested_end_date": end_date,
            "effective_end_date": event_window_used["end_date"],
        }
    )

  unavailable_window = _unavailable_change_event_window(
      start_date,
      end_date,
      max(start_date, oldest_event_start),
  )
  if unavailable_window:
    coverage["unavailable_window"] = unavailable_window

  if not include_recent_events:
    coverage["reason"] = "include_recent_events is false."
  elif event_window_used is None:
    coverage["reason"] = (
        "The requested range does not overlap the Google Ads "
        "change_event lookback window."
    )
  elif unavailable_window:
    coverage["reason"] = (
        "Older granular change_event rows are unavailable from Google Ads; "
        "use change_status rows for that slice."
    )
  elif event_window_used and event_window_used["end_date"] < end_date:
    coverage["reason"] = (
        "Future granular change_event rows are unavailable from Google Ads."
    )
  return coverage


def _apply_resource_type_coverage(
    coverage: dict[str, Any],
    resource_type_coverage: dict[str, Any],
    resource_name: str,
) -> dict[str, Any]:
  """Marks date coverage unavailable when a filtered resource cannot query."""
  source_coverage = resource_type_coverage[resource_name]
  if (
      not resource_type_coverage["filter_applied"]
      or not source_coverage["query_skipped"]
  ):
    return coverage

  coverage = dict(coverage)
  coverage.update(
      {
          "available": False,
          "full_requested_range_covered": False,
          "query_skipped_for_resource_types": True,
          "reason": (
              f"{resource_name} does not support any requested resource_types; "
              "the query was skipped instead of sending an invalid enum."
          ),
      }
  )
  return coverage


def _execute_change_status_page(
    plan: _SourcePagePlan,
    *,
    customer_id: str,
    resource_types: list[str],
    limit: int,
    page_token: str | None,
    login_customer_id: str | None,
    scope: dict[str, str] | None = None,
) -> dict[str, Any]:
  """Executes one already-resolved change_status page plan."""
  scope = scope or {}
  where_conditions = _datetime_range_conditions(
      "change_status.last_change_date_time",
      plan.start_date,
      plan.end_date,
  )
  if resource_types:
    where_conditions.append(
        "change_status.resource_type IN "
        f"({quote_enum_values(resource_types)})"
    )
  where_conditions.extend(
      _scope_conditions("change_status", customer_id, scope)
  )
  query = f"""
      SELECT
        {", ".join(_CHANGE_STATUS_EXPORT_FIELDS)}
      FROM change_status
      {build_where_clause(where_conditions)}
      ORDER BY change_status.last_change_date_time DESC
      LIMIT {_CHANGE_HISTORY_RESULT_CAP}
  """
  page = run_gaql_query_page(
      query=query,
      customer_id=customer_id,
      page_size=limit,
      page_token=page_token,
      login_customer_id=login_customer_id,
  )
  result = _build_change_page_response("change_statuses", page, limit)
  result["next_page_token"] = _bind_change_page_token(
      result.get("next_page_token"),
      plan.start_date,
      plan.end_date,
  )
  result["account_time_zone"] = plan.request.snapshot.time_zone
  result["account_today"] = plan.request.snapshot.today.isoformat()
  result["resolved_date_range"] = {
      "start_date": plan.start_date,
      "end_date": plan.end_date,
  }
  if result.get("api_result_cap"):
    result.update(
        {
            "next_page_token": None,
            "has_more": False,
            "pagination_suppressed": True,
            "pagination_suppressed_reason": (
                "Google's 10,000-row result cap makes this snapshot "
                "incomplete. Paging it could skip changes; use "
                "bulk_export_call instead."
            ),
        }
    )
    result["bulk_export_call"] = {
        "tool": "export_change_history_csv",
        "arguments": {
            "customer_id": customer_id,
            **scope,
            "resource_types": resource_types,
            "start_date": plan.start_date,
            "end_date": plan.end_date,
            "include_recent_events": False,
            "login_customer_id": login_customer_id,
        },
    }
    result["bulk_export_note"] = (
        "The inline snapshot reached Google's 10,000-row query cap. Use the "
        "change-history exporter above; it subdivides capped windows instead "
        "of exporting the incomplete capped snapshot."
    )
  if result["next_page_token"]:
    result["continuation"] = {
        "tool": "list_change_statuses",
        "arguments": {
            "customer_id": customer_id,
            **scope,
            "resource_types": resource_types,
            "start_date": plan.start_date,
            "end_date": plan.end_date,
            "limit": limit,
            "page_token": result["next_page_token"],
            "login_customer_id": login_customer_id,
        },
    }
  if scope:
    result["entity_scope"] = _entity_scope(scope)
  return result


def _execute_change_event_page(
    plan: _SourcePagePlan,
    *,
    customer_id: str,
    resource_change_operations: list[str],
    change_resource_types: list[str],
    limit: int,
    page_token: str | None,
    login_customer_id: str | None,
    query_metadata: dict[str, Any] | None = None,
    scope: dict[str, str] | None = None,
    include_values: bool = False,
) -> dict[str, Any]:
  """Executes one already-resolved change_event page plan."""
  scope = scope or {}
  where_conditions = _datetime_range_conditions(
      "change_event.change_date_time",
      plan.start_date,
      plan.end_date,
  )
  if resource_change_operations:
    where_conditions.append(
        "change_event.resource_change_operation IN "
        f"({quote_enum_values(resource_change_operations)})"
    )
  if change_resource_types:
    where_conditions.append(
        "change_event.change_resource_type IN "
        f"({quote_enum_values(change_resource_types)})"
    )
  where_conditions.extend(
      _scope_conditions("change_event", customer_id, scope)
  )
  select_fields = [
      field
      for field in _CHANGE_EVENT_EXPORT_FIELDS
      if include_values
      or field
      not in {"change_event.old_resource", "change_event.new_resource"}
  ]
  query = f"""
      SELECT
        {", ".join(select_fields)}
      FROM change_event
      {build_where_clause(where_conditions)}
      ORDER BY change_event.change_date_time DESC
      LIMIT {_CHANGE_HISTORY_RESULT_CAP}
  """
  page = run_gaql_query_page(
      query=query,
      customer_id=customer_id,
      page_size=limit,
      page_token=page_token,
      login_customer_id=login_customer_id,
      **({"query_metadata": query_metadata} if query_metadata else {}),
  )
  if include_values:
    page = {
        **page,
        "rows": [_compact_change_values(row) for row in page["rows"]],
    }
  result = _build_change_page_response("change_events", page, limit)
  if include_values:
    result["values_note"] = (
        "field_changes contains only Google-reported changed_fields; a missing "
        "snapshot value is marked unavailable, not inferred. Exact exports "
        "retain raw old_resource/new_resource snapshots. Large events remain "
        "atomic and may require the export hand-off."
    )
  if query_metadata:
    result.update(query_metadata)
  result["next_page_token"] = _bind_change_page_token(
      result.get("next_page_token"),
      plan.start_date,
      plan.end_date,
  )
  result["account_time_zone"] = plan.request.snapshot.time_zone
  result["account_today"] = plan.request.snapshot.today.isoformat()
  result["resolved_date_range"] = {
      "start_date": plan.start_date,
      "end_date": plan.end_date,
  }
  if result.get("api_result_cap"):
    result.update(
        {
            "next_page_token": None,
            "has_more": False,
            "pagination_suppressed": True,
            "pagination_suppressed_reason": (
                "Google's 10,000-row result cap makes this snapshot "
                "incomplete. Paging it could skip changes; use "
                "bulk_export_call instead."
            ),
        }
    )
    result["bulk_export_call"] = {
        "tool": "export_change_history_csv",
        "arguments": {
            "customer_id": customer_id,
            **scope,
            "resource_types": change_resource_types,
            "resource_change_operations": resource_change_operations,
            "start_date": plan.start_date,
            "end_date": plan.end_date,
            "include_recent_events": True,
            "login_customer_id": login_customer_id,
        },
    }
    result["bulk_export_note"] = (
        "The inline snapshot reached Google's 10,000-row query cap. Use the "
        "change-history exporter above; it subdivides capped windows instead "
        "of exporting the incomplete capped snapshot."
    )
  if result["next_page_token"]:
    result["continuation"] = {
        "tool": "list_change_events",
        "arguments": {
            **({"include_values": True} if include_values else {}),
            "customer_id": customer_id,
            **scope,
            "resource_change_operations": resource_change_operations,
            "change_resource_types": change_resource_types,
            "start_date": plan.start_date,
            "end_date": plan.end_date,
            "limit": limit,
            "page_token": result["next_page_token"],
            "login_customer_id": login_customer_id,
            **(
                {"retention_policy": query_metadata["retention"]["policy"]}
                if query_metadata
                else {}
            ),
        },
    }
  if scope:
    result["entity_scope"] = _entity_scope(scope)
  return result


change_tool = ads_read_tool(mcp, tags={"changes", "audit"})
change_export_tool = local_write_tool(
    mcp,
    tags={"changes", "audit", "export"},
)


@change_tool
def list_change_statuses(
    customer_id: str,
    resource_types: list[str] | str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 100,
    page_token: str | None = None,
    login_customer_id: str | None = None,
    campaign_id: str | None = None,
    ad_group_id: str | None = None,
) -> dict[str, Any]:
  """Lists changed resources from change_status.

  Args:
      customer_id: Google Ads customer ID.
      resource_types: Optional resource types such as CAMPAIGN or AD_GROUP.
      start_date: Inclusive YYYY-MM-DD start date. Defaults to 7 days ago.
      end_date: Inclusive YYYY-MM-DD end date. Defaults to today in the
          Google Ads customer's timezone.
      limit: Maximum number of rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.
      campaign_id: Optional campaign ID. Returns only rows Google
          associates with that campaign; account-level shared changes may
          have no campaign association.
      ad_group_id: Optional ad-group ID; combined with campaign_id using AND.

  Returns:
      A dict containing change status rows plus completeness metadata.
  """
  validate_limit(limit)
  scope = _scope_arguments(campaign_id, ad_group_id)
  resource_types = normalize_list_arg(resource_types, "resource_types")
  delegated_plan = _DELEGATED_SOURCE_PLAN.get()
  if delegated_plan is not None:
    if delegated_plan.source != _CHANGE_STATUS_SOURCE:
      raise RuntimeError("Delegated change-history source plan mismatch.")
    return _execute_change_status_page(
        delegated_plan,
        customer_id=customer_id,
        resource_types=resource_types,
        limit=limit,
        page_token=page_token,
        login_customer_id=login_customer_id,
        scope=scope,
    )

  page_token, bound_start_date, bound_end_date = _decode_change_page_token(
      page_token
  )
  start_date, end_date = _resolve_bound_page_dates(
      start_date,
      end_date,
      bound_start_date,
      bound_end_date,
  )
  snapshot = _account_snapshot(
      customer_id,
      login_customer_id,
  )
  request = _HistoryDateIntent(
      start_date=start_date,
      end_date=end_date,
      default_days_back=7,
  ).resolve(snapshot)
  plan = _source_page_plan(
      request,
      _CHANGE_STATUS_SOURCE,
      "continuation" if page_token else "strict",
  )
  assert plan is not None
  read = _run_source_page_plan(
      plan,
      customer_id=customer_id,
      login_customer_id=login_customer_id,
      limit=limit,
      operation_name="list_change_statuses",
      execute=lambda source_plan: _execute_change_status_page(
          source_plan,
          customer_id=customer_id,
          resource_types=resource_types,
          limit=limit,
          page_token=page_token,
          login_customer_id=login_customer_id,
          scope=scope,
      ),
  )
  result = read.response
  if read.retention_refreshed and read.plan is not None:
    refreshed_today = read.plan.request.snapshot.today.isoformat()
    result["retention_refresh_note"] = (
        "change_status retention advanced during list_change_statuses; its "
        f"window was recomputed for {refreshed_today}."
    )
  return result


@change_tool
def list_change_events(
    customer_id: str,
    resource_change_operations: list[str] | str | None = None,
    change_resource_types: (
        list[ChangeEventResourceType] | SkipJsonSchema[str] | None
    ) = None,
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 100,
    page_token: str | None = None,
    login_customer_id: str | None = None,
    lookback_days: StrictInt | None = None,
    retention_policy: _history.RetentionPolicy = "error",
    campaign_id: str | None = None,
    ad_group_id: str | None = None,
    include_values: bool = False,
) -> dict[str, Any]:
  """Lists granular changes from change_event.

  Args:
      customer_id: Google Ads customer ID.
      resource_change_operations: Optional operations such as CREATE,
          UPDATE, or REMOVE.
      change_resource_types: Optional changed resource types.
      start_date: Inclusive YYYY-MM-DD start date. Defaults to 7 days ago.
          Google Ads only exposes change_event for the last 30 days.
      end_date: Inclusive YYYY-MM-DD end date. Defaults to today in the
          Google Ads customer's timezone.
      limit: Maximum number of rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.
      lookback_days: Optional inclusive relative window ending today in the
          Google Ads customer's timezone. Values above 30 are clamped to 30.
          Cannot be combined with explicit dates. Repeat it with the
          server-issued page_token when requesting the next page.
      retention_policy: error rejects explicit dates outside retained history.
          clamp intersects them with the last 30 account-local days and returns
          requested/applied/unavailable ranges. An empty intersection returns
          no events, never a different period. Repeat this policy on subsequent
          pages; their original account calendar and coverage stay frozen.
      campaign_id: Optional campaign ID. Returns only rows Google
          associates with that campaign; account-level shared changes may
          have no campaign association.
      ad_group_id: Optional ad-group ID; combined with campaign_id using AND.
      include_values: Include compact old/new values for changed fields.
          Unavailable values are marked explicitly. Full raw snapshots remain
          available through the exact export hand-off.

  Returns:
      A dict containing change event rows plus completeness metadata.
  """
  validate_limit(limit)
  scope = _scope_arguments(campaign_id, ad_group_id)
  _history.validate_retention_policy(retention_policy)
  resource_change_operations = normalize_list_arg(
      resource_change_operations,
      "resource_change_operations",
  )
  change_resource_types = _normalize_change_event_resource_types(
      change_resource_types,
  )
  applied_lookback_days = _applied_change_event_lookback_days(
      lookback_days,
      start_date=start_date,
      end_date=end_date,
  )
  delegated_plan = _DELEGATED_SOURCE_PLAN.get()
  if delegated_plan is not None:
    if delegated_plan.source != _CHANGE_EVENT_SOURCE:
      raise RuntimeError("Delegated change-history source plan mismatch.")
    return _execute_change_event_page(
        delegated_plan,
        customer_id=customer_id,
        resource_change_operations=resource_change_operations,
        change_resource_types=change_resource_types,
        limit=limit,
        page_token=page_token,
        login_customer_id=login_customer_id,
        scope=scope,
        include_values=include_values,
    )

  page_token, bound_start_date, bound_end_date = _decode_change_page_token(
      page_token
  )
  captured_metadata = get_gaql_page_metadata(page_token) if page_token else {}
  if "retention" in captured_metadata:
    if retention_policy != captured_metadata["retention"]["policy"]:
      raise ToolError(
          "page_token is bound to a different retention_policy. "
          "Reuse the original policy."
      )
    requested = captured_metadata["retention"]["requested_range"]
    # A caller may repeat original inputs or use the explicit continuation.
    original_start = requested["start"][:10]
    original_end = (
        (datetime.fromisoformat(requested["end"]) - timedelta(days=1))
        .date()
        .isoformat()
    )
    if start_date == original_start:
      start_date = bound_start_date
    if end_date == original_end:
      end_date = bound_end_date
  _validate_change_event_lookback_page_token(
      applied_lookback_days,
      page_token,
      bound_start_date,
      bound_end_date,
  )
  start_date, end_date = _resolve_bound_page_dates(
      start_date,
      end_date,
      bound_start_date,
      bound_end_date,
  )
  snapshot = (
      _AccountSnapshot(
          date.fromisoformat(captured_metadata["account_today"]),
          captured_metadata["account_time_zone"],
      )
      if "retention" in captured_metadata
      else _account_snapshot(customer_id, login_customer_id)
  )
  request = _HistoryDateIntent(
      start_date=start_date,
      end_date=end_date,
      default_days_back=(
          applied_lookback_days - 1 if applied_lookback_days is not None else 7
      ),
  ).resolve(snapshot)
  if not page_token:
    applied, metadata = _history.plan_retention(
        _history.date_interval(request.start_date, request.end_date),
        snapshot.today,
        snapshot.time_zone,
        retention_policy,
    )
    if applied is None:
      return {
          **_empty_change_events_response(limit),
          **metadata,
          "resolved_date_range": None,
      }
  plan = _source_page_plan(
      request,
      _CHANGE_EVENT_SOURCE,
      "continuation"
      if page_token
      else "available"
      if retention_policy == "clamp"
      else "strict",
  )
  assert plan is not None

  def execute(source_plan: _SourcePagePlan) -> dict[str, Any]:
    metadata = captured_metadata
    if "retention" not in metadata:
      _, metadata = (
          _history.plan_retention(
              _history.date_interval(
                  source_plan.request.start_date, source_plan.request.end_date
              ),
              source_plan.request.snapshot.today,
              source_plan.request.snapshot.time_zone,
              retention_policy,
          )
          if not page_token
          else (None, {})
      )
    return _execute_change_event_page(
        source_plan,
        customer_id=customer_id,
        resource_change_operations=resource_change_operations,
        change_resource_types=change_resource_types,
        limit=limit,
        page_token=page_token,
        login_customer_id=login_customer_id,
        query_metadata=metadata,
        scope=scope,
        include_values=include_values,
    )

  read = _run_source_page_plan(
      plan,
      customer_id=customer_id,
      login_customer_id=login_customer_id,
      limit=limit,
      operation_name="list_change_events",
      execute=execute,
  )
  result = read.response
  if read.retention_refreshed:
    if read.plan is None:
      _, metadata = _history.plan_retention(
          _history.date_interval(
              read.request.start_date, read.request.end_date
          ),
          read.request.snapshot.today,
          read.request.snapshot.time_zone,
          retention_policy,
      )
      result.update(metadata)
      result["resolved_date_range"] = None
    result["retention_refreshed"] = True
    result["retention_refresh_note"] = (
        "change_event retention advanced during list_change_events; its window "
        f"was recomputed for {read.request.snapshot.today.isoformat()}."
    )
  if applied_lookback_days is not None:
    result["requested_lookback_days"] = lookback_days
    result["applied_lookback_days"] = applied_lookback_days
    result["lookback_days_clamped"] = lookback_days != applied_lookback_days
  return finalize_bounded_response(result, ("change_events",))


@change_export_tool
def export_change_history_csv(
    customer_id: str,
    resource_types: list[str] | str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    include_recent_events: bool = True,
    max_queries_per_resource: int = _DEFAULT_EXPORT_QUERY_BUDGET,
    login_customer_id: str | None = None,
    resource_change_operations: list[str] | str | None = None,
    campaign_id: str | None = None,
    ad_group_id: str | None = None,
) -> dict[str, Any]:
  """Exports maximum manageable history across available retention windows.

  For a full, all, or maximum-history request, omit start_date and end_date.
  The export then covers 90 inclusive days of change_status rather than
  limiting the whole result to change_event's 30-day retention. Granular
  change_event data overlays the most recent 30 inclusive days. Explicit date
  bounds are respected wherever Google retains the data. Change status is
  partitioned daily when the query budget permits, exposing the latest status
  per resource per day rather than claiming field-level event completeness.
  Queries that reach Google's 10,000-row cap are repeatedly split into smaller
  time windows. The response remains compact by returning file paths and
  coverage metadata instead of rows.

  Args:
      customer_id: Google Ads customer ID.
      resource_types: Optional resource types such as CAMPAIGN or AD_GROUP.
      start_date: Inclusive YYYY-MM-DD start date. Defaults to the oldest
          available change_status date.
      end_date: Inclusive YYYY-MM-DD end date. Defaults to today in the
          Google Ads customer's timezone.
      include_recent_events: Whether to export granular change_event rows,
          including old and new resource snapshots where Google exposes them.
      max_queries_per_resource: Safety budget applied separately to
          change_status and change_event. Increase or use a narrower range if
          unresolved windows are reported.
      login_customer_id: Optional manager account ID.
      resource_change_operations: Optional CREATE, UPDATE, or REMOVE filter
          for granular change_event rows. change_status has no operation field
          and is unaffected by this filter.
      campaign_id: Optional campaign ID. Returns only rows Google
          associates with that campaign; account-level shared changes may
          have no campaign association.
      ad_group_id: Optional ad-group ID; combined with campaign_id using AND.

  Returns:
      A compact dict with CSV paths, row counts, query counts, and explicit
      completeness metadata for both Google Ads change resources.
  """
  _validate_query_budget(max_queries_per_resource)
  scope = _scope_arguments(campaign_id, ad_group_id)
  start_date_omitted = start_date is None
  end_date_omitted = end_date is None
  account_today, account_time_zone = _account_today(
      customer_id,
      login_customer_id,
  )
  start_date, end_date = _resolve_date_range(
      start_date,
      end_date,
      89,
      account_today,
  )
  retention_refresh_notes = []
  status_resource_types, event_resource_types, resource_type_coverage = (
      _partition_resource_types(resource_types)
  )
  resource_change_operations = normalize_list_arg(
      resource_change_operations,
      "resource_change_operations",
  )
  resource_filter_applied = resource_type_coverage["filter_applied"]

  status_today, account_time_zone = _account_today(
      customer_id,
      login_customer_id,
  )
  if status_today > account_today:
    start_date, end_date = _refresh_omitted_date_bounds(
        start_date,
        end_date,
        start_date_omitted=start_date_omitted,
        end_date_omitted=end_date_omitted,
        today=status_today,
    )
    retention_refresh_notes.append(
        "change_status retention advanced before its export phase; its window "
        f"was recomputed for {status_today.isoformat()}."
    )
  account_today = max(account_today, status_today)
  status_window = _available_date_window(
      start_date,
      end_date,
      _oldest_change_status_start(status_today),
      status_today,
  )
  status_partitioning = None

  def _status_query(window_start: datetime, window_end: datetime) -> str:
    return _build_export_query(
        _CHANGE_STATUS_EXPORT_FIELDS,
        "change_status",
        "change_status.last_change_date_time",
        "change_status.resource_type",
        status_resource_types,
        window_start,
        window_end,
        _scope_conditions("change_status", customer_id, scope),
    )

  status_query_builder = (
      _status_query
      if not resource_filter_applied or status_resource_types
      else None
  )
  if status_window and status_query_builder is not None:
    status_start, status_end = _date_range_datetimes(
        status_window["start_date"],
        status_window["end_date"],
    )
    status_windows, status_partitioning = _status_partition_windows(
        status_start,
        status_end,
        max_queries_per_resource,
    )
    status_windows.reverse()
    status_partitioning["window_days"].reverse()

    try:
      status_collection = _collect_complete_change_rows(
          status_query_builder,
          customer_id,
          status_start,
          status_end,
          login_customer_id,
          max_queries_per_resource,
          _CHANGE_STATUS_EXPORT_FIELDS,
          initial_windows=status_windows,
      )
    except ToolError as exc:
      if not _is_start_date_too_old_error(exc):
        raise
      attempted_queries = _queries_attempted_before_error(exc)
      remaining_queries = max_queries_per_resource - attempted_queries
      if remaining_queries <= 0:
        raise _retention_retry_budget_error(
            "change_status",
            attempted_queries,
            max_queries_per_resource,
        ) from exc
      retry_today, account_time_zone = _account_today(
          customer_id,
          login_customer_id,
      )
      if retry_today <= status_today:
        raise _retention_refresh_unavailable_error("change_status") from exc
      start_date, end_date = _refresh_omitted_date_bounds(
          start_date,
          end_date,
          start_date_omitted=start_date_omitted,
          end_date_omitted=end_date_omitted,
          today=retry_today,
      )
      account_today = max(account_today, retry_today)
      retention_refresh_notes.append(
          "change_status retention advanced during export; its window was "
          f"recomputed for {retry_today.isoformat()}."
      )
      status_today = retry_today
      status_window = _available_date_window(
          start_date,
          end_date,
          _oldest_change_status_start(status_today),
          status_today,
      )
      if status_window is None:
        status_collection = {
            "fragment_paths": [],
            "row_count": 0,
            "query_count": attempted_queries,
            "complete": True,
            "unresolved_windows": [],
        }
        status_partitioning = None
      else:
        status_start, status_end = _date_range_datetimes(
            status_window["start_date"],
            status_window["end_date"],
        )
        status_windows, status_partitioning = _status_partition_windows(
            status_start,
            status_end,
            remaining_queries,
        )
        status_windows.reverse()
        status_partitioning["window_days"].reverse()
        status_collection = _collect_after_retention_refresh(
            "change_status",
            status_query_builder,
            customer_id,
            status_start,
            status_end,
            login_customer_id,
            remaining_queries,
            _CHANGE_STATUS_EXPORT_FIELDS,
            initial_windows=status_windows,
        )
        status_collection["query_count"] += attempted_queries
    status_collection["partitioning"] = status_partitioning
  else:
    status_collection = {
        "fragment_paths": [],
        "row_count": 0,
        "query_count": 0,
        "complete": True,
        "unresolved_windows": [],
        "partitioning": status_partitioning,
    }
  event_window = None
  event_collection = None
  event_export = None
  if include_recent_events:
    event_today, account_time_zone = _account_today(
        customer_id,
        login_customer_id,
    )
    if event_today > account_today:
      start_date, end_date = _refresh_omitted_date_bounds(
          start_date,
          end_date,
          start_date_omitted=start_date_omitted,
          end_date_omitted=end_date_omitted,
          today=event_today,
      )
      retention_refresh_notes.append(
          "change_event retention advanced before its export phase; its window "
          f"was recomputed for {event_today.isoformat()}."
      )
      retained_status_window = _available_date_window(
          start_date,
          end_date,
          _oldest_change_status_start(event_today),
          event_today,
      )
      refreshed_status_window = _status_window_after_retention_refresh(
          status_window,
          retained_status_window,
          start_date_omitted=start_date_omitted,
      )
      if (
          status_query_builder is not None
          and refreshed_status_window != status_window
      ):
        status_collection, status_partitioning = (
            _realign_change_status_collection(
                status_collection,
                status_window,
                refreshed_status_window,
                status_query_builder,
                customer_id,
                login_customer_id,
                max_queries_per_resource,
                _CHANGE_STATUS_EXPORT_FIELDS,
            )
        )
      status_window = refreshed_status_window
    account_today = max(account_today, event_today)
    event_window = _available_date_window(
        start_date,
        end_date,
        _oldest_change_event_start(event_today),
        event_today,
    )
    if event_window and (not resource_filter_applied or event_resource_types):
      event_start, event_end = _date_range_datetimes(
          event_window["start_date"],
          event_window["end_date"],
      )

      def _event_query(window_start: datetime, window_end: datetime) -> str:
        event_conditions = _scope_conditions(
            "change_event", customer_id, scope
        )
        if resource_change_operations:
          event_conditions.append(
              "change_event.resource_change_operation IN "
              f"({quote_enum_values(resource_change_operations)})"
          )
        return _build_export_query(
            _CHANGE_EVENT_EXPORT_FIELDS,
            "change_event",
            "change_event.change_date_time",
            "change_event.change_resource_type",
            event_resource_types,
            window_start,
            window_end,
            event_conditions,
        )

      try:
        event_collection = _collect_complete_change_rows(
            _event_query,
            customer_id,
            event_start,
            event_end,
            login_customer_id,
            max_queries_per_resource,
            _CHANGE_EVENT_EXPORT_FIELDS,
        )
      except ToolError as exc:
        if not _is_start_date_too_old_error(exc):
          _remove_collection_fragments(status_collection)
          raise
        attempted_queries = _queries_attempted_before_error(exc)
        remaining_queries = max_queries_per_resource - attempted_queries
        if remaining_queries <= 0:
          _remove_collection_fragments(status_collection)
          raise _retention_retry_budget_error(
              "change_event",
              attempted_queries,
              max_queries_per_resource,
          ) from exc
        retry_today, account_time_zone = _account_today(
            customer_id,
            login_customer_id,
        )
        if retry_today <= event_today:
          _remove_collection_fragments(status_collection)
          raise _retention_refresh_unavailable_error("change_event") from exc
        start_date, end_date = _refresh_omitted_date_bounds(
            start_date,
            end_date,
            start_date_omitted=start_date_omitted,
            end_date_omitted=end_date_omitted,
            today=retry_today,
        )
        account_today = max(account_today, retry_today)
        retention_refresh_notes.append(
            "change_event retention advanced during export; its window was "
            f"recomputed for {retry_today.isoformat()}."
        )
        retained_status_window = _available_date_window(
            start_date,
            end_date,
            _oldest_change_status_start(retry_today),
            retry_today,
        )
        refreshed_status_window = _status_window_after_retention_refresh(
            status_window,
            retained_status_window,
            start_date_omitted=start_date_omitted,
        )
        if (
            status_query_builder is not None
            and refreshed_status_window != status_window
        ):
          status_collection, status_partitioning = (
              _realign_change_status_collection(
                  status_collection,
                  status_window,
                  refreshed_status_window,
                  status_query_builder,
                  customer_id,
                  login_customer_id,
                  max_queries_per_resource,
                  _CHANGE_STATUS_EXPORT_FIELDS,
              )
          )
        status_window = refreshed_status_window
        event_window = _available_date_window(
            start_date,
            end_date,
            _oldest_change_event_start(retry_today),
            retry_today,
        )
        if event_window is None:
          event_collection = {
              "fragment_paths": [],
              "row_count": 0,
              "query_count": attempted_queries,
              "complete": True,
              "unresolved_windows": [],
          }
        else:
          event_start, event_end = _date_range_datetimes(
              event_window["start_date"],
              event_window["end_date"],
          )
          try:
            event_collection = _collect_after_retention_refresh(
                "change_event",
                _event_query,
                customer_id,
                event_start,
                event_end,
                login_customer_id,
                remaining_queries,
                _CHANGE_EVENT_EXPORT_FIELDS,
            )
            event_collection["query_count"] += attempted_queries
          except Exception:
            _remove_collection_fragments(status_collection)
            raise
      except Exception:
        _remove_collection_fragments(status_collection)
        raise

  try:
    status_export = _write_change_export(
        status_collection,
        status_window,
        _CHANGE_STATUS_EXPORT_FIELDS,
    )
  except Exception:
    if event_collection is not None:
      _remove_collection_fragments(event_collection)
    raise
  status_export["partitioning"] = status_collection["partitioning"]
  status_export["daily_resolution_complete"] = (
      status_partitioning is None
      or status_partitioning["daily_partitioning_complete"]
  )
  if event_collection is not None:
    try:
      event_export = _write_change_export(
          event_collection,
          event_window,
          _CHANGE_EVENT_EXPORT_FIELDS,
      )
    except Exception:
      _remove_temp_file(status_export["file_path"])
      raise

  available_data_complete = (
      status_export["complete"]
      and status_export["daily_resolution_complete"]
      and (event_export is None or event_export["complete"])
  )
  status_coverage = _apply_resource_type_coverage(
      _change_status_coverage(
          start_date,
          end_date,
          status_window,
      ),
      resource_type_coverage,
      "change_status",
  )
  event_coverage = _change_event_coverage(
      start_date,
      end_date,
      event_window,
      include_recent_events,
      account_today,
  )
  if include_recent_events:
    event_coverage = _apply_resource_type_coverage(
        event_coverage,
        resource_type_coverage,
        "change_event",
    )
  status_applicable = not resource_filter_applied or bool(
      status_resource_types
  )
  event_applicable = include_recent_events and (
      not resource_filter_applied or bool(event_resource_types)
  )
  applicable_range_coverage = []
  if status_applicable:
    applicable_range_coverage.append(
        status_coverage["full_requested_range_covered"]
    )
  if event_applicable:
    applicable_range_coverage.append(
        event_coverage["full_requested_range_covered"]
    )
  requested_range_fully_available = bool(applicable_range_coverage) and all(
      applicable_range_coverage
  )
  result = {
      "requested_date_range": {
          "start_date": start_date,
          "end_date": end_date,
      },
      "account_time_zone": account_time_zone,
      "account_today": account_today.isoformat(),
      "change_status_coverage": status_coverage,
      "change_event_coverage": event_coverage,
      "resource_type_coverage": resource_type_coverage,
      "resource_change_operations": resource_change_operations,
      "change_status_export": status_export,
      "change_event_export": event_export,
      "available_data_complete": available_data_complete,
      "requested_range_fully_available": requested_range_fully_available,
      "complete": available_data_complete,
      "complete_meaning": (
          "complete means all planned queries for data available within Google "
          "Ads retention and the stated daily change_status resolution "
          "completed without unresolved capped windows. It does not mean the "
          "entire requested range was retained or that change_status contains "
          "every field-level event."
      ),
      "max_queries_per_resource": max_queries_per_resource,
      "coverage_note": (
          "CSV files keep full available rows outside the model context. "
          "change_status covers up to 90 inclusive days; change_event covers "
          "up to 30 inclusive days and includes old/new snapshots. "
          "change_status is partitioned daily when the query budget permits, "
          "but Google exposes only the latest status per resource in each "
          "partition."
      ),
  }
  if retention_refresh_notes:
    result["retention_refresh_note"] = " ".join(retention_refresh_notes)
    result["coverage_note"] += " " + result["retention_refresh_note"]
  if not available_data_complete:
    unsplittable_sources = []
    retention_budget_sources = []
    for source_name, source_export in (
        ("change_status", status_export),
        ("change_event", event_export),
    ):
      if source_export and any(
          window["reason"] == "api_cap_reached_within_one_microsecond"
          for window in source_export["unresolved_windows"]
      ):
        unsplittable_sources.append(source_name)
      if source_export and any(
          window["reason"] == "retention_advanced_after_query_budget_exhausted"
          for window in source_export["unresolved_windows"]
      ):
        retention_budget_sources.append(source_name)

    if unsplittable_sources:
      requested_types = resource_type_coverage["requested"]
      requested_types_text = ", ".join(requested_types)
      unsplittable_sources_text = ", ".join(unsplittable_sources)
      if len(requested_types) == 1:
        narrowing_advice = (
            f"The request is already filtered to {requested_types[0]}, so the "
            "current tool cannot subdivide it further; do not retry unchanged."
        )
      elif requested_types:
        narrowing_advice = (
            "Rerun with the requested resource_types divided into smaller "
            f"subsets ({requested_types_text}), ideally one type at a "
            "time."
        )
      else:
        narrowing_advice = (
            "Rerun with resource_types divided into smaller subsets, ideally "
            "one supported type at a time."
        )
      result["next_step"] = (
          "Time subdivision is exhausted for capped "
          f"{unsplittable_sources_text} rows within one microsecond. "
          "A narrower date range or higher max_queries_per_resource cannot "
          f"resolve those windows. {narrowing_advice}"
      )
    elif retention_budget_sources:
      retention_budget_sources_text = ", ".join(retention_budget_sources)
      result["next_step"] = (
          "Account retention advanced after the configured query budget was "
          f"consumed for {retention_budget_sources_text}. The CSV excludes "
          "out-of-range fragments and lists the uncovered windows. Rerun the "
          "same export to start from the current account day, or increase "
          "max_queries_per_resource enough to query the reported delta."
      )
    elif not status_export["daily_resolution_complete"]:
      result["next_step"] = (
          "Increase max_queries_per_resource to at least the requested status "
          "day count for daily change_status resolution, then address any "
          "reported capped windows."
      )
    else:
      result["next_step"] = (
          "Rerun export_change_history_csv for each unresolved window with a "
          "narrower date range or a higher max_queries_per_resource."
      )
  if scope:
    result["entity_scope"] = _entity_scope(scope)
  return result


@change_tool
def get_change_history_extended(
    customer_id: str,
    resource_types: list[str] | str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    include_recent_events: bool = True,
    limit: int = 100,
    login_customer_id: str | None = None,
    campaign_id: str | None = None,
    ad_group_id: str | None = None,
    include_values: bool = False,
) -> dict[str, Any]:
  """Previews requested change history with token-safe bounded rows.

  Google Ads exposes change_status for 90 inclusive days and granular
  change_event rows for 30 inclusive days. When dates are omitted, this helper
  previews the full 90-day status window plus the recent 30-day event overlay;
  it does not limit all history to 30 days. Explicit dates preserve the user's
  requested context, subject to Google's retention windows. Use
  export_change_history_csv for a full, all, or maximum-history request that
  needs maximum manageable retained detail, automatic cap subdivision, and
  old/new event snapshots.

  Args:
      customer_id: Google Ads customer ID.
      resource_types: Optional resource types such as CAMPAIGN or AD_GROUP.
      start_date: Inclusive YYYY-MM-DD start date. Defaults to 89 days ago,
          which is the oldest date in the 90-day inclusive status window.
      end_date: Inclusive YYYY-MM-DD end date. Defaults to today in the
          Google Ads customer's timezone.
      include_recent_events: Whether to include granular change_event rows
          for the portion of the window available in Google Ads.
      limit: Maximum preview rows to return for each underlying section.
      login_customer_id: Optional manager account ID.
      campaign_id: Optional campaign ID. Returns only rows Google
          associates with that campaign; account-level shared changes may
          have no campaign association.
      ad_group_id: Optional ad-group ID; combined with campaign_id using AND.
      include_values: Include compact old/new values for changed fields.
          Unavailable values are marked explicitly. Full raw snapshots remain
          available through the exact export hand-off.

  Returns:
      A bounded dict with status/event previews, pagination tokens, and
      explicit coverage/export guidance.
  """
  validate_limit(limit)
  scope = _scope_arguments(campaign_id, ad_group_id)
  request = _HistoryDateIntent(
      start_date=start_date,
      end_date=end_date,
      default_days_back=89,
  ).resolve(
      _account_snapshot(
          customer_id,
          login_customer_id,
      )
  )
  status_resource_types, event_resource_types, resource_type_coverage = (
      _partition_resource_types(resource_types)
  )
  resource_filter_applied = resource_type_coverage["filter_applied"]
  retention_refresh_notes = []

  def _window_from_plan(
      plan: _SourcePagePlan | None,
  ) -> dict[str, str] | None:
    if plan is None:
      return None
    return {
        "start_date": plan.start_date,
        "end_date": plan.end_date,
    }

  def _call_status_preview(plan: _SourcePagePlan) -> dict[str, Any]:
    delegated_plan_token = _DELEGATED_SOURCE_PLAN.set(plan)
    try:
      return list_change_statuses(
          customer_id=customer_id,
          resource_types=status_resource_types,
          start_date=plan.start_date,
          end_date=plan.end_date,
          limit=limit,
          login_customer_id=login_customer_id,
          **scope,
      )
    finally:
      _DELEGATED_SOURCE_PLAN.reset(delegated_plan_token)

  def _call_event_preview(plan: _SourcePagePlan) -> dict[str, Any]:
    delegated_plan_token = _DELEGATED_SOURCE_PLAN.set(plan)
    try:
      return list_change_events(
          customer_id=customer_id,
          change_resource_types=event_resource_types,
          start_date=plan.start_date,
          end_date=plan.end_date,
          limit=limit,
          login_customer_id=login_customer_id,
          **scope,
          **({"include_values": True} if include_values else {}),
      )
    finally:
      _DELEGATED_SOURCE_PLAN.reset(delegated_plan_token)

  def _read_status_preview(
      resolved_request: _ResolvedHistoryRequest,
  ) -> _SourcePageRead:
    plan = _source_page_plan(
        resolved_request,
        _CHANGE_STATUS_SOURCE,
        "available",
    )
    if plan is None or (resource_filter_applied and not status_resource_types):
      return _SourcePageRead(
          response=_empty_change_statuses_response(limit),
          plan=plan,
          request=resolved_request,
          retention_refreshed=False,
      )
    return _run_source_page_plan(
        plan,
        customer_id=customer_id,
        login_customer_id=login_customer_id,
        limit=limit,
        operation_name="get_change_history_extended",
        execute=_call_status_preview,
    )

  def _read_event_preview(
      resolved_request: _ResolvedHistoryRequest,
  ) -> _SourcePageRead:
    plan = _source_page_plan(
        resolved_request,
        _CHANGE_EVENT_SOURCE,
        "available",
    )
    if plan is None or (resource_filter_applied and not event_resource_types):
      return _SourcePageRead(
          response=_empty_change_events_response(limit),
          plan=plan,
          request=resolved_request,
          retention_refreshed=False,
      )
    return _run_source_page_plan(
        plan,
        customer_id=customer_id,
        login_customer_id=login_customer_id,
        limit=limit,
        operation_name="get_change_history_extended",
        execute=_call_event_preview,
    )

  def _record_runner_refresh(
      read: _SourcePageRead,
      source: _HistorySourceSpec,
  ) -> None:
    if not read.retention_refreshed:
      return
    retention_refresh_notes.append(
        f"{source.name} retention advanced during the preview; its window was "
        f"recomputed for {read.request.snapshot.today.isoformat()}."
    )

  event_window_used = None
  recent_events = _empty_change_events_response(limit)
  for _ in range(_PREVIEW_CONVERGENCE_MAX_ATTEMPTS):
    status_snapshot = _account_snapshot(
        customer_id,
        login_customer_id,
    )
    advanced_request = request.advance(status_snapshot)
    if advanced_request != request:
      retention_refresh_notes.append(
          "change_status retention advanced before its preview; its window "
          f"was recomputed for {status_snapshot.today.isoformat()}."
      )
    request = advanced_request
    status_read = _read_status_preview(request)
    _record_runner_refresh(status_read, _CHANGE_STATUS_SOURCE)
    request = status_read.request
    statuses = status_read.response
    status_window_used = _window_from_plan(status_read.plan)
    if not include_recent_events:
      break

    event_snapshot = _account_snapshot(
        customer_id,
        login_customer_id,
    )
    advanced_request = request.advance(event_snapshot)
    if advanced_request != request:
      retention_refresh_notes.append(
          "change_event retention advanced before its preview; its window was "
          f"recomputed for {event_snapshot.today.isoformat()}."
      )
      request = advanced_request
      continue
    event_read = _read_event_preview(request)
    _record_runner_refresh(event_read, _CHANGE_EVENT_SOURCE)
    if event_read.request != request:
      request = event_read.request
      continue
    recent_events = event_read.response
    event_window_used = _window_from_plan(event_read.plan)
    break
  else:
    raise ToolError(
        "Account-local change-history retention advanced repeatedly while "
        "building a consistent status/event preview. Call "
        "get_change_history_extended again; the next call starts from a new "
        "account-date snapshot."
    )

  start_date = request.start_date
  end_date = request.end_date
  account_today = request.snapshot.today
  account_time_zone = request.snapshot.time_zone

  coverage_note = (
      "change_status is available for the last "
      f"{_CHANGE_STATUS_MAX_LOOKBACK_DAYS} inclusive days; granular "
      "change_event rows are available for the last "
      f"{_CHANGE_EVENT_MAX_LOOKBACK_DAYS} inclusive days. Each query is "
      f"capped at {_CHANGE_HISTORY_RESULT_CAP} rows."
  )
  if status_window_used and status_window_used["start_date"] > start_date:
    effective_status_start_date = status_window_used["start_date"]
    coverage_note += (
        f" Requested change_status start_date {start_date} was clamped to "
        f"{effective_status_start_date}."
    )
  if event_window_used and event_window_used["start_date"] > start_date:
    effective_start_date = event_window_used["start_date"]
    coverage_note += (
        f" Requested change_event start_date {start_date} was clamped to "
        f"{effective_start_date} to keep the date range within "
        "the 30-day inclusive API window."
    )
  if not include_recent_events:
    coverage_note += " Granular change_event rows were not requested."
  elif not event_window_used:
    coverage_note += " The requested range does not overlap that window."
  if retention_refresh_notes:
    coverage_note += " " + " ".join(retention_refresh_notes)

  status_coverage = _apply_resource_type_coverage(
      _change_status_coverage(
          start_date,
          end_date,
          status_window_used,
      ),
      resource_type_coverage,
      "change_status",
  )
  event_coverage = _change_event_coverage(
      start_date,
      end_date,
      event_window_used,
      include_recent_events,
      account_today,
  )
  if include_recent_events:
    event_coverage = _apply_resource_type_coverage(
        event_coverage,
        resource_type_coverage,
        "change_event",
    )
  shared_delivery = bound_inline_sections(
      {
          "change_statuses": statuses["change_statuses"],
          "change_events": recent_events["change_events"],
      }
  )
  bounded_history = shared_delivery.pop("sections")
  statuses["change_statuses"] = bounded_history["change_statuses"]
  recent_events["change_events"] = bounded_history["change_events"]
  for response, item_key in (
      (statuses, "change_statuses"),
      (recent_events, "change_events"),
  ):
    response["source_page_returned_count"] = response["returned_count"]
    response["returned_count"] = shared_delivery["returned_counts"][item_key]
    response["represented_row_count"] = len(response[item_key])
    omitted_count = shared_delivery["omitted_counts"][item_key]
    if not omitted_count:
      continue
    response["shared_inline_omitted_count"] = omitted_count
    response["truncated"] = True
    response["complete_inline"] = False
    response["has_more"] = False
    response["next_page_token"] = None

  bulk_export_calls_by_source = {}
  if statuses.get("bulk_export_call"):
    bulk_export_calls_by_source["change_status"] = statuses["bulk_export_call"]
  if recent_events.get("bulk_export_call"):
    bulk_export_calls_by_source["change_event"] = recent_events[
        "bulk_export_call"
    ]

  result = {
      "date_range": {"start_date": start_date, "end_date": end_date},
      "account_time_zone": account_time_zone,
      "account_today": account_today.isoformat(),
      "change_status_window": status_window_used,
      "change_status_coverage": status_coverage,
      "change_event_window": event_window_used,
      "change_event_coverage": event_coverage,
      "resource_type_coverage": resource_type_coverage,
      "coverage_note": coverage_note,
      "change_statuses": statuses["change_statuses"],
      "change_status_returned_count": statuses["returned_count"],
      "change_status_total_count": statuses["total_count"],
      "change_status_truncated": statuses["truncated"],
      "change_status_next_page_token": statuses.get("next_page_token"),
      "recent_change_events": recent_events["change_events"],
      "recent_change_event_returned_count": recent_events["returned_count"],
      "recent_change_event_total_count": recent_events["total_count"],
      "recent_change_event_truncated": recent_events["truncated"],
      "recent_change_event_next_page_token": recent_events.get(
          "next_page_token"
      ),
      "shared_inline_delivery": shared_delivery,
      "continuation_guidance": _preview_continuation_guidance(
          statuses,
          recent_events,
          customer_id=customer_id,
          status_window=status_window_used,
          event_window=event_window_used,
          status_resource_types=status_resource_types,
          event_resource_types=event_resource_types,
          limit=limit,
          login_customer_id=login_customer_id,
          scope=scope,
          include_values=include_values,
      ),
      "bulk_export_tool": "export_change_history_csv",
  }
  if bulk_export_calls_by_source:
    result["bulk_export_calls_by_source"] = bulk_export_calls_by_source
  if retention_refresh_notes:
    result["retention_refresh_note"] = " ".join(retention_refresh_notes)
  if scope:
    result["entity_scope"] = _entity_scope(scope)
  return result
