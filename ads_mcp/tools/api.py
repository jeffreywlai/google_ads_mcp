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

"""This module contains tools for interacting with the Google Ads API."""

from collections import OrderedDict
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Sequence
from concurrent import futures
import contextlib
from contextvars import ContextVar
import csv
import ctypes
from copy import deepcopy
from dataclasses import dataclass
from datetime import date
from datetime import datetime
import difflib
import errno
import functools
import hashlib
import importlib.metadata
import itertools
import json
import math
import operator
import os
import re
import sqlite3
import stat
import sys
import tempfile
import threading
import time
from typing import Any
from typing import TypeVar
import uuid
from zoneinfo import ZoneInfo
from zoneinfo import ZoneInfoNotFoundError

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from google.ads.googleads.client import GoogleAdsClient
from google.ads.googleads.errors import GoogleAdsException
from google.ads.googleads.util import get_nested_attr
from google.ads.googleads.v25.services.services.customer_service import CustomerServiceClient
from google.ads.googleads.v25.services.services.google_ads_service import GoogleAdsServiceClient
from google.protobuf.descriptor import FieldDescriptor
from google.protobuf.field_mask_pb2 import FieldMask
from google.protobuf.json_format import MessageToDict
from google.protobuf.message import Message as ProtobufMessage
from google.oauth2.credentials import Credentials
from google.api_core import exceptions as google_exceptions
import proto
from pydantic import StrictInt
import yaml

from ads_mcp.coordinator import mcp_server as mcp
from ads_mcp.api_version import API_VERSION
from ads_mcp.tooling import ads_read_tool
from ads_mcp.tooling import local_read_tool
from ads_mcp.tooling import local_write_tool
from ads_mcp.tools import _gaql
from ads_mcp.tools import _history
from ads_mcp.tools._gaql import gaql_quote_string as _gaql_quote_string
from ads_mcp.tools._gaql import prepare_gaql_query
from ads_mcp.tools._gaql import preprocess_gaql_query
from ads_mcp.utils import ROOT_DIR

_ReadResult = TypeVar("_ReadResult")
_ADS_CLIENTS: OrderedDict[str | None, GoogleAdsClient] = OrderedDict()
_ADS_CLIENT_BUILDS: dict[str | None, futures.Future] = {}
_ADS_CLIENTS_LOCK = threading.Lock()
_ADS_CLIENTS_MAX_ENTRIES = 8
_ADS_CLIENTS_CREDENTIALS_MTIME: float | None = None
_ADS_CLIENTS_CREDENTIALS_PATH: str | None = None
_ADS_CONFIG_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_SECURE_EXPORT_PATHS_SUPPORTED = (
    hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
    and {os.open, os.mkdir, os.stat, os.link, os.rename, os.unlink, os.rmdir}
    <= os.supports_dir_fd
    and os.stat in os.supports_follow_symlinks
    and os.link in os.supports_follow_symlinks
)
_PAGED_QUERY_CACHE_TTL_SECONDS = 15 * 60.0
_PAGED_QUERY_CACHE_MAX_ENTRIES_PER_SCOPE = 8
_PAGED_QUERY_CACHE_MAX_ENTRIES = 16
_PAGED_QUERY_CACHE_MAX_BYTES = 64 * 1024 * 1024
_PAGE_PLAN_INSERT_BATCH_SIZE = 256
_MAX_INLINE_PAGE_SIZE = 100
INLINE_PAGE_BYTE_LIMIT = 32 * 1024
INLINE_SECTION_BYTE_LIMIT = 40 * 1024
INLINE_RESPONSE_BYTE_LIMIT = 48 * 1024
_MAX_INLINE_PAGE_BYTES = INLINE_PAGE_BYTE_LIMIT
_SNAPSHOT_TOKEN_PREFIX = "gaql-snapshot-v1:"
_MATERIALIZED_SNAPSHOT_TOKEN_PREFIX = "materialized-snapshot-v1:"
_PUBLIC_SCHEMA_SNAPSHOT_TOKEN_PREFIX = "public-schema-snapshot-v1:"
_PUBLIC_SCHEMA_SNAPSHOT_SCOPE = "public-native-schema"
_MATERIALIZED_SNAPSHOT_CACHE_TTL_SECONDS = 15 * 60.0
_MATERIALIZED_SNAPSHOT_CACHE_MAX_ENTRIES_PER_SCOPE = 8
_MATERIALIZED_SNAPSHOT_CACHE_MAX_ENTRIES = 16
_MATERIALIZED_SNAPSHOT_CACHE_MAX_BYTES = 32 * 1024 * 1024
_MATERIALIZED_SNAPSHOT_CACHE: OrderedDict[
    tuple[str, str],
    tuple[float, list[dict[str, Any]], int],
] = OrderedDict()
_MATERIALIZED_SNAPSHOT_CACHE_LOCK = threading.Lock()
# Where captured results are kept. None is the system's temporary folder.
SNAPSHOT_FOLDER: str | None = None
_INLINE_OMISSION_KEY = "_google_ads_mcp_inline_omission"
_ACCOUNT_SNAPSHOT_TOKEN_PREFIX = "accounts-snapshot-v1:"
_ACCOUNT_PAGE_TOKEN_PREFIX = "accounts-page-v1:"
_ACCOUNT_SNAPSHOT_CACHE_TTL_SECONDS = 90.0
_ACCOUNT_SNAPSHOT_CACHE_MAX_ENTRIES_PER_SCOPE = 4
_ACCOUNT_SNAPSHOT_CACHE_MAX_ENTRIES = 8
_ACCOUNT_SNAPSHOT_CACHE_MAX_BYTES = 16 * 1024 * 1024
_MANAGED_TEMP_ARTIFACT_TTL_SECONDS = 60 * 60
_MANAGED_TEMP_ARTIFACT_MAX_ENTRIES = 64
_MANAGED_TEMP_ARTIFACT_MAX_BYTES = 512 * 1024 * 1024
_PagedQueryCacheKey = tuple[
    str,
    str,
    str | None,
    str,
    tuple[str, ...],
]
_PagedSnapshotCacheKey = tuple[
    str,
    str,
    str | None,
    str,
    tuple[str, ...],
    str,
]
_PAGED_QUERY_CACHE: OrderedDict[
    _PagedSnapshotCacheKey,
    tuple[float, Any, int],
] = OrderedDict()
_PAGED_QUERY_LATEST: dict[_PagedQueryCacheKey, str] = {}
_PAGED_QUERY_BUILDS: dict[
    _PagedQueryCacheKey,
    futures.Future,
] = {}
_PAGED_QUERY_SNAPSHOT_GROUPS: dict[_PagedSnapshotCacheKey, set[str]] = {}
_PAGED_QUERY_GROUP_SNAPSHOTS: dict[str, set[_PagedSnapshotCacheKey]] = {}
_ACTIVE_PAGED_QUERY_GROUPS: dict[str, int] = {}
_CURRENT_PAGED_QUERY_GROUP: ContextVar[str | None] = ContextVar(
    "google_ads_mcp_paged_query_group",
    default=None,
)
_PAGED_QUERY_CACHE_LOCK = threading.Lock()
_ACCOUNT_SNAPSHOT_CACHE: OrderedDict[
    tuple[str, str],
    tuple[float, tuple[str, ...], int],
] = OrderedDict()
_ACCOUNT_SNAPSHOT_CACHE_LOCK = threading.Lock()
_MANAGED_TEMP_ARTIFACTS: OrderedDict[
    str,
    tuple[float, float, int, int, int],
] = OrderedDict()
_MANAGED_TEMP_ARTIFACT_CONDITION = threading.Condition()
_MANAGED_TEMP_ARTIFACT_REAPER: threading.Thread | None = None
_GAQL_FIELD_NAMES_CACHE: tuple[str, ...] | None = None
_DEFAULT_EXECUTE_GAQL_WARNING_ROW_THRESHOLD = 100
gaql_quote_string = _gaql_quote_string
_EXECUTE_GAQL_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "data": {"type": "array", "items": {"type": "object"}},
        "returned_row_count": {"type": "integer"},
        "total_row_count": {"type": "integer"},
        "truncated": {"type": "boolean"},
        "max_rows_applied": {"type": "integer"},
        "warning_row_threshold": {"type": "integer"},
        "token_efficiency_warning": {"type": "string"},
        "complete_inline": {"type": "boolean"},
        "row_offset": {"type": "integer"},
        "next_row_offset": {"type": ["integer", "null"]},
        "has_more": {"type": "boolean"},
        "next_inline_call": {"type": ["object", "null"]},
        "inline_delivery_scope": {"type": "string"},
        "inline_omission_note": {"type": "string"},
        "inline_bytes": {"type": "integer"},
        "inline_byte_limit": {"type": "integer"},
        "inline_omitted_row_count": {"type": "integer"},
        "represented_row_count": {"type": "integer"},
        "bulk_export_call": {"type": "object"},
        "export_row_count": {"type": "integer"},
        "export_scope": {"type": "string"},
        "snapshot_lifetime": {"type": "object"},
        "ordering_warning": {"type": "string"},
        "query_adjustments": {"type": ["array", "object"]},
        "original_query": {"type": ["string", "object"]},
        "executed_query": {"type": ["string", "null", "object"]},
        "retention": {"type": "object"},
        "warnings": {"type": ["array", "object"]},
    },
    "required": ["data"],
}
_KNOWN_FIELD_CORRECTIONS = {
    "campaign_criterion.audience.audience": "campaign_criterion.audience",
    "recommendation.impact.base_campaign": "recommendation.campaign",
}
_TRANSIENT_GOOGLE_ADS_ERROR_MARKERS = (
    "DEADLINE_EXCEEDED",
    "INTERNAL_ERROR",
    "UNAVAILABLE",
)
_NON_RETRYABLE_GOOGLE_ADS_ERROR_MARKERS = (
    "QUOTA_ERROR",
    "RESOURCE_EXHAUSTED",
)
_GOOGLE_ADS_ERROR_HINTS = (
    (
        ("RESOURCE_NAME_MISSING",),
        True,
        "Inspect resource references for empty strings. If a resource-name "
        "filter compares to '', remove that predicate explicitly and filter "
        "client-side; removing it broadens results. This is one possible "
        "cause, not a diagnosis of every RESOURCE_NAME_MISSING error.",
    ),
    (
        ("PROHIBITED_RESOURCE_TYPE_IN_SELECT",),
        True,
        "The selected field is not compatible with the FROM resource. Use "
        "get_resource_metadata for that resource or switch to a *_view that "
        "joins the resources you need.",
    ),
    (
        ("PROHIBITED_SEGMENT", "PROHIBITED_METRIC"),
        False,
        "At least one selected metric/segment is incompatible with this "
        "resource. Drop the incompatible segment or query a more specific "
        "reporting view.",
    ),
    (
        ("BAD_ENUM_CONSTANT", "DETAILED_DEMOGRAPHIC"),
        True,
        "DETAILED_DEMOGRAPHIC is not a CampaignCriterionType. Use "
        "AGE_RANGE, GENDER, INCOME_RANGE, PARENTAL_STATUS, USER_LIST, "
        "USER_INTEREST, CUSTOM_AUDIENCE, or COMBINED_AUDIENCE as "
        "applicable.",
    ),
    (
        ("Metrics cannot be requested for a manager account",),
        True,
        "Use the child customer_id for metric queries and pass the manager "
        "account as login_customer_id.",
    ),
    (
        ("USER_PERMISSION_DENIED", "CUSTOMER_NOT_FOUND"),
        False,
        "Call list_accessible_accounts to confirm valid customer IDs, then "
        "use login_customer_id for manager-account access when needed.",
    ),
)
_EXPORT_GAQL_CSV_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "file_path": {"type": "string"},
        "row_count": {"type": "integer"},
        "total_row_count": {"type": "integer"},
        "truncated": {"type": "boolean"},
        "max_rows_applied": {"type": "integer"},
        "columns": {"type": "array", "items": {"type": "string"}},
        "bytes_written": {"type": "integer"},
    },
    "required": [
        "file_path",
        "row_count",
        "total_row_count",
        "truncated",
        "columns",
        "bytes_written",
    ],
}


@functools.lru_cache(maxsize=1)
def _package_ads_assistant() -> str:
  """Returns the process-wide default Google Ads assistant tag."""
  try:
    version = importlib.metadata.version("google-ads-mcp")
  except importlib.metadata.PackageNotFoundError:
    return "google-ads-mcp"

  return f"google-ads-mcp-{version}"


def _default_ads_assistant() -> str | None:
  """Returns the default Google Ads assistant request tag."""
  configured_tag = os.getenv("GOOGLE_ADS_ADS_ASSISTANT")
  if configured_tag is not None:
    configured_tag = configured_tag.strip()
    return configured_tag or None

  return _package_ads_assistant()


def _apply_ads_client_defaults(ads_config: dict[str, Any]) -> dict[str, Any]:
  """Applies compact default client settings for this MCP server."""
  normalized_config = dict(ads_config)
  # The SDK removed this option in v32. Preserve old credential files while
  # using the SDK's current authentication behavior.
  normalized_config.pop("use_cloud_org_for_api_access", None)
  normalized_config["use_proto_plus"] = True

  ads_assistant = _default_ads_assistant()
  if ads_assistant and not normalized_config.get("ads_assistant"):
    normalized_config["ads_assistant"] = ads_assistant

  return normalized_config


def _load_ads_config(
    credentials_path: str, cache_mtime: float | None = None
) -> dict[str, Any]:
  """Loads the Google Ads YAML config with mtime-based caching."""
  if cache_mtime is None:
    cache_mtime = os.path.getmtime(credentials_path)
  cache_entry = _ADS_CONFIG_CACHE.get(credentials_path)
  if cache_entry and cache_entry[0] == cache_mtime:
    return cache_entry[1]

  with open(credentials_path, "r", encoding="utf-8") as f:
    ads_config = yaml.safe_load(f.read())

  _ADS_CONFIG_CACHE[credentials_path] = (cache_mtime, ads_config)
  return ads_config


def _normalize_login_customer_id(login_customer_id: Any) -> str | None:
  """Normalizes a caller-provided manager account ID to digits only."""
  if login_customer_id in (None, ""):
    return None
  normalized_id = re.sub(r"[\s-]", "", str(login_customer_id))
  if not normalized_id.isdigit():
    raise ToolError(
        "login_customer_id must be a numeric Google Ads customer ID "
        "(dashes and spaces are allowed)."
    )
  return normalized_id


def _default_login_customer_id_key(default_value: Any) -> str | None:
  """Normalizes the YAML default login ID without rejecting it locally.

  Malformed YAML defaults are passed through so client construction reports
  them; only caller-supplied IDs get strict local validation.
  """
  if default_value in (None, ""):
    return None
  normalized_id = re.sub(r"[\s-]", "", str(default_value))
  if normalized_id.isdigit():
    return normalized_id
  return str(default_value)


def _build_ads_client(
    ads_config: dict[str, Any],
    key: str | None,
) -> GoogleAdsClient:
  """Builds an immutable GoogleAdsClient for one login_customer_id key."""
  build_config = dict(ads_config)
  if key is None:
    build_config.pop("login_customer_id", None)
  else:
    build_config["login_customer_id"] = key
  try:
    return GoogleAdsClient.load_from_dict(build_config, version=API_VERSION)
  except ValueError as exc:
    raise ToolError(f"Invalid Google Ads client config: {exc}") from exc


def get_ads_client(
    login_customer_id: str | None = None,
) -> GoogleAdsClient:
  """Gets a GoogleAdsClient instance.

  Looks for an access token from the environment or loads credentials from
  a YAML file. YAML-backed clients are cached immutably per manager account
  so concurrent calls cannot change another request's login_customer_id.
  Clients are built outside the cache lock because construction refreshes
  OAuth tokens over the network.

  Args:
      login_customer_id: Optional manager account ID to use for this
          request. Uses the YAML default when not provided.

  Returns:
      A GoogleAdsClient instance.

  Raises:
      FileNotFoundError: If the credentials YAML file is not found.
      ToolError: If login_customer_id or the client config is invalid.
  """
  global _ADS_CLIENTS_CREDENTIALS_MTIME, _ADS_CLIENTS_CREDENTIALS_PATH

  access_token = get_access_token()
  if access_token:
    access_token = access_token.token

  default_path = f"{ROOT_DIR}/google-ads.yaml"
  credentials_path = os.environ.get("GOOGLE_ADS_CREDENTIALS", default_path)
  if not os.path.isfile(credentials_path):
    raise FileNotFoundError(
        "Google Ads credentials YAML file is not found. "
        "Check [GOOGLE_ADS_CREDENTIALS] config."
    )

  if access_token:
    credentials = Credentials(access_token)
    ads_config = _apply_ads_client_defaults(_load_ads_config(credentials_path))
    client = GoogleAdsClient(
        credentials,
        developer_token=ads_config.get("developer_token"),
        use_proto_plus=True,
        ads_assistant=ads_config.get("ads_assistant"),
        version=API_VERSION,
    )
    if login_customer_id:
      client.login_customer_id = login_customer_id
    return client

  credentials_mtime = os.path.getmtime(credentials_path)
  ads_config = _apply_ads_client_defaults(
      _load_ads_config(credentials_path, credentials_mtime)
  )
  key = _normalize_login_customer_id(login_customer_id)
  if key is None:
    key = _default_login_customer_id_key(ads_config.get("login_customer_id"))

  with _ADS_CLIENTS_LOCK:
    if (
        credentials_path != _ADS_CLIENTS_CREDENTIALS_PATH
        or credentials_mtime != _ADS_CLIENTS_CREDENTIALS_MTIME
    ):
      _ADS_CLIENTS.clear()
      _ADS_CLIENT_BUILDS.clear()
      _ADS_CLIENTS_CREDENTIALS_PATH = credentials_path
      _ADS_CLIENTS_CREDENTIALS_MTIME = credentials_mtime

    cached_client = _ADS_CLIENTS.get(key)
    if cached_client is not None:
      _ADS_CLIENTS.move_to_end(key)
      return cached_client

    build = _ADS_CLIENT_BUILDS.get(key)
    owns_build = build is None
    if owns_build:
      build = futures.Future()
      _ADS_CLIENT_BUILDS[key] = build

  if not owns_build:
    return build.result()

  try:
    client = _build_ads_client(ads_config, key)
  except BaseException as exc:
    with _ADS_CLIENTS_LOCK:
      _ADS_CLIENT_BUILDS.pop(key, None)
    build.set_exception(exc)
    raise

  with _ADS_CLIENTS_LOCK:
    _ADS_CLIENT_BUILDS.pop(key, None)
    if (
        credentials_path == _ADS_CLIENTS_CREDENTIALS_PATH
        and credentials_mtime == _ADS_CLIENTS_CREDENTIALS_MTIME
    ):
      _ADS_CLIENTS[key] = client
      while len(_ADS_CLIENTS) > _ADS_CLIENTS_MAX_ENTRIES:
        _ADS_CLIENTS.popitem(last=False)
  build.set_result(client)
  return client


@ads_read_tool(mcp, tags={"accounts", "discovery"})
def list_accessible_accounts(
    page_size: int = 100,
    page_token: str | None = None,
) -> dict[str, Any]:
  """Lists every directly accessible Google Ads customer ID.

  This read remains side-effect free: it keeps a short-lived,
  credential-scoped snapshot in memory and never writes a file implicitly.
  Follow `next_page_token` for every ID, or explicitly call the returned
  `bulk_export_call` to write the exact snapshot to CSV. The IDs can be used
  as `login_customer_id`.

  Args:
      page_size: Requested inline page size. Values above the shared token-safe
          ceiling are clamped; later pages remain available.
      page_token: Stable continuation token from the previous response.

  Returns:
      A bounded page of account IDs, complete counts, and exact export guidance.
  """
  requested_page_size = page_size
  page_size = applied_inline_page_size(page_size)
  if page_token:
    snapshot_id, offset, token_page_size = _decode_account_page_token(
        page_token
    )
    if token_page_size != page_size:
      raise ToolError(
          f"page_token is bound to page_size={token_page_size}. Continue with "
          "the same page_size or restart without page_token."
      )
    account_ids = _get_account_snapshot(snapshot_id)
  else:
    ads_client = get_ads_client()
    customer_service: CustomerServiceClient = ads_client.get_service(
        "CustomerService"
    )
    with handle_google_ads_errors():
      response = customer_service.list_accessible_customers()
      resource_names = list(response.resource_names)
    account_ids = tuple(account.split("/")[-1] for account in resource_names)
    snapshot_id = _store_account_snapshot(account_ids)
    offset = 0

  if (
      offset < 0
      or (account_ids and offset >= len(account_ids))
      or offset % page_size
  ):
    raise ToolError(
        "page_token does not identify a valid page boundary. Restart without "
        "page_token."
    )
  page_account_ids = list(account_ids[offset : offset + page_size])
  next_offset = offset + len(page_account_ids)
  next_page_token = (
      _encode_account_page_token(snapshot_id, next_offset, page_size)
      if next_offset < len(account_ids)
      else None
  )
  snapshot_token = _encode_account_snapshot_token(snapshot_id)
  return {
      "accounts": page_account_ids,
      "returned_count": len(page_account_ids),
      "total_count": len(account_ids),
      "total_page_count": math.ceil(len(account_ids) / page_size),
      "truncated": next_page_token is not None,
      "has_more": next_page_token is not None,
      "complete_inline": next_page_token is None and offset == 0,
      "next_page_token": next_page_token,
      "page_size": page_size,
      "requested_page_size": requested_page_size,
      "page_size_clamped": requested_page_size != page_size,
      "bulk_export_call": {
          "tool": "export_accessible_accounts_csv",
          "arguments": {"snapshot_token": snapshot_token},
      },
  }


