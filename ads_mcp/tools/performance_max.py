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

"""Performance Max diagnostic read tools."""

from typing import Any

from ads_mcp.coordinator import mcp_server as mcp
from ads_mcp.tooling import ads_read_tool
from ads_mcp.tools._gaql import build_where_clause
from ads_mcp.tools._gaql import merge_single_and_list_arg
from ads_mcp.tools._gaql import normalize_list_arg
from ads_mcp.tools._gaql import quote_enum_values
from ads_mcp.tools._gaql import quote_int_values
from ads_mcp.tools._gaql import segments_date_condition
from ads_mcp.tools._gaql import validate_limit
from ads_mcp.tools.api import build_paginated_list_response
from ads_mcp.tools.api import OmittedRows
from ads_mcp.tools.api import run_gaql_query_page

performance_max_tool = ads_read_tool(mcp, tags={"performance_max"})


def _merge_ids(
    single_id: str | None,
    multiple_ids: list[str] | str | None,
    field_name: str,
) -> list[str] | None:
  return merge_single_and_list_arg(single_id, multiple_ids, field_name)


@performance_max_tool
def list_asset_group_assets(
    customer_id: str,
    campaign_id: str | None = None,
    campaign_ids: list[str] | str | None = None,
    asset_group_id: str | None = None,
    asset_group_ids: list[str] | str | None = None,
    date_range: str | dict[str, str] | None = None,
    limit: int = 25,
    page_token: str | None = None,
    login_customer_id: str | None = None,
    include_primary_status_details: bool = False,
) -> dict[str, Any]:
  """Lists Performance Max asset links and their serving diagnostics.

  Args:
      customer_id: Google Ads customer ID.
      campaign_id: Optional single campaign ID filter.
      campaign_ids: Optional campaign IDs to filter to.
      asset_group_id: Optional single asset group ID filter.
      asset_group_ids: Optional asset group IDs to filter to.
      date_range: Optional GAQL date range for the conversion metrics, which
          cover all time by default. Every linked asset is listed either way,
          with zeros if it had no conversions.
      limit: Maximum number of rows to return. The token-safe default is 25.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.
      include_primary_status_details: Whether to include the potentially large
          nested primary-status detail payload. Defaults to false.

  Returns:
      A dict containing asset group asset diagnostics.
  """
  validate_limit(limit)
  campaign_ids = _merge_ids(campaign_id, campaign_ids, "campaign_ids")
  asset_group_ids = _merge_ids(
      asset_group_id, asset_group_ids, "asset_group_ids"
  )

  where_conditions = ["asset_group_asset.status != REMOVED"]
  if campaign_ids:
    campaign_id_values = quote_int_values(campaign_ids, "campaign_ids")
    where_conditions.append(f"campaign.id IN ({campaign_id_values})")
  if asset_group_ids:
    asset_group_id_values = quote_int_values(
        asset_group_ids,
        "asset_group_ids",
    )
    where_conditions.append(f"asset_group.id IN ({asset_group_id_values})")

  select_fields = [
      "campaign.id",
      "campaign.name",
      "asset_group.id",
      "asset_group.name",
      "asset_group.tracking_url_template",
      "asset_group.url_custom_parameters",
      "asset_group.final_url_suffix",
      "asset.id",
      "asset.name",
      "asset.type",
      "asset_group_asset.asset",
      "asset_group_asset.field_type",
      "asset_group_asset.primary_status",
      "asset_group_asset.status",
  ]
  if include_primary_status_details:
    select_fields.insert(
        select_fields.index("asset_group_asset.status"),
        "asset_group_asset.primary_status_details",
    )

  link_order = (
      "campaign.id, asset_group.id, asset.id, asset_group_asset.field_type"
  )
  # When a query uses campaign fields, Google leaves out every link whose
  # metrics are all zero. A second query without metrics finds those.
  links_query = f"""
      SELECT
        {", ".join(select_fields)}
      FROM asset_group_asset
      {build_where_clause(where_conditions)}
      ORDER BY {link_order}
  """
  metrics = [
      "metrics.conversions",
      "metrics.conversions_value",
      "metrics.value_per_conversion",
  ]
  if date_range:
    where_conditions.append(segments_date_condition(date_range))
  query = f"""
      SELECT
        {", ".join(select_fields + metrics)}
      FROM asset_group_asset
      {build_where_clause(where_conditions)}
      ORDER BY metrics.conversions DESC, {link_order}
  """
  page = run_gaql_query_page(
      query=query,
      customer_id=customer_id,
      page_size=limit,
      page_token=page_token,
      login_customer_id=login_customer_id,
      omitted_rows=OmittedRows(
          query=links_query,
          key_fields=(
              "asset_group.id",
              "asset.id",
              "asset_group_asset.field_type",
          ),
          values=dict.fromkeys(metrics, 0.0),
      ),
  )
  result = build_paginated_list_response(
      "asset_group_assets",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )
  result["primary_status_details_included"] = include_primary_status_details
  return result


