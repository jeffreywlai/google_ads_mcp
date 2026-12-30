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

"""Tests for performance_max.py."""

import csv
from unittest import mock

import pytest

from ads_mcp.tools import api
from ads_mcp.tools import performance_max

CUSTOMER_ID = "1234567890"
# Asset 12 sells as a headline in group 1, but not as a long headline there or
# as a headline in group 2.
ASSET_LINKS = [
    ("2", "21", "HEADLINE", 5.0),
    ("1", "12", "HEADLINE", 2.0),
    ("1", "11", "HEADLINE", 0.0),
    ("1", "12", "LONG_HEADLINE", 0.0),
    ("2", "12", "HEADLINE", 0.0),
]


@pytest.fixture(name="queries")
def fixture_queries(monkeypatch, tmp_path):
  """Answers asset link queries like Google, and records them.

  The tool's queries use campaign fields. Google then leaves out every row
  whose metrics are all zero.
  """
  queries = []

  def _answer(query, customer_id, login_customer_id=None):
    del customer_id, login_customer_id
    queries.append(query)
    for group, asset, field_type, conversions in ASSET_LINKS:
      row = {
          "asset_group.id": group,
          "asset.id": asset,
          "asset_group_asset.field_type": field_type,
      }
      if "metrics." not in query:
        yield row
      elif conversions:
        yield row | {
            "metrics.conversions": conversions,
            "metrics.conversions_value": conversions * 10,
            "metrics.value_per_conversion": 10.0,
        }

  monkeypatch.setenv("GOOGLE_ADS_MCP_EXPORT_DIR", str(tmp_path))
  with (
      mock.patch.object(api, "_iter_gaql_query_attempt", _answer),
      mock.patch.object(api, "_page_cache_scope", return_value="test"),
  ):
    yield queries


def _links(rows):
  return [
      (
          row["asset_group.id"],
          row["asset.id"],
          row["asset_group_asset.field_type"],
          float(row["metrics.conversions"]),
      )
      for row in rows
  ]


@pytest.mark.parametrize("date_range", [None, "LAST_30_DAYS"])
def test_list_asset_group_assets_includes_links_without_conversions(
    queries, date_range
):
  result = performance_max.list_asset_group_assets(
      CUSTOMER_ID,
      campaign_ids=["111"],
      asset_group_ids=["222"],
      date_range=date_range,
  )

  assert _links(result["asset_group_assets"]) == ASSET_LINKS
  assert result["total_count"] == len(ASSET_LINKS)
  assert result["complete_inline"] is True
  assert result["asset_group_assets"][-1] == {
      "asset_group.id": "2",
      "asset.id": "12",
      "asset_group_asset.field_type": "HEADLINE",
      "metrics.conversions": 0.0,
      "metrics.conversions_value": 0.0,
      "metrics.value_per_conversion": 0.0,
  }
  for query in queries:
    assert "campaign.id IN (111)" in query
    assert "asset_group.id IN (222)" in query
    assert "asset_group_asset.status != REMOVED" in query
    # A date filter would hide the links that had no activity in the range.
    assert ("segments.date" in query) == (
        date_range is not None and "metrics." in query
    )


def test_list_asset_group_assets_pages_and_exports_every_link(queries):
  pages = []
  token = None
  while token or not pages:
    pages.append(
        performance_max.list_asset_group_assets(
            CUSTOMER_ID, limit=2, page_token=token
        )
    )
    token = pages[-1]["next_page_token"]
  export = api.export_gaql_csv(**pages[0]["bulk_export_call"]["arguments"])

  assert [len(page["asset_group_assets"]) for page in pages] == [2, 2, 1]
  assert [
      link for page in pages for link in _links(page["asset_group_assets"])
  ] == ASSET_LINKS
  with open(export["file_path"], newline="", encoding="utf-8") as csv_file:
    assert _links(csv.DictReader(csv_file)) == ASSET_LINKS
  api.remove_temp_csv_file(export["file_path"])
  assert len(queries) == 2, "later pages and the export reuse the first read"


def test_list_asset_group_assets_builds_query():
  with mock.patch(
      "ads_mcp.tools.performance_max.run_gaql_query_page",
      return_value={
          "rows": [],
          "next_page_token": None,
          "total_results_count": 0,
      },
  ) as mock_query:
    result = performance_max.list_asset_group_assets(
        CUSTOMER_ID,
        campaign_ids=["111"],
        asset_group_ids=["222"],
    )

  query = mock_query.call_args.kwargs["query"]
  assert "FROM asset_group_asset" in query
  assert "campaign.id IN (111)" in query
  assert "asset_group.id IN (222)" in query
  assert "asset_group_asset.status != REMOVED" in query
  assert "asset_group.tracking_url_template" in query
  assert "asset_group.url_custom_parameters" in query
  assert "asset_group.final_url_suffix" in query
  assert "asset_group_asset.primary_status" in query
  assert "asset_group_asset.primary_status_details" not in query
  assert "asset_group_asset.performance_label" not in query
  assert "segments.date DURING" not in query
  assert (
      "ORDER BY metrics.conversions DESC, campaign.id, asset_group.id, "
      "asset.id, asset_group_asset.field_type"
  ) in " ".join(query.split())
  assert mock_query.call_args.kwargs["page_size"] == 25
  assert result["returned_count"] == 0
  assert result["total_count"] == 0


def test_list_asset_group_assets_can_include_primary_status_details():
  with mock.patch(
      "ads_mcp.tools.performance_max.run_gaql_query_page",
      return_value={
          "rows": [],
          "next_page_token": None,
          "total_results_count": 0,
      },
  ) as mock_query:
    performance_max.list_asset_group_assets(
        CUSTOMER_ID,
        include_primary_status_details=True,
    )

  query = mock_query.call_args.kwargs["query"]
  assert "asset_group_asset.primary_status_details" in query


def test_list_asset_group_assets_accepts_singular_id_aliases():
  with mock.patch(
      "ads_mcp.tools.performance_max.run_gaql_query_page",
      return_value={
          "rows": [],
          "next_page_token": None,
          "total_results_count": 0,
      },
  ) as mock_query:
    performance_max.list_asset_group_assets(
        CUSTOMER_ID,
        campaign_id="111",
        asset_group_id="222",
    )

  query = mock_query.call_args.kwargs["query"]
  assert "campaign.id IN (111)" in query
  assert "asset_group.id IN (222)" in query


def test_list_asset_group_assets_includes_date_filter_when_requested():
  with mock.patch(
      "ads_mcp.tools.performance_max.run_gaql_query_page",
      return_value={
          "rows": [],
          "next_page_token": None,
          "total_results_count": 0,
      },
  ) as mock_query:
    performance_max.list_asset_group_assets(
        CUSTOMER_ID,
        date_range="LAST_30_DAYS",
    )

  query = mock_query.call_args.kwargs["query"]
  assert "segments.date DURING LAST_30_DAYS" in query


def test_list_asset_group_top_combinations_builds_query():
  with mock.patch(
      "ads_mcp.tools.performance_max.run_gaql_query_page",
      return_value={
          "rows": [],
          "next_page_token": None,
          "total_results_count": 0,
      },
  ) as mock_query:
    performance_max.list_asset_group_top_combinations(
        CUSTOMER_ID, asset_group_ids=["222"]
    )

  query = mock_query.call_args.kwargs["query"]
  assert "FROM asset_group_top_combination_view" in query
  assert "asset_group.id IN (222)" in query
  assert (
      "asset_group_top_combination_view.asset_group_top_combinations" in query
  )


def test_list_performance_max_placements_builds_query():
  with mock.patch(
      "ads_mcp.tools.performance_max.run_gaql_query_page",
      return_value={
          "rows": [],
          "next_page_token": None,
          "total_results_count": 0,
      },
  ) as mock_query:
    result = performance_max.list_performance_max_placements(
        CUSTOMER_ID,
        campaign_ids=["111"],
        placement_types=["website"],
    )

  query = mock_query.call_args.kwargs["query"]
  assert "FROM performance_max_placement_view" in query
  assert "campaign.id IN (111)" in query
  assert "placement_type IN (WEBSITE)" in query
  assert "metrics.impressions" in query
  assert mock_query.call_args.kwargs["page_size"] == 500
  assert result["returned_count"] == 0
  assert result["total_count"] == 0


def test_list_performance_max_placements_ignores_empty_string_filters():
  with mock.patch(
      "ads_mcp.tools.performance_max.run_gaql_query_page",
      return_value={
          "rows": [],
          "next_page_token": None,
          "total_results_count": 0,
      },
  ) as mock_query:
    performance_max.list_performance_max_placements(
        CUSTOMER_ID,
        campaign_ids="[]",
        placement_types="[]",
    )

  query = mock_query.call_args.kwargs["query"]
  assert "campaign.id IN ()" not in query
  assert "placement_type IN ()" not in query
  assert "campaign.id IN" not in query
  assert "placement_type IN" not in query