@local_write_tool(mcp, tags={"accounts", "discovery", "export"})
def export_accessible_accounts_csv(
    snapshot_token: str,
    output_path: str | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
  """Exports an exact accessible-account snapshot to CSV.

  Args:
      snapshot_token: Token from `list_accessible_accounts.bulk_export_call`.
      output_path: Optional destination inside GOOGLE_ADS_MCP_EXPORT_DIR.
          Defaults to a uniquely named file in the system temp directory.
      overwrite: Whether to replace an existing explicit output path.

  Returns:
      CSV path, row count, columns, and bytes written.
  """
  snapshot_id = _decode_account_snapshot_token(snapshot_token)
  account_ids = _get_account_snapshot(snapshot_id)
  resolved_output_path = _resolve_export_path(output_path, overwrite)
  rows = [{"customer_id": account_id} for account_id in account_ids]
  file_path, columns, bytes_written = _write_csv_rows(
      rows,
      resolved_output_path,
      overwrite,
      columns=["customer_id"],
  )
  return {
      "file_path": file_path,
      "row_count": len(rows),
      "total_row_count": len(rows),
      "columns": columns,
      "bytes_written": bytes_written,
      "complete": True,
      "snapshot_token": snapshot_token,
  }


def _account_snapshot_size(account_ids: tuple[str, ...]) -> int:
  """Returns the retained payload size for one account snapshot."""
  return sum(len(account_id.encode("utf-8")) for account_id in account_ids)


def _prune_account_snapshots_unlocked(now: float) -> None:
  """Removes expired accessible-account snapshots under the cache lock."""
  expired_keys = [
      cache_key
      for cache_key, cache_entry in _ACCOUNT_SNAPSHOT_CACHE.items()
      if now - cache_entry[0] > _ACCOUNT_SNAPSHOT_CACHE_TTL_SECONDS
  ]
  for cache_key in expired_keys:
    _ACCOUNT_SNAPSHOT_CACHE.pop(cache_key, None)


def _enforce_account_snapshot_bounds_unlocked(credential_scope: str) -> None:
  """Applies per-credential, process-count, and process-byte cache bounds."""
  scoped_keys = [
      cache_key
      for cache_key in _ACCOUNT_SNAPSHOT_CACHE
      if cache_key[0] == credential_scope
  ]
  while len(scoped_keys) > _ACCOUNT_SNAPSHOT_CACHE_MAX_ENTRIES_PER_SCOPE:
    _ACCOUNT_SNAPSHOT_CACHE.pop(scoped_keys.pop(0), None)

  while len(_ACCOUNT_SNAPSHOT_CACHE) > _ACCOUNT_SNAPSHOT_CACHE_MAX_ENTRIES:
    _ACCOUNT_SNAPSHOT_CACHE.popitem(last=False)

  retained_bytes = sum(
      cache_entry[2] for cache_entry in _ACCOUNT_SNAPSHOT_CACHE.values()
  )
  # Always retain the newest snapshot even if that one result exceeds the
  # ordinary process budget; otherwise a successful read would return dead
  # continuation/export tokens immediately.
  while (
      retained_bytes > _ACCOUNT_SNAPSHOT_CACHE_MAX_BYTES
      and len(_ACCOUNT_SNAPSHOT_CACHE) > 1
  ):
    _, removed_entry = _ACCOUNT_SNAPSHOT_CACHE.popitem(last=False)
    retained_bytes -= removed_entry[2]


def _store_account_snapshot(account_ids: tuple[str, ...]) -> str:
  """Stores one credential-scoped account snapshot and returns its ID."""
  credential_scope = _page_cache_scope()
  snapshot_id = uuid.uuid4().hex
  with _ACCOUNT_SNAPSHOT_CACHE_LOCK:
    now = time.monotonic()
    _prune_account_snapshots_unlocked(now)
    cache_key = (credential_scope, snapshot_id)
    _ACCOUNT_SNAPSHOT_CACHE[cache_key] = (
        now,
        account_ids,
        _account_snapshot_size(account_ids),
    )
    _ACCOUNT_SNAPSHOT_CACHE.move_to_end(cache_key)
    _enforce_account_snapshot_bounds_unlocked(credential_scope)
  return snapshot_id


def _get_account_snapshot(snapshot_id: str) -> tuple[str, ...]:
  """Returns an unexpired account snapshot for the active credentials."""
  credential_scope = _page_cache_scope()
  cache_key = (credential_scope, snapshot_id)
  with _ACCOUNT_SNAPSHOT_CACHE_LOCK:
    _prune_account_snapshots_unlocked(time.monotonic())
    cache_entry = _ACCOUNT_SNAPSHOT_CACHE.get(cache_key)
    if cache_entry is not None:
      _ACCOUNT_SNAPSHOT_CACHE.move_to_end(cache_key)
      return cache_entry[1]
  raise ToolError(
      "Accessible-account snapshot expired, was evicted, or belongs to "
      "different Google Ads credentials. Call list_accessible_accounts again "
      "without page_token, then promptly use its continuation or export call."
  )


def _encode_account_page_token(
    snapshot_id: str,
    offset: int,
    page_size: int,
) -> str:
  """Encodes an account snapshot continuation token."""
  return f"{_ACCOUNT_PAGE_TOKEN_PREFIX}{snapshot_id}:{offset}:{page_size}"


def _decode_account_page_token(page_token: str) -> tuple[str, int, int]:
  """Validates and decodes an account snapshot continuation token."""
  if not isinstance(page_token, str):
    raise ToolError("Invalid page_token.")
  match = re.fullmatch(
      rf"{re.escape(_ACCOUNT_PAGE_TOKEN_PREFIX)}"
      r"([0-9a-f]{32}):([0-9]{1,18}):([0-9]{1,18})",
      page_token,
  )
  if not match:
    raise ToolError("Invalid page_token.")
  offset, page_size = int(match.group(2)), int(match.group(3))
  if offset <= 0 or page_size <= 0:
    raise ToolError("Invalid page_token.")
  return match.group(1), offset, page_size


def _encode_account_snapshot_token(snapshot_id: str) -> str:
  """Encodes an exact accessible-account export token."""
  return f"{_ACCOUNT_SNAPSHOT_TOKEN_PREFIX}{snapshot_id}"


def _decode_account_snapshot_token(snapshot_token: str) -> str:
  """Validates an exact accessible-account export token."""
  if not isinstance(snapshot_token, str):
    raise ToolError(
        "Invalid snapshot_token. Use the exact bulk_export_call returned by "
        "list_accessible_accounts."
    )
  match = re.fullmatch(
      rf"{re.escape(_ACCOUNT_SNAPSHOT_TOKEN_PREFIX)}([0-9a-f]{{32}})",
      snapshot_token,
  )
  if not match:
    raise ToolError(
        "Invalid snapshot_token. Use the exact bulk_export_call returned by "
        "list_accessible_accounts."
    )
  return match.group(1)


def preprocess_gaql(query: str) -> str:
  """Preprocesses GAQL for safer, lower-retry execution."""
  return preprocess_gaql_query(query)


@functools.lru_cache(maxsize=128)
def customer_time_zone_for_credential(
    credential_scope: str, customer_id: str, login_customer_id: str | None
) -> ZoneInfo:
  """Resolves reporting timezone, cached separately for each principal."""
  del credential_scope
  rows = run_gaql_query(
      "SELECT customer.time_zone FROM customer LIMIT 1",
      customer_id,
      login_customer_id,
  )
  name = rows[0].get("customer.time_zone") if rows else None
  if not isinstance(name, str) or not name:
    raise ToolError(
        "Unable to resolve customer.time_zone for change-history dates."
    )
  try:
    return ZoneInfo(name)
  except ZoneInfoNotFoundError as exc:
    raise ToolError(f"Unsupported customer.time_zone: {name}.") from exc


def get_customer_time_zone(
    customer_id: str, login_customer_id: str | None
) -> ZoneInfo:
  return customer_time_zone_for_credential(
      get_ads_credential_cache_scope(), customer_id, login_customer_id
  )


def get_account_calendar(
    customer_id: str, login_customer_id: str | None
) -> tuple[date, str]:
  """Resolves one account-local calendar date, independent of host timezone."""
  zone = get_customer_time_zone(customer_id, login_customer_id)
  return datetime.now(zone).date(), zone.key


def _prepare_public_gaql(
    query: str,
    customer_id: str,
    login_customer_id: str | None,
    retention_policy: _history.RetentionPolicy,
) -> tuple[str | None, dict[str, Any]]:
  """Combines pure query preparation with account-scoped date resolution."""
  _history.validate_retention_policy(retention_policy)
  history_metadata = {}
  history_query = query
  resource = (
      _gaql._query_from_resource(query)  # pylint: disable=protected-access
      if isinstance(query, str)
      else None
  )
  if resource == "change_event":
    _history.validate_change_event_query(query)
    # This pass validates fields and syntax only. Discard its rewrites so named
    # history dates are still resolved once using the account calendar below.
    prepare_gaql_query(query)
    today, zone = get_account_calendar(customer_id, login_customer_id)
    history_query, history_metadata = _history.prepare_change_event_query(
        query, today, zone, retention_policy
    )
  prepared, metadata = prepare_gaql_query(
      history_query if history_query is not None else query
  )
  if history_metadata:
    adjustments = history_metadata.get("query_adjustments", []) + metadata.get(
        "query_adjustments", []
    )
    metadata = {
        **history_metadata,
        "original_query": query,
        "executed_query": prepared if history_query is not None else None,
    }
    if adjustments:
      metadata["query_adjustments"] = adjustments
  return (
      prepared if metadata else query
  ) if history_query is not None else None, metadata


def _load_known_gaql_field_names() -> tuple[str, ...]:
  """Loads local field metadata for lightweight error suggestions."""
  global _GAQL_FIELD_NAMES_CACHE
  if _GAQL_FIELD_NAMES_CACHE is not None:
    return _GAQL_FIELD_NAMES_CACHE

  fields = _gaql._load_field_metadata()  # pylint: disable=protected-access
  _GAQL_FIELD_NAMES_CACHE = tuple(sorted(fields))
  return _GAQL_FIELD_NAMES_CACHE


def _field_suggestions(field_name: str) -> list[str]:
  if field_name in _KNOWN_FIELD_CORRECTIONS:
    return [_KNOWN_FIELD_CORRECTIONS[field_name]]

  field_names = _load_known_gaql_field_names()
  if not field_names:
    return []
  return difflib.get_close_matches(
      field_name,
      field_names,
      n=3,
      cutoff=0.72,
  )


def _format_google_ads_error(error: GoogleAdsException) -> str:
  """Formats Google Ads errors with common self-recovery hints."""
  message = "\n".join(str(i) for i in error.failure.errors)
  hints = []

  unrecognized_field_match = re.search(
      r"Unrecognized field in the query: '([^']+)'",
      message,
  )
  if unrecognized_field_match:
    field_name = unrecognized_field_match.group(1)
    suggestions = _field_suggestions(field_name)
    if suggestions:
      hints.append("Did you mean: " + ", ".join(suggestions) + "?")
    else:
      hints.append(
          "Use get_resource_metadata or search_google_ads_fields to find "
          "valid selectable fields for this FROM resource."
      )

  referenced_field_match = re.search(
      r"must be present in SELECT clause: '([^']+)'",
      message,
  )
  if referenced_field_match:
    hints.append(
        "Add "
        f"{referenced_field_match.group(1)} to SELECT; GAQL requires "
        "referenced segment fields to be selected, except core date "
        "segments."
    )

  for markers, require_all, hint in _GOOGLE_ADS_ERROR_HINTS:
    marker_matcher = all if require_all else any
    if marker_matcher(marker in message for marker in markers):
      hints.append(hint)

  if not hints:
    return message
  return message + "\n\nHints:\n- " + "\n- ".join(hints)


@contextlib.contextmanager
def handle_google_ads_errors(*, reraise_google_ads: bool = False):
  """Converts API errors, optionally preserving Ads errors for read retries."""
  try:
    yield
  except GoogleAdsException as exc:
    if reraise_google_ads:
      raise
    raise ToolError(_format_google_ads_error(exc)) from exc
  except google_exceptions.GoogleAPICallError as exc:
    raise ToolError(str(exc)) from exc


def _google_ads_error_text(error: GoogleAdsException) -> str:
  """Returns searchable text for a GoogleAdsException."""
  parts = [str(error)]
  failure = getattr(error, "failure", None)
  for failure_error in getattr(failure, "errors", ()) or ():
    parts.append(str(failure_error))

  for attr_name in ("error", "call"):
    attr_value = getattr(error, attr_name, None)
    if attr_value:
      parts.append(str(attr_value))

  return "\n".join(part for part in parts if part)


def _is_retryable_google_ads_error(error: GoogleAdsException) -> bool:
  message = _google_ads_error_text(error)
  if any(
      marker in message for marker in _NON_RETRYABLE_GOOGLE_ADS_ERROR_MARKERS
  ):
    return False
  return any(
      marker in message for marker in _TRANSIENT_GOOGLE_ADS_ERROR_MARKERS
  )


def _validate_optional_positive_int(
    value: int | None,
    field_name: str,
) -> None:
  """Validates optional positive integer tool arguments."""
  if value is None:
    return
  if isinstance(value, bool) or not isinstance(value, int):
    raise ToolError(f"{field_name} must be an integer.")
  if value <= 0:
    raise ToolError(f"{field_name} must be greater than 0.")


def applied_inline_page_size(requested_page_size: int | None) -> int:
  """Returns the presentation size without limiting full-data access."""
  _validate_optional_positive_int(requested_page_size, "page_size")
  if requested_page_size is None:
    return _MAX_INLINE_PAGE_SIZE
  return min(requested_page_size, _MAX_INLINE_PAGE_SIZE)


def _serialized_json_bytes(value: Any) -> int:
  """Returns a conservative UTF-8 size for an inline JSON value."""
  return len(
      json.dumps(
          value,
          ensure_ascii=False,
          separators=(",", ":"),
          default=str,
      ).encode("utf-8")
  )


def _inline_page_plan(
    rows: list[dict[str, Any]],
    page_size: int,
    *,
    first_page_only: bool = False,
) -> list[dict[str, Any]]:
  """Partitions rows by count and bytes without restricting snapshot export."""
  pages = []
  cursor = 0
  while cursor < len(rows):
    start_offset = cursor
    display_rows = []
    page_bytes = 2
    omitted_row_count = 0
    byte_limited = False
    while cursor < len(rows) and len(display_rows) < page_size:
      row = rows[cursor]
      row_bytes = _serialized_json_bytes(row)
      separator_bytes = 1 if display_rows else 0
      if page_bytes + row_bytes > _MAX_INLINE_PAGE_BYTES and not display_rows:
        display_rows.append(
            {
                _INLINE_OMISSION_KEY: {
                    "row_index": cursor,
                    "serialized_bytes": row_bytes,
                    "reason": "single_row_exceeds_inline_byte_budget",
                    "full_row_available_via": "bulk_export_call",
                }
            }
        )
        omitted_row_count = 1
        byte_limited = True
        cursor += 1
        break
      if (
          display_rows
          and page_bytes + separator_bytes + row_bytes > _MAX_INLINE_PAGE_BYTES
      ):
        byte_limited = True
        break
      display_rows.append(row)
      page_bytes += separator_bytes + row_bytes
      cursor += 1
    pages.append(
        {
            "start_offset": start_offset,
            "end_offset": cursor,
            "rows": display_rows,
            "inline_bytes": _serialized_json_bytes(display_rows),
            "inline_omitted_row_count": omitted_row_count,
            "byte_limited": byte_limited,
        }
    )
    if first_page_only:
      break
  return pages


def is_inline_omission(row: dict[str, Any]) -> bool:
  """Returns whether a row is an explicit oversized-row placeholder."""
  return _INLINE_OMISSION_KEY in row


def project_inline_rows(
    rows: list[dict[str, Any]],
    projector: Callable[[dict[str, Any]], dict[str, Any]],
) -> list[dict[str, Any]]:
  """Projects data rows while preserving inline-omission placeholders."""
  return [row if is_inline_omission(row) else projector(row) for row in rows]


def bound_inline_sections(
    sections: dict[str, list[dict[str, Any]]],
    *,
    max_rows: int = _MAX_INLINE_PAGE_SIZE,
    max_bytes: int = INLINE_SECTION_BYTE_LIMIT,
) -> dict[str, Any]:
  """Shares one count/byte presentation budget across fan-out sections.

  This helper only bounds the inline representation. Callers retain their
  source totals, continuation tokens, and exact snapshot exports so no source
  data becomes inaccessible when a later section is omitted from the preview.
  """
  bounded_sections = {section_name: [] for section_name in sections}
  omitted_counts = {section_name: 0 for section_name in sections}
  represented_count = 0
  limited_by_rows = False
  limited_by_bytes = False

  for section_name, rows in sections.items():
    for row_index, row in enumerate(rows):
      if represented_count >= max_rows:
        omitted_counts[section_name] += len(rows) - row_index
        limited_by_rows = True
        break
      bounded_sections[section_name].append(row)
      if _serialized_json_bytes(bounded_sections) > max_bytes:
        bounded_sections[section_name].pop()
        omitted_counts[section_name] += len(rows) - row_index
        limited_by_bytes = True
        break
      represented_count += 1

  returned_counts = {
      section_name: sum(not is_inline_omission(row) for row in section_rows)
      for section_name, section_rows in bounded_sections.items()
  }
  represented_counts = {
      section_name: len(section_rows)
      for section_name, section_rows in bounded_sections.items()
  }
  return {
      "sections": bounded_sections,
      "returned_counts": returned_counts,
      "represented_counts": represented_counts,
      "omitted_counts": omitted_counts,
      "limited": limited_by_rows or limited_by_bytes,
      "limited_by_rows": limited_by_rows,
      "limited_by_bytes": limited_by_bytes,
      "inline_bytes": _serialized_json_bytes(bounded_sections),
      "inline_byte_limit": max_bytes,
      "inline_row_limit": max_rows,
  }


def build_bounded_materialized_response(
    materialized_result: dict[str, Any],
    section_keys: tuple[str, ...],
    *,
    artifact_key: str,
    truncation_note: str,
    artifact_failure_is_error: bool = True,
    defer_artifact_write: bool = False,
    max_bytes: int = INLINE_RESPONSE_BYTE_LIMIT,
    public_schema: bool = False,
) -> dict[str, Any]:
  """Bounds materialized arrays and preserves omitted values losslessly.

  Small responses are returned unchanged. When aggregate result arrays exceed
  the shared inline count or byte budget, they are shortened together. Normal
  local/mutation callers write a temporary CSV; read finalizers defer that
  write and return an exact in-memory snapshot export call instead.
  """
  if (
      isinstance(max_bytes, bool)
      or not isinstance(max_bytes, int)
      or not 8 * 1024 <= max_bytes <= INLINE_RESPONSE_BYTE_LIMIT
  ):
    raise ValueError(
        "max_bytes must be an integer between 8192 and "
        f"{INLINE_RESPONSE_BYTE_LIMIT}."
    )
  section_byte_limit = min(INLINE_SECTION_BYTE_LIMIT, max_bytes - 8 * 1024)
  section_values = {}
  section_kinds = {}
  for section_key in section_keys:
    values = materialized_result.get(section_key)
    if isinstance(values, list):
      section_kinds[section_key] = "list"
      section_values[section_key] = [{"value": value} for value in values]
    elif isinstance(values, dict):
      section_kinds[section_key] = "dict"
      section_values[section_key] = [
          {"entry_key": entry_key, "value": value}
          for entry_key, value in values.items()
      ]
    else:
      raise ValueError(
          f"Materialized result section {section_key!r} must be a list or "
          "dict."
      )

  delivery = bound_inline_sections(
      section_values, max_bytes=section_byte_limit
  )
  bounded_sections = delivery.pop("sections")
  whole_response_too_large = (
      _serialized_json_bytes(materialized_result) > max_bytes
  )
  if not delivery["limited"] and not whole_response_too_large:
    return materialized_result

  base_result = {
      key: value
      for key, value in materialized_result.items()
      if key not in section_keys
  }
  base_needs_artifact = _serialized_json_bytes(base_result) > 4 * 1024
  artifact_rows = [
      {
          "result_type": section_key,
          "result_index": result_index,
          "result": json.dumps(
              (
                  row["value"]
                  if section_kinds[section_key] == "list"
                  else {
                      "entry_key": row["entry_key"],
                      "value": row["value"],
                  }
              ),
              ensure_ascii=False,
              separators=(",", ":"),
              default=str,
          ),
      }
      for section_key in section_keys
      for result_index, row in enumerate(section_values[section_key])
  ]
  if base_needs_artifact:
    artifact_rows.append(
        {
            "result_type": "response_metadata",
            "result_index": 0,
            "result": json.dumps(
                base_result,
                ensure_ascii=False,
                separators=(",", ":"),
                default=str,
            ),
        }
    )
  artifact_columns = ["result_type", "result_index", "result"]
  if defer_artifact_write:
    snapshot_token = _store_materialized_snapshot(
        artifact_rows, public_schema=public_schema
    )
    artifact = {
        "available": True,
        "row_count": len(artifact_rows),
        "columns": artifact_columns,
        "export_call": {
            "tool": "export_materialized_response_csv",
            "arguments": {"snapshot_token": snapshot_token},
        },
        "expires_after_seconds": _MATERIALIZED_SNAPSHOT_CACHE_TTL_SECONDS,
    }
  else:
    try:
      file_path, columns, bytes_written = write_rows_to_temp_csv(
          artifact_rows,
          columns=artifact_columns,
      )
      artifact = {
          "available": True,
          "file_path": file_path,
          "row_count": len(artifact_rows),
          "bytes_written": bytes_written,
          "columns": columns,
          **managed_temp_artifact_metadata(file_path),
      }
    except (OSError, ToolError) as exc:
      if artifact_failure_is_error:
        raise
      artifact = {
          "available": False,
          "row_count": len(artifact_rows),
          "error": str(exc),
          "mutation_completed": True,
          "do_not_retry_mutation": True,
          "recovery": (
              "The Google Ads mutation already completed. Do not repeat it. "
              "Use the corresponding list/read tool to verify final state."
          ),
      }
  effective_truncation_note = (
      truncation_note
      if artifact["available"]
      else (
          "Inline result arrays were bounded, but the artifact could not be "
          f"written. Inspect {artifact_key}. If this was a mutation, it "
          "already completed; do not retry it."
      )
  )

  metadata_omitted_fields = []
  if base_needs_artifact:
    compact_base_result = {}
    for field_name, value in base_result.items():
      candidate = {**compact_base_result, field_name: value}
      if _serialized_json_bytes(candidate) <= 4 * 1024:
        compact_base_result[field_name] = value
      else:
        metadata_omitted_fields.append(field_name)
        placeholder = {
            "inline_omitted": True,
            "reason": "whole_response_byte_budget",
            "full_value_available_in": artifact_key,
        }
        candidate = {**compact_base_result, field_name: placeholder}
        if _serialized_json_bytes(candidate) <= 4 * 1024:
          compact_base_result[field_name] = placeholder
    base_result = compact_base_result

  def _assemble_result(
      current_delivery: dict[str, Any],
      current_sections: dict[str, list[dict[str, Any]]],
  ) -> dict[str, Any]:
    delivery_metadata = {
        key: value
        for key, value in current_delivery.items()
        if key != "sections"
    }
    if metadata_omitted_fields:
      omitted_field_preview = []
      for field_name in metadata_omitted_fields:
        candidate = [*omitted_field_preview, field_name]
        if len(candidate) > 25 or _serialized_json_bytes(candidate) > 1024:
          break
        omitted_field_preview = candidate
      delivery_metadata.update(
          {
              "metadata_omitted_field_count": len(metadata_omitted_fields),
              "metadata_omitted_fields": omitted_field_preview,
              "metadata_omitted_fields_truncated": (
                  len(omitted_field_preview) < len(metadata_omitted_fields)
              ),
          }
      )

    def _restore_section(
        section_key: str,
        rows: list[dict[str, Any]],
    ) -> list[Any] | dict[Any, Any]:
      if section_kinds[section_key] == "list":
        return [row["value"] for row in rows]
      return {row["entry_key"]: row["value"] for row in rows}

    return {
        **base_result,
        **{
            section_key: _restore_section(
                section_key,
                current_sections[section_key],
            )
            for section_key in section_keys
        },
        "complete_counts": {
            section_key: len(section_values[section_key])
            for section_key in section_keys
        },
        "returned_counts": delivery_metadata["returned_counts"],
        "shared_inline_delivery": delivery_metadata,
        "truncated": True,
        artifact_key: artifact,
        "truncation_note": effective_truncation_note,
    }

  result = _assemble_result(delivery, bounded_sections)
  while _serialized_json_bytes(result) > max_bytes and any(
      bounded_sections.values()
  ):
    overflow_bytes = _serialized_json_bytes(result) - max_bytes
    section_byte_limit = max(
        0,
        section_byte_limit - overflow_bytes - 256,
    )
    delivery_with_sections = bound_inline_sections(
        section_values,
        max_bytes=section_byte_limit,
    )
    bounded_sections = delivery_with_sections["sections"]
    result = _assemble_result(delivery_with_sections, bounded_sections)
  return result


def finalize_bounded_response(
    response: dict[str, Any],
    section_keys: tuple[str, ...],
    *,
    max_bytes: int = INLINE_RESPONSE_BYTE_LIMIT,
    public_schema: bool = False,
) -> dict[str, Any]:
  """Finalizes a variable-cardinality read under one whole-response budget.

  Every requested source row is still fetched before this presentation step.
  Small responses retain their existing shape. If sections or enrichment make
  the serialized response too large, the inline representation is bounded
  across all named list/dict sections. The read stores an in-memory exact
  snapshot and returns an explicit local-write export call; it never writes a
  file implicitly. Callers should also retain exact source snapshot exports.
  """
  return build_bounded_materialized_response(
      response,
      section_keys,
      artifact_key="full_materialized_response_export",
      truncation_note=(
          "Inline read sections were bounded across the whole response. "
          "Call full_materialized_response_export.export_call to write every "
          "already-materialized section item and any omitted response "
          "metadata to CSV. Exact source export calls remain valid."
      ),
      defer_artifact_write=True,
      max_bytes=max_bytes,
      public_schema=public_schema,
  )


def build_bounded_mutation_response(
    mutation_result: dict[str, Any],
    section_keys: tuple[str, ...],
) -> dict[str, Any]:
  """Bounds mutation arrays without restricting applied operations."""
  return build_bounded_materialized_response(
      mutation_result,
      section_keys,
      artifact_key="full_mutation_result_artifact",
      truncation_note=(
          "The mutation used every input. Inline result arrays were bounded; "
          "full_mutation_result_artifact contains every already-fetched result "
          "item, including all success and failure details."
      ),
      artifact_failure_is_error=False,
  )


def format_value(value: Any) -> Any:
  """Formats a value from a Google Ads API response."""
  if isinstance(value, proto.marshal.collections.repeated.Repeated):
    return_value = [format_value(i) for i in value]
  elif isinstance(value, proto.Message):
    # covert to json first to avoid serialization issues
    return_value = proto.Message.to_json(
        value,
        use_integers_for_enums=False,
    )
    return_value = json.loads(return_value)
  elif isinstance(value, FieldMask):
    return_value = {"paths": list(value.paths)}
  elif isinstance(value, ProtobufMessage):
    return_value = MessageToDict(
        value,
        preserving_proto_field_name=True,
    )
  elif isinstance(value, proto.Enum):
    return_value = value.name
  else:
    return_value = value

  return return_value


_NUMBER_TYPES = frozenset(
    (
        FieldDescriptor.CPPTYPE_INT32,
        FieldDescriptor.CPPTYPE_INT64,
        FieldDescriptor.CPPTYPE_UINT32,
        FieldDescriptor.CPPTYPE_UINT64,
        FieldDescriptor.CPPTYPE_FLOAT,
        FieldDescriptor.CPPTYPE_DOUBLE,
    )
)
_LIFT_METRIC_PREFIXES = (
    "absolute_brand_lift",
    "brand_lift_",
    "conversion_lift_",
    "cost_per_incremental_conversion",
    "cost_per_lifted_cookie",
    "fractional_lifted_cookies",
    "headroom_brand_lift",
    "incremental_conversion",
    "relative_brand_lift",
    "relative_conversion_lift",
    "relative_conversion_value_lift",
)


def _extract_gaql_field_value(row: Any, field_name: str) -> Any:
  """Keeps missing lift statistics distinct from zeros in native API rows."""
  if field_name.startswith("metrics."):
    metric_name = field_name.removeprefix("metrics.")
    if metric_name.startswith(_LIFT_METRIC_PREFIXES):
      native_row = (
          proto.Message.pb(row) if isinstance(row, proto.Message) else row
      )
      metrics = getattr(native_row, "metrics", None)
      if isinstance(metrics, ProtobufMessage):
        field = metrics.DESCRIPTOR.fields_by_name.get(metric_name)
        if field is not None and field.has_presence:
          # Unavailable p-values must not become zero and imply significance.
          # A present zero is a distinct API observation and remains zero.
          if not metrics.HasField(metric_name):
            return None
  return format_value(get_nested_attr(row, field_name))


def _is_set(message: Any, names: Iterable[str]) -> bool:
  """Returns whether Google sent the field at the end of a path."""
  for name in names:
    if not message.HasField(name):
      return False
    message = getattr(message, name)
  return True


@functools.lru_cache(maxsize=256)
def _native_columns(row_descriptor: Any, paths: tuple[str, ...]) -> dict[
    str,
    tuple[Callable[[Any], Any], dict[int, str] | None, tuple[str, ...] | None],
]:
  """Maps scalar and enum columns to how they are read.

  Each has a protobuf getter, the names of an enum, and for a number the path
  that shows whether Google sent it. Repeated, message, and presence-sensitive
  lift columns are left out because they need _extract_gaql_field_value.
  """
  columns = {}
  for path in paths:
    if path.removeprefix("metrics.").startswith(_LIFT_METRIC_PREFIXES):
      continue
    message = row_descriptor
    native_names = []
    for name in path.split("."):
      fields = message.fields_by_name if message else {}
      # The SDK renames fields that shadow Python names, as in type_.
      field = fields.get(name) or fields.get(f"{name}_")
      if field is None or field.is_repeated:
        break
      native_names.append(field.name)
      message = field.message_type
    else:
      if message is None:
        columns[path] = (
            operator.attrgetter(".".join(native_names)),
            {value.number: value.name for value in field.enum_type.values}
            if field.enum_type
            else None,
            # Without presence of its own, a number is missing with its parent.
            tuple(native_names if field.has_presence else native_names[:-1])
            if field.cpp_type in _NUMBER_TYPES
            else None,
        )
  return columns


def iter_batch_values(
    batch: Any,
    read_other: Callable[[Any, str], Any] = _extract_gaql_field_value,
    missing_numbers_as_none: bool = False,
) -> Iterator[tuple[Any, ...]]:
  """Yields plain values, reading scalars and enums without proto-plus.

  Values follow the order of batch.field_mask.paths. read_other gets a row and
  a path for the repeated, message and lift columns. A number that Google left
  out, such as the quality score of a keyword without one, reads as 0 unless
  missing_numbers_as_none is set.
  """
  paths = tuple(batch.field_mask.paths)
  native_rows = (
      list(proto.Message.pb(batch).results)
      if isinstance(batch, proto.Message)
      else []
  )
  native = (
      _native_columns(native_rows[0].DESCRIPTOR, paths) if native_rows else {}
  )
  rows = [] if native.keys() >= set(paths) else list(batch.results)

  def read_column(path: str) -> Iterable[Any]:
    if path not in native:
      return (read_other(row, path) for row in rows)
    getter, names, number = native[path]
    values = map(getter, native_rows)
    if missing_numbers_as_none and number:
      return (
          value if value or _is_set(row, number) else None
          for value, row in zip(values, native_rows)
      )
    # Keep the number when Google returns an enum value newer than the SDK.
    return (names.get(v, v) for v in values) if names else values

  return zip(*map(read_column, paths))


def _iter_batch_dicts(batch: Any) -> Iterator[dict[str, Any]]:
  """Yields plain rows keyed by GAQL field name."""
  paths = tuple(batch.field_mask.paths)
  for values in iter_batch_values(batch):
    yield dict(zip(paths, values))


def gaql_results_to_dicts(query_res: Any) -> list[dict[str, Any]]:
  """Converts a Google Ads search stream response into plain dict rows."""
  return [row for batch in query_res for row in _iter_batch_dicts(batch)]


def _decode_page_token(
    page_token: str | None,
) -> tuple[str | None, int, int | None]:
  """Decodes a snapshot-bound page token."""
  if not page_token:
    return None, 0, None
  if not isinstance(page_token, str):
    raise ToolError("Invalid page_token.")
  match = re.fullmatch(
      r"([0-9a-f]{32}):([0-9]+)(?::([0-9]+))?",
      page_token,
  )
  if not match:
    raise ToolError("Invalid page_token.")
  offset_text = match.group(2)
  page_size_text = match.group(3)
  if len(offset_text) > 18 or (
      page_size_text is not None and len(page_size_text) > 18
  ):
    raise ToolError("Invalid page_token.")
  try:
    offset = int(offset_text)
    bound_page_size = (
        int(page_size_text) if page_size_text is not None else None
    )
  except ValueError as exc:
    raise ToolError("Invalid page_token.") from exc
  if bound_page_size is not None and bound_page_size <= 0:
    raise ToolError("Invalid page_token.")
  return match.group(1), offset, bound_page_size


def _encode_snapshot_token(
    snapshot_id: str,
    *,
    page_size: int | None = None,
    total_page_count: int | None = None,
    byte_limited: bool = False,
) -> str:
  """Builds an opaque exact-snapshot token with optional delivery metadata."""
  token = f"{_SNAPSHOT_TOKEN_PREFIX}{snapshot_id}"
  if page_size is None or total_page_count is None:
    return token
  return f"{token}:{page_size}:{total_page_count}:{int(byte_limited)}"


def _snapshot_delivery_metadata(
    snapshot_token: str,
) -> tuple[int | None, int | None, bool]:
  """Returns page-size metadata carried by a snapshot token."""
  match = re.fullmatch(
      rf"{re.escape(_SNAPSHOT_TOKEN_PREFIX)}([0-9a-f]{{32}})"
      r"(?::([0-9]+):([0-9]+):([01]))?",
      snapshot_token,
  )
  if not match:
    raise ToolError(
        "Invalid snapshot_token. Use the exact bulk_export_call returned by "
        "the original list or report response."
    )
  if match.group(2) is None:
    return None, None, False
  return int(match.group(2)), int(match.group(3)), match.group(4) == "1"


def _decode_snapshot_token(snapshot_token: str) -> str:
  """Validates an exact-snapshot export token."""
  if not isinstance(snapshot_token, str):
    raise ToolError(
        "Invalid snapshot_token. Use the exact bulk_export_call returned by "
        "the original list or report response."
    )
  match = re.fullmatch(
      rf"{re.escape(_SNAPSHOT_TOKEN_PREFIX)}([0-9a-f]{{32}})"
      r"(?::[0-9]+:[0-9]+:[01])?",
      snapshot_token,
  )
  if not match:
    raise ToolError(
        "Invalid snapshot_token. Use the exact bulk_export_call returned by "
        "the original list or report response."
    )
  return match.group(1)


def _page_cache_key(
    query: str,
    customer_id: str,
    login_customer_id: str | None,
    row_sort_fields: tuple[str, ...] | None = None,
) -> _PagedQueryCacheKey:
  """Builds a stable cache key for paged GAQL queries."""
  return (
      _page_cache_scope(),
      customer_id,
      login_customer_id,
      query,
      tuple(row_sort_fields or ()),
  )


def _page_cache_scope() -> str:
  """Returns the credential scope used by paged-query snapshots."""
  return get_ads_credential_cache_scope()


def get_ads_credential_cache_scope() -> str:
  """Returns a non-secret identity for the active Google Ads credentials."""
  access_token = get_access_token()
  if access_token and access_token.token:
    token_digest = hashlib.sha256(
        str(access_token.token).encode("utf-8")
    ).hexdigest()
    return f"oauth:{token_digest}"

  default_path = f"{ROOT_DIR}/google-ads.yaml"
  credentials_path = os.path.realpath(
      os.environ.get("GOOGLE_ADS_CREDENTIALS", default_path)
  )
  try:
    credentials_stat = os.stat(credentials_path)
  except OSError as exc:
    raise FileNotFoundError(
        "Google Ads credentials YAML file is not found. "
        "Check [GOOGLE_ADS_CREDENTIALS] config."
    ) from exc
  return (
      f"yaml:{credentials_path}:{credentials_stat.st_dev}:"
      f"{credentials_stat.st_ino}:{credentials_stat.st_ctime_ns}:"
      f"{credentials_stat.st_mtime_ns}:{credentials_stat.st_size}"
  )


def _prune_materialized_snapshot_cache_unlocked(now: float) -> None:
  """Removes expired deferred read exports while holding the cache lock."""
  expired_keys = [
      cache_key
      for cache_key, (cached_at, _, _) in _MATERIALIZED_SNAPSHOT_CACHE.items()
      if now - cached_at > _MATERIALIZED_SNAPSHOT_CACHE_TTL_SECONDS
  ]
  for cache_key in expired_keys:
    _MATERIALIZED_SNAPSHOT_CACHE.pop(cache_key, None)


def _store_materialized_snapshot(
    rows: list[dict[str, Any]], *, public_schema: bool = False
) -> str:
  """Stores one exact read result for a later explicit local-write export."""
  credential_scope = (
      _PUBLIC_SCHEMA_SNAPSHOT_SCOPE
      if public_schema
      else get_ads_credential_cache_scope()
  )
  snapshot_id = uuid.uuid4().hex
  cache_key = (credential_scope, snapshot_id)
  with _MATERIALIZED_SNAPSHOT_CACHE_LOCK:
    _prune_materialized_snapshot_cache_unlocked(time.monotonic())
    _MATERIALIZED_SNAPSHOT_CACHE[cache_key] = (
        time.monotonic(),
        rows,
        _serialized_json_bytes(rows),
    )
    _MATERIALIZED_SNAPSHOT_CACHE.move_to_end(cache_key)
    scoped_keys = [
        current_key
        for current_key in _MATERIALIZED_SNAPSHOT_CACHE
        if current_key[0] == credential_scope
    ]
    while (
        len(scoped_keys) > _MATERIALIZED_SNAPSHOT_CACHE_MAX_ENTRIES_PER_SCOPE
    ):
      _MATERIALIZED_SNAPSHOT_CACHE.pop(scoped_keys.pop(0), None)
    while (
        len(_MATERIALIZED_SNAPSHOT_CACHE)
        > _MATERIALIZED_SNAPSHOT_CACHE_MAX_ENTRIES
    ):
      _MATERIALIZED_SNAPSHOT_CACHE.popitem(last=False)
    retained_bytes = sum(
        cache_entry[2] for cache_entry in _MATERIALIZED_SNAPSHOT_CACHE.values()
    )
    while (
        retained_bytes > _MATERIALIZED_SNAPSHOT_CACHE_MAX_BYTES
        and len(_MATERIALIZED_SNAPSHOT_CACHE) > 1
    ):
      _, removed_entry = _MATERIALIZED_SNAPSHOT_CACHE.popitem(last=False)
      retained_bytes -= removed_entry[2]
  prefix = (
      _PUBLIC_SCHEMA_SNAPSHOT_TOKEN_PREFIX
      if public_schema
      else _MATERIALIZED_SNAPSHOT_TOKEN_PREFIX
  )
  return f"{prefix}{snapshot_id}"


def _get_materialized_snapshot_rows(
    snapshot_token: str,
) -> list[dict[str, Any]]:
  """Returns a credential-scoped deferred read export snapshot."""
  if not isinstance(snapshot_token, str):
    raise ToolError(
        "Invalid materialized snapshot_token. Use the exact export_call "
        "returned by the original read response."
    )
  public_schema = snapshot_token.startswith(
      _PUBLIC_SCHEMA_SNAPSHOT_TOKEN_PREFIX
  )
  prefix = (
      _PUBLIC_SCHEMA_SNAPSHOT_TOKEN_PREFIX
      if public_schema
      else _MATERIALIZED_SNAPSHOT_TOKEN_PREFIX
  )
  match = re.fullmatch(
      rf"{re.escape(prefix)}([0-9a-f]{{32}})",
      snapshot_token,
  )
  if not match:
    raise ToolError(
        "Invalid materialized snapshot_token. Use the exact export_call "
        "returned by the original read response."
    )
  credential_scope = (
      _PUBLIC_SCHEMA_SNAPSHOT_SCOPE
      if public_schema
      else get_ads_credential_cache_scope()
  )
  cache_key = (credential_scope, match.group(1))
  with _MATERIALIZED_SNAPSHOT_CACHE_LOCK:
    now = time.monotonic()
    _prune_materialized_snapshot_cache_unlocked(now)
    cache_entry = _MATERIALIZED_SNAPSHOT_CACHE.get(cache_key)
    if cache_entry is None:
      raise ToolError(
          "materialized snapshot_token expired, was evicted, or belongs to "
          "different Google Ads credentials. Rerun the original read to "
          "create a fresh export_call."
      )
    _MATERIALIZED_SNAPSHOT_CACHE.move_to_end(cache_key)
    return deepcopy(cache_entry[1])


def _insert_page_plan_batch(
    connection: sqlite3.Connection,
    plans: Sequence[tuple[int, int, int, int, int, int]],
) -> None:
  """Writes one bounded batch of page boundaries to a snapshot spool."""
  connection.executemany(
      "INSERT OR IGNORE INTO page_plans "
      "(page_size, start_offset, end_offset, inline_bytes, "
      "omitted_count, byte_limited) VALUES (?, ?, ?, ?, ?, ?)",
      plans,
  )


class _SpooledGaqlSnapshot:
  """Immutable disk-backed GAQL rows with bounded page reads."""

  def __init__(
      self,
      file_path: str,
      row_count: int,
      columns: tuple[str, ...],
  ):
    self.file_path = file_path
    self.row_count = row_count
    self.columns = columns
    self._plan_lock = threading.Lock()
    self.query_metadata: dict[str, Any] = {}
    self.preparation_metadata: dict[str, Any] = {}

  @property
  def serialized_bytes(self) -> int:
    """Returns the current spool size, including materialized page plans."""
    return (
        os.path.getsize(self.file_path)
        + _serialized_json_bytes(self.query_metadata)
        + _serialized_json_bytes(self.preparation_metadata)
    )

  def __del__(self):
    with contextlib.suppress(OSError):
      os.remove(self.file_path)

  def iter_rows(self) -> Iterator[dict[str, Any]]:
    """Streams ordered rows without retaining the full result in memory."""
    with sqlite3.connect(self.file_path) as connection:
      cursor = connection.execute(
          "SELECT payload FROM ordered_rows ORDER BY position"
      )
      for (payload,) in cursor:
        yield json.loads(payload)

  def row_at(self, position: int) -> dict[str, Any]:
    """Returns one zero-based ordered row."""
    with sqlite3.connect(self.file_path) as connection:
      result = connection.execute(
          "SELECT payload FROM ordered_rows WHERE position = ?",
          (position + 1,),
      ).fetchone()
    if result is None:
      raise IndexError(position)
    return json.loads(result[0])

  def rows_between(self, start: int, end: int) -> list[dict[str, Any]]:
    """Returns one bounded half-open row interval."""
    with sqlite3.connect(self.file_path) as connection:
      cursor = connection.execute(
          "SELECT payload FROM ordered_rows "
          "WHERE position > ? AND position <= ? ORDER BY position",
          (start, end),
      )
      return [json.loads(payload) for (payload,) in cursor]

  def ensure_page_plan(self, page_size: int) -> None:
    """Materializes compact page boundaries in SQLite, not Python memory."""
    with self._plan_lock, sqlite3.connect(self.file_path) as connection:
      existing = connection.execute(
          "SELECT 1 FROM page_plans WHERE page_size = ? LIMIT 1",
          (page_size,),
      ).fetchone()
      if existing is not None or self.row_count == 0:
        return

      cursor = connection.execute(
          "SELECT position, row_bytes FROM ordered_rows ORDER BY position"
      )
      start_offset = 0
      page_bytes = 2
      displayed_count = 0
      plans = []

      def _append_plan(
          plan: tuple[int, int, int, int, int, int],
      ) -> None:
        plans.append(plan)
        if len(plans) < _PAGE_PLAN_INSERT_BATCH_SIZE:
          return
        _insert_page_plan_batch(connection, plans)
        plans.clear()

      for position, row_bytes in cursor:
        row_offset = position - 1
        oversized_row = row_bytes > _MAX_INLINE_PAGE_BYTES - 2
        if oversized_row and displayed_count:
          _append_plan(
              (
                  page_size,
                  start_offset,
                  row_offset,
                  page_bytes,
                  0,
                  1,
              )
          )
          start_offset = row_offset
          page_bytes = 2
          displayed_count = 0
        if oversized_row:
          placeholder = {
              _INLINE_OMISSION_KEY: {
                  "row_index": row_offset,
                  "serialized_bytes": row_bytes,
                  "reason": "single_row_exceeds_inline_byte_budget",
                  "full_row_available_via": "bulk_export_call",
              }
          }
          _append_plan(
              (
                  page_size,
                  start_offset,
                  row_offset + 1,
                  _serialized_json_bytes([placeholder]),
                  1,
                  1,
              )
          )
          start_offset = row_offset + 1
          page_bytes = 2
          displayed_count = 0
          continue
        separator_bytes = 1 if displayed_count else 0
        if displayed_count and (
            displayed_count >= page_size
            or page_bytes + separator_bytes + row_bytes
            > _MAX_INLINE_PAGE_BYTES
        ):
          _append_plan(
              (
                  page_size,
                  start_offset,
                  row_offset,
                  page_bytes,
                  0,
                  int(displayed_count < page_size),
              )
          )
          start_offset = row_offset
          page_bytes = 2
          displayed_count = 0
          separator_bytes = 0
        page_bytes += separator_bytes + row_bytes
        displayed_count += 1
      if displayed_count:
        _append_plan(
            (
                page_size,
                start_offset,
                self.row_count,
                page_bytes,
                0,
                0,
            )
        )
      if plans:
        _insert_page_plan_batch(connection, plans)

  def page(self, page_size: int, offset: int) -> dict[str, Any] | None:
    """Reads one validated page and compact plan metadata."""
    self.ensure_page_plan(page_size)
    if self.row_count == 0 and offset == 0:
      return {
          "start_offset": 0,
          "end_offset": 0,
          "rows": [],
          "inline_bytes": 2,
          "inline_omitted_row_count": 0,
          "byte_limited": False,
          "total_page_count": 0,
          "byte_limited_pagination": False,
      }
    with sqlite3.connect(self.file_path) as connection:
      plan = connection.execute(
          "SELECT end_offset, inline_bytes, omitted_count, byte_limited "
          "FROM page_plans WHERE page_size = ? AND start_offset = ?",
          (page_size, offset),
      ).fetchone()
      totals = connection.execute(
          "SELECT COUNT(*), COALESCE(MAX(byte_limited), 0) "
          "FROM page_plans WHERE page_size = ?",
          (page_size,),
      ).fetchone()
    if plan is None:
      return None
    end_offset, inline_bytes, omitted_count, byte_limited = plan
    if omitted_count:
      row = self.row_at(offset)
      row_bytes = _serialized_json_bytes(row)
      page_rows = [
          {
              _INLINE_OMISSION_KEY: {
                  "row_index": offset,
                  "serialized_bytes": row_bytes,
                  "reason": "single_row_exceeds_inline_byte_budget",
                  "full_row_available_via": "bulk_export_call",
              }
          }
      ]
    else:
      page_rows = self.rows_between(offset, end_offset)
    return {
        "start_offset": offset,
        "end_offset": end_offset,
        "rows": page_rows,
        "inline_bytes": inline_bytes,
        "inline_omitted_row_count": omitted_count,
        "byte_limited": bool(byte_limited),
        "total_page_count": totals[0],
        "byte_limited_pagination": bool(totals[1]),
    }


class _SpooledRows(Sequence[dict[str, Any]]):
  """Repeatable sequence view over a live immutable spool snapshot."""

  def __init__(self, snapshot: _SpooledGaqlSnapshot):
    self._snapshot = snapshot

  def __len__(self) -> int:
    return self._snapshot.row_count

  @property
  def query_metadata(self) -> dict[str, Any]:
    """Returns captured preparation facts without resolving dates again."""
    return deepcopy(
        {
            **self._snapshot.preparation_metadata,
            **self._snapshot.query_metadata,
        }
    )

  def __iter__(self) -> Iterator[dict[str, Any]]:
    return self._snapshot.iter_rows()

  def __getitem__(self, index):
    if isinstance(index, slice):
      start, stop, step = index.indices(len(self))
      if step == 1:
        return self._snapshot.rows_between(start, stop)
      return [
          self._snapshot.row_at(position)
          for position in range(start, stop, step)
      ]
    if index < 0:
      index += len(self)
    return self._snapshot.row_at(index)

  def __eq__(self, other: Any) -> bool:
    if isinstance(other, Sequence):
      return list(self) == list(other)
    return False


@contextlib.contextmanager
def gaql_snapshot_group() -> Iterator[str]:
  """Groups every exact GAQL snapshot created by one public read tool.

  Cache bounds evict groups atomically, so a composite response never returns
  one live export token and another token that was already evicted while the
  response was still being assembled. Nested read helpers inherit the outer
  group. The newest group may temporarily exceed ordinary cache bounds, just
  as one oversized exact snapshot already could, and remains subject to the
  normal TTL and eviction caused by later independent reads.
  """
  inherited_group_id = _CURRENT_PAGED_QUERY_GROUP.get()
  if inherited_group_id is not None:
    yield inherited_group_id
    return

  group_id = uuid.uuid4().hex
  group_token = _CURRENT_PAGED_QUERY_GROUP.set(group_id)
  with _PAGED_QUERY_CACHE_LOCK:
    _ACTIVE_PAGED_QUERY_GROUPS[group_id] = (
        _ACTIVE_PAGED_QUERY_GROUPS.get(group_id, 0) + 1
    )
  try:
    yield group_id
  finally:
    _CURRENT_PAGED_QUERY_GROUP.reset(group_token)
    with _PAGED_QUERY_CACHE_LOCK:
      remaining_uses = _ACTIVE_PAGED_QUERY_GROUPS.get(group_id, 1) - 1
      if remaining_uses:
        _ACTIVE_PAGED_QUERY_GROUPS[group_id] = remaining_uses
      else:
        _ACTIVE_PAGED_QUERY_GROUPS.pop(group_id, None)


def _snapshot_cache_key(
    query_key: _PagedQueryCacheKey,
    snapshot_id: str,
) -> _PagedSnapshotCacheKey:
  """Builds the cache key for one exact query-result snapshot."""
  return (*query_key, snapshot_id)


def _snapshot_query_key(
    snapshot_key: _PagedSnapshotCacheKey,
) -> _PagedQueryCacheKey:
  """Returns a snapshot cache key's query-identity portion."""
  return (
      snapshot_key[0],
      snapshot_key[1],
      snapshot_key[2],
      snapshot_key[3],
      snapshot_key[4],
  )


def _remove_page_snapshot_unlocked(
    snapshot_key: _PagedSnapshotCacheKey,
) -> None:
  """Removes a snapshot and any latest-query pointer to it."""
  _PAGED_QUERY_CACHE.pop(snapshot_key, None)
  group_ids = _PAGED_QUERY_SNAPSHOT_GROUPS.pop(snapshot_key, set())
  for group_id in group_ids:
    group_snapshot_keys = _PAGED_QUERY_GROUP_SNAPSHOTS.get(group_id)
    if group_snapshot_keys is None:
      continue
    group_snapshot_keys.discard(snapshot_key)
    if not group_snapshot_keys:
      _PAGED_QUERY_GROUP_SNAPSHOTS.pop(group_id, None)
  query_key = _snapshot_query_key(snapshot_key)
  if _PAGED_QUERY_LATEST.get(query_key) == snapshot_key[5]:
    _PAGED_QUERY_LATEST.pop(query_key, None)


def _get_page_snapshot_unlocked(
    query_key: _PagedQueryCacheKey,
    snapshot_id: str,
) -> _SpooledGaqlSnapshot | None:
  """Returns one exact cached snapshot while the cache lock is held."""
  snapshot_key = _snapshot_cache_key(query_key, snapshot_id)
  cache_entry = _PAGED_QUERY_CACHE.get(snapshot_key)
  if not cache_entry:
    return None

  cached_at, cached_snapshot, _ = cache_entry
  component_keys = _snapshot_component_keys(snapshot_key)
  component_group_ids = {
      group_id
      for component_key in component_keys
      for group_id in _snapshot_group_ids(component_key)
  }
  if (
      time.monotonic() - cached_at
  ) > _PAGED_QUERY_CACHE_TTL_SECONDS and not component_group_ids.intersection(
      _ACTIVE_PAGED_QUERY_GROUPS
  ):
    _remove_page_snapshot_component_unlocked(component_keys)
    return None

  if _CURRENT_PAGED_QUERY_GROUP.get() is not None:
    _associate_snapshot_with_current_group_unlocked(
        snapshot_key,
        snapshot_id,
    )
  _PAGED_QUERY_CACHE.move_to_end(snapshot_key)
  return cached_snapshot


def _get_export_snapshot_rows(snapshot_token: str) -> _SpooledRows:
  """Returns the exact cached rows authorized for the active credentials."""
  snapshot_id = _decode_snapshot_token(snapshot_token)
  credential_scope = _page_cache_scope()
  with _PAGED_QUERY_CACHE_LOCK:
    snapshot_key = next(
        (
            cache_key
            for cache_key in _PAGED_QUERY_CACHE
            if cache_key[0] == credential_scope and cache_key[5] == snapshot_id
        ),
        None,
    )
    if snapshot_key is not None:
      snapshot = _get_page_snapshot_unlocked(
          _snapshot_query_key(snapshot_key),
          snapshot_id,
      )
      if snapshot is not None:
        return _SpooledRows(snapshot)

  raise ToolError(
      "snapshot_token expired, was evicted, or belongs to different Google "
      "Ads credentials. Call the original list or report tool again without "
      "page_token, then promptly use the new bulk_export_call it returns."
  )


def get_gaql_page_metadata(page_token: str | None) -> dict[str, Any]:
  """Reads bound calendar metadata from an authorized immutable snapshot."""
  if page_token is None or not re.fullmatch(
      r"[0-9a-f]{32}:\d+(?::\d+)?", page_token
  ):
    return {}
  snapshot_id, _, _ = _decode_page_token(page_token)
  rows = _get_export_snapshot_rows(_encode_snapshot_token(snapshot_id))
  return deepcopy(rows._snapshot.query_metadata)  # pylint: disable=protected-access


def _prune_page_cache_unlocked(now: float) -> None:
  """Removes expired snapshots and dangling latest-query pointers."""
  expired_snapshot_keys = [
      snapshot_key
      for snapshot_key, cache_entry in _PAGED_QUERY_CACHE.items()
      if (
          (now - cache_entry[0]) > _PAGED_QUERY_CACHE_TTL_SECONDS
          and not _snapshot_group_ids(snapshot_key).intersection(
              _ACTIVE_PAGED_QUERY_GROUPS
          )
      )
  ]
  for snapshot_key in expired_snapshot_keys:
    if snapshot_key not in _PAGED_QUERY_CACHE:
      continue
    component_keys = _snapshot_component_keys(snapshot_key)
    component_group_ids = {
        group_id
        for component_key in component_keys
        for group_id in _snapshot_group_ids(component_key)
    }
    if component_group_ids.intersection(_ACTIVE_PAGED_QUERY_GROUPS):
      continue
    _remove_page_snapshot_component_unlocked(component_keys)

  dangling_query_keys = [
      query_key
      for query_key, snapshot_id in _PAGED_QUERY_LATEST.items()
      if _snapshot_cache_key(query_key, snapshot_id) not in _PAGED_QUERY_CACHE
  ]
  for query_key in dangling_query_keys:
    _PAGED_QUERY_LATEST.pop(query_key, None)

  stale_group_keys = [
      snapshot_key
      for snapshot_key in _PAGED_QUERY_SNAPSHOT_GROUPS
      if snapshot_key not in _PAGED_QUERY_CACHE
  ]
  for snapshot_key in stale_group_keys:
    group_ids = _PAGED_QUERY_SNAPSHOT_GROUPS.pop(snapshot_key, set())
    for group_id in group_ids:
      group_snapshot_keys = _PAGED_QUERY_GROUP_SNAPSHOTS.get(group_id)
      if group_snapshot_keys is None:
        continue
      group_snapshot_keys.discard(snapshot_key)
      if not group_snapshot_keys:
        _PAGED_QUERY_GROUP_SNAPSHOTS.pop(group_id, None)


def _snapshot_group_ids(snapshot_key: _PagedSnapshotCacheKey) -> set[str]:
  """Returns every public-response group that advertises one snapshot."""
  return _PAGED_QUERY_SNAPSHOT_GROUPS.get(
      snapshot_key,
      {snapshot_key[5]},
  )


def _associate_snapshot_with_current_group_unlocked(
    snapshot_key: _PagedSnapshotCacheKey,
    fallback_group_id: str,
) -> str:
  """Associates a reused snapshot with the response now advertising it."""
  group_id = _CURRENT_PAGED_QUERY_GROUP.get() or fallback_group_id
  _PAGED_QUERY_SNAPSHOT_GROUPS.setdefault(snapshot_key, set()).add(group_id)
  _PAGED_QUERY_GROUP_SNAPSHOTS.setdefault(group_id, set()).add(snapshot_key)
  return group_id


def _snapshot_component_keys(
    seed_snapshot_key: _PagedSnapshotCacheKey,
) -> set[_PagedSnapshotCacheKey]:
  """Returns the transitive atomic component for overlapping responses."""
  component_keys = set()
  pending_keys = [seed_snapshot_key]
  visited_group_ids = set()
  while pending_keys:
    snapshot_key = pending_keys.pop()
    if snapshot_key in component_keys:
      continue
    component_keys.add(snapshot_key)
    for group_id in _snapshot_group_ids(snapshot_key):
      if group_id in visited_group_ids:
        continue
      visited_group_ids.add(group_id)
      pending_keys.extend(_PAGED_QUERY_GROUP_SNAPSHOTS.get(group_id, ()))
  return component_keys


def _remove_page_snapshot_component_unlocked(
    snapshot_keys: set[_PagedSnapshotCacheKey],
) -> None:
  """Evicts overlapping exact-response groups as one indivisible unit."""
  for snapshot_key in snapshot_keys:
    _remove_page_snapshot_unlocked(snapshot_key)


def _oldest_removable_snapshot_component(
    snapshot_keys: Sequence[_PagedSnapshotCacheKey],
    preserved_group_id: str,
) -> set[_PagedSnapshotCacheKey] | None:
  """Returns the oldest inactive component that can be evicted atomically."""
  for snapshot_key in snapshot_keys:
    component_keys = _snapshot_component_keys(snapshot_key)
    component_group_ids = {
        group_id
        for component_key in component_keys
        for group_id in _snapshot_group_ids(component_key)
    }
    if preserved_group_id in component_group_ids:
      continue
    if component_group_ids.intersection(_ACTIVE_PAGED_QUERY_GROUPS):
      continue
    return component_keys
  return None


def _enforce_page_cache_bounds_unlocked(
    credential_scope: str,
    preserved_group_id: str,
) -> None:
  """Applies cache bounds without splitting an advertised snapshot group."""
  while True:
    scoped_snapshot_keys = [
        snapshot_key
        for snapshot_key in _PAGED_QUERY_CACHE
        if snapshot_key[0] == credential_scope
    ]
    if len(scoped_snapshot_keys) <= (_PAGED_QUERY_CACHE_MAX_ENTRIES_PER_SCOPE):
      break
    component_keys = _oldest_removable_snapshot_component(
        scoped_snapshot_keys,
        preserved_group_id,
    )
    if component_keys is None:
      break
    _remove_page_snapshot_component_unlocked(component_keys)

  while len(_PAGED_QUERY_CACHE) > _PAGED_QUERY_CACHE_MAX_ENTRIES:
    component_keys = _oldest_removable_snapshot_component(
        list(_PAGED_QUERY_CACHE),
        preserved_group_id,
    )
    if component_keys is None:
      break
    _remove_page_snapshot_component_unlocked(component_keys)

  retained_bytes = sum(
      cache_entry[2] for cache_entry in _PAGED_QUERY_CACHE.values()
  )
  # Preserve every snapshot in the newest public response even when that
  # response's on-disk spools exceed the ordinary process budget. Splitting a
  # group would return export tokens that were dead on arrival.
  while retained_bytes > _PAGED_QUERY_CACHE_MAX_BYTES:
    component_keys = _oldest_removable_snapshot_component(
        list(_PAGED_QUERY_CACHE),
        preserved_group_id,
    )
    if component_keys is None:
      break
    removed_bytes = sum(
        _PAGED_QUERY_CACHE[snapshot_key][2]
        for snapshot_key in component_keys
        if snapshot_key in _PAGED_QUERY_CACHE
    )
    _remove_page_snapshot_component_unlocked(component_keys)
    retained_bytes -= removed_bytes


def _publish_page_snapshot_unlocked(
    query_key: _PagedQueryCacheKey,
    snapshot_id: str,
    snapshot: _SpooledGaqlSnapshot,
    *,
    make_latest: bool = False,
    make_latest_if_missing: bool = False,
) -> None:
  """Publishes one exact snapshot and applies expiry and LRU bounds."""
  cached_at = time.monotonic()
  _prune_page_cache_unlocked(cached_at)
  snapshot_key = _snapshot_cache_key(query_key, snapshot_id)
  _PAGED_QUERY_CACHE[snapshot_key] = (
      cached_at,
      snapshot,
      snapshot.serialized_bytes,
  )
  group_id = _associate_snapshot_with_current_group_unlocked(
      snapshot_key,
      snapshot_id,
  )
  _PAGED_QUERY_CACHE.move_to_end(snapshot_key)
  _enforce_page_cache_bounds_unlocked(query_key[0], group_id)
  if make_latest or (
      make_latest_if_missing and query_key not in _PAGED_QUERY_LATEST
  ):
    _PAGED_QUERY_LATEST[query_key] = snapshot_id


def _refresh_page_snapshot_size_unlocked(
    query_key: _PagedQueryCacheKey,
    snapshot_id: str,
    snapshot: _SpooledGaqlSnapshot,
) -> None:
  """Accounts for page-plan disk growth without extending snapshot TTL."""
  snapshot_key = _snapshot_cache_key(query_key, snapshot_id)
  cache_entry = _PAGED_QUERY_CACHE.get(snapshot_key)
  if cache_entry is None:
    _publish_page_snapshot_unlocked(
        query_key,
        snapshot_id,
        snapshot,
        make_latest_if_missing=True,
    )
    return
  cached_at, _, _ = cache_entry
  _PAGED_QUERY_CACHE[snapshot_key] = (
      cached_at,
      snapshot,
      snapshot.serialized_bytes,
  )
  group_id = _associate_snapshot_with_current_group_unlocked(
      snapshot_key,
      snapshot_id,
  )
  _PAGED_QUERY_CACHE.move_to_end(snapshot_key)
  _enforce_page_cache_bounds_unlocked(query_key[0], group_id)


@dataclass(frozen=True)
class OmittedRows:
  """A second query, for the rows that Google leaves out of a first one.

  Its rows follow those of the first query, except the ones that `key_fields`
  show to be there already. `values` fills the columns it does not select.
  """

  query: str
  key_fields: tuple[str, ...]
  values: dict[str, Any]


def _get_or_build_page_snapshot(
    query_key: _PagedQueryCacheKey,
    query: str,
    customer_id: str,
    login_customer_id: str | None,
    row_sort_fields: tuple[str, ...] | None,
    omitted_rows: OmittedRows | None = None,
) -> tuple[
    str,
    _SpooledGaqlSnapshot,
    futures.Future | None,
]:
  """Starts a fresh snapshot, sharing only concurrent identical query work.

  Completed snapshots remain addressable by their opaque continuation and
  export tokens. A new tokenless request intentionally does not reuse one:
  Google Ads state may have changed between independent calls.
  """
  with _PAGED_QUERY_CACHE_LOCK:
    build = _PAGED_QUERY_BUILDS.get(query_key)
    owns_build = build is None
    if owns_build:
      build = futures.Future()
      _PAGED_QUERY_BUILDS[query_key] = build

  if not owns_build:
    snapshot_id, snapshot = build.result()
    with _PAGED_QUERY_CACHE_LOCK:
      _associate_snapshot_with_current_group_unlocked(
          _snapshot_cache_key(query_key, snapshot_id),
          snapshot_id,
      )
    return snapshot_id, snapshot, None

  try:
    snapshot = _build_spooled_gaql_snapshot(
        query=query,
        customer_id=customer_id,
        login_customer_id=login_customer_id,
        row_sort_fields=row_sort_fields,
        omitted_rows=omitted_rows,
    )
    snapshot_id = uuid.uuid4().hex
  except BaseException as exc:
    with _PAGED_QUERY_CACHE_LOCK:
      if _PAGED_QUERY_BUILDS.get(query_key) is build:
        _PAGED_QUERY_BUILDS.pop(query_key, None)
    build.set_exception(exc)
    raise

  with _PAGED_QUERY_CACHE_LOCK:
    _publish_page_snapshot_unlocked(
        query_key,
        snapshot_id,
        snapshot,
        make_latest=True,
    )
  build.set_result((snapshot_id, snapshot))
  return snapshot_id, snapshot, build


def _csv_columns(rows: list[dict[str, Any]]) -> list[str]:
  """Returns CSV columns in first-seen row/key order."""
  columns = []
  seen_columns = set()
  for row in rows:
    for column in row:
      if column in seen_columns:
        continue
      seen_columns.add(column)
      columns.append(column)
  return columns


def _csv_cell_value(value: Any) -> Any:
  """Serializes a row value into a CSV-safe scalar."""
  if value is None:
    return ""
  if isinstance(value, (str, int, float, bool)):
    return value
  return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _allowed_export_bases() -> list[str]:
  """Returns real paths explicit export paths must stay within."""
  configured_base = os.environ.get("GOOGLE_ADS_MCP_EXPORT_DIR")
  if configured_base:
    return [os.path.realpath(configured_base)]

  allowed_bases = [os.path.realpath(tempfile.gettempdir())]
  # macOS gettempdir() is the per-user $TMPDIR; users reasonably expect
  # /tmp to count as the system temp directory too.
  if os.path.isdir("/tmp"):
    posix_tmp = os.path.realpath("/tmp")
    if posix_tmp not in allowed_bases:
      allowed_bases.append(posix_tmp)
  return allowed_bases


def _resolve_export_path(
    output_path: str | None,
    overwrite: bool,
) -> str | None:
  """Validates an explicit export path before any query work runs."""
  if not output_path:
    return None

  _require_secure_export_paths()
  allowed_bases = _allowed_export_bases()
  resolved_path = os.path.realpath(output_path)
  for allowed_base in allowed_bases:
    try:
      if os.path.commonpath([allowed_base, resolved_path]) == allowed_base:
        break
    except ValueError:
      continue
  else:
    raise ToolError(
        "output_path must be inside GOOGLE_ADS_MCP_EXPORT_DIR "
        f"(currently {allowed_bases[0]}). Omit output_path to write a "
        "uniquely named temp file instead."
    )
  if os.path.isdir(resolved_path):
    raise ToolError("output_path must be a file path, not a directory.")
  if os.path.exists(resolved_path) and not overwrite:
    raise ToolError(
        "output_path already exists; pass overwrite=True to replace it."
    )
  return resolved_path


def _require_secure_export_paths() -> None:
  """Rejects explicit paths if the platform cannot pin their directories."""
  if not _SECURE_EXPORT_PATHS_SUPPORTED:
    raise ToolError(
        "Secure output_path exports require directory-descriptor support. "
        "Omit output_path to use an automatically generated temp file."
    )


@contextlib.contextmanager
def _open_export_parent(
    resolved_path: str, *, create: bool = True
) -> Iterator[int]:
  """Pins a canonical export parent without following any symlink component."""
  _require_secure_export_paths()
  flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
  flags |= getattr(os, "O_CLOEXEC", 0)
  parent_fd = None
  try:
    parent_fd = os.open(os.path.sep, flags)
    for component in os.path.dirname(resolved_path).split(os.path.sep):
      if not component:
        continue
      try:
        child_fd = os.open(component, flags, dir_fd=parent_fd)
      except FileNotFoundError:
        if not create:
          raise
        try:
          os.mkdir(component, dir_fd=parent_fd)
        except FileExistsError:
          pass
        child_fd = os.open(component, flags, dir_fd=parent_fd)
      os.close(parent_fd)
      parent_fd = child_fd
    yield parent_fd
  except OSError as exc:
    raise ToolError(f"Unable to write output_path: {exc}") from exc
  finally:
    if parent_fd is not None:
      os.close(parent_fd)


@contextlib.contextmanager
def _open_export_staging(parent_fd: int) -> Iterator[int]:
  """Keeps staging private even when the export parent is shared."""
  staging_name = f".google_ads_mcp_{uuid.uuid4().hex}.tmp"
  os.mkdir(staging_name, mode=0o700, dir_fd=parent_fd)
  staging_fd = None
  private_staging = False
  try:
    staging_fd = os.open(
        staging_name,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
        dir_fd=parent_fd,
    )
    staging_stat = os.fstat(staging_fd)
    if (
        staging_stat.st_uid != os.geteuid()
        or staging_stat.st_mode & 0o077
        or _export_staging_has_acl(staging_fd)
        or os.listdir(staging_fd)
    ):
      raise ToolError("Unable to create a private export staging directory.")
    private_staging = True
    yield staging_fd
  finally:
    if staging_fd is not None:
      try:
        if private_staging:
          _remove_export_file("export.csv", dir_fd=staging_fd)
        _remove_empty_export_staging(parent_fd, staging_fd, staging_name)
      finally:
        os.close(staging_fd)


def _remove_empty_export_staging(
    parent_fd: int, staging_fd: int, staging_name: str
) -> None:
  """Removes staging only inside an owner-controlled parent namespace."""
  with contextlib.suppress(OSError, ToolError):
    parent = os.fstat(parent_fd)
    if (
        parent.st_uid != os.geteuid()
        or parent.st_mode & 0o022
        or _export_staging_has_acl(parent_fd)
    ):
      return
    expected = os.fstat(staging_fd)
    current = os.stat(staging_name, dir_fd=parent_fd, follow_symlinks=False)
    if expected.st_uid != os.geteuid() or (
        expected.st_dev,
        expected.st_ino,
    ) != (current.st_dev, current.st_ino):
      return
    os.rmdir(staging_name, dir_fd=parent_fd)


def _export_staging_has_acl(staging_fd: int) -> bool:
  """Checks Darwin's ACLs, which can grant access beyond BSD mode bits."""
  if sys.platform != "darwin":
    return False
  try:
    libc = ctypes.CDLL(None, use_errno=True)
    get_acl = libc.acl_get_fd_np
    get_acl.argtypes = [ctypes.c_int, ctypes.c_int]
    get_acl.restype = ctypes.c_void_p
    get_entry = libc.acl_get_entry
    get_entry.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    get_entry.restype = ctypes.c_int
    free_acl = libc.acl_free
    free_acl.argtypes = [ctypes.c_void_p]
    free_acl.restype = ctypes.c_int
  except (AttributeError, OSError) as exc:
    raise ToolError("Unable to inspect export staging permissions.") from exc
  ctypes.set_errno(0)
  acl = get_acl(staging_fd, 0x100)  # Darwin ACL_TYPE_EXTENDED.
  if not acl:
    error = ctypes.get_errno() or errno.EIO
    if error == errno.ENOENT:
      return False  # Darwin reports an absent filesystem ACL as ENOENT.
    raise OSError(error, os.strerror(error))
  try:
    entry = ctypes.c_void_p()
    ctypes.set_errno(0)
    result = get_entry(acl, 0, ctypes.byref(entry))  # Darwin ACL_FIRST_ENTRY.
    if result == 0:
      return True
    error = ctypes.get_errno()
    # Darwin reports an empty valid ACL as -1/EINVAL, unlike Linux's 0.
    if result == -1 and error == errno.EINVAL:
      return False
    error = error or errno.EIO
    raise OSError(error, os.strerror(error))
  finally:
    free_acl(acl)


def _verify_export_parent(
    resolved_path: str,
    parent_fd: int,
    published_identity: tuple[int, int] | None = None,
) -> None:
  """Refuses a changed parent or a published path naming a different file."""
  with _open_export_parent(resolved_path, create=False) as current_fd:
    expected = os.fstat(parent_fd)
    current = os.fstat(current_fd)
    if (expected.st_dev, expected.st_ino) != (current.st_dev, current.st_ino):
      raise ToolError("The output_path directory changed during export.")
    if published_identity is not None:
      try:
        published = os.stat(
            os.path.basename(resolved_path),
            dir_fd=current_fd,
            follow_symlinks=False,
        )
      except OSError as exc:
        raise ToolError("output_path changed during export.") from exc
      if (published.st_dev, published.st_ino) != published_identity:
        raise ToolError("output_path changed during export.")


def _open_export_file(resolved_path: str, overwrite: bool) -> Any:
  """Opens an export target without following any symlink component."""
  open_flags = os.O_WRONLY | os.O_CREAT
  open_flags |= os.O_TRUNC if overwrite else os.O_EXCL
  _require_secure_export_paths()
  open_flags |= os.O_NOFOLLOW
  try:
    with _open_export_parent(resolved_path) as parent_fd:
      file_descriptor = os.open(
          os.path.basename(resolved_path), open_flags, 0o600, dir_fd=parent_fd
      )
  except FileExistsError as exc:
    raise ToolError(
        "output_path already exists; pass overwrite=True to replace it."
    ) from exc
  except IsADirectoryError as exc:
    raise ToolError(
        "output_path must be a file path, not a directory."
    ) from exc
  except OSError as exc:
    raise ToolError(f"Unable to write output_path: {exc}") from exc
  return os.fdopen(file_descriptor, "w", newline="", encoding="utf-8")


def _write_csv_rows(
    rows: list[dict[str, Any]],
    resolved_output_path: str | None = None,
    overwrite: bool = False,
    columns: list[str] | None = None,
) -> tuple[str, list[str], int]:
  """Writes GAQL rows to CSV and returns the path, columns, and size."""
  with contextlib.ExitStack() as temp_cleanup:
    existing_mode = None
    existing_identity = None
    if resolved_output_path:
      final_path = resolved_output_path
      final_name = os.path.basename(final_path)
      parent_fd = temp_cleanup.enter_context(_open_export_parent(final_path))
      staging_fd = temp_cleanup.enter_context(_open_export_staging(parent_fd))
      if overwrite:
        try:
          os.link(
              final_name,
              "expected.csv",
              src_dir_fd=parent_fd,
              dst_dir_fd=staging_fd,
              follow_symlinks=False,
          )
          # A private hard link pins the inode without requiring file access.
          temp_cleanup.callback(
              _remove_export_file, "expected.csv", dir_fd=staging_fd
          )
          target_stat = os.stat(
              "expected.csv", dir_fd=staging_fd, follow_symlinks=False
          )
          if not stat.S_ISREG(target_stat.st_mode):
            raise ToolError("output_path must name a regular file.")
          existing_mode = stat.S_IMODE(target_stat.st_mode)
          existing_identity = (target_stat.st_dev, target_stat.st_ino)
        except FileNotFoundError:
          pass
      working_path = "export.csv"
      file_descriptor = os.open(
          working_path,
          os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
          0o600,
          dir_fd=staging_fd,
      )
    else:
      final_path = None
      file_descriptor, working_path = tempfile.mkstemp(
          prefix="google_ads_mcp_",
          suffix=".csv",
          dir=os.path.realpath(tempfile.gettempdir()),
      )
      temp_cleanup.callback(_remove_export_file, working_path)
    try:
      csv_file = os.fdopen(
          file_descriptor,
          "w",
          newline="",
          encoding="utf-8",
      )
    except OSError:
      os.close(file_descriptor)
      raise

    columns = list(columns) if columns is not None else _csv_columns(rows)
    with csv_file:
      writer = csv.writer(csv_file)
      if columns:
        writer.writerow(columns)
        for row in rows:
          writer.writerow(
              [_csv_cell_value(row.get(column)) for column in columns]
          )
      csv_file.flush()
      written_stat = os.fstat(csv_file.fileno())
      bytes_written = written_stat.st_size
      written_identity = (written_stat.st_dev, written_stat.st_ino)
      if existing_mode is not None:
        os.fchmod(csv_file.fileno(), existing_mode)
      if final_path:
        # Keep the published inode alive until verification and rollback finish.
        temp_cleanup.callback(os.close, os.dup(csv_file.fileno()))

    if final_path:
      _verify_export_parent(final_path, parent_fd)
      try:
        with _MANAGED_TEMP_ARTIFACT_CONDITION:
          has_previous = False
          if overwrite:
            try:
              os.rename(
                  final_name,
                  "previous.csv",
                  src_dir_fd=parent_fd,
                  dst_dir_fd=staging_fd,
              )
            except FileNotFoundError:
              if existing_identity is not None:
                raise ToolError(
                    "output_path changed before export publication."
                ) from None
            else:
              has_previous = True
              # Retain captured user data until publication or restoration is
              # confirmed, including when an unexpected exception interrupts.
              try:
                previous_stat = os.stat(
                    "previous.csv", dir_fd=staging_fd, follow_symlinks=False
                )
                if (
                    previous_stat.st_dev,
                    previous_stat.st_ino,
                ) != existing_identity:
                  _put_back_export_entry(
                      staging_fd, "previous.csv", parent_fd, final_name
                  )
                  raise ToolError(
                      "output_path changed before export publication."
                  )
              except OSError as exc:
                raise _export_recovery_error() from exc
          try:
            os.link(
                working_path,
                final_name,
                src_dir_fd=staging_fd,
                dst_dir_fd=parent_fd,
                follow_symlinks=False,
            )
          except OSError:
            if has_previous:
              try:
                os.link(
                    "previous.csv",
                    final_name,
                    src_dir_fd=staging_fd,
                    dst_dir_fd=parent_fd,
                    follow_symlinks=False,
                )
              except OSError as exc:
                raise _export_recovery_error() from exc
              _remove_export_file("previous.csv", dir_fd=staging_fd)
            raise
          try:
            _verify_export_parent(final_path, parent_fd, written_identity)
          except ToolError:
            try:
              undone = _undo_export_publication(
                  parent_fd,
                  staging_fd,
                  final_name,
                  written_identity,
                  has_previous,
              )
              if not undone:
                raise OSError(
                    "The published destination changed during cleanup."
                )
            except OSError as exc:
              raise _export_recovery_error() from exc
            if has_previous:
              _remove_export_file("previous.csv", dir_fd=staging_fd)
            raise
          if overwrite:
            _MANAGED_TEMP_ARTIFACTS.pop(final_path, None)
            _MANAGED_TEMP_ARTIFACT_CONDITION.notify_all()
          if has_previous:
            _remove_export_file("previous.csv", dir_fd=staging_fd)
          _remove_export_file(working_path, dir_fd=staging_fd)
      except FileExistsError as exc:
        raise ToolError(
            "output_path already exists; pass overwrite=True to replace it."
        ) from exc
      except OSError as exc:
        raise ToolError(f"Unable to write output_path: {exc}") from exc
      output_path = final_path
    else:
      output_path = working_path
      temp_cleanup.pop_all()
    return output_path, columns, bytes_written


def _export_recovery_error() -> ToolError:
  """Explains how files are retained when no-overwrite recovery cannot finish."""
  return ToolError(
      "The export destination changed and cleanup could not finish. "
      "Any previous CSV is retained in private export staging, "
      "along with any file or folder that cleanup could not put back."
  )


def _put_back_export_entry(
    staging_fd: int, staged_name: str, parent_fd: int, final_name: str
) -> None:
  """Restores an unexpected private entry without replacing another writer."""
  captured = os.stat(staged_name, dir_fd=staging_fd, follow_symlinks=False)
  if not stat.S_ISDIR(captured.st_mode):
    os.link(
        staged_name,
        final_name,
        src_dir_fd=staging_fd,
        dst_dir_fd=parent_fd,
        follow_symlinks=False,
    )
    os.unlink(staged_name, dir_fd=staging_fd)
    return
  # Directories cannot be hard-linked. Never use a replacing rename to recover.
  try:
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
      rename = libc.renameatx_np
      flags = 0x4  # Darwin RENAME_EXCL.
    elif sys.platform == "linux":
      rename = libc.renameat2
      flags = 1  # Linux RENAME_NOREPLACE.
    else:
      raise AttributeError("No exclusive directory rename is available.")
    rename.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    rename.restype = ctypes.c_int
  except (AttributeError, OSError) as exc:
    raise OSError(
        errno.ENOTSUP, "Exclusive folder restoration is unavailable."
    ) from exc
  ctypes.set_errno(0)
  result = rename(
      staging_fd,
      os.fsencode(staged_name),
      parent_fd,
      os.fsencode(final_name),
      flags,
  )
  if result != 0:
    error = ctypes.get_errno() or errno.EIO
    raise OSError(error, os.strerror(error))


def _undo_export_publication(
    parent_fd: int,
    staging_fd: int,
    final_name: str,
    written_identity: tuple[int, int],
    has_previous: bool,
) -> bool:
  """Captures failed output privately before deciding what can be removed."""
  captured_name = "published.csv"
  try:
    os.rename(
        final_name,
        captured_name,
        src_dir_fd=parent_fd,
        dst_dir_fd=staging_fd,
    )
  except FileNotFoundError:
    return False
  current = os.stat(captured_name, dir_fd=staging_fd, follow_symlinks=False)
  if (current.st_dev, current.st_ino) != written_identity:
    # A different writer owns this entry. Put it back only if the name is free.
    _put_back_export_entry(staging_fd, captured_name, parent_fd, final_name)
    return False
  try:
    if has_previous:
      os.link(
          "previous.csv",
          final_name,
          src_dir_fd=staging_fd,
          dst_dir_fd=parent_fd,
          follow_symlinks=False,
      )
  finally:
    os.unlink(captured_name, dir_fd=staging_fd)
  return True


def write_rows_to_temp_csv(
    rows: list[dict[str, Any]],
    columns: list[str] | None = None,
) -> tuple[str, list[str], int]:
  """Writes an internally managed temporary CSV with bounded retention."""
  file_path, output_columns, bytes_written = _write_csv_rows(
      rows,
      columns=columns,
  )
  _register_managed_temp_artifact(file_path, bytes_written)
  return file_path, output_columns, bytes_written


def write_rows_to_explicit_csv(
    rows: list[dict[str, Any]],
    columns: list[str] | None = None,
) -> tuple[str, list[str], int]:
  """Writes a user-requested temp CSV that is not auto-expired."""
  return _write_csv_rows(rows, columns=columns)


def write_rows_to_intermediate_csv(
    rows: list[dict[str, Any]],
    columns: list[str] | None = None,
) -> tuple[str, list[str], int]:
  """Writes an internally scoped CSV whose caller owns immediate cleanup."""
  return _write_csv_rows(rows, columns=columns)


def _unlink_temp_artifacts(
    artifacts: list[tuple[str, int, int]],
) -> None:
  """Unlinks only the exact managed artifact inode selected for cleanup."""
  for file_path, expected_device, expected_inode in artifacts:
    with _MANAGED_TEMP_ARTIFACT_CONDITION:
      try:
        current_stat = os.stat(file_path, follow_symlinks=False)
      except OSError:
        continue
      if (current_stat.st_dev, current_stat.st_ino) != (
          expected_device,
          expected_inode,
      ):
        continue
      with contextlib.suppress(OSError):
        os.remove(file_path)


def _collect_expired_managed_temp_artifacts_unlocked(
    now: float,
) -> list[tuple[str, int, int]]:
  """Drops expired or externally removed files while the lock is held."""
  removed_artifacts = []
  for file_path, artifact in list(_MANAGED_TEMP_ARTIFACTS.items()):
    expires_at, _, _, expected_device, expected_inode = artifact
    try:
      current_stat = os.stat(file_path, follow_symlinks=False)
    except OSError:
      _MANAGED_TEMP_ARTIFACTS.pop(file_path, None)
      continue
    if (current_stat.st_dev, current_stat.st_ino) != (
        expected_device,
        expected_inode,
    ):
      _MANAGED_TEMP_ARTIFACTS.pop(file_path, None)
      continue
    if expires_at <= now:
      _MANAGED_TEMP_ARTIFACTS.pop(file_path, None)
      removed_artifacts.append((file_path, expected_device, expected_inode))
  return removed_artifacts


def _enforce_managed_temp_artifact_bounds_unlocked() -> (
    list[tuple[str, int, int]]
):
  """Evicts oldest files until count and byte limits are satisfied."""
  removed_paths = []
  retained_bytes = sum(
      artifact[2] for artifact in _MANAGED_TEMP_ARTIFACTS.values()
  )
  while _MANAGED_TEMP_ARTIFACTS and (
      len(_MANAGED_TEMP_ARTIFACTS) > _MANAGED_TEMP_ARTIFACT_MAX_ENTRIES
      or retained_bytes > _MANAGED_TEMP_ARTIFACT_MAX_BYTES
  ):
    file_path, artifact = _MANAGED_TEMP_ARTIFACTS.popitem(last=False)
    _, _, bytes_written, expected_device, expected_inode = artifact
    retained_bytes -= bytes_written
    removed_paths.append((file_path, expected_device, expected_inode))
  return removed_paths


def _managed_temp_artifact_reaper() -> None:
  """Runs one daemon reaper for all registered automatic artifacts."""
  global _MANAGED_TEMP_ARTIFACT_REAPER
  while True:
    removed_paths = []
    should_exit = False
    with _MANAGED_TEMP_ARTIFACT_CONDITION:
      removed_paths.extend(
          _collect_expired_managed_temp_artifacts_unlocked(time.monotonic())
      )
      if not _MANAGED_TEMP_ARTIFACTS:
        _MANAGED_TEMP_ARTIFACT_REAPER = None
        should_exit = True
      else:
        next_expiry = min(
            entry[0] for entry in _MANAGED_TEMP_ARTIFACTS.values()
        )
        wait_seconds = max(0.0, next_expiry - time.monotonic())
        if not removed_paths:
          _MANAGED_TEMP_ARTIFACT_CONDITION.wait(timeout=wait_seconds)
    _unlink_temp_artifacts(removed_paths)
    if should_exit:
      return


def _register_managed_temp_artifact(
    file_path: str,
    bytes_written: int,
) -> None:
  """Registers one automatic artifact and starts bounded cleanup."""
  global _MANAGED_TEMP_ARTIFACT_REAPER
  created_at = time.monotonic()
  expires_at = created_at + _MANAGED_TEMP_ARTIFACT_TTL_SECONDS
  expires_at_epoch = time.time() + _MANAGED_TEMP_ARTIFACT_TTL_SECONDS
  try:
    artifact_stat = os.stat(file_path, follow_symlinks=False)
  except OSError:
    _remove_export_file(file_path)
    raise
  removed_paths = []
  with _MANAGED_TEMP_ARTIFACT_CONDITION:
    removed_paths.extend(
        _collect_expired_managed_temp_artifacts_unlocked(created_at)
    )
    _MANAGED_TEMP_ARTIFACTS[file_path] = (
        expires_at,
        expires_at_epoch,
        bytes_written,
        artifact_stat.st_dev,
        artifact_stat.st_ino,
    )
    _MANAGED_TEMP_ARTIFACTS.move_to_end(file_path)
    removed_paths.extend(_enforce_managed_temp_artifact_bounds_unlocked())
    retained = file_path in _MANAGED_TEMP_ARTIFACTS
    if retained and _MANAGED_TEMP_ARTIFACT_REAPER is None:
      _MANAGED_TEMP_ARTIFACT_REAPER = threading.Thread(
          target=_managed_temp_artifact_reaper,
          name="google-ads-mcp-artifact-reaper",
          daemon=True,
      )
      _MANAGED_TEMP_ARTIFACT_REAPER.start()
    _MANAGED_TEMP_ARTIFACT_CONDITION.notify_all()
  _unlink_temp_artifacts(removed_paths)
  if not retained:
    raise ToolError(
        "Automatic result artifact exceeded the managed temporary-file byte "
        "budget and was removed. The Google Ads operation may already have "
        "completed; follow the caller's do-not-retry guidance."
    )


def managed_temp_artifact_metadata(file_path: str) -> dict[str, Any]:
  """Returns explicit expiry metadata for an automatic result artifact."""
  removed_paths = []
  with _MANAGED_TEMP_ARTIFACT_CONDITION:
    removed_paths.extend(
        _collect_expired_managed_temp_artifacts_unlocked(time.monotonic())
    )
    cache_entry = _MANAGED_TEMP_ARTIFACTS.get(file_path)
    if cache_entry is None:
      metadata = {
          "automatic_cleanup": True,
          "available": False,
          "expires_after_seconds": _MANAGED_TEMP_ARTIFACT_TTL_SECONDS,
      }
    else:
      metadata = {
          "automatic_cleanup": True,
          "expires_after_seconds": _MANAGED_TEMP_ARTIFACT_TTL_SECONDS,
          "expires_at_epoch_seconds": cache_entry[1],
          "may_be_evicted_earlier": True,
      }
  _unlink_temp_artifacts(removed_paths)
  return metadata


def remove_temp_csv_file(file_path: str) -> None:
  """Removes and unregisters a managed or unmanaged temporary CSV."""
  _remove_export_file(file_path)


def _remove_export_file(file_path: str, *, dir_fd: int | None = None) -> None:
  """Removes an export file if it still exists."""
  if dir_fd is not None:
    with contextlib.suppress(OSError):
      os.unlink(file_path, dir_fd=dir_fd)
    return
  with _MANAGED_TEMP_ARTIFACT_CONDITION:
    _MANAGED_TEMP_ARTIFACTS.pop(file_path, None)
    _MANAGED_TEMP_ARTIFACT_CONDITION.notify_all()
  with contextlib.suppress(OSError):
    os.remove(file_path)


def merge_temp_csv_files(
    fragment_paths: list[str],
    columns: list[str],
) -> tuple[str, list[str], int]:
  """Merges temporary CSV fragments and removes them after the attempt."""
  with contextlib.ExitStack() as fragment_cleanup:
    for fragment_path in fragment_paths:
      fragment_cleanup.callback(_remove_export_file, fragment_path)

    output_path, output_columns, _ = _write_csv_rows([], columns=columns)
    with contextlib.ExitStack() as output_cleanup:
      output_cleanup.callback(_remove_export_file, output_path)
      with open(output_path, "a", newline="", encoding="utf-8") as output_file:
        writer = csv.writer(output_file)
        for fragment_path in fragment_paths:
          with open(
              fragment_path,
              "r",
              newline="",
              encoding="utf-8",
          ) as fragment_file:
            reader = csv.reader(fragment_file)
            next(reader, None)
            writer.writerows(reader)
      output_cleanup.pop_all()
    return output_path, output_columns, os.path.getsize(output_path)


def iter_gaql_batches(
    query: str,
    customer_id: str,
    login_customer_id: str | None = None,
) -> Iterator[Any]:
  """Yields native batches from one Google Ads streaming-query attempt."""
  query = preprocess_gaql(query)
  ads_client = get_ads_client(login_customer_id)
  ads_service: GoogleAdsServiceClient = ads_client.get_service(
      "GoogleAdsService"
  )
  with handle_google_ads_errors(reraise_google_ads=True):
    yield from ads_service.search_stream(
        query=query,
        customer_id=customer_id,
    )


def _iter_gaql_query_attempt(
    query: str,
    customer_id: str,
    login_customer_id: str | None = None,
) -> Iterator[dict[str, Any]]:
  """Yields plain rows from one Google Ads streaming-query attempt."""
  for batch in iter_gaql_batches(query, customer_id, login_customer_id):
    yield from _iter_batch_dicts(batch)


def _iter_rows_and_omitted_rows(
    query: str,
    omitted_rows: OmittedRows,
    customer_id: str,
    login_customer_id: str | None,
) -> Iterator[dict[str, Any]]:
  """Yields one attempt's rows, then those Google left out of the query."""
  row_key = operator.itemgetter(*omitted_rows.key_fields)
  listed = set()
  for row in _iter_gaql_query_attempt(query, customer_id, login_customer_id):
    listed.add(row_key(row))
    yield row
  for row in _iter_gaql_query_attempt(
      omitted_rows.query, customer_id, login_customer_id
  ):
    if row_key(row) not in listed:
      yield row | omitted_rows.values


def _build_spooled_gaql_snapshot(
    query: str,
    customer_id: str,
    login_customer_id: str | None,
    row_sort_fields: tuple[str, ...] | None,
    source_rows: list[dict[str, Any]] | None = None,
    omitted_rows: OmittedRows | None = None,
) -> _SpooledGaqlSnapshot:
  """Streams one retry-safe exact GAQL snapshot into an internal SQLite DB."""
  descriptor, file_path = tempfile.mkstemp(
      prefix="google_ads_mcp_snapshot_",
      suffix=".sqlite3",
      dir=SNAPSHOT_FOLDER,
  )
  os.close(descriptor)
  sort_fields = tuple(row_sort_fields or ())
  # Leave sort columns without SQLite type affinity so typed GAQL values keep
  # their native ordering. Declaring these columns as TEXT and stringifying
  # values makes numeric identifiers sort lexicographically (for example,
  # 10 before 2).
  sort_definitions = ", ".join(
      f"sort_{index}" for index in range(len(sort_fields))
  )
  source_columns = "seq INTEGER PRIMARY KEY, payload TEXT, row_bytes INTEGER"
  if sort_definitions:
    source_columns = f"{source_columns}, {sort_definitions}"
  insert_columns = "payload, row_bytes"
  value_placeholders = "?, ?"
  if sort_fields:
    insert_columns += ", " + ", ".join(
        f"sort_{index}" for index in range(len(sort_fields))
    )
    value_placeholders += ", " + ", ".join("?" for _ in sort_fields)

  columns = []
  seen_columns = set()
  try:
    with sqlite3.connect(file_path) as connection:
      connection.execute("PRAGMA journal_mode = OFF")
      connection.execute("PRAGMA synchronous = OFF")
      connection.execute(f"CREATE TABLE source_rows ({source_columns})")
      connection.execute(
          "CREATE TABLE ordered_rows ("
          "position INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT, "
          "row_bytes INTEGER)"
      )
      connection.execute(
          "CREATE TABLE page_plans ("
          "page_size INTEGER, start_offset INTEGER, end_offset INTEGER, "
          "inline_bytes INTEGER, omitted_count INTEGER, "
          "byte_limited INTEGER, PRIMARY KEY (page_size, start_offset))"
      )
      for attempt in range(3):
        connection.execute("DELETE FROM source_rows")
        columns.clear()
        seen_columns.clear()
        try:
          if source_rows is not None:
            rows = source_rows
          elif omitted_rows is not None:
            rows = _iter_rows_and_omitted_rows(
                query, omitted_rows, customer_id, login_customer_id
            )
          else:
            rows = _iter_gaql_query_attempt(
                query=query,
                customer_id=customer_id,
                login_customer_id=login_customer_id,
            )
          for row in rows:
            for column in row:
              if column not in seen_columns:
                seen_columns.add(column)
                columns.append(column)
            payload = json.dumps(
                row,
                ensure_ascii=False,
                separators=(",", ":"),
                default=str,
            )
            values = [payload, len(payload.encode("utf-8"))]
            values.extend(row.get(field, "") for field in sort_fields)
            connection.execute(
                f"INSERT INTO source_rows ({insert_columns}) "
                f"VALUES ({value_placeholders})",
                values,
            )
          break
        except GoogleAdsException as exc:
          if attempt == 2 or not _is_retryable_google_ads_error(exc):
            raise ToolError(_format_google_ads_error(exc)) from exc
          connection.rollback()
          time.sleep(2**attempt)

      order_clause = "seq"
      if sort_fields:
        order_clause = ", ".join(
            f"sort_{index} COLLATE BINARY" for index in range(len(sort_fields))
        )
        order_clause += ", seq"
      connection.execute(
          "INSERT INTO ordered_rows (payload, row_bytes) "
          f"SELECT payload, row_bytes FROM source_rows ORDER BY {order_clause}"
      )
      row_count = connection.execute(
          "SELECT COUNT(*) FROM ordered_rows"
      ).fetchone()[0]
      connection.execute("DROP TABLE source_rows")
      connection.commit()
    snapshot = _SpooledGaqlSnapshot(file_path, row_count, tuple(columns))
    if source_rows is None:
      prepared, metadata = prepare_gaql_query(query)
      if _gaql._query_from_resource(query) == "change_event":  # pylint: disable=protected-access
        metadata.update({"original_query": query, "executed_query": prepared})
      snapshot.preparation_metadata = metadata
    return snapshot
  except BaseException:
    with contextlib.suppress(OSError):
      os.remove(file_path)
    raise


def with_read_retries(read: Callable[[], _ReadResult]) -> _ReadResult:
  """Repeats a whole GAQL read after transient errors. Never wrap a write."""
  for attempt in itertools.count():
    try:
      return read()
    except GoogleAdsException as e:
      if attempt == 2 or not _is_retryable_google_ads_error(e):
        raise ToolError(_format_google_ads_error(e)) from e
      time.sleep(2**attempt)


def run_gaql_query(
    query: str,
    customer_id: str,
    login_customer_id: str | None = None,
) -> list[dict[str, Any]]:
  """Executes a GAQL query and returns formatted rows."""
  return with_read_retries(
      lambda: list(
          _iter_gaql_query_attempt(
              query=query,
              customer_id=customer_id,
              login_customer_id=login_customer_id,
          )
      )
  )


def run_gaql_query_snapshot(
    query: str,
    customer_id: str,
    login_customer_id: str | None = None,
    row_sort_fields: tuple[str, ...] | None = None,
) -> dict[str, Any]:
  """Materializes one immutable GAQL snapshot for complete local analysis."""
  query_key = _page_cache_key(
      query,
      customer_id,
      login_customer_id,
      row_sort_fields,
  )
  snapshot_id, snapshot, owned_build = _get_or_build_page_snapshot(
      query_key,
      query,
      customer_id,
      login_customer_id,
      row_sort_fields,
  )
  try:
    snapshot_rows = _SpooledRows(snapshot)
  finally:
    if owned_build is not None:
      with _PAGED_QUERY_CACHE_LOCK:
        if _PAGED_QUERY_BUILDS.get(query_key) is owned_build:
          _PAGED_QUERY_BUILDS.pop(query_key, None)
  return {
      "rows": snapshot_rows,
      "total_results_count": snapshot.row_count,
      "snapshot_token": _encode_snapshot_token(snapshot_id),
  }


def run_gaql_query_page(
    query: str,
    customer_id: str,
    page_size: int | None,
    page_token: str | None = None,
    login_customer_id: str | None = None,
    row_sort_fields: tuple[str, ...] | None = None,
    query_metadata: dict[str, Any] | None = None,
    omitted_rows: OmittedRows | None = None,
) -> dict[str, Any]:
  """Executes a GAQL query and slices the results into stable pages.

  Google Ads Search uses a fixed page size for some resources, so this helper
  provides a consistent cursor contract for MCP tools by applying client-side
  paging over the full result set. Inline pages are capped independently from
  full-data access. Continuation and export tokens refer to the same immutable
  result snapshot. Tokens expire after 15 minutes or normal bounded-LRU
  eviction; callers receive a restart hint rather than rows from a different
  result snapshot. Pass `omitted_rows` if the query cannot return every row.
  """
  requested_page_size = page_size
  page_size = applied_inline_page_size(requested_page_size)

  requested_snapshot_id, offset, bound_page_size = _decode_page_token(
      page_token
  )
  if bound_page_size is not None and bound_page_size != page_size:
    raise ToolError(
        f"page_token is bound to page_size={bound_page_size}. Continue with "
        "the same limit/page_size used for the first page, or restart without "
        "page_token."
    )
  # A plain run of the same query has fewer rows, so it must not share these.
  identity = f"{query}\n{omitted_rows}" if omitted_rows else query
  query_key = _page_cache_key(
      json.dumps([identity, query_metadata], sort_keys=True)
      if query_metadata
      else identity,
      customer_id,
      login_customer_id,
      row_sort_fields,
  )
  owned_build = None
  if requested_snapshot_id:
    with _PAGED_QUERY_CACHE_LOCK:
      snapshot = _get_page_snapshot_unlocked(
          query_key,
          requested_snapshot_id,
      )
      query_has_other_snapshots = query_key in _PAGED_QUERY_LATEST or any(
          _snapshot_query_key(snapshot_key) == query_key
          for snapshot_key in _PAGED_QUERY_CACHE
      )
    if snapshot is None and query_has_other_snapshots:
      raise ToolError(
          "page_token belongs to an expired result snapshot. Restart "
          "pagination by calling the same tool without page_token."
      )
    if snapshot is None:
      raise ToolError(
          "page_token expired or its result snapshot was evicted. Restart "
          "pagination by calling the same tool without page_token."
      )
    snapshot_id = requested_snapshot_id
    if offset <= 0 or offset >= snapshot.row_count:
      raise ToolError("Invalid page_token.")
  else:
    snapshot_id, snapshot, owned_build = _get_or_build_page_snapshot(
        query_key,
        query,
        customer_id,
        login_customer_id,
        row_sort_fields,
        omitted_rows,
    )
  try:
    if not requested_snapshot_id and query_metadata:
      snapshot.query_metadata = deepcopy(query_metadata)
    planned_page = snapshot.page(page_size, offset)
    if planned_page is None:
      raise ToolError(
          "page_token does not identify a valid page boundary for this "
          "snapshot. Restart without page_token."
      )
    next_offset = planned_page["end_offset"]
    page_rows = deepcopy(planned_page["rows"])

    next_page_token = None
    if next_offset < snapshot.row_count:
      next_page_token = f"{snapshot_id}:{next_offset}:{page_size}"
    byte_limited = planned_page["byte_limited_pagination"]
    snapshot_token = _encode_snapshot_token(
        snapshot_id,
        page_size=page_size,
        total_page_count=planned_page["total_page_count"],
        byte_limited=byte_limited,
    )
    with _PAGED_QUERY_CACHE_LOCK:
      if next_page_token is not None:
        _publish_page_snapshot_unlocked(
            query_key,
            snapshot_id,
            snapshot,
            make_latest_if_missing=True,
        )
      else:
        _refresh_page_snapshot_size_unlocked(
            query_key,
            snapshot_id,
            snapshot,
        )
    return {
        "rows": page_rows,
        "next_page_token": next_page_token,
        "total_results_count": snapshot.row_count,
        "snapshot_token": snapshot_token,
        "requested_page_size": requested_page_size,
        "page_size": page_size,
        "page_size_clamped": requested_page_size != page_size,
        "total_page_count": planned_page["total_page_count"],
        "inline_bytes": planned_page["inline_bytes"],
        "inline_byte_limit": _MAX_INLINE_PAGE_BYTES,
        "inline_omitted_row_count": planned_page["inline_omitted_row_count"],
        "page_size_reduced_by_bytes": planned_page["byte_limited"],
        "byte_limited_pagination": byte_limited,
    }
  finally:
    if owned_build is not None:
      with _PAGED_QUERY_CACHE_LOCK:
        if _PAGED_QUERY_BUILDS.get(query_key) is owned_build:
          _PAGED_QUERY_BUILDS.pop(query_key, None)


def build_paginated_list_response(
    item_key: str,
    rows: list[dict[str, Any]],
    total_count: int,
    page_size: int | None,
    next_page_token: str | None,
    snapshot_token: str | None = None,
) -> dict[str, Any]:
  """Builds a consistent paginated list response envelope."""
  requested_page_size = page_size
  page_size = applied_inline_page_size(requested_page_size)
  inline_omitted_row_count = sum(is_inline_omission(row) for row in rows)
  returned_count = len(rows) - inline_omitted_row_count
  complete_inline = (
      inline_omitted_row_count == 0 and total_count == returned_count
  )
  planned_page_size = None
  planned_total_page_count = None
  byte_limited_pagination = False
  if snapshot_token is not None:
    (
        planned_page_size,
        planned_total_page_count,
        byte_limited_pagination,
    ) = _snapshot_delivery_metadata(snapshot_token)
  if planned_page_size is not None and planned_page_size != page_size:
    raise ToolError(
        "snapshot_token delivery metadata does not match page_size. Restart "
        "pagination without page_token."
    )
  result = {
      item_key: rows,
      "returned_count": returned_count,
      "total_count": total_count,
      "total_page_count": (
          planned_total_page_count
          if planned_total_page_count is not None
          else math.ceil(total_count / page_size)
          if total_count
          else 0
      ),
      "truncated": (
          next_page_token is not None or inline_omitted_row_count > 0
      ),
      "has_more": next_page_token is not None,
      "complete_inline": complete_inline,
      "next_page_token": next_page_token,
      "page_size": page_size,
      "requested_page_size": requested_page_size,
      "page_size_clamped": (
          requested_page_size is None or requested_page_size != page_size
      ),
  }
  if byte_limited_pagination or inline_omitted_row_count:
    result.update(
        {
            "inline_bytes": _serialized_json_bytes(rows),
            "inline_byte_limit": _MAX_INLINE_PAGE_BYTES,
            "byte_limited_pagination": byte_limited_pagination,
            "page_size_reduced_by_bytes": (
                inline_omitted_row_count > 0
                or (next_page_token is not None and len(rows) < page_size)
            ),
        }
    )
  if inline_omitted_row_count:
    result["inline_omitted_row_count"] = inline_omitted_row_count
    result["represented_row_count"] = len(rows)
    result["inline_omission_note"] = (
        "One or more individual rows exceeded the inline byte budget and are "
        "represented by explicit placeholders. Use bulk_export_call for the "
        "complete original rows."
    )
  if snapshot_token is None and next_page_token is not None:
    page_token_match = re.fullmatch(
        r"([0-9a-f]{32}):[0-9]+(?::[0-9]+)?",
        next_page_token,
    )
    if page_token_match:
      snapshot_token = _encode_snapshot_token(page_token_match.group(1))
  if snapshot_token is not None:
    result["bulk_export_call"] = {
        "tool": "export_gaql_csv",
        "arguments": {"snapshot_token": snapshot_token},
    }
    result["snapshot_lifetime"] = _snapshot_lifetime_metadata()
  return result


def _unbounded_gaql_response(
    rows: list[dict[str, Any]],
    warning_row_threshold: int | None,
) -> dict[str, Any]:
  """Builds an untruncated execute_gaql response with optional warning."""
  result: dict[str, Any] = {"data": rows}
  if warning_row_threshold is None or len(rows) <= warning_row_threshold:
    return result

  result.update(
      {
          "returned_row_count": len(rows),
          "total_row_count": len(rows),
          "truncated": False,
          "warning_row_threshold": warning_row_threshold,
          "token_efficiency_warning": (
              "Unbounded execute_gaql returned "
              f"{len(rows)} rows. For token efficiency, rerun with max_rows, "
              "use a paginated dedicated tool, or call export_gaql_csv for "
              "bulk extracts."
          ),
      }
  )
  return result


def _finalize_gaql_response(
    response: dict[str, Any],
    *,
    max_bytes: int = INLINE_RESPONSE_BYTE_LIMIT,
) -> dict[str, Any]:
  """Bounds large raw responses and their preparation metadata together."""
  if _serialized_json_bytes(response) <= max_bytes:
    return response
  result = finalize_bounded_response(response, ("data",), max_bytes=max_bytes)
  result["returned_row_count"] = sum(
      not is_inline_omission(row) for row in result["data"]
  )
  result.setdefault("total_row_count", len(response["data"]))
  result["complete_inline"] = False
  result["truncated"] = True
  result["inline_bytes"] = _serialized_json_bytes(result["data"])
  if "inline_omitted_row_count" in result:
    result["inline_omitted_row_count"] = sum(
        is_inline_omission(row) for row in result["data"]
    )
    result["represented_row_count"] = len(result["data"])
  return result


def _finalize_gaql_snapshot_response(
    response: dict[str, Any],
    snapshot_token: str,
    row_offset: int,
    max_rows: int,
) -> dict[str, Any]:
  """Adds navigation using delivered rows after all response bounding."""
  # Leave room for the fixed-size navigation envelope added after finalizing.
  result = _finalize_gaql_response(
      response, max_bytes=INLINE_RESPONSE_BYTE_LIMIT - 1024
  )
  represented_count = len(result["data"])
  omitted_count = sum(is_inline_omission(row) for row in result["data"])
  next_offset = row_offset + represented_count
  has_more = next_offset < response["total_row_count"]
  result.update(
      {
          "row_offset": row_offset,
          "returned_row_count": represented_count - omitted_count,
          "represented_row_count": represented_count,
          "complete_inline": not has_more and omitted_count == 0,
          "truncated": (
              result.get("truncated", False) or has_more or omitted_count > 0
          ),
          "inline_bytes": _serialized_json_bytes(result["data"]),
          "next_row_offset": next_offset if has_more else None,
          "has_more": has_more,
          "next_inline_call": (
              {
                  "tool": "get_gaql_snapshot_page",
                  "arguments": {
                      "snapshot_token": snapshot_token,
                      "row_offset": next_offset,
                      "max_rows": max_rows,
                  },
              }
              if has_more
              else None
          ),
          "inline_delivery_scope": (
              "complete_inline describes rows from row_offset onward. "
              "Combine earlier pages and check every page for inline "
              "omissions before treating the snapshot as complete."
          ),
      }
  )
  if omitted_count:
    result["inline_omitted_row_count"] = omitted_count
    result["inline_omission_note"] = (
        "An oversized source row is represented by a placeholder and is not "
        "included in returned_row_count. next_inline_call advances past "
        "that explicit placeholder. Use bulk_export_call for its full value."
    )
  return result


def _snapshot_lifetime_metadata() -> dict[str, Any]:
  """Describes exact GAQL snapshot retention without promising capacity."""
  return {
      "expires_after_seconds": _PAGED_QUERY_CACHE_TTL_SECONDS,
      "may_be_evicted_earlier": True,
      "eviction_policy": "Credential-scoped bounded least-recently-used cache.",
  }


def _capture_gaql_response_snapshot(
    rows: list[dict[str, Any]],
    query: str,
    customer_id: str,
    login_customer_id: str | None,
    query_metadata: dict[str, Any],
) -> str:
  """Captures already retrieved rows without rerunning the reporting query."""
  snapshot = _build_spooled_gaql_snapshot(
      query,
      customer_id,
      login_customer_id,
      row_sort_fields=None,
      source_rows=rows,
  )
  snapshot.query_metadata = deepcopy(query_metadata)
  snapshot_id = uuid.uuid4().hex
  query_key = _page_cache_key(query, customer_id, login_customer_id)
  with _PAGED_QUERY_CACHE_LOCK:
    _publish_page_snapshot_unlocked(query_key, snapshot_id, snapshot)
  return _encode_snapshot_token(snapshot_id)


def _bounded_gaql_response(
    response: dict[str, Any],
    rows: list[dict[str, Any]],
    query: str,
    customer_id: str,
    login_customer_id: str | None,
    query_metadata: dict[str, Any],
    max_rows: int | None,
) -> dict[str, Any]:
  """Bounds inline rows while preserving every retrieved row for export."""
  if rows:
    page = _inline_page_plan(
        rows, max_rows or len(rows), first_page_only=True
    )[0]
    inline_rows = page["rows"]
  else:
    inline_rows = []
  incomplete_rows = len(inline_rows) < len(rows) or any(
      is_inline_omission(row) for row in inline_rows
  )
  response["data"] = inline_rows
  metadata_needs_bounding = (
      _serialized_json_bytes(response) > INLINE_RESPONSE_BYTE_LIMIT
  )
  token = None
  if incomplete_rows or metadata_needs_bounding:
    token = _capture_gaql_response_snapshot(
        rows, query, customer_id, login_customer_id, query_metadata
    )
    response.update(
        {
            "returned_row_count": sum(
                not is_inline_omission(row) for row in inline_rows
            ),
            "total_row_count": len(rows),
            "truncated": incomplete_rows,
            "complete_inline": not incomplete_rows,
            "inline_bytes": _serialized_json_bytes(inline_rows),
            "inline_byte_limit": _MAX_INLINE_PAGE_BYTES,
            "bulk_export_call": {
                "tool": "export_gaql_csv",
                "arguments": {"snapshot_token": token},
            },
            "export_row_count": len(rows),
            "export_scope": (
                "All rows returned by this GAQL query; its LIMIT and Google "
                "Ads API restrictions still apply. max_rows only caps inline "
                "rows."
            ),
            "snapshot_lifetime": _snapshot_lifetime_metadata(),
        }
    )
    omitted_count = sum(is_inline_omission(row) for row in inline_rows)
    if omitted_count:
      response["inline_omitted_row_count"] = omitted_count
      response["represented_row_count"] = len(inline_rows)
    if (
        incomplete_rows or (metadata_needs_bounding and rows)
    ) and not re.search(
        r"\bORDER\s+BY\b",
        _gaql._query_without_string_literals(query),  # pylint: disable=protected-access
        re.I,
    ):
      response["ordering_warning"] = (
          "Inline rows are an incomplete subset in Google Ads API order. "
          "Read every next_inline_call page or use bulk_export_call before "
          "account-wide analysis. Check every page for inline omissions. "
          "Add ORDER BY when intentionally requesting a ranked subset."
      )
  result = (
      _finalize_gaql_snapshot_response(
          response, token, 0, applied_inline_page_size(max_rows)
      )
      if token is not None
      else _finalize_gaql_response(response)
  )
  if result.get("returned_row_count", len(rows)) == len(rows):
    result.pop("ordering_warning", None)
  return result


@ads_read_tool(
    mcp,
    tags={"gaql", "reporting"},
    output_schema=_EXECUTE_GAQL_OUTPUT_SCHEMA,
)
def execute_gaql(
    query: str,
    customer_id: str,
    max_rows: int | None = None,
    max_results: int | None = None,
    warning_row_threshold: int | None = (
        _DEFAULT_EXECUTE_GAQL_WARNING_ROW_THRESHOLD
    ),
    login_customer_id: str | None = None,
    retention_policy: _history.RetentionPolicy = "error",
) -> dict[str, Any]:
  """Executes a GAQL query to get reporting data.

  Prefer dedicated visible tools first. Use search_tools only when the right
  tool is unclear, then use get_tool_guide, get_gaql_doc, and
  get_reporting_view_doc when a custom GAQL query is needed. Set max_rows to
  cap large result sets without changing the underlying GAQL query.
  max_results is accepted as an alias for max_rows. Required segment fields
  are added to SELECT and recorded in query_adjustments. Filters and metrics
  are never silently removed or replaced. Inline rows are bounded to 32 KiB;
  incomplete responses provide next_inline_call to read remaining rows from
  the same immutable snapshot, plus bulk_export_call for every retrieved row.
  max_rows does not limit that exact export. Query LIMIT and API restrictions
  still apply. Snapshots expire after 15 minutes and may be evicted earlier
  by the credential-scoped bounded cache. Oversized metadata remains available
  through full_materialized_response_export.

  Args:
      query: GAQL reporting query.
      customer_id: Google Ads customer ID.
      max_rows: Optional explicit inline row cap.
      max_results: Alias for max_rows.
      warning_row_threshold: Row count above which to add efficiency guidance.
      login_customer_id: Optional manager account ID.
      retention_policy: For change_event, error rejects dates outside the
          retained 30 account-local days; clamp explicitly intersects them
          and reports unavailable coverage. A finite interval and LIMIT of
          1..10000 are required. Unrelated performance queries are unaffected.

  Returns:
      Rows, applicable query adjustments, and explicit retention coverage.
  """
  _validate_optional_positive_int(max_rows, "max_rows")
  _validate_optional_positive_int(max_results, "max_results")
  _validate_optional_positive_int(
      warning_row_threshold,
      "warning_row_threshold",
  )
  if (
      max_rows is not None
      and max_results is not None
      and max_rows != max_results
  ):
    raise ToolError("Use only one of max_rows or max_results.")
  if max_rows is None:
    max_rows = max_results

  prepared_query, query_metadata = _prepare_public_gaql(
      query, customer_id, login_customer_id, retention_policy
  )
  rows = (
      []
      if prepared_query is None
      else run_gaql_query(
          query=prepared_query,
          customer_id=customer_id,
          login_customer_id=login_customer_id,
      )
  )
  _history.add_result_coverage(query_metadata, len(rows))
  if max_rows is None:
    response = {
        **_unbounded_gaql_response(rows, warning_row_threshold),
        **query_metadata,
    }
  else:
    response = {
        "data": rows[:max_rows],
        "returned_row_count": len(rows[:max_rows]),
        "total_row_count": len(rows),
        "truncated": len(rows) > max_rows,
        "max_rows_applied": max_rows,
        **query_metadata,
    }
  return _bounded_gaql_response(
      response,
      rows,
      prepared_query or query,
      customer_id,
      login_customer_id,
      query_metadata,
      max_rows,
  )


@local_read_tool(
    mcp,
    tags={"gaql", "reporting"},
    output_schema=_EXECUTE_GAQL_OUTPUT_SCHEMA,
)
def get_gaql_snapshot_page(
    snapshot_token: str,
    row_offset: StrictInt = 0,
    max_rows: StrictInt | None = None,
) -> dict[str, Any]:
  """Reads the next inline slice of an existing exact GAQL snapshot.

  Use next_inline_call from execute_gaql or a preceding snapshot page. This
  local read never reruns GAQL, re-resolves dates, changes accounts, or writes
  an export file. The opaque token binds the original customer, manager,
  query, and credentials. Pages contain at most 100 represented rows and
  32 KiB of row data; the complete response is bounded to 48 KiB. Offsets
  count source rows, including explicit oversized-row placeholders, so
  following next_inline_call never silently skips an undelivered row.
  complete_inline refers to rows from the requested offset onward; combine
  earlier pages and check every page for inline omissions. The exact CSV
  export remains available for all original rows, including oversized rows.
  Tokens expire 15 minutes after capture and may be evicted earlier.

  Args:
      snapshot_token: Exact credential-scoped token from next_inline_call or
          bulk_export_call. It identifies the original immutable result.
      row_offset: Zero-based source-row offset from next_inline_call. Zero
          restarts inline delivery from the same snapshot; the total count
          returns an empty terminal page. Larger offsets are rejected.
      max_rows: Optional positive row cap, clamped to 100; defaults to 100.

  Returns:
      Snapshot rows, source totals, captured query coverage, delivery counts,
      explicit omissions, and the next inline call or exact full CSV call.
  """
  if isinstance(row_offset, bool) or not isinstance(row_offset, int):
    raise ToolError("row_offset must be an integer.")
  if row_offset < 0:
    raise ToolError("row_offset must be greater than or equal to 0.")
  _validate_optional_positive_int(max_rows, "max_rows")
  page_size = applied_inline_page_size(max_rows)
  rows = _get_export_snapshot_rows(snapshot_token)
  if row_offset > len(rows):
    raise ToolError(
        "row_offset exceeds the snapshot row count. Use the exact "
        "next_inline_call from the preceding response."
    )
  # Canonicalize optional list-delivery metadata before advertising the token.
  snapshot_token = _encode_snapshot_token(
      _decode_snapshot_token(snapshot_token)
  )
  candidates = rows[row_offset : row_offset + page_size]
  inline_rows = (
      _inline_page_plan(candidates, page_size, first_page_only=True)[0]["rows"]
      if candidates
      else []
  )
  for row in inline_rows:
    if is_inline_omission(row):
      row[_INLINE_OMISSION_KEY]["row_index"] += row_offset
  response = {
      "data": inline_rows,
      "total_row_count": len(rows),
      "inline_byte_limit": _MAX_INLINE_PAGE_BYTES,
      "bulk_export_call": {
          "tool": "export_gaql_csv",
          "arguments": {"snapshot_token": snapshot_token},
      },
      "export_row_count": len(rows),
      "export_scope": (
          "All rows captured by the original GAQL query. Its LIMIT and "
          "Google Ads API restrictions still apply."
      ),
      "snapshot_lifetime": _snapshot_lifetime_metadata(),
      **rows.query_metadata,
  }
  return _finalize_gaql_snapshot_response(
      response, snapshot_token, row_offset, page_size
  )


@local_write_tool(
    mcp,
    tags={"gaql", "reporting", "export"},
    output_schema=_EXPORT_GAQL_CSV_OUTPUT_SCHEMA,
)
def export_materialized_response_csv(
    snapshot_token: str,
    output_path: str | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
  """Writes an oversized read response captured by a bounded read tool.

  This explicit local-write step preserves the no-side-effects contract of
  read-only Google Ads tools. Pass the opaque snapshot_token exactly as shown
  in a read response's full_materialized_response_export.export_call.

  Args:
      snapshot_token: Exact token from a bounded response. Account snapshots
          stay credential-scoped; public native schema tokens need no credentials.
      output_path: Optional destination inside GOOGLE_ADS_MCP_EXPORT_DIR.
      overwrite: Whether to replace an existing explicit output path.

  Returns:
      The CSV path, row count, columns, and bytes written.
  """
  rows = _get_materialized_snapshot_rows(snapshot_token)
  resolved_output_path = _resolve_export_path(output_path, overwrite)
  file_path, columns, bytes_written = _write_csv_rows(
      rows,
      resolved_output_path,
      overwrite,
      columns=["result_type", "result_index", "result"],
  )
  return {
      "file_path": file_path,
      "row_count": len(rows),
      "total_row_count": len(rows),
      "columns": columns,
      "bytes_written": bytes_written,
      "truncated": False,
  }


@local_write_tool(
    mcp,
    tags={"gaql", "reporting", "export"},
    output_schema=_EXPORT_GAQL_CSV_OUTPUT_SCHEMA,
)
def export_gaql_csv(
    query: str | None = None,
    customer_id: str | None = None,
    output_path: str | None = None,
    overwrite: bool = False,
    max_rows: int | None = None,
    login_customer_id: str | None = None,
    snapshot_token: str | None = None,
    retention_policy: _history.RetentionPolicy = "error",
) -> dict[str, Any]:
  """Exports GAQL query results to a CSV file for bulk extraction.

  Prefer this over execute_gaql when the goal is loading a large result set
  into another system or reading the data outside the model context. Pass the
  opaque snapshot_token from a paginated tool's bulk_export_call for an exact,
  full export of the same result snapshot without reconstructing or rerunning
  its GAQL.

  Args:
      query: GAQL query to export. Required unless snapshot_token is provided.
      customer_id: Google Ads customer ID. Required unless snapshot_token is
          provided.
      output_path: Optional destination path inside GOOGLE_ADS_MCP_EXPORT_DIR.
        Defaults to a uniquely named CSV file in the system temp directory.
      overwrite: Whether to replace an existing explicit output path.
      max_rows: Optional row cap for partial query exports. Not accepted with
          snapshot_token because snapshot exports are always complete.
      login_customer_id: Optional manager account ID.
      snapshot_token: Opaque credential-scoped token from bulk_export_call.
      retention_policy: For raw change_event queries, error rejects unavailable
          dates; clamp explicitly intersects them with retained account-local
          history. Exact snapshot exports reuse captured dates and coverage,
          never a new retention override.

  Returns:
      A dict with the CSV path and export metadata.
  """
  _validate_optional_positive_int(max_rows, "max_rows")
  _history.validate_retention_policy(retention_policy)
  resolved_output_path = _resolve_export_path(output_path, overwrite)
  query_metadata = {}

  if snapshot_token is not None:
    if retention_policy != "error" or any(
        value is not None
        for value in (query, customer_id, max_rows, login_customer_id)
    ):
      raise ToolError(
          "Use snapshot_token by itself; query, customer_id, max_rows, and "
          "login_customer_id and retention overrides are not accepted for "
          "exact snapshot exports."
      )
    rows = _get_export_snapshot_rows(snapshot_token)
    query_metadata = rows.query_metadata
  else:
    if query is None or customer_id is None:
      raise ToolError(
          "query and customer_id are required unless snapshot_token is "
          "provided."
      )
    prepared_query, query_metadata = _prepare_public_gaql(
        query, customer_id, login_customer_id, retention_policy
    )
    rows = (
        []
        if prepared_query is None
        else run_gaql_query(
            query=prepared_query,
            customer_id=customer_id,
            login_customer_id=login_customer_id,
        )
    )
    _history.add_result_coverage(query_metadata, len(rows))
  exported_rows = rows if max_rows is None else rows[:max_rows]
  file_path, columns, bytes_written = _write_csv_rows(
      exported_rows, resolved_output_path, overwrite
  )

  result = {
      "file_path": file_path,
      "row_count": len(exported_rows),
      "total_row_count": len(rows),
      "truncated": len(exported_rows) < len(rows),
      "columns": columns,
      "bytes_written": bytes_written,
      **query_metadata,
  }
  if max_rows is not None:
    result["max_rows_applied"] = max_rows
  return finalize_bounded_response(result, ())