@performance_max_tool
def list_asset_group_top_combinations(
    customer_id: str,
    campaign_id: str | None = None,
    campaign_ids: list[str] | str | None = None,
    asset_group_id: str | None = None,
    asset_group_ids: list[str] | str | None = None,
    limit: int = 25,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists top served asset combinations for Performance Max.

  Args:
      customer_id: Google Ads customer ID.
      campaign_id: Optional single campaign ID filter.
      campaign_ids: Optional campaign IDs to filter to.
      asset_group_id: Optional single asset group ID filter.
      asset_group_ids: Optional asset group IDs to filter to.
      limit: Maximum number of rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.

  Returns:
      A dict containing top asset combination rows.
  """
  validate_limit(limit)
  campaign_ids = _merge_ids(campaign_id, campaign_ids, "campaign_ids")
  asset_group_ids = _merge_ids(
      asset_group_id, asset_group_ids, "asset_group_ids"
  )

  where_conditions = []
  if campaign_ids:
    campaign_id_values = quote_int_values(campaign_ids, "campaign_ids")
    where_conditions.append(f"campaign.id IN ({campaign_id_values})")
  if asset_group_ids:
    asset_group_id_values = quote_int_values(
        asset_group_ids,
        "asset_group_ids",
    )
    where_conditions.append(f"asset_group.id IN ({asset_group_id_values})")

  query = f"""
      SELECT
        campaign.id,
        campaign.name,
        asset_group.id,
        asset_group.name,
        asset_group_top_combination_view.resource_name,
        asset_group_top_combination_view.asset_group_top_combinations
      FROM asset_group_top_combination_view
      {build_where_clause(where_conditions)}
      ORDER BY asset_group.id
  """
  page = run_gaql_query_page(
      query=query,
      customer_id=customer_id,
      page_size=limit,
      page_token=page_token,
      login_customer_id=login_customer_id,
  )
  return build_paginated_list_response(
      "asset_group_top_combinations",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )


@performance_max_tool
def list_performance_max_placements(
    customer_id: str,
    campaign_id: str | None = None,
    campaign_ids: list[str] | str | None = None,
    placement_types: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    limit: int = 500,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists Performance Max placements with impression metrics.

  Args:
      customer_id: Google Ads customer ID.
      campaign_id: Optional single campaign ID filter.
      campaign_ids: Optional campaign IDs to filter to.
      placement_types: Optional types such as WEBSITE or YOUTUBE_VIDEO.
      date_range: GAQL date range used for impression metrics.
      limit: Maximum number of rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.

  Returns:
      A dict containing Performance Max placement rows.
  """
  validate_limit(limit)
  campaign_ids = _merge_ids(campaign_id, campaign_ids, "campaign_ids")

  where_conditions = [segments_date_condition(date_range)]
  if campaign_ids:
    campaign_id_values = quote_int_values(campaign_ids, "campaign_ids")
    where_conditions.append(f"campaign.id IN ({campaign_id_values})")
  placement_types = normalize_list_arg(placement_types, "placement_types")
  if placement_types:
    where_conditions.append(
        "performance_max_placement_view.placement_type IN "
        f"({quote_enum_values(placement_types)})"
    )

  query = f"""
      SELECT
        campaign.id,
        campaign.name,
        performance_max_placement_view.display_name,
        performance_max_placement_view.placement,
        performance_max_placement_view.placement_type,
        performance_max_placement_view.target_url,
        metrics.impressions
      FROM performance_max_placement_view
      {build_where_clause(where_conditions)}
      ORDER BY metrics.impressions DESC
  """
  page = run_gaql_query_page(
      query=query,
      customer_id=customer_id,
      page_size=limit,
      page_token=page_token,
      login_customer_id=login_customer_id,
  )
  return build_paginated_list_response(
      "performance_max_placements",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )
