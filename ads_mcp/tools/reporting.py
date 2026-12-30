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

"""Curated reporting tools for high-frequency Google Ads read workflows."""

from collections import Counter
from datetime import date
from datetime import timedelta
import json
import re
from typing import Any

from fastmcp.exceptions import ToolError

from ads_mcp.coordinator import mcp_server as mcp
from ads_mcp.tooling import ads_read_tool
from ads_mcp.tools._campaign_context import get_campaign_context
from ads_mcp.tools._gaql import build_where_clause
from ads_mcp.tools._gaql import date_range_bounds
from ads_mcp.tools._gaql import date_range_label
from ads_mcp.tools._gaql import gaql_quote_string
from ads_mcp.tools._gaql import normalize_list_arg
from ads_mcp.tools._gaql import quote_enum_values
from ads_mcp.tools._gaql import quote_int_value
from ads_mcp.tools._gaql import quote_int_values
from ads_mcp.tools._gaql import segments_date_condition
from ads_mcp.tools._gaql import validate_limit
from ads_mcp.tools._periods import aggregate_periods
from ads_mcp.tools._periods import normalize_periods
from ads_mcp.tools._periods import PERFORMANCE_FIELDS
from ads_mcp.tools._periods import periods_around_changes
from ads_mcp.tools.api import applied_inline_page_size
from ads_mcp.tools.api import bound_inline_sections
from ads_mcp.tools.api import build_paginated_list_response
from ads_mcp.tools.api import finalize_bounded_response
from ads_mcp.tools.api import get_account_calendar
from ads_mcp.tools.api import handle_google_ads_errors
from ads_mcp.tools.api import INLINE_PAGE_BYTE_LIMIT
from ads_mcp.tools.api import INLINE_RESPONSE_BYTE_LIMIT
from ads_mcp.tools.api import is_inline_omission
from ads_mcp.tools.api import run_gaql_query
from ads_mcp.tools.api import run_gaql_query_page
from ads_mcp.tools.api import run_gaql_query_snapshot


def _normalize_choice(
    value: object,
    field_name: str,
    allowed_values: set[str],
) -> str:
  if not isinstance(value, str) or not value:
    raise ToolError(f"{field_name} must be a non-empty string.")
  normalized_value = value.upper()
  if normalized_value not in allowed_values:
    allowed_values_text = ", ".join(sorted(allowed_values))
    raise ToolError(
        f"Invalid {field_name}: {value}. "
        f"Use one of: {allowed_values_text}."
    )
  return normalized_value


def _normalize_choices(
    values: list[str] | str,
    field_name: str,
    allowed_values: set[str],
) -> list[str]:
  """Normalizes and deduplicates a list of enum-like input values."""
  normalized_choices: list[str] = []
  seen: set[str] = set()
  for value in normalize_list_arg(values, field_name):
    normalized_value = _normalize_choice(value, field_name, allowed_values)
    if normalized_value in seen:
      continue
    seen.add(normalized_value)
    normalized_choices.append(normalized_value)
  return normalized_choices


def _normalize_enum_filters(
    values: list[str] | str,
    field_name: str,
) -> list[str]:
  """Normalizes GAQL enum filters while rejecting malformed values."""
  normalized_values: list[str] = []
  seen: set[str] = set()
  for value in normalize_list_arg(values, field_name):
    if not isinstance(value, str):
      raise ToolError(f"{field_name} values must be strings.")
    normalized_value = value.upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*", normalized_value):
      raise ToolError(
          f"Invalid {field_name}: {value}. Use Google Ads enum names."
      )
    if normalized_value in seen:
      continue
    seen.add(normalized_value)
    normalized_values.append(normalized_value)
  return normalized_values


def _validate_quality_score(min_quality_score: int | None) -> None:
  if min_quality_score is None:
    return
  if min_quality_score < 1 or min_quality_score > 10:
    raise ToolError("min_quality_score must be between 1 and 10.")


def _validate_non_negative(value: int | float, field_name: str) -> None:
  """Validates non-negative numeric threshold inputs."""
  if isinstance(value, bool) or not isinstance(value, (int, float)):
    raise ToolError(f"{field_name} must be a number.")
  if value < 0:
    raise ToolError(f"{field_name} must be non-negative.")


def _campaign_ids_from_rows(rows: list[dict[str, Any]]) -> list[str]:
  """Returns unique campaign IDs present in GAQL result rows."""
  campaign_ids = {
      row.get("campaign.id")
      for row in rows
      if row.get("campaign.id") not in (None, "")
  }
  return sorted((str(campaign_id) for campaign_id in campaign_ids), key=int)


def _append_campaign_ad_group_filters(
    where_conditions: list[str],
    campaign_ids: list[str] | str | None = None,
    ad_group_ids: list[str] | str | None = None,
) -> None:
  """Appends common campaign/ad-group ID filters to GAQL conditions."""
  _append_int_list_filter(
      where_conditions,
      "campaign.id",
      campaign_ids,
      "campaign_ids",
  )
  _append_int_list_filter(
      where_conditions,
      "ad_group.id",
      ad_group_ids,
      "ad_group_ids",
  )


def _append_int_list_filter(
    where_conditions: list[str],
    gaql_field: str,
    values: list[str] | str | None,
    field_name: str,
) -> None:
  """Appends an IN filter after normalizing optional string/list args."""
  normalized_values = normalize_list_arg(values, field_name)
  if not normalized_values:
    return
  value_list = quote_int_values(normalized_values, field_name)
  where_conditions.append(f"{gaql_field} IN ({value_list})")


def _single_campaign_id_filter(
    campaign_ids: list[str] | str | None,
    tool_name: str,
) -> tuple[list[Any], str]:
  """Returns normalized IDs and a required single-campaign equality filter."""
  normalized_campaign_ids = normalize_list_arg(campaign_ids, "campaign_ids")
  if len(normalized_campaign_ids) != 1:
    raise ToolError(
        f"{tool_name} requires exactly one campaign_id in campaign_ids."
    )
  campaign_id_filter = quote_int_value(
      normalized_campaign_ids[0],
      "campaign_ids",
  )
  return normalized_campaign_ids, f"campaign.id = {campaign_id_filter}"


def _single_shopping_product_campaign_filter(
    customer_id: str,
    campaign_ids: list[str] | str | None,
    tool_name: str,
) -> tuple[list[Any], str]:
  """Returns a required shopping_product.campaign equality filter."""
  normalized_campaign_ids, _ = _single_campaign_id_filter(
      campaign_ids,
      tool_name,
  )
  campaign_id = quote_int_value(normalized_campaign_ids[0], "campaign_ids")
  campaign_resource_name = f"customers/{customer_id}/campaigns/{campaign_id}"
  campaign_filter = "shopping_product.campaign = " + gaql_quote_string(
      campaign_resource_name
  )
  return (
      normalized_campaign_ids,
      campaign_filter,
  )


def _shopping_product_ad_group_filter(
    customer_id: str,
    ad_group_ids: list[str] | str | None,
    tool_name: str,
) -> tuple[list[Any], str | None]:
  """Returns an optional shopping_product.ad_group equality filter."""
  normalized_ad_group_ids = normalize_list_arg(ad_group_ids, "ad_group_ids")
  if not normalized_ad_group_ids:
    return normalized_ad_group_ids, None
  if len(normalized_ad_group_ids) != 1:
    raise ToolError(
        f"{tool_name} requires exactly one ad_group_id in ad_group_ids "
        "when filtering Shopping products by ad group."
    )
  ad_group_id = quote_int_value(normalized_ad_group_ids[0], "ad_group_ids")
  return (
      normalized_ad_group_ids,
      "shopping_product.ad_group = "
      f"{gaql_quote_string(f'customers/{customer_id}/adGroups/{ad_group_id}')}",
  )


def _uncapped_select_query(
    select_fields: list[str],
    from_resource: str,
    where_conditions: list[str],
    order_by: str,
) -> str:
  """Builds an export-ready SELECT query without a row limit."""
  return f"""
      SELECT
        {", ".join(select_fields)}
      FROM {from_resource}
      {build_where_clause(where_conditions)}
      ORDER BY {order_by}
  """


def _page_delivery(
    item_key: str,
    query: str,
    customer_id: str,
    page_size: int,
    page_token: str | None,
    login_customer_id: str | None,
) -> dict[str, Any]:
  """Returns a bounded page with exact continuation and snapshot export."""
  page = run_gaql_query_page(
      query=query,
      customer_id=customer_id,
      page_size=page_size,
      page_token=page_token,
      login_customer_id=login_customer_id,
  )
  return build_paginated_list_response(
      item_key,
      page["rows"],
      total_count=page["total_results_count"],
      page_size=page_size,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )


def _snapshot_export_call(snapshot_token: str) -> dict[str, Any]:
  """Builds an exact CSV call for a derived-report source snapshot."""
  return {
      "tool": "export_gaql_csv",
      "arguments": {"snapshot_token": snapshot_token},
  }


def _competitive_change_history(
    customer_id: str,
    date_range: str | dict[str, str],
    change_limit: int,
    login_customer_id: str | None,
) -> dict[str, Any]:
  """Returns change-history coverage aligned to a finite report window."""
  resolved_date_range = date_range_bounds(date_range)
  if resolved_date_range is None:
    return {
        "coverage_note": (
            "Change history needs finite date bounds. Pass an explicit "
            "{start_date, end_date} range when using ALL_TIME."
        ),
    }

  from ads_mcp.tools import changes  # pylint: disable=import-outside-toplevel

  return changes.get_change_history_extended(
      customer_id=customer_id,
      resource_types=[
          "CAMPAIGN",
          "CAMPAIGN_BUDGET",
          "AD_GROUP",
          "AD_GROUP_AD",
          "AD_GROUP_CRITERION",
      ],
      start_date=resolved_date_range[0],
      end_date=resolved_date_range[1],
      include_recent_events=True,
      limit=change_limit,
      login_customer_id=login_customer_id,
  )


_CART_GROUP_FIELDS = {
    "CAMPAIGN": ["campaign.id", "campaign.name"],
    "ADVERTISED_ITEM": ["segments.product_item_id", "segments.product_title"],
    "ADVERTISED_BRAND": ["segments.product_brand"],
    "ADVERTISED_CATEGORY": ["segments.product_category_level1"],
    "SOLD_ITEM": [
        "segments.product_sold_item_id",
        "segments.product_sold_title",
    ],
    "SOLD_BRAND": ["segments.product_sold_brand"],
    "SOLD_CATEGORY": ["segments.product_sold_category_level1"],
}
_CART_ALL_METRICS = [
    "metrics.all_revenue_micros",
    "metrics.all_cost_of_goods_sold_micros",
    "metrics.all_gross_profit_micros",
    "metrics.all_gross_profit_margin",
    "metrics.all_units_sold",
    "metrics.all_lead_revenue_micros",
    "metrics.all_lead_cost_of_goods_sold_micros",
    "metrics.all_lead_gross_profit_micros",
    "metrics.all_lead_units_sold",
    "metrics.all_cross_sell_revenue_micros",
    "metrics.all_cross_sell_cost_of_goods_sold_micros",
    "metrics.all_cross_sell_gross_profit_micros",
    "metrics.all_cross_sell_units_sold",
]
_CART_BIDDABLE_METRICS = [
    "metrics.revenue_micros",
    "metrics.cost_of_goods_sold_micros",
    "metrics.gross_profit_micros",
    "metrics.gross_profit_margin",
    "metrics.units_sold",
    "metrics.lead_revenue_micros",
    "metrics.lead_cost_of_goods_sold_micros",
    "metrics.lead_gross_profit_micros",
    "metrics.lead_units_sold",
    "metrics.cross_sell_revenue_micros",
    "metrics.cross_sell_cost_of_goods_sold_micros",
    "metrics.cross_sell_gross_profit_micros",
    "metrics.cross_sell_units_sold",
]
_CART_OUTLIER_SORT_FIELDS = {
    "GROSS_PROFIT": "metrics.all_gross_profit_micros",
    "GROSS_PROFIT_MARGIN": "metrics.all_gross_profit_margin",
    "REVENUE": "metrics.all_revenue_micros",
    "UNITS_SOLD": "metrics.all_units_sold",
    "CROSS_SELL_GROSS_PROFIT": ("metrics.all_cross_sell_gross_profit_micros"),
}
_VERTICAL_ADS_FIELDS = {
    "VERTICAL": "segments.vertical_ads_vertical",
    "LISTING": "segments.vertical_ads_listing",
    "BRAND": "segments.vertical_ads_listing_brand",
    "CITY": "segments.vertical_ads_listing_city",
    "COUNTRY": "segments.vertical_ads_listing_country",
    "REGION": "segments.vertical_ads_listing_region",
    "PARTNER_ACCOUNT": "segments.vertical_ads_partner_account",
    "ADVANCE_BOOKING_WINDOW": "segments.advance_booking_window",
    "LENGTH_OF_BOOKING": "segments.length_of_booking",
    "START_DATE": "segments.start_date",
    "START_DAY_OF_WEEK": "segments.start_day_of_week",
    "USER_SET_DATES": "segments.user_set_dates",
    "PRICE_TIER": "segments.vertical_ads_price_tier",
    "RATE_RULE_ID": "segments.vertical_ads_rate_rule_id",
    "RATE_TYPE": "segments.vertical_ads_rate_type",
}
_VERTICAL_ADS_ITINERARY_SEGMENTS = {
    "ADVANCE_BOOKING_WINDOW",
    "LENGTH_OF_BOOKING",
    "START_DATE",
    "START_DAY_OF_WEEK",
    "USER_SET_DATES",
}
_VERTICAL_ADS_BOOKING_METRICS = [
    "metrics.vertical_ads_average_booking_value_micros",
    "metrics.vertical_ads_potential_impressions",
    "metrics.vertical_ads_price_difference_percentage",
]
_LIFT_MEASUREMENT_FIELDS = {
    "CONFIG": (
        "lift_measurement_config",
        [
            "resource_name",
            "lift_measurement_config_id",
            "name",
            "conversion_actions",
            "survey_language",
            "conversion_lift_holdback_ratio_micros",
            "single_measurement_question_set.advertiser_preferred_choice",
            "single_measurement_question_set.competitor_choices",
            "single_measurement_question_set.question_measurements",
            "single_measurement_question_set.question_text_intended_action",
            "single_measurement_question_set.question_text_subject_type",
        ],
    ),
    "FLIGHT": (
        "lift_measurement_flight",
        [
            "resource_name",
            "lift_measurement_config_id",
            "lift_measurement_flight_id",
            "name",
            "status",
            "lift_type",
            "start_date",
            "end_date",
            "survey_lift_info.target_response_mode",
            "survey_lift_measurement.min_survey_response_date",
            "survey_lift_measurement.max_survey_response_date",
            "survey_lift_measurement.response_collection_ratio_micros",
        ],
    ),
    "CAMPAIGN": (
        "lift_measurement_campaign",
        ["resource_name", "lift_measurement_config_id", "campaign"],
    ),
    "AGE_RANGE": (
        "lift_measurement_age_range",
        [
            "resource_name",
            "lift_measurement_config_id",
            "campaign",
            "age_range",
        ],
    ),
    "DEVICE": (
        "lift_measurement_device",
        ["resource_name", "lift_measurement_config_id", "campaign", "device"],
    ),
    "GENDER": (
        "lift_measurement_gender",
        ["resource_name", "lift_measurement_config_id", "campaign", "gender"],
    ),
    "VIDEO": (
        "lift_measurement_video",
        ["resource_name", "lift_measurement_config_id", "campaign", "video"],
    ),
}
_BRAND_LIFT_METRICS = [
    f"metrics.{field}"
    for field in (
        "absolute_brand_lift",
        "absolute_brand_lift_p90_lower_bound",
        "absolute_brand_lift_p90_upper_bound",
        "absolute_brand_lift_p_value",
        "brand_lift_baseline_positive_response_rate",
        "brand_lift_baseline_positive_response_rate_p90_lower_bound",
        "brand_lift_baseline_positive_response_rate_p90_upper_bound",
        "brand_lift_exposed_positive_responder_fractional_cookies",
        (
            "brand_lift_exposed_positive_responder_fractional_cookies"
            "_p90_lower_bound"
        ),
        (
            "brand_lift_exposed_positive_responder_fractional_cookies"
            "_p90_upper_bound"
        ),
        "brand_lift_exposed_positive_response_rate",
        "brand_lift_exposed_positive_response_rate_p90_lower_bound",
        "brand_lift_exposed_positive_response_rate_p90_upper_bound",
        "brand_lift_responses_exposed",
        "brand_lift_responses_suppressed",
        "brand_lift_suppressed_positive_responder_fractional_cookies",
        (
            "brand_lift_suppressed_positive_responder_fractional_cookies"
            "_p90_lower_bound"
        ),
        (
            "brand_lift_suppressed_positive_responder_fractional_cookies"
            "_p90_upper_bound"
        ),
        "brand_lift_total_responses",
        "cost_per_lifted_cookie",
        "cost_per_lifted_cookie_p90_lower_bound",
        "cost_per_lifted_cookie_p90_upper_bound",
        "fractional_lifted_cookies",
        "fractional_lifted_cookies_p90_lower_bound",
        "fractional_lifted_cookies_p90_upper_bound",
        "headroom_brand_lift",
        "headroom_brand_lift_p90_lower_bound",
        "headroom_brand_lift_p90_upper_bound",
        "relative_brand_lift",
        "relative_brand_lift_p90_lower_bound",
        "relative_brand_lift_p90_upper_bound",
    )
]
_CONVERSION_LIFT_METRICS = [
    f"metrics.{field}"
    for field in (
        "conversion_lift_baseline_conversion_value",
        "conversion_lift_baseline_conversions",
        "conversion_lift_exposed_conversion_value",
        "conversion_lift_exposed_conversions",
        "cost_per_incremental_conversion",
        "cost_per_incremental_conversion_p90_lower_bound",
        "cost_per_incremental_conversion_p90_upper_bound",
        "cost_per_incremental_conversion_winner_score",
        "incremental_conversion_value",
        "incremental_conversion_value_p90_lower_bound",
        "incremental_conversion_value_p90_upper_bound",
        "incremental_conversion_value_p_value",
        "incremental_conversion_value_per_cost",
        "incremental_conversion_value_per_cost_p90_lower_bound",
        "incremental_conversion_value_per_cost_p90_upper_bound",
        "incremental_conversion_value_per_cost_winner_score",
        "incremental_conversion_value_winner_score",
        "incremental_conversions",
        "incremental_conversions_p90_lower_bound",
        "incremental_conversions_p90_upper_bound",
        "incremental_conversions_p_value",
        "incremental_conversions_winner_score",
        "relative_conversion_lift",
        "relative_conversion_lift_p90_lower_bound",
        "relative_conversion_lift_p90_upper_bound",
        "relative_conversion_value_lift",
        "relative_conversion_value_lift_p90_lower_bound",
        "relative_conversion_value_lift_p90_upper_bound",
    )
]
_CONTENT_SUITABILITY_VIEW_FIELDS = {
    "DETAIL": (
        "detail_content_suitability_placement_view",
        [
            "detail_content_suitability_placement_view.display_name",
            "detail_content_suitability_placement_view.placement",
            "detail_content_suitability_placement_view.placement_type",
            "detail_content_suitability_placement_view.target_url",
        ],
    ),
    "GROUP": (
        "group_content_suitability_placement_view",
        [
            "group_content_suitability_placement_view.display_name",
            "group_content_suitability_placement_view.placement",
            "group_content_suitability_placement_view.placement_type",
            "group_content_suitability_placement_view.target_url",
        ],
    ),
}
_LOCATION_INTEREST_VIEW_FIELDS = {
    "LOCATION_INTEREST": (
        "location_interest_view",
        ["ad_group_criterion.location.geo_target_constant"],
    ),
    "MATCHED_LOCATION_INTEREST": (
        "matched_location_interest_view",
        [
            "segments.geo_target_most_specific_location",
            "segments.geo_target_region",
            "segments.geo_target_city",
        ],
    ),
}
_DEMOGRAPHIC_VIEW_FIELDS = {
    "AGE": (
        "age_range_view",
        "ad_group_criterion.age_range.type",
        "age_range_view.resource_name",
    ),
    "GENDER": (
        "gender_view",
        "ad_group_criterion.gender.type",
        "gender_view.resource_name",
    ),
    "INCOME": (
        "income_range_view",
        "ad_group_criterion.income_range.type",
        "income_range_view.resource_name",
    ),
}
_LANDING_PAGE_VIEW_FIELDS = {
    "LANDING_PAGE": (
        "landing_page_view",
        "landing_page_view.unexpanded_final_url",
        "landing_page_view.resource_name",
    ),
    "EXPANDED": (
        "expanded_landing_page_view",
        "expanded_landing_page_view.expanded_final_url",
        "expanded_landing_page_view.resource_name",
    ),
}
_CORE_PERFORMANCE_METRICS = [
    "metrics.impressions",
    "metrics.clicks",
    "metrics.ctr",
    "metrics.average_cpc",
    "metrics.cost_micros",
    "metrics.conversions",
    "metrics.cost_per_conversion",
    "metrics.conversions_value",
]
_CAMPAIGN_PERFORMANCE_SEGMENTS = {
    "DATE": "segments.date",
    "DEVICE": "segments.device",
    "MONTH": "segments.month",
    "NETWORK": "segments.ad_network_type",
    "WEEK": "segments.week",
    "LOYALTY_MEMBERSHIP": "segments.loyalty_membership",
}
_ORIGINAL_VALUE_INCOMPATIBLE_SEGMENTS = {"DEVICE", "LOYALTY_MEMBERSHIP"}
_VIDEO_SOCIAL_METRICS = [
    "metrics.youtube_comments",
    "metrics.youtube_likes",
    "metrics.youtube_shares",
]
_CUSTOMER_ACQUISITION_GRANULARITIES = {
    "DAY": "segments.date",
    "MONTH": "segments.month",
    "WEEK": "segments.week",
}
_CUSTOMER_ACQUISITION_METRICS = {
    "conversions": "metrics.conversions",
    "conversions_value": "metrics.conversions_value",
    "all_conversions": "metrics.all_conversions",
    "all_conversions_value": "metrics.all_conversions_value",
    "new_customer_lifetime_value": "metrics.new_customer_lifetime_value",
}
_CUSTOMER_TYPE_ORDER = {
    "NEW": 0,
    "NEW_AND_HIGH_LTV": 1,
    "RETURNING": 2,
    "UNKNOWN": 3,
    "UNSPECIFIED": 4,
}
_COMPETITIVE_PRESSURE_METRICS = [
    "metrics.search_impression_share",
    "metrics.search_top_impression_share",
    "metrics.search_absolute_top_impression_share",
    "metrics.search_budget_lost_impression_share",
    "metrics.search_rank_lost_impression_share",
]
_AUCTION_INSIGHT_METRICS = [
    "metrics.auction_insight_search_impression_share",
    "metrics.auction_insight_search_overlap_rate",
    "metrics.auction_insight_search_position_above_rate",
    "metrics.auction_insight_search_outranking_share",
]
_AD_INVENTORY_TEXT_FIELDS = [
    "ad_group_ad.ad.responsive_search_ad.headlines",
    "ad_group_ad.ad.responsive_search_ad.descriptions",
    "ad_group_ad.ad.expanded_text_ad.headline_part1",
    "ad_group_ad.ad.expanded_text_ad.headline_part2",
    "ad_group_ad.ad.expanded_text_ad.headline_part3",
    "ad_group_ad.ad.expanded_text_ad.description",
    "ad_group_ad.ad.expanded_text_ad.description2",
]


def _issue_field(issue: Any, field_name: str) -> Any:
  """Returns a field from a shopping product issue dict/proto-like value."""
  if isinstance(issue, dict):
    return issue.get(field_name)
  return getattr(issue, field_name, None)


def _issue_label(issue: Any, field_name: str) -> str:
  """Returns a stable issue label for compact counters."""
  value = _issue_field(issue, field_name)
  if value in (None, ""):
    return "UNKNOWN"
  return str(value)


def _cart_group_fields(group_by: object) -> tuple[str, list[str]]:
  """Returns a normalized cart-data grouping and its select fields."""
  if not isinstance(group_by, str) or not group_by:
    raise ToolError("group_by must be a non-empty string.")
  normalized_group_by = group_by.upper()
  if normalized_group_by not in _CART_GROUP_FIELDS:
    raise ToolError(
        "Invalid group_by. Use one of: "
        + ", ".join(sorted(_CART_GROUP_FIELDS))
    )
  return normalized_group_by, _CART_GROUP_FIELDS[normalized_group_by]


def _numeric_delta(row: dict[str, Any], lhs: str, rhs: str) -> int | float:
  """Returns lhs - rhs while treating missing numeric metrics as zero."""
  return (row.get(lhs) or 0) - (row.get(rhs) or 0)


def _numeric_metric(row: dict[str, Any], field_name: str) -> int | float:
  """Returns a numeric metric while treating missing values as zero."""
  value = row.get(field_name)
  if isinstance(value, bool) or not isinstance(value, (int, float)):
    return 0
  return value


def _empty_customer_acquisition_metrics() -> dict[str, int | float]:
  return {metric_name: 0 for metric_name in _CUSTOMER_ACQUISITION_METRICS}


def _add_customer_acquisition_metrics(
    target: dict[str, int | float],
    row: dict[str, Any],
) -> None:
  for metric_name, field_name in _CUSTOMER_ACQUISITION_METRICS.items():
    target[metric_name] += _numeric_metric(row, field_name)


def _customer_type_sort_key(customer_type: str) -> tuple[int, str]:
  return (_CUSTOMER_TYPE_ORDER.get(customer_type, 5), customer_type)


def _keyword_quality_score_query(
    campaign_ids: list[str] | str | None = None,
    ad_group_ids: list[str] | str | None = None,
    min_quality_score: int | None = None,
) -> str:
  """Builds the shared keyword quality score GAQL query."""
  where_conditions = [
      "ad_group_criterion.type = KEYWORD",
      "ad_group_criterion.negative = FALSE",
  ]
  _append_int_list_filter(
      where_conditions,
      "campaign.id",
      campaign_ids,
      "campaign_ids",
  )
  _append_int_list_filter(
      where_conditions,
      "ad_group.id",
      ad_group_ids,
      "ad_group_ids",
  )
  if min_quality_score is not None:
    where_conditions.append(
        "ad_group_criterion.quality_info.quality_score >= "
        f"{min_quality_score}"
    )

  return f"""
      SELECT
        campaign.id,
        campaign.name,
        ad_group.id,
        ad_group.name,
        ad_group_criterion.criterion_id,
        ad_group_criterion.keyword.text,
        ad_group_criterion.keyword.match_type,
        ad_group_criterion.status,
        ad_group_criterion.quality_info.quality_score,
        ad_group_criterion.quality_info.creative_quality_score,
        ad_group_criterion.quality_info.post_click_quality_score,
        ad_group_criterion.quality_info.search_predicted_ctr
      FROM keyword_view
      {build_where_clause(where_conditions)}
      ORDER BY
        ad_group_criterion.quality_info.quality_score ASC,
        campaign.id ASC,
        ad_group.id ASC,
        ad_group_criterion.criterion_id ASC
  """


def _distribution(
    counter: Counter[Any],
    key_name: str,
    count_name: str,
) -> list[dict[str, Any]]:
  """Serializes a counter into a stable list of dicts."""

  def _sort_key(value: Any) -> tuple[int, Any]:
    if value is None:
      return (2, "")
    if isinstance(value, (int, float)):
      return (0, value)
    return (1, str(value))

  ordered_items = sorted(
      counter.items(),
      key=lambda item: _sort_key(item[0]),
  )
  return [
      {key_name: value, count_name: count} for value, count in ordered_items
  ]


reporting_tool = ads_read_tool(mcp, tags={"reporting"})


@reporting_tool
def list_device_performance(
    customer_id: str,
    campaign_ids: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    limit: int = 100,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists campaign performance segmented by device.

  Args:
      customer_id: Google Ads customer ID.
      campaign_ids: Optional campaign IDs to filter to.
      date_range: GAQL date range such as LAST_30_DAYS.
      limit: Maximum number of rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.

  Returns:
      A dict containing device-segmented campaign performance rows.
  """
  validate_limit(limit)

  where_conditions = [segments_date_condition(date_range)]
  _append_int_list_filter(
      where_conditions,
      "campaign.id",
      campaign_ids,
      "campaign_ids",
  )

  query = f"""
      SELECT
        campaign.id,
        campaign.name,
        campaign.status,
        campaign.advertising_channel_type,
        segments.device,
        metrics.impressions,
        metrics.clicks,
        metrics.ctr,
        metrics.cost_micros,
        metrics.conversions,
        metrics.conversions_value
      FROM campaign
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
      "device_performance",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )


@reporting_tool
def list_geographic_performance(
    customer_id: str,
    campaign_ids: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    location_view: str = "USER_LOCATION",
    limit: int = 100,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists campaign performance segmented by geography.

  Args:
      customer_id: Google Ads customer ID.
      campaign_ids: Optional campaign IDs to filter to.
      date_range: GAQL date range such as LAST_30_DAYS.
      location_view: USER_LOCATION or GEOGRAPHIC.
      limit: Maximum number of rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.

  Returns:
      Geographic rows and a country-ID-to-name map for this page. Any bounded
      page rows/names remain in the materialized export; continuation advances
      by the original source page, and source exports contain country IDs.
      USER_LOCATION describes physical location; GEOGRAPHIC may include
      location of interest. Country reporting can differ from campaign totals.
  """
  validate_limit(limit)
  normalized_view = _normalize_choice(
      location_view,
      "location_view",
      {"GEOGRAPHIC", "USER_LOCATION"},
  )

  where_conditions = [segments_date_condition(date_range)]
  _append_int_list_filter(
      where_conditions,
      "campaign.id",
      campaign_ids,
      "campaign_ids",
  )

  if normalized_view == "GEOGRAPHIC":
    select_fields = [
        "campaign.id",
        "campaign.name",
        "geographic_view.country_criterion_id",
        "geographic_view.location_type",
        "metrics.impressions",
        "metrics.clicks",
        "metrics.ctr",
        "metrics.cost_micros",
        "metrics.conversions",
        "metrics.conversions_value",
    ]
    from_resource = "geographic_view"
  else:
    select_fields = [
        "campaign.id",
        "campaign.name",
        "user_location_view.country_criterion_id",
        "user_location_view.targeting_location",
        "metrics.impressions",
        "metrics.clicks",
        "metrics.ctr",
        "metrics.cost_micros",
        "metrics.conversions",
        "metrics.conversions_value",
    ]
    from_resource = "user_location_view"

  query = f"""
      SELECT
        {", ".join(select_fields)}
      FROM {from_resource}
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
  result = build_paginated_list_response(
      "geographic_performance",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )
  result["location_view"] = normalized_view
  result["resolved_countries"] = _resolve_country_ids(
      customer_id,
      {
          str(row[f"{from_resource}.country_criterion_id"])
          for row in page["rows"]
          if row.get(f"{from_resource}.country_criterion_id") is not None
      },
      login_customer_id,
  )
  result["country_names_scope"] = "country IDs on this source page"
  bounded = finalize_bounded_response(
      result,
      ("resolved_countries",),
      max_bytes=INLINE_RESPONSE_BYTE_LIMIT - 1024,
  )
  if not isinstance(bounded["geographic_performance"], list):
    bounded = finalize_bounded_response(
        result,
        ("geographic_performance", "resolved_countries"),
        max_bytes=INLINE_RESPONSE_BYTE_LIMIT - 1024,
    )
  if "full_materialized_response_export" in bounded:
    kept = bounded["geographic_performance"]
    omitted = (
        len(page["rows"])
        - len(kept)
        + sum(is_inline_omission(row) for row in kept)
    )
    bounded["returned_count"] = len(kept) - sum(
        is_inline_omission(row) for row in kept
    )
    bounded["represented_row_count"] = len(page["rows"])
    bounded["inline_omitted_row_count"] = omitted
    bounded["complete_inline"] = (
        omitted == 0 and bounded["total_count"] == bounded["returned_count"]
    )
    if omitted:
      bounded["inline_omission_note"] = (
          "Continuation advances past the complete original source page. "
          "Export full_materialized_response_export for omitted rows and "
          "names on this page, or bulk_export_call for every raw source row."
      )
  return bounded


@reporting_tool
def list_impression_share(
    customer_id: str,
    campaign_ids: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    enabled_only: bool = True,
    limit: int = 100,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists campaign impression share metrics.

  Args:
      customer_id: Google Ads customer ID.
      campaign_ids: Optional campaign IDs to filter to.
      date_range: GAQL date range such as LAST_30_DAYS.
      enabled_only: Whether to include only ENABLED campaigns.
      limit: Maximum number of rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.

  Returns:
      A dict containing campaign impression share rows.
  """
  validate_limit(limit)

  where_conditions = [segments_date_condition(date_range)]
  if enabled_only:
    where_conditions.append("campaign.status = ENABLED")
  _append_int_list_filter(
      where_conditions,
      "campaign.id",
      campaign_ids,
      "campaign_ids",
  )

  query = f"""
      SELECT
        campaign.id,
        campaign.name,
        campaign.status,
        metrics.impressions,
        metrics.clicks,
        metrics.search_impression_share,
        metrics.search_top_impression_share,
        metrics.search_absolute_top_impression_share,
        metrics.search_budget_lost_impression_share,
        metrics.search_rank_lost_impression_share
      FROM campaign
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
      "impression_share",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )


@reporting_tool
def get_campaign_performance(
    customer_id: str,
    campaign_ids: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    segment_by: list[str] | str | None = None,
    limit: int = 100,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists campaign performance and unadjusted biddable conversion value.

  Original conversion value precedes value-rule and lifecycle-goal adjustments;
  conversions_value includes those adjustments. The API cannot combine original
  conversion value with DEVICE or LOYALTY_MEMBERSHIP. Those segments return core
  metrics and explicitly list the unavailable metric in omitted_metrics.

  Args:
      customer_id: Google Ads customer ID.
      campaign_ids: Optional campaign IDs to filter to.
      date_range: GAQL date range or {start_date, end_date}.
      segment_by: Optional DATE, WEEK, MONTH, DEVICE, NETWORK, or
          LOYALTY_MEMBERSHIP segments.
      limit: Maximum number of rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.

  Returns:
      A paginated dict containing campaign performance rows.
  """
  validate_limit(limit)
  customer_id = _report_customer_id(customer_id)
  segment_names = (
      _normalize_choices(
          segment_by,
          "segment_by",
          set(_CAMPAIGN_PERFORMANCE_SEGMENTS),
      )
      if segment_by
      else []
  )
  segment_fields = [
      _CAMPAIGN_PERFORMANCE_SEGMENTS[segment_name]
      for segment_name in segment_names
  ]
  original_value_available = not (
      set(segment_names) & _ORIGINAL_VALUE_INCOMPATIBLE_SEGMENTS
  )
  metrics = list(_CORE_PERFORMANCE_METRICS)
  if original_value_available:
    metrics.append("metrics.original_conversion_value")

  where_conditions = [segments_date_condition(date_range)]
  _append_campaign_ad_group_filters(where_conditions, campaign_ids)
  select_fields = [
      "campaign.id",
      "campaign.name",
      "campaign.status",
      "campaign.advertising_channel_type",
      *segment_fields,
      *metrics,
  ]
  order_by = "metrics.cost_micros DESC"
  if segment_fields:
    segment_order = ", ".join(segment_fields)
    order_by = f"{segment_order}, {order_by}"

  query = f"""
      SELECT
        {", ".join(select_fields)}
      FROM campaign
      {build_where_clause(where_conditions)}
      ORDER BY {order_by}
  """
  with handle_google_ads_errors():
    page = run_gaql_query_page(
        query=query,
        customer_id=customer_id,
        page_size=limit,
        page_token=page_token,
        login_customer_id=login_customer_id,
    )
  result = build_paginated_list_response(
      "campaign_performance",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )
  result["segment_by"] = segment_names
  result["omitted_metrics"] = (
      [] if original_value_available else ["metrics.original_conversion_value"]
  )
  return result


@reporting_tool
def get_asset_group_performance(
    customer_id: str,
    date_range: str | dict[str, str],
    campaign_ids: list[str] | str | None = None,
    asset_group_ids: list[str] | str | None = None,
    limit: int = 25,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists asset-group performance for an explicit, inclusive date window.

  Returns Google Ads conversion value and cost for each asset group. These
  observations can be joined to an external margin model; this tool does not
  calculate a business-specific bidding target.

  Args:
      customer_id: Google Ads customer ID.
      date_range: Required {start_date, end_date} with YYYY-MM-DD dates.
          Named relative ranges and ALL_TIME are not accepted.
      campaign_ids: Optional campaign IDs to filter to.
      asset_group_ids: Optional asset group IDs to filter to.
      limit: Requested page size. The token-safe default is 25.
      page_token: Token for the next page of the same captured result.
      login_customer_id: Optional manager account ID.

  Returns:
      Asset-group rows, explicit date bounds, stable continuation, and an
      exact snapshot CSV export call for all returned source rows.
  """
  validate_limit(limit)
  customer_id = _report_customer_id(customer_id)
  if not isinstance(date_range, dict):
    raise ToolError(
        "date_range must be an explicit {start_date, end_date} window "
        "with YYYY-MM-DD dates for get_asset_group_performance."
    )
  date_condition = segments_date_condition(date_range)
  where_conditions = [date_condition]
  _append_int_list_filter(
      where_conditions, "campaign.id", campaign_ids, "campaign_ids"
  )
  _append_int_list_filter(
      where_conditions, "asset_group.id", asset_group_ids, "asset_group_ids"
  )
  query = f"""
      SELECT
        campaign.id,
        campaign.name,
        campaign.status,
        asset_group.id,
        asset_group.name,
        asset_group.status,
        metrics.impressions,
        metrics.clicks,
        metrics.cost_micros,
        metrics.conversions,
        metrics.conversions_value,
        metrics.conversions_value_per_cost
      FROM asset_group
      {build_where_clause(where_conditions)}
      ORDER BY metrics.cost_micros DESC, campaign.id, asset_group.id
  """
  with handle_google_ads_errors():
    result = _page_delivery(
        "asset_group_performance",
        query,
        customer_id,
        limit,
        page_token,
        login_customer_id,
    )
  result["date_range"] = dict(date_range)
  return result


@reporting_tool
def analyze_customer_acquisition_performance(
    customer_id: str,
    campaign_id: str,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    granularity: str = "WEEK",
    include_conversion_action_breakdown: bool = False,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Analyzes new-versus-returning performance without invalid GAQL pairs.

  Google Ads does not allow traffic or cost metrics to be selected with the
  new-versus-returning customer segment. This tool runs a compatible conversion
  query and a separate total-performance query, then joins them by period. The
  resulting cost per new customer is blended total campaign cost divided by
  biddable NEW plus NEW_AND_HIGH_LTV conversions; it is not attributed cost.

  Args:
      customer_id: Google Ads customer ID.
      campaign_id: Campaign ID to analyze.
      date_range: GAQL date range or {start_date, end_date}.
      granularity: DAY, WEEK, or MONTH.
      include_conversion_action_breakdown: Whether to include conversion-action
          rows within each customer type and period.
      login_customer_id: Optional manager account ID.

  Returns:
      Joined period rows with total cost, customer-type conversion metrics,
      new-customer summary metrics, and methodology metadata.
  """
  normalized_campaign_id = quote_int_value(campaign_id, "campaign_id")
  normalized_granularity = _normalize_choice(
      granularity,
      "granularity",
      set(_CUSTOMER_ACQUISITION_GRANULARITIES),
  )
  period_field = _CUSTOMER_ACQUISITION_GRANULARITIES[normalized_granularity]
  where_conditions = [
      f"campaign.id = {normalized_campaign_id}",
      segments_date_condition(date_range),
  ]

  action_fields = []
  if include_conversion_action_breakdown:
    action_fields = [
        "segments.conversion_action",
        "segments.conversion_action_name",
        "segments.conversion_action_category",
    ]
  cohort_select_fields = [
      "campaign.id",
      "campaign.name",
      period_field,
      "segments.new_versus_returning_customers",
      *action_fields,
      *_CUSTOMER_ACQUISITION_METRICS.values(),
  ]
  cohort_order_fields = [
      period_field,
      "segments.new_versus_returning_customers",
      *action_fields,
  ]
  cohort_query = f"""
      SELECT
        {", ".join(cohort_select_fields)}
      FROM campaign
      {build_where_clause(where_conditions)}
      ORDER BY {", ".join(cohort_order_fields)}
  """

  total_query = f"""
      SELECT
        campaign.id,
        campaign.name,
        {period_field},
        metrics.impressions,
        metrics.clicks,
        metrics.cost_micros
      FROM campaign
      {build_where_clause(where_conditions)}
      ORDER BY {period_field}
  """

  cohort_rows = run_gaql_query(
      cohort_query,
      customer_id,
      login_customer_id,
  )
  total_rows = run_gaql_query(
      total_query,
      customer_id,
      login_customer_id,
  )

  periods: dict[str, dict[str, Any]] = {}

  def period_result(row: dict[str, Any]) -> dict[str, Any]:
    period = str(row.get(period_field) or "UNKNOWN")
    if period not in periods:
      periods[period] = {
          "period": period,
          "campaign_id": str(row.get("campaign.id") or normalized_campaign_id),
          "campaign_name": row.get("campaign.name"),
          "total_performance": {
              "impressions": 0,
              "clicks": 0,
              "cost_micros": 0,
          },
          "_customer_type_metrics": {},
          "_conversion_action_breakdown": [],
      }
    return periods[period]

  for row in total_rows:
    period_data = period_result(row)
    total_performance = period_data["total_performance"]
    total_performance["impressions"] += _numeric_metric(
        row, "metrics.impressions"
    )
    total_performance["clicks"] += _numeric_metric(row, "metrics.clicks")
    total_performance["cost_micros"] += _numeric_metric(
        row, "metrics.cost_micros"
    )

  for row in cohort_rows:
    period_data = period_result(row)
    raw_customer_type = row.get("segments.new_versus_returning_customers")
    customer_type = str(raw_customer_type or "UNSPECIFIED").upper()
    customer_type_metrics = period_data["_customer_type_metrics"].setdefault(
        customer_type,
        _empty_customer_acquisition_metrics(),
    )
    _add_customer_acquisition_metrics(customer_type_metrics, row)

    if include_conversion_action_breakdown:
      action_metrics = _empty_customer_acquisition_metrics()
      _add_customer_acquisition_metrics(action_metrics, row)
      period_data["_conversion_action_breakdown"].append(
          {
              "customer_type": customer_type,
              "conversion_action": row.get("segments.conversion_action"),
              "conversion_action_name": row.get(
                  "segments.conversion_action_name"
              ),
              "conversion_action_category": row.get(
                  "segments.conversion_action_category"
              ),
              **action_metrics,
          }
      )

  period_rows = []
  for period in sorted(periods):
    period_data = periods[period]
    customer_type_metrics = period_data.pop("_customer_type_metrics")
    action_breakdown = period_data.pop("_conversion_action_breakdown")
    customer_type_performance = [
        {
            "customer_type": customer_type,
            **customer_type_metrics[customer_type],
        }
        for customer_type in sorted(
            customer_type_metrics,
            key=_customer_type_sort_key,
        )
    ]
    period_data["customer_type_performance"] = customer_type_performance

    new_customer_summary = _empty_customer_acquisition_metrics()
    for customer_type in ("NEW", "NEW_AND_HIGH_LTV"):
      for metric_name, value in customer_type_metrics.get(
          customer_type,
          {},
      ).items():
        new_customer_summary[metric_name] += value
    new_customer_conversions = new_customer_summary["conversions"]
    total_cost_micros = period_data["total_performance"]["cost_micros"]
    new_customer_summary["blended_cost_per_new_customer_micros"] = (
        total_cost_micros / new_customer_conversions
        if new_customer_conversions
        else None
    )
    period_data["new_customer_summary"] = new_customer_summary

    if include_conversion_action_breakdown:
      action_breakdown.sort(
          key=lambda row: (
              _customer_type_sort_key(row["customer_type"]),
              str(row.get("conversion_action_name") or ""),
              str(row.get("conversion_action") or ""),
          )
      )
      period_data["conversion_action_breakdown"] = action_breakdown
    period_rows.append(period_data)

  result = {
      "campaign_id": normalized_campaign_id,
      "date_range": date_range_label(date_range),
      "granularity": normalized_granularity,
      "period_count": len(period_rows),
      "periods": period_rows,
      "methodology": {
          "query_count": 2,
          "cost_is_customer_type_segmented": False,
          "new_customer_definition": "NEW plus NEW_AND_HIGH_LTV",
          "blended_cost_per_new_customer_micros": (
              "total campaign cost in the period divided by biddable new "
              "customer conversions; cost is not attributed by customer type"
          ),
      },
  }
  return finalize_bounded_response(result, ("periods",))


@reporting_tool
def get_competitive_pressure_report(
    customer_id: str,
    campaign_ids: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    granularity: str = "DATE",
    include_auction_insights: bool = True,
    include_change_history: bool = True,
    trend_limit: int = 500,
    auction_insight_limit: int = 100,
    change_limit: int = 50,
    login_customer_id: str | None = None,
    trend_page_token: str | None = None,
    auction_insight_page_token: str | None = None,
) -> dict[str, Any]:
  """Bundles impression-share pressure, auction insights, and changes.

  Args:
      customer_id: Google Ads customer ID.
      campaign_ids: Optional campaign IDs to filter to.
      date_range: GAQL date range or {start_date, end_date}.
      granularity: DATE, WEEK, MONTH, or NONE for pressure trend rows.
      include_auction_insights: Whether to include domain-level auction
          insight rows for the same campaign/date filters.
      include_change_history: Whether to include compact change history
          coverage for the same window.
      trend_limit: Requested pressure-trend page size. Inline output is
          bounded without limiting access to the complete result.
      auction_insight_limit: Requested auction-insight page size. Inline
          output is bounded without limiting complete-result access.
      change_limit: Maximum rows in each change-history section.
      login_customer_id: Optional manager account ID.
      trend_page_token: Token for the next pressure-trend page.
      auction_insight_page_token: Token for the next auction-insight page.

  Returns:
      A dict with pressure trend rows, optional auction insights, and
      optional change-history metadata.
  """
  validate_limit(trend_limit)
  validate_limit(auction_insight_limit)
  validate_limit(change_limit)
  normalized_granularity = _normalize_choice(
      granularity,
      "granularity",
      {"DATE", "MONTH", "NONE", "WEEK"},
  )

  segment_fields = {
      "DATE": ["segments.date"],
      "WEEK": ["segments.week"],
      "MONTH": ["segments.month"],
      "NONE": [],
  }[normalized_granularity]
  where_conditions = [segments_date_condition(date_range)]
  _append_campaign_ad_group_filters(where_conditions, campaign_ids)

  trend_fields = [
      "campaign.id",
      "campaign.name",
      "campaign.status",
      *segment_fields,
      *_CORE_PERFORMANCE_METRICS,
      *_COMPETITIVE_PRESSURE_METRICS,
  ]
  trend_order_by = "metrics.cost_micros DESC"
  if segment_fields:
    segment_order = ", ".join(segment_fields)
    trend_order_by = f"{segment_order}, {trend_order_by}"
  trend_query = _uncapped_select_query(
      trend_fields,
      "campaign",
      where_conditions,
      trend_order_by,
  )
  section_count = 1 + int(include_auction_insights)
  total_requested_rows = trend_limit + (
      auction_insight_limit if include_auction_insights else 0
  )
  total_inline_rows = applied_inline_page_size(total_requested_rows)
  per_section_ceiling = max(
      1,
      total_inline_rows // section_count,
  )
  if total_requested_rows == total_inline_rows:
    trend_page_size = trend_limit
    auction_page_size = auction_insight_limit
  else:
    trend_page_size = min(trend_limit, per_section_ceiling)
    auction_page_size = min(auction_insight_limit, per_section_ceiling)
  trend_delivery = _page_delivery(
      "pressure_trend",
      trend_query,
      customer_id,
      trend_page_size,
      trend_page_token,
      login_customer_id,
  )

  auction_delivery = None
  if include_auction_insights:
    auction_fields = [
        "campaign.id",
        "campaign.name",
        "segments.auction_insight_domain",
        *_AUCTION_INSIGHT_METRICS,
    ]
    auction_query = _uncapped_select_query(
        auction_fields,
        "campaign",
        where_conditions,
        "metrics.auction_insight_search_impression_share DESC",
    )
    auction_delivery = _page_delivery(
        "auction_insights",
        auction_query,
        customer_id,
        auction_page_size,
        auction_insight_page_token,
        login_customer_id,
    )

  change_history = None
  if include_change_history:
    change_history = _competitive_change_history(
        customer_id,
        date_range,
        change_limit,
        login_customer_id,
    )

  pressure_trend = trend_delivery.pop("pressure_trend")
  auction_insights = (
      auction_delivery.pop("auction_insights") if auction_delivery else []
  )
  inline_sections = {
      "pressure_trend": pressure_trend,
      "auction_insights": auction_insights,
  }
  if change_history:
    inline_sections["change_statuses"] = change_history.get(
        "change_statuses", []
    )
    inline_sections["change_events"] = change_history.get(
        "recent_change_events", []
    )
  shared_delivery = bound_inline_sections(inline_sections)
  bounded_sections = shared_delivery.pop("sections")
  pressure_trend = bounded_sections["pressure_trend"]
  auction_insights = bounded_sections["auction_insights"]

  def _apply_shared_budget_to_delivery(
      delivery: dict[str, Any],
      section_name: str,
  ) -> None:
    delivery["source_page_returned_count"] = delivery["returned_count"]
    delivery["returned_count"] = shared_delivery["returned_counts"][
        section_name
    ]
    delivery["represented_row_count"] = len(bounded_sections[section_name])
    omitted_count = shared_delivery["omitted_counts"][section_name]
    if not omitted_count:
      return
    delivery["shared_inline_omitted_count"] = omitted_count
    delivery["truncated"] = True
    delivery["complete_inline"] = False
    delivery["has_more"] = False
    delivery["next_page_token"] = None
    delivery["continuation_unavailable"] = (
        "The shared response budget omitted rows from this source page, so "
        "its later-page token would skip data. Use bulk_export_call instead."
    )

  _apply_shared_budget_to_delivery(trend_delivery, "pressure_trend")
  if auction_delivery is not None:
    _apply_shared_budget_to_delivery(
        auction_delivery,
        "auction_insights",
    )

  if change_history:
    history_sections = (
        ("change_status", "change_statuses", "change_statuses"),
        ("change_event", "recent_change_events", "change_events"),
    )
    history_exports = change_history.get("bulk_export_calls_by_source", {})
    for source_name, result_key, section_name in history_sections:
      if section_name not in bounded_sections:
        continue
      if (
          result_key not in change_history
          and not bounded_sections[section_name]
      ):
        continue
      change_history[result_key] = bounded_sections[section_name]
      returned_key = (
          "change_status_returned_count"
          if source_name == "change_status"
          else "recent_change_event_returned_count"
      )
      if returned_key in change_history:
        change_history[returned_key] = shared_delivery["returned_counts"][
            section_name
        ]
      omitted_count = shared_delivery["omitted_counts"][section_name]
      if not omitted_count:
        continue
      token_key = (
          "change_status_next_page_token"
          if source_name == "change_status"
          else "recent_change_event_next_page_token"
      )
      change_history[token_key] = None
      change_history[f"{source_name}_shared_inline_omitted_count"] = (
          omitted_count
      )
      export_call = history_exports.get(source_name)
      if export_call:
        change_history.setdefault("continuation_guidance", {})[source_name] = {
            **export_call,
            "instruction": (
                "The outer report budget omitted rows from this source page, "
                "so a later-page token would skip data. Call the exact export "
                "above instead."
            ),
        }

  result = {
      "date_range": date_range_label(date_range),
      "granularity": normalized_granularity,
      "campaign_ids": normalize_list_arg(campaign_ids, "campaign_ids"),
      "pressure_trend": pressure_trend,
      "pressure_trend_returned_count": trend_delivery["returned_count"],
      "pressure_trend_total_count": trend_delivery["total_count"],
      "pressure_trend_limit": trend_delivery["page_size"],
      "requested_pressure_trend_limit": trend_limit,
      "pressure_trend_delivery": trend_delivery,
      "auction_insights": auction_insights,
      "auction_insight_returned_count": (
          auction_delivery["returned_count"] if auction_delivery else 0
      ),
      "change_history": change_history,
      "shared_inline_delivery": shared_delivery,
  }
  if auction_delivery is not None:
    result["auction_insight_total_count"] = auction_delivery["total_count"]
    result["auction_insight_limit"] = auction_delivery["page_size"]
    result["requested_auction_insight_limit"] = auction_insight_limit
    result["auction_insight_delivery"] = auction_delivery
  return result


@reporting_tool
def get_campaign_conversion_goals(
    customer_id: str,
    campaign_id: str,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Returns campaign conversion goals, including custom goal config.

  Args:
      customer_id: Google Ads customer ID.
      campaign_id: Campaign ID to inspect.
      login_customer_id: Optional manager account ID.

  Returns:
      A dict with campaign goal config, standard goals, and custom goal
      details when configured.
  """
  campaign_id = str(int(campaign_id))
  config_rows = run_gaql_query(
      f"""
      SELECT
        campaign.id,
        campaign.name,
        campaign.status,
        conversion_goal_campaign_config.goal_config_level,
        conversion_goal_campaign_config.custom_conversion_goal
      FROM conversion_goal_campaign_config
      WHERE campaign.id = {campaign_id}
      LIMIT 1
      """,
      customer_id,
      login_customer_id,
  )
  if not config_rows:
    raise ToolError(
        f"No conversion goal config was returned for {campaign_id}."
    )

  standard_goal_rows = run_gaql_query(
      f"""
      SELECT
        campaign_conversion_goal.category,
        campaign_conversion_goal.origin,
        campaign_conversion_goal.biddable
      FROM campaign_conversion_goal
      WHERE campaign.id = {campaign_id}
      ORDER BY campaign_conversion_goal.category,
        campaign_conversion_goal.origin
      """,
      customer_id,
      login_customer_id,
  )

  config = config_rows[0]
  custom_goal_resource = config.get(
      "conversion_goal_campaign_config.custom_conversion_goal"
  )
  custom_goal = None
  if custom_goal_resource:
    quoted_custom_goal_resource = gaql_quote_string(custom_goal_resource)
    custom_goal_resource_condition = (
        "custom_conversion_goal.resource_name = "
        f"{quoted_custom_goal_resource}"
    )
    custom_goal_rows = run_gaql_query(
        f"""
        SELECT
          custom_conversion_goal.id,
          custom_conversion_goal.name,
          custom_conversion_goal.status,
          custom_conversion_goal.conversion_actions
        FROM custom_conversion_goal
        WHERE {custom_goal_resource_condition}
        LIMIT 1
        """,
        customer_id,
        login_customer_id,
    )
    if custom_goal_rows:
      custom_goal = {
          "id": custom_goal_rows[0].get("custom_conversion_goal.id"),
          "name": custom_goal_rows[0].get("custom_conversion_goal.name"),
          "status": custom_goal_rows[0].get("custom_conversion_goal.status"),
          "conversion_actions": custom_goal_rows[0].get(
              "custom_conversion_goal.conversion_actions"
          ),
          "resource_name": custom_goal_resource,
      }

  campaign_context = get_campaign_context(
      customer_id,
      [campaign_id],
      login_customer_id,
  ).get(campaign_id, {})

  result = {
      "campaign": {
          "id": config["campaign.id"],
          "name": config.get("campaign.name"),
          "status": config.get("campaign.status"),
          "recent_30_day_cost_micros": campaign_context.get(
              "recent_30_day_cost_micros", 0
          ),
      },
      "goal_config_level": config.get(
          "conversion_goal_campaign_config.goal_config_level"
      ),
      "uses_custom_conversion_goal": bool(custom_goal_resource),
      "custom_conversion_goal": custom_goal,
      "standard_conversion_goals": [
          {
              "category": row.get("campaign_conversion_goal.category"),
              "origin": row.get("campaign_conversion_goal.origin"),
              "biddable": row.get("campaign_conversion_goal.biddable"),
          }
          for row in standard_goal_rows
      ],
  }
  return finalize_bounded_response(
      result,
      ("standard_conversion_goals",),
  )


@reporting_tool
def list_keyword_quality_scores(
    customer_id: str,
    campaign_ids: list[str] | str | None = None,
    ad_group_ids: list[str] | str | None = None,
    min_quality_score: int | None = None,
    limit: int | None = 1000,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists keyword quality score diagnostics.

  Args:
      customer_id: Google Ads customer ID.
      campaign_ids: Optional campaign IDs to filter to.
      ad_group_ids: Optional ad group IDs to filter to.
      min_quality_score: Optional minimum quality score from 1 to 10.
      limit: Requested page size. Inline output is capped at the shared
          token-safe ceiling; set to None to request maximum access through
          the bounded preview, pagination, and exact CSV export.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.

  Returns:
      A dict containing keyword quality score rows.
  """
  _validate_quality_score(min_quality_score)
  if limit is not None:
    validate_limit(limit)

  query = _keyword_quality_score_query(
      campaign_ids=campaign_ids,
      ad_group_ids=ad_group_ids,
      min_quality_score=min_quality_score,
  )

  page = run_gaql_query_page(
      query=query,
      customer_id=customer_id,
      page_size=limit,
      page_token=page_token,
      login_customer_id=login_customer_id,
  )
  campaign_context = get_campaign_context(
      customer_id,
      _campaign_ids_from_rows(page["rows"]),
      login_customer_id,
  )

  result = build_paginated_list_response(
      "keyword_quality_scores",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )
  result["returned_row_count"] = result["returned_count"]
  result["total_row_count"] = result["total_count"]
  result["campaign_context"] = campaign_context
  return finalize_bounded_response(
      result,
      ("keyword_quality_scores", "campaign_context"),
  )


@reporting_tool
def summarize_keyword_quality_scores(
    customer_id: str,
    campaign_ids: list[str] | str | None = None,
    ad_group_ids: list[str] | str | None = None,
    min_quality_score: int | None = None,
    top_campaigns_limit: int = 20,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Summarizes keyword quality-score results without returning raw rows.

  Args:
      customer_id: Google Ads customer ID.
      campaign_ids: Optional campaign IDs to filter to.
      ad_group_ids: Optional ad group IDs to filter to.
      min_quality_score: Optional minimum quality score from 1 to 10.
      top_campaigns_limit: Maximum number of campaign summary rows to return.
      login_customer_id: Optional manager account ID.

  Returns:
      A dict with compact quality-score distributions and top campaigns.
  """
  _validate_quality_score(min_quality_score)
  validate_limit(top_campaigns_limit)

  source_snapshot = run_gaql_query_snapshot(
      _keyword_quality_score_query(
          campaign_ids=campaign_ids,
          ad_group_ids=ad_group_ids,
          min_quality_score=min_quality_score,
      ),
      customer_id,
      login_customer_id,
  )
  rows = source_snapshot["rows"]
  quality_score_counts: Counter[Any] = Counter()
  match_type_counts: Counter[Any] = Counter()
  status_counts: Counter[Any] = Counter()
  campaign_counts: Counter[str] = Counter()
  campaign_names: dict[str, Any] = {}
  scored_keywords = 0
  total_quality_score = 0

  for row in rows:
    quality_score = row.get("ad_group_criterion.quality_info.quality_score")
    quality_score_counts[quality_score] += 1
    match_type_counts[row.get("ad_group_criterion.keyword.match_type")] += 1
    status_counts[row.get("ad_group_criterion.status")] += 1

    campaign_id = row.get("campaign.id")
    if campaign_id:
      campaign_counts[campaign_id] += 1
      campaign_names[campaign_id] = row.get("campaign.name")

    if quality_score is not None:
      scored_keywords += 1
      total_quality_score += quality_score

  top_campaigns = []
  for campaign_id, keyword_count in campaign_counts.most_common(
      top_campaigns_limit
  ):
    top_campaigns.append(
        {
            "campaign.id": campaign_id,
            "campaign.name": campaign_names.get(campaign_id),
            "keyword_count": keyword_count,
        }
    )
  campaign_context = get_campaign_context(
      customer_id,
      [row["campaign.id"] for row in top_campaigns],
      login_customer_id,
  )

  result = {
      "total_keyword_count": len(rows),
      "scored_keyword_count": scored_keywords,
      "unscored_keyword_count": len(rows) - scored_keywords,
      "average_quality_score": (
          round(total_quality_score / scored_keywords, 2)
          if scored_keywords
          else None
      ),
      "quality_score_distribution": _distribution(
          quality_score_counts,
          "quality_score",
          "keyword_count",
      ),
      "match_type_distribution": _distribution(
          match_type_counts,
          "match_type",
          "keyword_count",
      ),
      "keyword_status_distribution": _distribution(
          status_counts,
          "status",
          "keyword_count",
      ),
      "campaign_distribution": top_campaigns,
      "campaign_context": campaign_context,
      "bulk_export_call": _snapshot_export_call(
          source_snapshot["snapshot_token"],
      ),
      "bulk_export_scope": "complete_source_rows",
  }
  return finalize_bounded_response(
      result,
      (
          "quality_score_distribution",
          "match_type_distribution",
          "keyword_status_distribution",
          "campaign_distribution",
          "campaign_context",
      ),
  )


@reporting_tool
def list_rsa_ad_strength(
    customer_id: str,
    campaign_ids: list[str] | str | None = None,
    ad_group_ids: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    limit: int = 100,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists RSA ad strength diagnostics.

  Args:
      customer_id: Google Ads customer ID.
      campaign_ids: Optional campaign IDs to filter to.
      ad_group_ids: Optional ad group IDs to filter to.
      date_range: GAQL date range such as LAST_30_DAYS.
      limit: Maximum number of rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.

  Returns:
      A dict containing responsive search ad strength rows.
  """
  validate_limit(limit)

  where_conditions = [
      segments_date_condition(date_range),
      "ad_group_ad.ad.type = RESPONSIVE_SEARCH_AD",
  ]
  _append_int_list_filter(
      where_conditions,
      "campaign.id",
      campaign_ids,
      "campaign_ids",
  )
  _append_int_list_filter(
      where_conditions,
      "ad_group.id",
      ad_group_ids,
      "ad_group_ids",
  )

  query = f"""
      SELECT
        campaign.id,
        campaign.name,
        ad_group.id,
        ad_group.name,
        ad_group_ad.ad.id,
        ad_group_ad.ad.name,
        ad_group_ad.status,
        ad_group_ad.ad_strength,
        ad_group_ad.primary_status,
        ad_group_ad.policy_summary.approval_status,
        ad_group_ad.action_items,
        metrics.impressions,
        metrics.clicks
      FROM ad_group_ad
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
      "rsa_ad_strength",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )


@reporting_tool
def list_conversion_actions(
    customer_id: str,
    statuses: list[str] | str | None = None,
    types: list[str] | str | None = None,
    limit: int = 100,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists conversion action configuration.

  Args:
      customer_id: Google Ads customer ID.
      statuses: Optional conversion action statuses to filter to.
      types: Optional conversion action types to filter to.
      limit: Maximum number of rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.

  Returns:
      A dict containing conversion action rows.
  """
  validate_limit(limit)

  where_conditions = []
  statuses = normalize_list_arg(statuses, "statuses")
  if statuses:
    where_conditions.append(
        "conversion_action.status IN " f"({quote_enum_values(statuses)})"
    )
  types = normalize_list_arg(types, "types")
  if types:
    where_conditions.append(
        f"conversion_action.type IN ({quote_enum_values(types)})"
    )

  query = f"""
      SELECT
        conversion_action.id,
        conversion_action.name,
        conversion_action.category,
        conversion_action.type,
        conversion_action.status,
        conversion_action.origin,
        conversion_action.primary_for_goal,
        conversion_action.include_in_conversions_metric,
        conversion_action.counting_type,
        conversion_action.attribution_model_settings.attribution_model
      FROM conversion_action
      {build_where_clause(where_conditions)}
      ORDER BY conversion_action.name
  """
  page = run_gaql_query_page(
      query=query,
      customer_id=customer_id,
      page_size=limit,
      page_token=page_token,
      login_customer_id=login_customer_id,
  )
  return build_paginated_list_response(
      "conversion_actions",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )


@reporting_tool
def list_audience_performance(
    customer_id: str,
    scope: str = "CAMPAIGN",
    campaign_ids: list[str] | str | None = None,
    ad_group_ids: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    limit: int = 25,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists audience performance at campaign or ad group scope.

  Args:
      customer_id: Google Ads customer ID.
      scope: CAMPAIGN or AD_GROUP.
      campaign_ids: Optional campaign IDs to filter to.
      ad_group_ids: Optional ad group IDs to filter to when scope is AD_GROUP.
      date_range: GAQL date range such as LAST_30_DAYS.
      limit: Maximum number of rows to return. The token-safe default is 25;
          use page_token for additional rows.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.

  Returns:
      A dict containing audience performance rows.
  """
  validate_limit(limit)
  normalized_scope = _normalize_choice(
      scope, "scope", {"AD_GROUP", "CAMPAIGN"}
  )
  if normalized_scope == "CAMPAIGN" and ad_group_ids:
    raise ToolError("ad_group_ids can only be used when scope is AD_GROUP.")

  where_conditions = [segments_date_condition(date_range)]
  _append_int_list_filter(
      where_conditions,
      "campaign.id",
      campaign_ids,
      "campaign_ids",
  )

  if normalized_scope == "AD_GROUP":
    select_fields = [
        "campaign.id",
        "campaign.name",
        "ad_group.id",
        "ad_group.name",
        "ad_group_audience_view.resource_name",
        "ad_group_criterion.criterion_id",
        "ad_group_criterion.type",
        "ad_group_criterion.user_list.user_list",
        "ad_group_criterion.user_interest.user_interest_category",
        "ad_group_criterion.combined_audience.combined_audience",
        "ad_group_criterion.custom_audience.custom_audience",
        "ad_group_criterion.audience.audience",
        "metrics.impressions",
        "metrics.clicks",
        "metrics.ctr",
        "metrics.cost_micros",
        "metrics.conversions",
        "metrics.conversions_value",
    ]
    from_resource = "ad_group_audience_view"
    identity_order_fields = [
        "campaign.id",
        "ad_group.id",
        "ad_group_criterion.criterion_id",
    ]
    _append_int_list_filter(
        where_conditions,
        "ad_group.id",
        ad_group_ids,
        "ad_group_ids",
    )
  else:
    select_fields = [
        "campaign.id",
        "campaign.name",
        "campaign_audience_view.resource_name",
        "campaign_criterion.criterion_id",
        "campaign_criterion.type",
        "campaign_criterion.user_list.user_list",
        "campaign_criterion.user_interest.user_interest_category",
        "campaign_criterion.combined_audience.combined_audience",
        "campaign_criterion.custom_audience.custom_audience",
        "metrics.impressions",
        "metrics.clicks",
        "metrics.ctr",
        "metrics.cost_micros",
        "metrics.conversions",
        "metrics.conversions_value",
    ]
    from_resource = "campaign_audience_view"
    identity_order_fields = [
        "campaign.id",
        "campaign_criterion.criterion_id",
    ]

  query = f"""
      SELECT
        {", ".join(select_fields)}
      FROM {from_resource}
      {build_where_clause(where_conditions)}
      ORDER BY metrics.impressions DESC, {", ".join(identity_order_fields)}
  """
  page = run_gaql_query_page(
      query=query,
      customer_id=customer_id,
      page_size=limit,
      page_token=page_token,
      login_customer_id=login_customer_id,
  )
  result = build_paginated_list_response(
      "audience_performance",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )
  result["scope"] = normalized_scope
  return result


@reporting_tool
def get_demographic_performance(
    customer_id: str,
    campaign_ids: list[str] | str | None = None,
    ad_group_ids: list[str] | str | None = None,
    demographic_types: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    limit_per_type: int = 10,
    login_customer_id: str | None = None,
    page_tokens_by_type: dict[str, str] | None = None,
) -> dict[str, Any]:
  """Fans out age, gender, and income performance into one response.

  Args:
      customer_id: Google Ads customer ID.
      campaign_ids: Optional campaign IDs to filter to.
      ad_group_ids: Optional ad group IDs to filter to.
      demographic_types: Optional subset of AGE, GENDER, and INCOME.
      date_range: GAQL date range or {start_date, end_date}.
      limit_per_type: Requested page size for each demographic resource.
          Inline output is bounded without limiting complete-result access.
      login_customer_id: Optional manager account ID.
      page_tokens_by_type: Optional next-page tokens keyed by AGE, GENDER, or
          INCOME. Use the returned mapping to continue each result snapshot.

  Returns:
      A dict keyed by demographic type with bounded pages, exact continuation
      tokens, and exact snapshot CSV exports.
  """
  validate_limit(limit_per_type)
  if demographic_types:
    selected_types = _normalize_choices(
        demographic_types,
        "demographic_types",
        set(_DEMOGRAPHIC_VIEW_FIELDS),
    )
  else:
    selected_types = sorted(_DEMOGRAPHIC_VIEW_FIELDS)
  if page_tokens_by_type is None:
    normalized_page_tokens = {}
  elif not isinstance(page_tokens_by_type, dict):
    raise ToolError("page_tokens_by_type must be an object.")
  else:
    normalized_page_tokens = {
        _normalize_choice(
            demographic_type,
            "page_tokens_by_type key",
            set(_DEMOGRAPHIC_VIEW_FIELDS),
        ): page_token
        for demographic_type, page_token in page_tokens_by_type.items()
    }
  per_type_page_size = min(
      limit_per_type,
      max(
          1,
          applied_inline_page_size(
              limit_per_type * max(1, len(selected_types))
          )
          // max(1, len(selected_types)),
      ),
  )

  performance_by_type = {}
  returned_counts = {}
  total_counts = {}
  truncated_by_type = {}
  has_more_by_type = {}
  next_page_tokens_by_type = {}
  deliveries_by_type = {}
  bulk_export_calls_by_type = {}
  for demographic_type in selected_types:
    from_resource, segment_field, resource_name_field = (
        _DEMOGRAPHIC_VIEW_FIELDS[demographic_type]
    )
    where_conditions = [segments_date_condition(date_range)]
    _append_campaign_ad_group_filters(
        where_conditions,
        campaign_ids,
        ad_group_ids,
    )
    select_fields = [
        "campaign.id",
        "campaign.name",
        "ad_group.id",
        "ad_group.name",
        "ad_group_criterion.criterion_id",
        resource_name_field,
        segment_field,
        *_CORE_PERFORMANCE_METRICS,
    ]
    order_by = (
        "metrics.cost_micros DESC, campaign.id, ad_group.id, "
        "ad_group_criterion.criterion_id"
    )
    query = _uncapped_select_query(
        select_fields,
        from_resource,
        where_conditions,
        order_by,
    )
    delivery = _page_delivery(
        "rows",
        query,
        customer_id,
        per_type_page_size,
        normalized_page_tokens.get(demographic_type),
        login_customer_id,
    )
    rows = delivery.pop("rows")
    performance_by_type[demographic_type] = rows
    total_counts[demographic_type] = delivery["total_count"]
    truncated_by_type[demographic_type] = delivery["truncated"]
    has_more_by_type[demographic_type] = delivery["has_more"]
    next_page_tokens_by_type[demographic_type] = delivery["next_page_token"]
    bulk_export_call = delivery.pop("bulk_export_call", None)
    if bulk_export_call is not None:
      bulk_export_calls_by_type[demographic_type] = bulk_export_call
    deliveries_by_type[demographic_type] = delivery

  shared_delivery = bound_inline_sections(performance_by_type)
  performance_by_type = shared_delivery.pop("sections")
  returned_counts = shared_delivery.pop("returned_counts")
  shared_omitted_counts = shared_delivery["omitted_counts"]
  for demographic_type, omitted_count in shared_omitted_counts.items():
    delivery = deliveries_by_type[demographic_type]
    delivery["source_page_returned_count"] = delivery["returned_count"]
    delivery["returned_count"] = returned_counts[demographic_type]
    delivery["represented_row_count"] = len(
        performance_by_type[demographic_type]
    )
    if omitted_count:
      truncated_by_type[demographic_type] = True
      delivery["shared_inline_omitted_count"] = omitted_count
      delivery["truncated"] = True
      delivery["complete_inline"] = False
      delivery["has_more"] = False
      delivery["next_page_token"] = None
      delivery["continuation_unavailable"] = (
          "The shared response budget omitted rows from this source page, so "
          "its later-page token would skip data. Use the exact "
          "bulk_export_calls_by_type entry instead."
      )
      has_more_by_type[demographic_type] = False
      next_page_tokens_by_type[demographic_type] = None

  applied_limit_per_type = (
      next(iter(deliveries_by_type.values()))["page_size"]
      if deliveries_by_type
      else applied_inline_page_size(limit_per_type)
  )

  result = {
      "date_range": date_range_label(date_range),
      "campaign_ids": normalize_list_arg(campaign_ids, "campaign_ids"),
      "ad_group_ids": normalize_list_arg(ad_group_ids, "ad_group_ids"),
      "demographic_types": selected_types,
      "limit_per_type": applied_limit_per_type,
      "requested_limit_per_type": limit_per_type,
      "limit_per_type_clamped": limit_per_type != applied_limit_per_type,
      "demographic_performance": performance_by_type,
      "returned_counts": returned_counts,
      "total_counts": total_counts,
      "truncated_by_type": truncated_by_type,
      "has_more_by_type": has_more_by_type,
      "next_page_tokens_by_type": next_page_tokens_by_type,
      "deliveries_by_type": deliveries_by_type,
      "truncated": any(truncated_by_type.values()),
      "bulk_export_tool": "export_gaql_csv",
      "shared_inline_delivery": shared_delivery,
  }
  if bulk_export_calls_by_type:
    result["bulk_export_calls_by_type"] = bulk_export_calls_by_type
  if result["truncated"]:
    result["next_step"] = (
        "For complete rows, call each entry in bulk_export_calls_by_type with "
        "the arguments exactly as shown."
    )
  elif bulk_export_calls_by_type:
    result["next_step"] = (
        "The complete result fits inline. If the user requested a file or "
        "export, call each entry in bulk_export_calls_by_type with the "
        "arguments exactly as shown."
    )
  return result


@reporting_tool
def get_landing_page_performance(
    customer_id: str,
    campaign_ids: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    landing_page_view: str = "LANDING_PAGE",
    segment_by_device: bool = False,
    limit: int = 100,
    login_customer_id: str | None = None,
    page_token: str | None = None,
) -> dict[str, Any]:
  """Returns landing-page performance with compact cost/conversion metrics.

  Args:
      customer_id: Google Ads customer ID.
      campaign_ids: Optional campaign IDs to filter to.
      date_range: GAQL date range or {start_date, end_date}.
      landing_page_view: LANDING_PAGE or EXPANDED.
      segment_by_device: Whether to include segments.device in the output.
      limit: Requested page size. Inline output is bounded without limiting
          access to the complete result.
      login_customer_id: Optional manager account ID.
      page_token: Token for the next page of results.

  Returns:
      A paginated dict with an exact snapshot export for complete results.
  """
  validate_limit(limit)
  normalized_view = _normalize_choice(
      landing_page_view,
      "landing_page_view",
      set(_LANDING_PAGE_VIEW_FIELDS),
  )
  from_resource, url_field, resource_name_field = _LANDING_PAGE_VIEW_FIELDS[
      normalized_view
  ]
  segment_fields = ["segments.device"] if segment_by_device else []
  where_conditions = [segments_date_condition(date_range)]
  _append_campaign_ad_group_filters(where_conditions, campaign_ids)
  select_fields = [
      "campaign.id",
      "campaign.name",
      resource_name_field,
      url_field,
      *segment_fields,
      *_CORE_PERFORMANCE_METRICS,
  ]
  query = _uncapped_select_query(
      select_fields,
      from_resource,
      where_conditions,
      "metrics.cost_micros DESC",
  )
  result = _page_delivery(
      "landing_page_performance",
      query,
      customer_id,
      limit,
      page_token,
      login_customer_id,
  )
  result.update(
      {
          "date_range": date_range_label(date_range),
          "landing_page_view": normalized_view,
          "segment_by_device": segment_by_device,
      }
  )
  return result


@reporting_tool
def get_ad_inventory(
    customer_id: str,
    campaign_ids: list[str] | str | None = None,
    ad_group_ids: list[str] | str | None = None,
    ad_statuses: list[str] | str | None = None,
    ad_types: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    include_text_assets: bool = True,
    include_metrics: bool = True,
    limit: int = 100,
    login_customer_id: str | None = None,
    page_token: str | None = None,
) -> dict[str, Any]:
  """Returns ad creative inventory with optional recent performance.

  Args:
      customer_id: Google Ads customer ID.
      campaign_ids: Optional campaign IDs to filter to.
      ad_group_ids: Optional ad group IDs to filter to.
      ad_statuses: Optional ad_group_ad statuses such as ENABLED or PAUSED.
      ad_types: Optional ad types such as RESPONSIVE_SEARCH_AD.
      date_range: GAQL date range or {start_date, end_date} for metrics.
      include_text_assets: Whether to include RSA/ETA text fields.
      include_metrics: Whether to include recent performance metrics.
      limit: Requested page size. Inline output is bounded without limiting
          access to the complete result.
      login_customer_id: Optional manager account ID.
      page_token: Token for the next page of results.

  Returns:
      A paginated dict with an exact snapshot export for complete results.
  """
  validate_limit(limit)
  date_condition = segments_date_condition(date_range)
  normalized_date_range = date_range_label(date_range)
  where_conditions = []
  if include_metrics:
    where_conditions.append(date_condition)
  _append_campaign_ad_group_filters(
      where_conditions,
      campaign_ids,
      ad_group_ids,
  )
  ad_statuses = normalize_list_arg(ad_statuses, "ad_statuses")
  if ad_statuses:
    where_conditions.append(
        f"ad_group_ad.status IN ({quote_enum_values(ad_statuses)})"
    )
  ad_types = normalize_list_arg(ad_types, "ad_types")
  if ad_types:
    where_conditions.append(
        f"ad_group_ad.ad.type IN ({quote_enum_values(ad_types)})"
    )

  select_fields = [
      "campaign.id",
      "campaign.name",
      "ad_group.id",
      "ad_group.name",
      "ad_group_ad.resource_name",
      "ad_group_ad.ad.id",
      "ad_group_ad.ad.name",
      "ad_group_ad.ad.type",
      "ad_group_ad.status",
      "ad_group_ad.primary_status",
      "ad_group_ad.ad_strength",
      "ad_group_ad.policy_summary.approval_status",
      "ad_group_ad.ad.final_urls",
  ]
  if include_text_assets:
    select_fields.extend(_AD_INVENTORY_TEXT_FIELDS)
  if include_metrics:
    select_fields.extend(_CORE_PERFORMANCE_METRICS)

  order_by = (
      "metrics.cost_micros DESC"
      if include_metrics
      else "campaign.id ASC, ad_group.id ASC, ad_group_ad.ad.id ASC"
  )
  query = _uncapped_select_query(
      select_fields,
      "ad_group_ad",
      where_conditions,
      order_by,
  )
  result = _page_delivery(
      "ad_inventory",
      query,
      customer_id,
      limit,
      page_token,
      login_customer_id,
  )
  result.update(
      {
          "date_range": normalized_date_range,
          "include_text_assets": include_text_assets,
          "include_metrics": include_metrics,
      }
  )
  return result


@reporting_tool
def list_video_enhancements(
    customer_id: str,
    sources: list[str] | str | None = None,
    campaign_ids: list[str] | str | None = None,
    ad_group_ids: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    limit: int = 100,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists Video Enhancement rows with performance metrics.

  Args:
      customer_id: Google Ads customer ID.
      sources: Optional source filters. Accepted values are ADVERTISER,
          ENHANCED_BY_GOOGLE_ADS, UNKNOWN, and UNSPECIFIED.
      campaign_ids: Optional campaign IDs to filter to.
      ad_group_ids: Optional ad group IDs to filter to.
      date_range: GAQL date range such as LAST_30_DAYS. Videos without
          activity in this range are left out.
      limit: Maximum number of rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.

  Returns:
      A dict containing Video Enhancement rows and pagination metadata.
  """
  validate_limit(limit)

  normalized_sources = None
  if sources:
    normalized_sources = _normalize_choices(
        sources,
        "sources",
        {
            "ADVERTISER",
            "ENHANCED_BY_GOOGLE_ADS",
            "UNKNOWN",
            "UNSPECIFIED",
        },
    )

  where_conditions = [segments_date_condition(date_range)]
  if normalized_sources:
    where_conditions.append(
        "video_enhancement.source IN "
        f"({quote_enum_values(normalized_sources)})"
    )
  _append_int_list_filter(
      where_conditions,
      "campaign.id",
      campaign_ids,
      "campaign_ids",
  )
  _append_int_list_filter(
      where_conditions,
      "ad_group.id",
      ad_group_ids,
      "ad_group_ids",
  )

  query = f"""
      SELECT
        campaign.id,
        campaign.name,
        campaign.advertising_channel_type,
        ad_group.id,
        ad_group.name,
        video_enhancement.resource_name,
        video_enhancement.title,
        video_enhancement.source,
        video_enhancement.duration_millis,
        metrics.impressions,
        metrics.clicks,
        metrics.video_trueview_views,
        metrics.video_trueview_view_rate,
        metrics.video_watch_time_duration_millis
      FROM video_enhancement
      {build_where_clause(where_conditions)}
      ORDER BY
        metrics.impressions DESC,
        campaign.id ASC,
        ad_group.id ASC,
        video_enhancement.title ASC,
        video_enhancement.source ASC,
        video_enhancement.duration_millis ASC
  """
  page = run_gaql_query_page(
      query=query,
      customer_id=customer_id,
      page_size=limit,
      page_token=page_token,
      login_customer_id=login_customer_id,
  )
  result = build_paginated_list_response(
      "video_enhancements",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )
  if normalized_sources:
    result["sources"] = normalized_sources
  return result


@reporting_tool
def summarize_cart_data_sales(
    customer_id: str,
    group_by: str = "CAMPAIGN",
    campaign_ids: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    top_limit: int = 25,
    login_customer_id: str | None = None,
    page_token: str | None = None,
) -> dict[str, Any]:
  """Summarizes cart-data sales and profit metrics.

  This uses `cart_data_sales_view`, which only returns useful rows when
  conversions with cart data are implemented. Prefer this summary before
  requesting detailed product rows.

  Args:
      customer_id: Google Ads customer ID.
      group_by: CAMPAIGN, ADVERTISED_ITEM, ADVERTISED_BRAND,
          ADVERTISED_CATEGORY, SOLD_ITEM, SOLD_BRAND, or SOLD_CATEGORY.
      campaign_ids: Optional campaign IDs to filter to.
      date_range: GAQL date range such as LAST_30_DAYS.
      top_limit: Requested grouped-row page size. Inline output is bounded
          without limiting access to the complete result.
      login_customer_id: Optional manager account ID.
      page_token: Token for the next grouped-row page.

  Returns:
      A paginated dict containing grouped all-conversion cart profitability.
  """
  validate_limit(top_limit)
  normalized_group_by, group_fields = _cart_group_fields(group_by)
  normalized_campaign_ids = normalize_list_arg(campaign_ids, "campaign_ids")

  where_conditions = [segments_date_condition(date_range)]
  if normalized_campaign_ids:
    campaign_id_values = quote_int_values(
        normalized_campaign_ids,
        "campaign_ids",
    )
    where_conditions.append(f"campaign.id IN ({campaign_id_values})")

  query = f"""
      SELECT
        {", ".join(group_fields + _CART_ALL_METRICS)}
      FROM cart_data_sales_view
      {build_where_clause(where_conditions)}
      ORDER BY metrics.all_gross_profit_micros DESC
  """
  result = _page_delivery(
      "cart_data_sales",
      query,
      customer_id,
      top_limit,
      page_token,
      login_customer_id,
  )
  rows = result["cart_data_sales"]
  context_campaign_ids = (
      normalized_campaign_ids
      if normalized_campaign_ids
      else _campaign_ids_from_rows(rows)
      if normalized_group_by == "CAMPAIGN"
      else []
  )
  result.update(
      {
          "group_by": normalized_group_by,
          "date_range": date_range_label(date_range),
          "top_limit": result["page_size"],
          "requested_top_limit": top_limit,
          "campaign_context": get_campaign_context(
              customer_id,
              context_campaign_ids,
              login_customer_id,
          ),
      }
  )
  return finalize_bounded_response(
      result,
      ("cart_data_sales", "campaign_context"),
  )


@reporting_tool
def compare_biddable_vs_all_cart_value(
    customer_id: str,
    campaign_ids: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    limit: int = 25,
    login_customer_id: str | None = None,
    page_token: str | None = None,
) -> dict[str, Any]:
  """Compares biddable cart metrics with all cart metrics by campaign.

  Args:
      customer_id: Google Ads customer ID.
      campaign_ids: Optional campaign IDs to filter to.
      date_range: GAQL date range such as LAST_30_DAYS.
      limit: Requested campaign-row page size. Inline output is bounded
          without limiting access to the complete result.
      login_customer_id: Optional manager account ID.
      page_token: Token for the next campaign-row page.

  Returns:
      A dict with campaign rows and deltas showing value outside biddable
      conversion metrics.
  """
  validate_limit(limit)

  normalized_date_range = date_range_label(date_range)
  where_conditions = [segments_date_condition(date_range)]
  _append_int_list_filter(
      where_conditions,
      "campaign.id",
      campaign_ids,
      "campaign_ids",
  )

  query = f"""
      SELECT
        campaign.id,
        campaign.name,
        {", ".join(_CART_BIDDABLE_METRICS + _CART_ALL_METRICS)}
      FROM cart_data_sales_view
      {build_where_clause(where_conditions)}
      ORDER BY metrics.all_gross_profit_micros DESC
  """
  page = run_gaql_query_page(
      query=query,
      customer_id=customer_id,
      page_size=limit,
      page_token=page_token,
      login_customer_id=login_customer_id,
  )
  rows = page["rows"]
  comparisons = []
  for row in rows:
    enriched_row = dict(row)
    enriched_row["non_biddable_revenue_micros"] = _numeric_delta(
        row,
        "metrics.all_revenue_micros",
        "metrics.revenue_micros",
    )
    enriched_row["non_biddable_gross_profit_micros"] = _numeric_delta(
        row,
        "metrics.all_gross_profit_micros",
        "metrics.gross_profit_micros",
    )
    enriched_row["non_biddable_units_sold"] = _numeric_delta(
        row,
        "metrics.all_units_sold",
        "metrics.units_sold",
    )
    comparisons.append(enriched_row)

  campaign_context = get_campaign_context(
      customer_id,
      _campaign_ids_from_rows(comparisons),
      login_customer_id,
  )
  campaign_context_rows = [
      {"campaign.id": campaign_id, **context}
      for campaign_id, context in campaign_context.items()
  ]
  shared_preview = bound_inline_sections(
      {
          "cart_value_comparisons": comparisons,
          "campaign_context": campaign_context_rows,
      }
  )
  preview_sections = shared_preview.pop("sections")
  primary_rows_omitted = shared_preview["omitted_counts"][
      "cart_value_comparisons"
  ]
  next_page_token = None if primary_rows_omitted else page["next_page_token"]
  result = build_paginated_list_response(
      "cart_value_comparisons",
      preview_sections["cart_value_comparisons"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=next_page_token,
      snapshot_token=page.get("snapshot_token"),
  )
  result.update(
      {
          "date_range": normalized_date_range,
          "limit": result["page_size"],
          "requested_limit": limit,
          "campaign_context": {
              row["campaign.id"]: {
                  key: value
                  for key, value in row.items()
                  if key != "campaign.id"
              }
              for row in preview_sections["campaign_context"]
          },
          "campaign_context_total_count": len(campaign_context_rows),
          "campaign_context_returned_count": shared_preview["returned_counts"][
              "campaign_context"
          ],
          "campaign_context_preview_truncated": bool(
              shared_preview["omitted_counts"]["campaign_context"]
          ),
          "shared_inline_delivery": shared_preview,
      }
  )
  if primary_rows_omitted:
    result.update(
        {
            "truncated": True,
            "has_more": False,
            "complete_inline": False,
            "pagination_suppressed": True,
            "pagination_suppressed_reason": (
                "Derived fields needed a smaller inline preview than the "
                "source page. Use bulk_export_call for the complete exact "
                "source snapshot, or restart with a smaller limit."
            ),
        }
    )
  return finalize_bounded_response(
      result,
      ("cart_value_comparisons", "campaign_context"),
  )


@reporting_tool
def list_cart_profit_outliers(
    customer_id: str,
    group_by: str = "SOLD_ITEM",
    sort_by: str = "GROSS_PROFIT",
    campaign_ids: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    direction: str = "ASC",
    limit: int = 25,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists highest or lowest cart-data profit outliers.

  Args:
      customer_id: Google Ads customer ID.
      group_by: Cart grouping such as SOLD_ITEM, SOLD_BRAND, or CAMPAIGN.
      sort_by: GROSS_PROFIT, GROSS_PROFIT_MARGIN, REVENUE, UNITS_SOLD, or
          CROSS_SELL_GROSS_PROFIT.
      campaign_ids: Optional campaign IDs to filter to.
      date_range: GAQL date range such as LAST_30_DAYS.
      direction: ASC for worst/lowest or DESC for best/highest.
      limit: Maximum rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.

  Returns:
      A paginated dict containing cart-data profit outlier rows.
  """
  validate_limit(limit)
  normalized_group_by, group_fields = _cart_group_fields(group_by)
  normalized_sort_by = _normalize_choice(
      sort_by,
      "sort_by",
      set(_CART_OUTLIER_SORT_FIELDS),
  )
  normalized_direction = _normalize_choice(
      direction,
      "direction",
      {"ASC", "DESC"},
  )

  where_conditions = [segments_date_condition(date_range)]
  _append_int_list_filter(
      where_conditions,
      "campaign.id",
      campaign_ids,
      "campaign_ids",
  )

  query = f"""
      SELECT
        {", ".join(group_fields + _CART_ALL_METRICS)}
      FROM cart_data_sales_view
      {build_where_clause(where_conditions)}
      ORDER BY {_CART_OUTLIER_SORT_FIELDS[normalized_sort_by]}
        {normalized_direction}
  """
  page = run_gaql_query_page(
      query=query,
      customer_id=customer_id,
      page_size=limit,
      page_token=page_token,
      login_customer_id=login_customer_id,
  )
  result = build_paginated_list_response(
      "cart_profit_outliers",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )
  result["group_by"] = normalized_group_by
  result["sort_by"] = normalized_sort_by
  result["direction"] = normalized_direction
  return result


@reporting_tool
def list_shopping_attribution_breakdown(
    customer_id: str,
    campaign_ids: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    limit: int = 100,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists Shopping performance by conversion attribution event type.

  Args:
      customer_id: Google Ads customer ID.
      campaign_ids: Optional campaign IDs to filter to.
      date_range: GAQL date range such as LAST_30_DAYS.
      limit: Maximum rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.

  Returns:
      A paginated dict containing Shopping attribution breakdown rows.
  """
  validate_limit(limit)

  where_conditions = [segments_date_condition(date_range)]
  _append_int_list_filter(
      where_conditions,
      "campaign.id",
      campaign_ids,
      "campaign_ids",
  )

  query = f"""
      SELECT
        campaign.id,
        campaign.name,
        segments.conversion_attribution_event_type,
        segments.product_item_id,
        segments.product_title,
        segments.product_brand,
        metrics.conversions,
        metrics.conversions_value,
        metrics.all_conversions,
        metrics.all_conversions_value,
        metrics.revenue_micros,
        metrics.all_revenue_micros,
        metrics.gross_profit_micros,
        metrics.all_gross_profit_micros,
        metrics.units_sold,
        metrics.all_units_sold
      FROM shopping_performance_view
      {build_where_clause(where_conditions)}
      ORDER BY metrics.all_conversions_value DESC
  """
  page = run_gaql_query_page(
      query=query,
      customer_id=customer_id,
      page_size=limit,
      page_token=page_token,
      login_customer_id=login_customer_id,
  )
  return build_paginated_list_response(
      "shopping_attribution_breakdown",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )


@reporting_tool
def list_campaign_view_through_optimization(
    customer_id: str,
    campaign_ids: list[str] | str | None = None,
    advertising_channel_types: list[str] | str | None = None,
    limit: int = 100,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists campaign view-through conversion optimization settings.

  Args:
      customer_id: Google Ads customer ID.
      campaign_ids: Optional campaign IDs to filter to.
      advertising_channel_types: Optional channel filters such as DEMAND_GEN
          or MULTI_CHANNEL.
      limit: Maximum rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.

  Returns:
      A paginated dict containing view-through optimization settings.
  """
  validate_limit(limit)

  where_conditions = []
  _append_int_list_filter(
      where_conditions,
      "campaign.id",
      campaign_ids,
      "campaign_ids",
  )
  advertising_channel_types = _normalize_enum_filters(
      advertising_channel_types,
      "advertising_channel_types",
  )
  if advertising_channel_types:
    where_conditions.append(
        "campaign.advertising_channel_type IN "
        f"({quote_enum_values(advertising_channel_types)})"
    )

  query = f"""
      SELECT
        campaign.id,
        campaign.name,
        campaign.status,
        campaign.advertising_channel_type,
        campaign.view_through_conversion_optimization_enabled
      FROM campaign
      {build_where_clause(where_conditions)}
      ORDER BY campaign.id ASC
  """
  page = run_gaql_query_page(
      query=query,
      customer_id=customer_id,
      page_size=limit,
      page_token=page_token,
      login_customer_id=login_customer_id,
  )
  return build_paginated_list_response(
      "campaign_view_through_optimization",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )


@reporting_tool
def list_video_audibility_performance(
    customer_id: str,
    campaign_ids: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    limit: int = 100,
    page_token: str | None = None,
    login_customer_id: str | None = None,
    segment_by: str | None = None,
) -> dict[str, Any]:
  """Lists video audibility, watch time, and Shorts social interactions.

  Args:
      customer_id: Google Ads customer ID.
      campaign_ids: Optional campaign IDs to filter to.
      date_range: GAQL date range such as LAST_30_DAYS.
      limit: Maximum rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.
      segment_by: Optional AD_FORMAT or AD_SUB_FORMAT. AD_SUB_FORMAT also
          selects the mandatory AD_FORMAT parent. Social metrics are not
          selectable with AD_SUB_FORMAT and are listed in omitted_metrics.

  Returns:
      A paginated dict containing video audibility rows.
  """
  validate_limit(limit)
  customer_id = _report_customer_id(customer_id)
  segment_fields = []
  if segment_by is not None:
    segment_by = _normalize_choice(
        segment_by, "segment_by", {"AD_FORMAT", "AD_SUB_FORMAT"}
    )
    segment_fields.append("segments.ad_format_type")
    if segment_by == "AD_SUB_FORMAT":
      segment_fields.append("segments.ad_sub_format_type")
  social_metrics = (
      [] if segment_by == "AD_SUB_FORMAT" else _VIDEO_SOCIAL_METRICS
  )

  where_conditions = [segments_date_condition(date_range)]
  _append_int_list_filter(
      where_conditions,
      "campaign.id",
      campaign_ids,
      "campaign_ids",
  )

  select_fields = [
      "campaign.id",
      "campaign.name",
      "campaign.status",
      "campaign.advertising_channel_type",
      *segment_fields,
      "metrics.impressions",
      "metrics.video_trueview_views",
      "metrics.video_trueview_view_rate",
      "metrics.video_watch_time_duration_millis",
      "metrics.average_video_watch_time_duration_millis",
      "metrics.active_view_audibility_measurable_impressions",
      "metrics.active_view_audibility_measurable_impressions_rate",
      "metrics.active_view_audible_impressions",
      "metrics.active_view_audible_impressions_rate",
      "metrics.active_view_audible_two_seconds_impressions",
      "metrics.active_view_audible_two_seconds_impressions_rate",
      "metrics.active_view_audible_thirty_seconds_impressions",
      "metrics.active_view_audible_thirty_seconds_impressions_rate",
      *social_metrics,
  ]
  query = f"""
      SELECT {", ".join(select_fields)}
      FROM campaign
      {build_where_clause(where_conditions)}
      ORDER BY metrics.impressions DESC
  """
  with handle_google_ads_errors():
    page = run_gaql_query_page(
        query=query,
        customer_id=customer_id,
        page_size=limit,
        page_token=page_token,
        login_customer_id=login_customer_id,
    )
  result = build_paginated_list_response(
      "video_audibility_performance",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )
  result["segment_by"] = segment_by
  result["omitted_metrics"] = (
      [] if social_metrics else list(_VIDEO_SOCIAL_METRICS)
  )
  return result


@reporting_tool
def list_lift_measurements(
    customer_id: str,
    dimension: str = "CONFIG",
    measurement_type: str = "CONFIGURATION",
    lift_measurement_config_ids: list[str] | str | None = None,
    date_range: str | dict[str, str] | None = None,
    limit: int = 100,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists lift studies, flights, and measured brand or conversion lift.

  CONFIGURATION returns current resource attributes. BRAND returns available
  brand-lift metrics and statistical bounds by measurement type. CONVERSION
  returns study-level conversion-lift metrics, bounds, and winner scores by
  measurement window and conversion category. Winner scores cannot be combined
  with conversion-action segmentation. These API observations do not
  establish that a study or a statistically significant result is available.

  Args:
      customer_id: Google Ads customer ID.
      dimension: CONFIG, FLIGHT, CAMPAIGN, AGE_RANGE, DEVICE, GENDER, or VIDEO.
      measurement_type: CONFIGURATION, BRAND, or CONVERSION. FLIGHT supports
          CONFIGURATION only; CONVERSION supports CONFIG only.
      lift_measurement_config_ids: Optional positive numeric study IDs;
          accepts an array or JSON array string.
      date_range: Optional GAQL date range or {start_date, end_date} for BRAND
          metrics only. Omit for all available results. Conversion lift uses
          measured study windows, which are returned as start/end segments.
      limit: Maximum rows to return on this presentation page.
      page_token: Token for the next page of the same immutable result.
      login_customer_id: Optional manager account ID.

  Returns:
      A bounded paginated dict of raw lift observations with dimension and
      measurement type, total count, and exact retained CSV export access.
      CONFIG identifies its omitted campaign-associations field and directs
      callers to CAMPAIGN for those associations.
  """
  validate_limit(limit)
  customer_id = _report_customer_id(customer_id)
  dimension = _normalize_choice(
      dimension, "dimension", set(_LIFT_MEASUREMENT_FIELDS)
  )
  measurement_type = _normalize_choice(
      measurement_type,
      "measurement_type",
      {"CONFIGURATION", "BRAND", "CONVERSION"},
  )
  if dimension == "FLIGHT" and measurement_type != "CONFIGURATION":
    raise ToolError("FLIGHT supports CONFIGURATION only.")
  if measurement_type == "CONVERSION" and dimension != "CONFIG":
    raise ToolError("CONVERSION lift supports the CONFIG dimension only.")
  if date_range is not None and measurement_type != "BRAND":
    raise ToolError(
        "date_range filters BRAND metrics only. Conversion lift returns "
        "its measured start/end windows; configuration reads have no "
        "reporting date filter."
    )
  resource, fields = _LIFT_MEASUREMENT_FIELDS[dimension]
  select_fields = [f"{resource}.{field}" for field in fields]
  where_conditions = []
  if lift_measurement_config_ids is not None:
    ids = list(
        dict.fromkeys(
            _positive_report_id(value, "lift_measurement_config_ids")
            for value in normalize_list_arg(
                lift_measurement_config_ids, "lift_measurement_config_ids"
            )
        )
    )
    if not ids:
      raise ToolError("lift_measurement_config_ids must not be empty.")
    ids_csv = ", ".join(ids)
    where_conditions.append(
        f"{resource}.lift_measurement_config_id IN ({ids_csv})"
    )
  order_fields = [f"{resource}.lift_measurement_config_id"]
  if measurement_type == "BRAND":
    select_fields.extend(
        ["segments.brand_lift_measurement_type", *_BRAND_LIFT_METRICS]
    )
    order_fields.append("segments.brand_lift_measurement_type")
    if date_range is not None:
      where_conditions.append(segments_date_condition(date_range))
  elif measurement_type == "CONVERSION":
    select_fields.extend(
        [
            "segments.conversion_lift_start_date",
            "segments.conversion_lift_end_date",
            "segments.conversion_lift_conversion_category",
            "segments.conversion_lift_included_conversion_action_types",
            *_CONVERSION_LIFT_METRICS,
        ]
    )
    order_fields.extend(
        [
            "segments.conversion_lift_start_date",
            "segments.conversion_lift_end_date",
        ]
    )
  fields_csv = ", ".join(select_fields)
  order_csv = ", ".join(order_fields)
  query = (
      f"SELECT {fields_csv} FROM {resource}"
      + build_where_clause(where_conditions)
      + f" ORDER BY {order_csv}"
  )
  with handle_google_ads_errors():
    page = run_gaql_query_page(
        query=query,
        customer_id=customer_id,
        page_size=limit,
        page_token=page_token,
        login_customer_id=login_customer_id,
    )
  result = build_paginated_list_response(
      "lift_measurements",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )
  result["dimension"] = dimension
  result["measurement_type"] = measurement_type
  result["omitted_fields"] = (
      ["lift_measurement_config.campaigns"] if dimension == "CONFIG" else []
  )
  if dimension == "CONFIG":
    result["configuration_note"] = (
        "Campaign associations are omitted after a Google Ads API internal "
        "error observed on 2026-10-02. Use dimension='CAMPAIGN' to read "
        "campaign associations."
    )
  if date_range is not None:
    result["date_range"] = date_range_label(date_range)
  return result


@reporting_tool
def list_vertical_ads_performance(
    customer_id: str,
    segment_by: str = "VERTICAL",
    campaign_ids: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    limit: int = 100,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists vertical-ads performance, booking value, and price competitiveness.

  Args:
      customer_id: Google Ads customer ID.
      segment_by: VERTICAL, LISTING, BRAND, CITY, COUNTRY, REGION, or
          PARTNER_ACCOUNT; hotel/travel selectors ADVANCE_BOOKING_WINDOW,
          LENGTH_OF_BOOKING, START_DATE, START_DAY_OF_WEEK, USER_SET_DATES,
          PRICE_TIER, RATE_RULE_ID, or RATE_TYPE.
      campaign_ids: Optional campaign IDs to filter to.
      date_range: GAQL date range such as LAST_30_DAYS.
      limit: Maximum rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.

  Returns:
      A paginated dict containing vertical-ads performance rows.
      Average booking value is the click-weighted average daily rate in micros
      including taxes/fees, over the total stay, rather than conversion revenue.
      Itinerary selectors cannot include booking/price metrics; omitted_metrics
      explicitly identifies those unavailable combinations.
  """
  validate_limit(limit)
  customer_id = _report_customer_id(customer_id)
  normalized_segment_by = _normalize_choice(
      segment_by,
      "segment_by",
      set(_VERTICAL_ADS_FIELDS),
  )

  where_conditions = [segments_date_condition(date_range)]
  _append_int_list_filter(
      where_conditions,
      "campaign.id",
      campaign_ids,
      "campaign_ids",
  )
  booking_metrics = (
      []
      if normalized_segment_by in _VERTICAL_ADS_ITINERARY_SEGMENTS
      else _VERTICAL_ADS_BOOKING_METRICS
  )
  select_fields = [
      "campaign.id",
      "campaign.name",
      _VERTICAL_ADS_FIELDS[normalized_segment_by],
      "metrics.impressions",
      "metrics.clicks",
      "metrics.ctr",
      "metrics.cost_micros",
      "metrics.conversions",
      "metrics.conversions_value",
      *booking_metrics,
  ]

  query = f"""
      SELECT
        {", ".join(select_fields)}
      FROM campaign
      {build_where_clause(where_conditions)}
      ORDER BY metrics.conversions_value DESC
  """
  with handle_google_ads_errors():
    page = run_gaql_query_page(
        query=query,
        customer_id=customer_id,
        page_size=limit,
        page_token=page_token,
        login_customer_id=login_customer_id,
    )
  result = build_paginated_list_response(
      "vertical_ads_performance",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )
  result["segment_by"] = normalized_segment_by
  result["omitted_metrics"] = (
      [] if booking_metrics else list(_VERTICAL_ADS_BOOKING_METRICS)
  )
  return result


@reporting_tool
def list_campaign_search_terms(
    customer_id: str,
    campaign_ids: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    min_clicks: int = 0,
    min_cost_micros: int = 0,
    limit: int = 100,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists campaign-level search terms with compact cost metrics.

  Args:
      customer_id: Google Ads customer ID.
      campaign_ids: Optional campaign IDs to filter to.
      date_range: GAQL date range such as LAST_30_DAYS.
      min_clicks: Optional minimum clicks filter.
      min_cost_micros: Optional minimum cost filter.
      limit: Maximum rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.

  Returns:
      A paginated dict containing campaign search term rows.
  """
  validate_limit(limit)
  _validate_non_negative(min_clicks, "min_clicks")
  _validate_non_negative(min_cost_micros, "min_cost_micros")

  where_conditions = [segments_date_condition(date_range)]
  _append_int_list_filter(
      where_conditions,
      "campaign.id",
      campaign_ids,
      "campaign_ids",
  )
  if min_clicks:
    where_conditions.append(f"metrics.clicks >= {min_clicks}")
  if min_cost_micros:
    where_conditions.append(f"metrics.cost_micros >= {min_cost_micros}")

  query = f"""
      SELECT
        campaign.id,
        campaign.name,
        campaign_search_term_view.search_term,
        segments.search_term_match_source,
        segments.search_term_match_type,
        segments.search_term_targeting_status,
        metrics.impressions,
        metrics.clicks,
        metrics.ctr,
        metrics.cost_micros,
        metrics.conversions,
        metrics.cost_per_conversion,
        metrics.conversions_value
      FROM campaign_search_term_view
      {build_where_clause(where_conditions)}
      ORDER BY metrics.cost_micros DESC
  """
  page = run_gaql_query_page(
      query=query,
      customer_id=customer_id,
      page_size=limit,
      page_token=page_token,
      login_customer_id=login_customer_id,
  )
  return build_paginated_list_response(
      "campaign_search_terms",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )


@reporting_tool
def list_ai_max_search_term_ad_combinations(
    customer_id: str,
    campaign_ids: list[str] | str | None = None,
    ad_group_ids: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    min_impressions: int = 0,
    limit: int = 100,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists AI Max search term, headline, and landing-page combinations.

  Args:
      customer_id: Google Ads customer ID.
      campaign_ids: Optional campaign IDs to filter to.
      ad_group_ids: Optional ad group IDs to filter to.
      date_range: GAQL date range such as LAST_30_DAYS.
      min_impressions: Optional minimum impressions filter.
      limit: Maximum rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.

  Returns:
      A paginated dict containing AI Max combination rows.
  """
  validate_limit(limit)
  _validate_non_negative(min_impressions, "min_impressions")

  where_conditions = [segments_date_condition(date_range)]
  _append_int_list_filter(
      where_conditions,
      "campaign.id",
      campaign_ids,
      "campaign_ids",
  )
  _append_int_list_filter(
      where_conditions,
      "ad_group.id",
      ad_group_ids,
      "ad_group_ids",
  )
  if min_impressions:
    where_conditions.append(f"metrics.impressions >= {min_impressions}")

  query = f"""
      SELECT
        campaign.id,
        campaign.name,
        ad_group.id,
        ad_group.name,
        ai_max_search_term_ad_combination_view.search_term,
        ai_max_search_term_ad_combination_view.headline,
        ai_max_search_term_ad_combination_view.landing_page,
        metrics.impressions,
        metrics.clicks,
        metrics.cost_micros,
        metrics.conversions,
        metrics.conversions_value
      FROM ai_max_search_term_ad_combination_view
      {build_where_clause(where_conditions)}
      ORDER BY metrics.conversions_value DESC
  """
  page = run_gaql_query_page(
      query=query,
      customer_id=customer_id,
      page_size=limit,
      page_token=page_token,
      login_customer_id=login_customer_id,
  )
  return build_paginated_list_response(
      "ai_max_search_term_ad_combinations",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )


@reporting_tool
def list_final_url_expansion_assets(
    customer_id: str,
    campaign_ids: list[str] | str | None = None,
    asset_group_ids: list[str] | str | None = None,
    statuses: list[str] | str | None = None,
    field_types: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    limit: int = 100,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists final URL expansion assets with recent performance.

  Args:
      customer_id: Google Ads customer ID.
      campaign_ids: Optional campaign IDs to filter to.
      asset_group_ids: Optional asset group IDs to filter to.
      statuses: Optional final URL expansion asset statuses.
      field_types: Optional final URL expansion field types.
      date_range: GAQL date range such as LAST_30_DAYS. Assets without
          activity in this range are left out.
      limit: Maximum rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.

  Returns:
      A paginated dict containing final URL expansion asset rows.
  """
  validate_limit(limit)
  try:
    _, campaign_filter = _single_campaign_id_filter(
        campaign_ids,
        "list_final_url_expansion_assets",
    )
  except ToolError as exc:
    raise ToolError(
        "list_final_url_expansion_assets requires exactly one campaign_id "
        "in campaign_ids because Google Ads requires "
        "final_url_expansion_asset_view to be filtered by a single campaign."
    ) from exc

  where_conditions = [segments_date_condition(date_range)]
  where_conditions.append(campaign_filter)
  where_conditions.append(
      "campaign.advertising_channel_type = PERFORMANCE_MAX"
  )
  _append_int_list_filter(
      where_conditions,
      "asset_group.id",
      asset_group_ids,
      "asset_group_ids",
  )
  statuses = _normalize_enum_filters(statuses, "statuses")
  if statuses:
    where_conditions.append(
        "final_url_expansion_asset_view.status IN "
        f"({quote_enum_values(statuses)})"
    )
  field_types = _normalize_enum_filters(field_types, "field_types")
  if field_types:
    where_conditions.append(
        "final_url_expansion_asset_view.field_type IN "
        f"({quote_enum_values(field_types)})"
    )

  query = f"""
      SELECT
        campaign.id,
        campaign.name,
        asset_group.id,
        asset_group.name,
        final_url_expansion_asset_view.final_url,
        final_url_expansion_asset_view.field_type,
        final_url_expansion_asset_view.status,
        metrics.impressions,
        metrics.conversions,
        metrics.conversions_value
      FROM final_url_expansion_asset_view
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
      "final_url_expansion_assets",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )


@reporting_tool
def list_targeting_expansion_performance(
    customer_id: str,
    campaign_ids: list[str] | str | None = None,
    ad_group_ids: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    limit: int = 100,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists automated targeting expansion performance.

  Args:
      customer_id: Google Ads customer ID.
      campaign_ids: Optional campaign IDs to filter to.
      ad_group_ids: Optional ad group IDs to filter to.
      date_range: GAQL date range such as LAST_30_DAYS.
      limit: Maximum rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.

  Returns:
      A paginated dict containing targeting expansion performance rows.
  """
  validate_limit(limit)

  where_conditions = [segments_date_condition(date_range)]
  _append_int_list_filter(
      where_conditions,
      "campaign.id",
      campaign_ids,
      "campaign_ids",
  )
  _append_int_list_filter(
      where_conditions,
      "ad_group.id",
      ad_group_ids,
      "ad_group_ids",
  )

  query = f"""
      SELECT
        campaign.id,
        campaign.name,
        ad_group.id,
        ad_group.name,
        targeting_expansion_view.resource_name,
        metrics.impressions,
        metrics.clicks,
        metrics.ctr,
        metrics.cost_micros,
        metrics.conversions,
        metrics.conversions_value,
        metrics.value_per_conversion
      FROM targeting_expansion_view
      {build_where_clause(where_conditions)}
      ORDER BY metrics.conversions_value DESC
  """
  page = run_gaql_query_page(
      query=query,
      customer_id=customer_id,
      page_size=limit,
      page_token=page_token,
      login_customer_id=login_customer_id,
  )
  return build_paginated_list_response(
      "targeting_expansion_performance",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )


@reporting_tool
def list_content_suitability_placements(
    customer_id: str,
    placement_view: str = "GROUP",
    campaign_ids: list[str] | str | None = None,
    ad_group_ids: list[str] | str | None = None,
    placement_types: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    limit: int = 100,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists content-suitability placements by grouped or detailed view.

  Args:
      customer_id: Google Ads customer ID.
      placement_view: GROUP or DETAIL.
      campaign_ids: Optional campaign IDs to filter to.
      ad_group_ids: Optional ad group IDs to filter to.
      placement_types: Optional placement type filters.
      date_range: GAQL date range such as LAST_30_DAYS.
      limit: Maximum rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.

  Returns:
      A paginated dict containing content-suitability placement rows.
  """
  validate_limit(limit)
  normalized_view = _normalize_choice(
      placement_view,
      "placement_view",
      set(_CONTENT_SUITABILITY_VIEW_FIELDS),
  )
  from_resource, placement_fields = _CONTENT_SUITABILITY_VIEW_FIELDS[
      normalized_view
  ]

  where_conditions = [segments_date_condition(date_range)]
  _append_int_list_filter(
      where_conditions,
      "campaign.id",
      campaign_ids,
      "campaign_ids",
  )
  _append_int_list_filter(
      where_conditions,
      "ad_group.id",
      ad_group_ids,
      "ad_group_ids",
  )
  placement_types = _normalize_enum_filters(
      placement_types,
      "placement_types",
  )
  if placement_types:
    where_conditions.append(
        f"{from_resource}.placement_type IN "
        f"({quote_enum_values(placement_types)})"
    )

  query = f"""
      SELECT
        campaign.id,
        campaign.name,
        ad_group.id,
        ad_group.name,
        {", ".join(placement_fields)},
        metrics.impressions
      FROM {from_resource}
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
  result = build_paginated_list_response(
      "content_suitability_placements",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )
  result["placement_view"] = normalized_view
  return result


@reporting_tool
def list_location_interest_performance(
    customer_id: str,
    interest_view: str = "LOCATION_INTEREST",
    campaign_ids: list[str] | str | None = None,
    ad_group_ids: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    limit: int = 100,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists location-interest performance for geo optimization.

  Args:
      customer_id: Google Ads customer ID.
      interest_view: LOCATION_INTEREST or MATCHED_LOCATION_INTEREST.
      campaign_ids: Optional campaign IDs to filter to.
      ad_group_ids: Optional ad group IDs to filter to.
      date_range: GAQL date range such as LAST_30_DAYS.
      limit: Maximum rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.

  Returns:
      A paginated dict containing location-interest performance rows.
  """
  validate_limit(limit)
  normalized_view = _normalize_choice(
      interest_view,
      "interest_view",
      set(_LOCATION_INTEREST_VIEW_FIELDS),
  )
  from_resource, location_fields = _LOCATION_INTEREST_VIEW_FIELDS[
      normalized_view
  ]

  where_conditions = [segments_date_condition(date_range)]
  _append_int_list_filter(
      where_conditions,
      "campaign.id",
      campaign_ids,
      "campaign_ids",
  )
  _append_int_list_filter(
      where_conditions,
      "ad_group.id",
      ad_group_ids,
      "ad_group_ids",
  )

  query = f"""
      SELECT
        campaign.id,
        campaign.name,
        ad_group.id,
        ad_group.name,
        {", ".join(location_fields)},
        metrics.impressions,
        metrics.clicks,
        metrics.cost_micros,
        metrics.conversions,
        metrics.conversions_value
      FROM {from_resource}
      {build_where_clause(where_conditions)}
      ORDER BY metrics.conversions_value DESC
  """
  page = run_gaql_query_page(
      query=query,
      customer_id=customer_id,
      page_size=limit,
      page_token=page_token,
      login_customer_id=login_customer_id,
  )
  result = build_paginated_list_response(
      "location_interest_performance",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )
  result["interest_view"] = normalized_view
  return result


@reporting_tool
def summarize_shopping_product_status(
    customer_id: str,
    campaign_ids: list[str] | str | None = None,
    ad_group_ids: list[str] | str | None = None,
    statuses: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    row_limit: int = 5000,
    top_issue_products_limit: int = 25,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Summarizes Shopping product status and issues compactly.

  Args:
      customer_id: Google Ads customer ID.
      campaign_ids: Optional campaign IDs to filter to.
      ad_group_ids: Optional ad group IDs to filter to.
      statuses: Optional Shopping product statuses such as ELIGIBLE,
          LIMITED, NOT_ELIGIBLE, or PENDING.
      date_range: GAQL date range used for product performance context.
      row_limit: Deprecated compatibility input. The analysis always covers
          the complete matching source; use top_issue_products_limit to
          control the inline preview.
      top_issue_products_limit: Requested issue-product preview size. Inline
          output is bounded without limiting complete-result access.
      login_customer_id: Optional manager account ID.

  Returns:
      A compact dict with status and issue distributions plus top products
      with issues ordered by recent cost.
  """
  validate_limit(row_limit)
  validate_limit(top_issue_products_limit)
  normalized_campaign_ids, campaign_filter = (
      _single_shopping_product_campaign_filter(
          customer_id,
          campaign_ids,
          "summarize_shopping_product_status",
      )
  )
  _, ad_group_filter = _shopping_product_ad_group_filter(
      customer_id,
      ad_group_ids,
      "summarize_shopping_product_status",
  )

  normalized_date_range = date_range_label(date_range)
  where_conditions = [segments_date_condition(date_range), campaign_filter]
  if ad_group_filter:
    where_conditions.append(ad_group_filter)
  statuses = _normalize_enum_filters(statuses, "statuses")
  if statuses:
    where_conditions.append(
        f"shopping_product.status IN ({quote_enum_values(statuses)})"
    )

  ad_group_select = (
      "ad_group.id,\n        ad_group.name," if ad_group_filter else ""
  )
  query = f"""
      SELECT
        campaign.id,
        campaign.name,
        {ad_group_select}
        shopping_product.item_id,
        shopping_product.title,
        shopping_product.brand,
        shopping_product.merchant_center_id,
        shopping_product.status,
        shopping_product.issues,
        metrics.impressions,
        metrics.clicks,
        metrics.cost_micros,
        metrics.conversions,
        metrics.conversions_value
      FROM shopping_product
      {build_where_clause(where_conditions)}
      ORDER BY metrics.cost_micros DESC
  """
  source_snapshot = run_gaql_query_snapshot(
      query,
      customer_id,
      login_customer_id,
  )
  rows = source_snapshot["rows"]
  status_counts: Counter[Any] = Counter()
  issue_type_counts: Counter[Any] = Counter()
  issue_severity_counts: Counter[Any] = Counter()
  issue_products = []

  for row in rows:
    status_counts[row.get("shopping_product.status")] += 1
    issues = row.get("shopping_product.issues") or []
    if not issues:
      continue
    for issue in issues:
      issue_type_counts[_issue_label(issue, "type")] += 1
      issue_severity_counts[_issue_label(issue, "severity")] += 1
    issue_products.append(row)

  applied_issue_limit = applied_inline_page_size(top_issue_products_limit)
  shared_preview = bound_inline_sections(
      {"top_issue_products": issue_products[:applied_issue_limit]}
  )
  top_issue_products = shared_preview.pop("sections")["top_issue_products"]
  issue_products_truncated = len(issue_products) > len(top_issue_products)
  result = {
      "date_range": normalized_date_range,
      "analyzed_row_count": len(rows),
      "analysis_complete": True,
      "row_limit": row_limit,
      "row_limit_applied": False,
      "truncated": issue_products_truncated,
      "truncated_scope": (
          "top_issue_products" if issue_products_truncated else None
      ),
      "status_distribution": _distribution(
          status_counts,
          "status",
          "product_count",
      ),
      "issue_type_distribution": _distribution(
          issue_type_counts,
          "issue_type",
          "issue_count",
      ),
      "issue_severity_distribution": _distribution(
          issue_severity_counts,
          "issue_severity",
          "issue_count",
      ),
      "top_issue_products": top_issue_products,
      "issue_product_count": len(issue_products),
      "shared_inline_delivery": shared_preview,
      "top_issue_products_limit": applied_issue_limit,
      "requested_top_issue_products_limit": top_issue_products_limit,
      "top_issue_products_limit_clamped": (
          top_issue_products_limit != applied_issue_limit
      ),
      "bulk_export_call": _snapshot_export_call(
          source_snapshot["snapshot_token"],
      ),
      "bulk_export_scope": "complete_source_rows",
      "campaign_ids": normalized_campaign_ids,
      "campaign_context": get_campaign_context(
          customer_id,
          (
              normalized_campaign_ids
              if normalized_campaign_ids
              else _campaign_ids_from_rows(top_issue_products)
          ),
          login_customer_id,
      ),
  }
  return finalize_bounded_response(
      result,
      (
          "status_distribution",
          "issue_type_distribution",
          "issue_severity_distribution",
          "top_issue_products",
          "campaign_ids",
          "campaign_context",
      ),
  )


@reporting_tool
def list_shopping_product_status(
    customer_id: str,
    campaign_ids: list[str] | str | None = None,
    ad_group_ids: list[str] | str | None = None,
    statuses: list[str] | str | None = None,
    date_range: str | dict[str, str] = "LAST_30_DAYS",
    limit: int = 100,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists Shopping products with status, issues, and performance context.

  Args:
      customer_id: Google Ads customer ID.
      campaign_ids: Optional campaign IDs to filter to.
      ad_group_ids: Optional ad group IDs to filter to.
      statuses: Optional Shopping product statuses such as ELIGIBLE,
          LIMITED, NOT_ELIGIBLE, or PENDING.
      date_range: GAQL date range used for product performance context.
      limit: Maximum rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.

  Returns:
      A paginated dict containing Shopping product health rows.
  """
  validate_limit(limit)
  _, campaign_filter = _single_shopping_product_campaign_filter(
      customer_id,
      campaign_ids,
      "list_shopping_product_status",
  )
  _, ad_group_filter = _shopping_product_ad_group_filter(
      customer_id,
      ad_group_ids,
      "list_shopping_product_status",
  )

  where_conditions = [segments_date_condition(date_range), campaign_filter]
  if ad_group_filter:
    where_conditions.append(ad_group_filter)
  statuses = _normalize_enum_filters(statuses, "statuses")
  if statuses:
    where_conditions.append(
        f"shopping_product.status IN ({quote_enum_values(statuses)})"
    )

  ad_group_select = (
      "ad_group.id,\n        ad_group.name," if ad_group_filter else ""
  )
  query = f"""
      SELECT
        campaign.id,
        campaign.name,
        {ad_group_select}
        shopping_product.item_id,
        shopping_product.title,
        shopping_product.brand,
        shopping_product.merchant_center_id,
        shopping_product.status,
        shopping_product.issues,
        metrics.impressions,
        metrics.clicks,
        metrics.cost_micros,
        metrics.conversions,
        metrics.conversions_value
      FROM shopping_product
      {build_where_clause(where_conditions)}
      ORDER BY metrics.cost_micros DESC
  """
  page = run_gaql_query_page(
      query=query,
      customer_id=customer_id,
      page_size=limit,
      page_token=page_token,
      login_customer_id=login_customer_id,
  )
  return build_paginated_list_response(
      "shopping_product_status",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )


@reporting_tool
def list_travel_feed_asset_sets(
    customer_id: str,
    statuses: list[str] | str | None = None,
    limit: int = 100,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists travel feed asset sets and their linked feed IDs.

  Args:
      customer_id: Google Ads customer ID.
      statuses: Optional asset set statuses to filter to.
      limit: Maximum rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.

  Returns:
      A paginated dict containing travel feed asset set configuration rows.
  """
  validate_limit(limit)

  where_conditions = ["asset_set.type = TRAVEL_FEED"]
  statuses = _normalize_enum_filters(statuses, "statuses")
  if statuses:
    where_conditions.append(
        f"asset_set.status IN ({quote_enum_values(statuses)})"
    )

  query = f"""
      SELECT
        asset_set.resource_name,
        asset_set.id,
        asset_set.name,
        asset_set.status,
        asset_set.type,
        asset_set.travel_feed_data.travel_feed_vertical_type,
        asset_set.travel_feed_data.hotel_center_account_id,
        asset_set.travel_feed_data.merchant_center_id,
        asset_set.travel_feed_data.partner_center_id,
        asset_set.travel_feed_data.subset_id
      FROM asset_set
      {build_where_clause(where_conditions)}
      ORDER BY asset_set.name ASC
  """
  page = run_gaql_query_page(
      query=query,
      customer_id=customer_id,
      page_size=limit,
      page_token=page_token,
      login_customer_id=login_customer_id,
  )
  return build_paginated_list_response(
      "travel_feed_asset_sets",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )


@reporting_tool
def list_retail_filter_shared_criteria(
    customer_id: str,
    shared_set_ids: list[str] | str | None = None,
    limit: int = 100,
    page_token: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Lists tag-based retail filter shared criteria.

  Args:
      customer_id: Google Ads customer ID.
      shared_set_ids: Optional shared set IDs to filter to.
      limit: Maximum rows to return.
      page_token: Token for the next page of results.
      login_customer_id: Optional manager account ID.

  Returns:
      A paginated dict containing retail filter shared criteria rows.
  """
  validate_limit(limit)

  where_conditions = ["shared_set.type = RETAIL_FILTER"]
  _append_int_list_filter(
      where_conditions,
      "shared_set.id",
      shared_set_ids,
      "shared_set_ids",
  )

  query = f"""
      SELECT
        shared_set.resource_name,
        shared_set.id,
        shared_set.name,
        shared_set.status,
        shared_set.type,
        shared_criterion.resource_name,
        shared_criterion.criterion_id,
        shared_criterion.type,
        shared_criterion.retail_filter.expression.name,
        shared_criterion.retail_filter.tag.expression_name,
        shared_criterion.retail_filter.tag.value
      FROM shared_criterion
      {build_where_clause(where_conditions)}
      ORDER BY shared_set.name ASC, shared_criterion.criterion_id ASC
  """
  page = run_gaql_query_page(
      query=query,
      customer_id=customer_id,
      page_size=limit,
      page_token=page_token,
      login_customer_id=login_customer_id,
  )
  return build_paginated_list_response(
      "retail_filter_shared_criteria",
      page["rows"],
      total_count=page["total_results_count"],
      page_size=limit,
      next_page_token=page["next_page_token"],
      snapshot_token=page.get("snapshot_token"),
  )


_CAMPAIGN_SETTINGS_FIELDS = [
    "campaign.resource_name",
    "campaign.id",
    "campaign.name",
    "campaign.status",
    "campaign.advertising_channel_type",
    "campaign.bidding_strategy_type",
    "campaign.bidding_strategy",
    "campaign.accessible_bidding_strategy",
    "campaign.target_roas.target_roas",
    "campaign.target_cpa.target_cpa_micros",
    "campaign.maximize_conversion_value.target_roas",
    "campaign.maximize_conversions.target_cpa_micros",
    "campaign.start_date_time",
    "campaign.end_date_time",
    "campaign.ai_max_setting.enable_ai_max",
    "campaign.ai_max_setting.bundling_required",
    "campaign.aca_migration_date_time",
    "campaign.broad_match_migration_date_time",
    "campaign.shopping_setting.ignore_brand_exclusion_in_shopping_ads",
    "campaign.pmax_campaign_settings.brand_targeting_overrides."
    "ignore_exclusions_for_shopping_ads",
    "campaign.pmax_campaign_settings.local_services_enabled",
    "campaign.pmax_campaign_settings.local_services_pmax_campaign_settings."
    "navigational_query_leads_enabled",
    "campaign.pmax_campaign_settings.local_services_pmax_campaign_settings."
    "founding_year",
    "campaign.pmax_campaign_settings.local_services_pmax_campaign_settings."
    "country_code",
    "campaign.pmax_campaign_settings.local_services_pmax_campaign_settings."
    "phone_numbers",
    "campaign.third_party_integration_partners."
    "conversion_attribution_integration_partners",
    "campaign.geo_target_type_setting.positive_geo_target_type",
    "campaign.geo_target_type_setting.negative_geo_target_type",
    "campaign.asset_automation_settings",
    "campaign_budget.resource_name",
    "campaign_budget.id",
    "campaign_budget.name",
    "campaign_budget.amount_micros",
    "campaign_budget.total_amount_micros",
    "campaign_budget.period",
    "campaign_budget.type",
    "campaign_budget.explicitly_shared",
]
_PORTFOLIO_TARGET_FIELDS = [
    "accessible_bidding_strategy.resource_name",
    "accessible_bidding_strategy.name",
    "accessible_bidding_strategy.type",
    "accessible_bidding_strategy.target_roas.target_roas",
    "accessible_bidding_strategy.target_cpa.target_cpa_micros",
    "accessible_bidding_strategy.maximize_conversion_value.target_roas",
    "accessible_bidding_strategy.maximize_conversions.target_cpa_micros",
]
_GOAL_VALUE_FIELDS = (
    "additional_value",
    "value_multiplier",
    "additional_high_lifetime_value",
    "high_lifetime_value_multiplier",
)
_GOAL_FIELDS = [
    "goal.resource_name",
    "goal.goal_id",
    "goal.goal_type",
    "goal.owner_customer",
    "goal.optimization_eligibility",
    *[
        f"goal.{settings}.value_settings.{field}"
        for settings in (
            "new_customer_acquisition_goal_settings",
            "retention_goal_settings",
        )
        for field in _GOAL_VALUE_FIELDS
    ],
    "goal.loyalty_retention_goal_settings.value_settings.value_multiplier",
]
_CAMPAIGN_GOAL_CONFIG_FIELDS = [
    "campaign_goal_config.resource_name",
    "campaign_goal_config.campaign",
    "campaign_goal_config.goal",
    "campaign_goal_config.goal_type",
    *[
        f"campaign_goal_config.{settings}.value_settings_override.{field}"
        for settings in (
            "campaign_new_customer_acquisition_settings",
            "campaign_retention_settings",
        )
        for field in _GOAL_VALUE_FIELDS
    ],
    "campaign_goal_config.campaign_new_customer_acquisition_settings."
    "target_option",
    "campaign_goal_config.campaign_retention_settings.target_option",
    "campaign_goal_config.campaign_loyalty_retention_settings."
    "enable_bid_adjustments_for_loyalty_members",
    "campaign_goal_config.campaign_loyalty_retention_settings."
    "show_targeted_loyalty_member_benefits_in_pla",
    "campaign_goal_config.campaign_loyalty_retention_settings."
    "value_settings_override.value_multiplier",
]


def _positive_report_id(value: Any, field_name: str) -> str:
  normalized = quote_int_value(value, field_name)
  if not 0 < int(normalized) < 2**63:
    raise ToolError(f"{field_name} must be a positive int64 integer.")
  return normalized


def _report_customer_id(value: Any) -> str:
  if isinstance(value, str):
    value = value.strip()
    if not re.fullmatch(r"[0-9]+(?:[ -]+[0-9]+)*", value):
      raise ToolError(
          "customer_id must be numeric; dashes/spaces are allowed."
      )
    value = re.sub(r"[ -]", "", value)
  return _positive_report_id(value, "customer_id")


def _settings_rows(
    customer_id: str,
    resource: str,
    fields: list[str],
    condition: str,
    login_customer_id: str | None,
) -> list[dict[str, Any]]:
  """Fetches complete settings rows without a presentation page or LIMIT."""
  fields_csv = ", ".join(fields)
  query = f"SELECT {fields_csv} FROM {resource}" + build_where_clause(
      [condition]
  )
  with handle_google_ads_errors():
    return run_gaql_query(query, customer_id, login_customer_id)


def _settings_by_key(
    rows: list[dict[str, Any]], field: str
) -> dict[str, list[dict[str, Any]]]:
  grouped: dict[str, list[dict[str, Any]]] = {}
  for row in rows:
    grouped.setdefault(str(row.get(field)), []).append(row)
  return grouped


def _settings_resource_condition(field: str, resources: list[str]) -> str:
  quoted_resources = ", ".join(map(gaql_quote_string, resources))
  return f"{field} IN ({quoted_resources})"


def _settings_custom_goals(
    configs: list[dict[str, Any]],
    login_customer_id: str | None,
) -> dict[str, dict[str, Any]]:
  """Fetches custom goals from their owning conversion accounts."""
  resources_by_owner: dict[str, set[str]] = {}
  for config in configs:
    resource = config.get(
        "conversion_goal_campaign_config.custom_conversion_goal"
    )
    if not resource:
      continue
    match = re.fullmatch(
        r"customers/(\d+)/customConversionGoals/\d+", resource
    )
    if not match:
      raise ToolError("Invalid custom conversion goal resource returned.")
    resources_by_owner.setdefault(match[1], set()).add(resource)
  goals = {}
  for owner, resources in resources_by_owner.items():
    rows = _settings_rows(
        owner,
        "custom_conversion_goal",
        [
            "custom_conversion_goal.resource_name",
            "custom_conversion_goal.id",
            "custom_conversion_goal.name",
            "custom_conversion_goal.status",
            "custom_conversion_goal.conversion_actions",
        ],
        _settings_resource_condition(
            "custom_conversion_goal.resource_name", sorted(resources)
        ),
        login_customer_id,
    )
    goals.update(
        {row["custom_conversion_goal.resource_name"]: row for row in rows}
    )
  return goals


_CAMPAIGN_SETTINGS_CORE_FIELDS = (
    "campaign.resource_name",
    "campaign.id",
    "campaign.name",
    "campaign.status",
    "campaign.advertising_channel_type",
    "campaign.bidding_strategy_type",
    "campaign.bidding_strategy",
    "campaign.accessible_bidding_strategy",
    "campaign.target_roas.target_roas",
    "campaign.target_cpa.target_cpa_micros",
    "campaign.maximize_conversion_value.target_roas",
    "campaign.maximize_conversions.target_cpa_micros",
    "campaign.start_date_time",
    "campaign.end_date_time",
    "campaign.geo_target_type_setting.positive_geo_target_type",
    "campaign.geo_target_type_setting.negative_geo_target_type",
    *[
        field
        for field in _CAMPAIGN_SETTINGS_FIELDS
        if field.startswith("campaign_budget.")
    ],
    "portfolio_bidding_strategy",
)


def _settings_json_size(value: Any) -> int:
  return len(
      json.dumps(
          value, ensure_ascii=False, separators=(",", ":"), default=str
      ).encode("utf-8")
  )


def _compact_campaign_goal_config(row: dict[str, Any]) -> dict[str, Any]:
  """Folds repeated field prefixes into objects without dropping values."""
  compact: dict[str, Any] = {}
  prefix = "campaign_goal_config."
  for field, value in row.items():
    path = field.removeprefix(prefix).split(".")
    target = compact
    for component in path[:-1]:
      target = target.setdefault(component, {})
    target[path[-1]] = value
  return compact


def _campaign_settings_core(campaign: dict[str, Any]) -> dict[str, Any]:
  """Retains comparable settings before admitting variable-size children."""
  conversion_goals = campaign["conversion_goals"]
  return {
      **{
          field: campaign[field]
          for field in _CAMPAIGN_SETTINGS_CORE_FIELDS
          if field in campaign
      },
      "conversion_goals": {
          "config": conversion_goals["config"],
          "standard_count": len(conversion_goals["standard"]),
          "custom_present": conversion_goals["custom"] is not None,
      },
      "campaign_goal_configs": [
          _compact_campaign_goal_config(config)
          for config in campaign["campaign_goal_configs"]
      ],
      "detail_counts": {
          "location_targets": len(campaign["location_targets"]),
          "shared_sets": len(campaign["shared_sets"]),
      },
      "full_detail_inline": False,
  }


def _finalize_campaign_settings(result: dict[str, Any]) -> dict[str, Any]:
  """Prioritizes every campaign core and keeps exact full records exportable."""
  campaigns = result["campaigns"]
  result = {
      **result,
      "requested_campaign_count": len(result["requested_campaign_ids"]),
      "found_campaign_count": len(campaigns),
      "missing_campaign_count": len(result["missing_campaign_ids"]),
      "settings_view": "full",
      "core_settings_complete_inline": True,
      "full_settings_complete_inline": True,
  }
  section_keys = (
      "campaigns",
      "account_goals",
      "requested_campaign_ids",
      "missing_campaign_ids",
  )
  full_delivery = bound_inline_sections(
      {
          key: [{"value": value} for value in result[key]]
          for key in section_keys
      },
      max_bytes=INLINE_PAGE_BYTE_LIMIT - 8 * 1024,
  )
  if not full_delivery["limited"] and (
      _settings_json_size(result) <= INLINE_PAGE_BYTE_LIMIT
  ):
    return finalize_bounded_response(
        result, section_keys, max_bytes=INLINE_PAGE_BYTE_LIMIT
    )

  compact_result = {
      **result,
      "settings_view": "compact_core",
      "campaigns": [_campaign_settings_core(row) for row in campaigns],
      "campaign_details": sorted(campaigns, key=_settings_json_size),
      "core_settings_complete_inline": False,
      "full_settings_complete_inline": False,
      "settings_delivery_note": (
          "campaigns contains compact cores; campaign_goal_configs folds "
          "dotted field paths into nested objects and preserves all values. "
          "campaign_details contains full original campaign records, with "
          "smaller records admitted first after the cores. Its counts are "
          "separate from core campaign counts. Export "
          "full_materialized_response_export for every full record and all "
          "account goals. snapshot_complete describes source reads, not "
          "inline detail completeness; missing_campaign_ids describes only "
          "IDs absent from the campaign source read."
      ),
  }
  bounded = finalize_bounded_response(
      compact_result,
      (
          "campaigns",
          "requested_campaign_ids",
          "missing_campaign_ids",
          "campaign_details",
          "account_goals",
      ),
      max_bytes=INLINE_PAGE_BYTE_LIMIT,
  )
  detail_ids = {str(row["campaign.id"]) for row in bounded["campaign_details"]}
  for core in bounded["campaigns"]:
    core["full_detail_inline"] = str(core["campaign.id"]) in detail_ids
  bounded["core_settings_complete_inline"] = len(bounded["campaigns"]) == len(
      campaigns
  )
  bounded["full_settings_complete_inline"] = (
      len(bounded["campaign_details"]) == len(campaigns)
      and len(bounded["account_goals"]) == len(result["account_goals"])
      and not bounded.get("shared_inline_delivery", {}).get(
          "metadata_omitted_field_count", 0
      )
  )
  return bounded


@reporting_tool
def get_campaign_settings(
    customer_id: str,
    campaign_ids: list[str] | str | None = None,
    login_customer_id: str | None = None,
    campaign_id: str | None = None,
) -> dict[str, Any]:
  """Returns a complete current settings snapshot for requested campaigns.

  Joins uncapped settings reads before bounding the response. Includes budget
  period/type, bidding targets, start/end times, AI Max migration dates, geo
  settings, location targets, shared sets, and asset automation (including
  automated video crawl). Includes Shopping brand exclusions, PMax Local
  Services settings, third-party attribution integrations, standard/custom
  conversion goals, and unified acquisition, retention, and loyalty goals.
  Values are current API observations, not historical settings or a transaction.

  Args:
      customer_id: Google Ads customer ID.
      campaign_ids: IDs as an array or JSON array string. Provide this or
          campaign_id, never both.
      login_customer_id: Optional manager account ID.
      campaign_id: Alias for one campaign ID. Cannot be combined with
          campaign_ids, even when both identify the same campaign.

  Returns:
      Campaign snapshots, account time zone/currency, missing IDs, and an exact
      materialized export call if the assembled response exceeds inline limits.
      Oversized responses prioritize compact cores for every found campaign,
      then full campaign_details as space permits. Separate core and detail
      counts and completeness flags describe the inline presentation.
      Missing source rows are null or empty, rather than invented zero settings.
      account_goals_read is false when no requested campaign was returned.
  """
  if campaign_id is not None and campaign_ids is not None:
    raise ToolError("Provide either campaign_id or campaign_ids, never both.")
  if campaign_id is not None:
    campaign_ids = [_positive_report_id(campaign_id, "campaign_id")]
  elif campaign_ids is None:
    raise ToolError("Provide campaign_id or campaign_ids with campaign IDs.")
  customer_id = _report_customer_id(customer_id)
  ids = list(
      dict.fromkeys(
          _positive_report_id(value, "campaign_ids")
          for value in normalize_list_arg(campaign_ids, "campaign_ids")
      )
  )
  if not ids:
    raise ToolError("campaign_ids must contain at least one campaign ID.")
  account_rows = _settings_rows(
      customer_id,
      "customer",
      [
          "customer.id",
          "customer.time_zone",
          "customer.currency_code",
          "customer.conversion_tracking_setting.google_ads_conversion_customer",
          "customer.video_customer.third_party_integration_partners."
          "conversion_attribution_integration_partners",
      ],
      "",
      login_customer_id,
  )
  if not account_rows:
    raise ToolError("No customer settings were returned.")
  account = account_rows[0]
  conversion_owner = account.get(
      "customer.conversion_tracking_setting.google_ads_conversion_customer"
  )
  conversion_customer_id = customer_id
  if conversion_owner:
    match = re.fullmatch(r"customers/([0-9]+)", conversion_owner)
    if not match:
      raise ToolError("Invalid conversion customer resource returned.")
    conversion_customer_id = _positive_report_id(
        match[1], "conversion customer"
    )
  ids_csv = ", ".join(ids)
  campaign_condition = f"campaign.id IN ({ids_csv})"
  campaigns = _settings_rows(
      customer_id,
      "campaign",
      _CAMPAIGN_SETTINGS_FIELDS,
      campaign_condition,
      login_customer_id,
  )
  returned_ids = {str(row["campaign.id"]) for row in campaigns}
  result = {
      "account": account,
      "requested_campaign_ids": ids,
      "missing_campaign_ids": [
          value for value in ids if value not in returned_ids
      ],
      "snapshot_complete": True,
      "goal_owner_customer_id": conversion_customer_id,
      "account_goals": [],
      "account_goals_read": False,
      "snapshot_note": (
          "Current settings from sequential API reads; changes during this "
          "call can affect consistency. Raw scalar API defaults do not prove "
          "a bidding target or goal value override is explicitly set, or "
          "identify the active value-adjustment oneof. No returned goal row "
          "means unavailable, not zero. Campaign goal configs are read from "
          "the serving account; account goals from its conversion owner."
      ),
      "campaigns": [],
  }
  if not campaigns:
    return _finalize_campaign_settings(result)

  configs = _settings_rows(
      customer_id,
      "conversion_goal_campaign_config",
      [
          "campaign.id",
          "conversion_goal_campaign_config.goal_config_level",
          "conversion_goal_campaign_config.custom_conversion_goal",
      ],
      campaign_condition,
      login_customer_id,
  )
  standard_goals = _settings_rows(
      customer_id,
      "campaign_conversion_goal",
      [
          "campaign.id",
          "campaign_conversion_goal.category",
          "campaign_conversion_goal.origin",
          "campaign_conversion_goal.biddable",
      ],
      campaign_condition,
      login_customer_id,
  )
  locations = _settings_rows(
      customer_id,
      "campaign_criterion",
      [
          "campaign.id",
          "campaign_criterion.resource_name",
          "campaign_criterion.criterion_id",
          "campaign_criterion.type",
          "campaign_criterion.status",
          "campaign_criterion.negative",
          "campaign_criterion.location.geo_target_constant",
      ],
      campaign_condition + " AND campaign_criterion.type = LOCATION"
      " AND campaign_criterion.status != REMOVED",
      login_customer_id,
  )
  geo_resources = sorted(
      {
          row["campaign_criterion.location.geo_target_constant"]
          for row in locations
      }
  )
  geo_rows = (
      _settings_rows(
          customer_id,
          "geo_target_constant",
          [
              "geo_target_constant.resource_name",
              "geo_target_constant.name",
              "geo_target_constant.canonical_name",
              "geo_target_constant.country_code",
              "geo_target_constant.target_type",
          ],
          _settings_resource_condition(
              "geo_target_constant.resource_name", geo_resources
          ),
          login_customer_id,
      )
      if geo_resources
      else []
  )
  geo_by_resource = {
      row["geo_target_constant.resource_name"]: row for row in geo_rows
  }
  for location in locations:
    location["resolved_location"] = geo_by_resource.get(
        location["campaign_criterion.location.geo_target_constant"]
    )
  shared_sets = _settings_rows(
      customer_id,
      "campaign_shared_set",
      [
          "campaign.id",
          "campaign_shared_set.resource_name",
          "campaign_shared_set.status",
          "shared_set.resource_name",
          "shared_set.id",
          "shared_set.name",
          "shared_set.type",
          "shared_set.status",
      ],
      campaign_condition + " AND campaign_shared_set.status != REMOVED",
      login_customer_id,
  )
  campaign_resources = [row["campaign.resource_name"] for row in campaigns]
  campaign_goal_configs = _settings_rows(
      customer_id,
      "campaign_goal_config",
      _CAMPAIGN_GOAL_CONFIG_FIELDS,
      _settings_resource_condition(
          "campaign_goal_config.campaign", campaign_resources
      ),
      login_customer_id,
  )
  result["account_goals"] = _settings_rows(
      conversion_customer_id,
      "goal",
      _GOAL_FIELDS,
      "",
      login_customer_id,
  )
  result["account_goals_read"] = True
  portfolios = sorted(
      {
          row["campaign.accessible_bidding_strategy"]
          for row in campaigns
          if row.get("campaign.accessible_bidding_strategy")
      }
  )
  portfolio_rows = (
      _settings_rows(
          customer_id,
          "accessible_bidding_strategy",
          _PORTFOLIO_TARGET_FIELDS,
          _settings_resource_condition(
              "accessible_bidding_strategy.resource_name", portfolios
          ),
          login_customer_id,
      )
      if portfolios
      else []
  )
  portfolios_by_resource = {
      row["accessible_bidding_strategy.resource_name"]: row
      for row in portfolio_rows
  }
  custom_goals = _settings_custom_goals(configs, login_customer_id)
  configs_by_id = _settings_by_key(configs, "campaign.id")
  standards_by_id = _settings_by_key(standard_goals, "campaign.id")
  locations_by_id = _settings_by_key(locations, "campaign.id")
  shared_sets_by_id = _settings_by_key(shared_sets, "campaign.id")
  goals_by_campaign = _settings_by_key(
      campaign_goal_configs, "campaign_goal_config.campaign"
  )
  for campaign in sorted(campaigns, key=lambda row: int(row["campaign.id"])):
    campaign_id = str(campaign["campaign.id"])
    config = next(iter(configs_by_id.get(campaign_id, [])), None)
    custom_resource = (config or {}).get(
        "conversion_goal_campaign_config.custom_conversion_goal"
    )
    result["campaigns"].append(
        {
            **campaign,
            "portfolio_bidding_strategy": portfolios_by_resource.get(
                campaign.get("campaign.accessible_bidding_strategy")
            ),
            "location_targets": locations_by_id.get(campaign_id, []),
            "shared_sets": shared_sets_by_id.get(campaign_id, []),
            "conversion_goals": {
                "config": config,
                "standard": standards_by_id.get(campaign_id, []),
                "custom": custom_goals.get(custom_resource),
            },
            "campaign_goal_configs": goals_by_campaign.get(
                campaign["campaign.resource_name"], []
            ),
        }
    )
  return _finalize_campaign_settings(result)


def _resolve_country_ids(
    customer_id: str,
    country_ids: set[str],
    login_customer_id: str | None,
) -> dict[str, Any]:
  """Resolves retained IDs without replacing unknowns with invented names."""
  resolved = dict.fromkeys(sorted(country_ids))
  positive_ids = [
      country_id
      for country_id in resolved
      if country_id.isdigit() and int(country_id) > 0
  ]
  if not positive_ids:
    return resolved
  rows = _settings_rows(
      customer_id,
      "geo_target_constant",
      [
          "geo_target_constant.id",
          "geo_target_constant.resource_name",
          "geo_target_constant.name",
          "geo_target_constant.canonical_name",
          "geo_target_constant.country_code",
          "geo_target_constant.target_type",
      ],
      "geo_target_constant.id IN ("
      + quote_int_values(positive_ids, "country_ids")
      + ")",
      login_customer_id,
  )
  for row in rows:
    country_id = str(row.get("geo_target_constant.id"))
    if country_id in resolved:
      resolved[country_id] = row
  return resolved


def _comparison_segment(
    segment_by: str | None,
) -> tuple[str | None, str | None]:
  normalized = (
      _normalize_choice(segment_by, "segment_by", {"DEVICE", "COUNTRY"})
      if segment_by is not None
      else None
  )
  field = {
      "DEVICE": "segments.device",
      "COUNTRY": "user_location_view.country_criterion_id",
  }.get(normalized)
  return normalized, field


def _daily_performance_source(
    customer_id: str,
    campaign_id: str,
    start_date: str,
    end_date: str,
    segment_field: str | None,
    login_customer_id: str | None,
) -> dict[str, Any]:
  """Captures all daily rows before any response presentation limit."""
  select_fields = ["campaign.id", "segments.date"]
  from_resource = "campaign"
  if segment_field:
    select_fields.append(segment_field)
    if segment_field == "user_location_view.country_criterion_id":
      from_resource = "user_location_view"
      select_fields.append("user_location_view.targeting_location")
  select_fields.extend(PERFORMANCE_FIELDS.values())
  date_condition = segments_date_condition(
      {"start_date": start_date, "end_date": end_date}
  )
  fields_csv = ", ".join(select_fields)
  query = (
      f"SELECT {fields_csv} FROM {from_resource} "
      f"WHERE campaign.id = {campaign_id} AND {date_condition} "
      "ORDER BY segments.date ASC"
  )
  with handle_google_ads_errors():
    source = run_gaql_query_snapshot(query, customer_id, login_customer_id)
  for row in source["rows"]:
    if str(row.get("campaign.id")) != campaign_id:
      raise ToolError("Performance source returned a different campaign.")
  return source


def _add_country_names(
    result: dict[str, Any],
    customer_id: str,
    login_customer_id: str | None,
) -> None:
  """Enriches the complete aggregated result, before bounding its preview."""
  if result["segment_by"] != "COUNTRY":
    return
  ids = {
      segment["segment"]
      for period in result["periods"]
      for segment in period.get("segments", [])
  }
  countries = _resolve_country_ids(customer_id, ids, login_customer_id)
  for period in result["periods"]:
    for segment in period.get("segments", []):
      segment["country_criterion_id"] = segment["segment"]
      segment["country"] = countries.get(segment["segment"])
  result["performance_source"] = "user_location_view"
  result["country_coverage_note"] = (
      "Physical user country; both targeting-location buckets are summed. "
      "Unresolved/unknown IDs remain visible. Totals cover all captured "
      "user-location rows; geographic reporting can differ from campaign "
      "summary totals and may not identify every user's country."
  )


@reporting_tool
def compare_performance_periods(
    customer_id: str,
    campaign_id: str,
    periods: list[dict[str, str]] | str,
    segment_by: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Compares complete campaign performance in explicit daily date windows.

  Fetches every daily row covering caller-supplied periods, then sums
  cost, impressions, clicks, conversions and conversion value. Ratios use summed
  numerators and denominators. Empty periods have zero totals and null ratios.
  Does not infer goal switches, settings history, causal effects, or allocation
  within a day. A mid-day settings change can mix settings in that day's data.

  Args:
      customer_id: Google Ads customer ID.
      campaign_id: Campaign ID to compare.
      periods: Nonoverlapping objects with start_date, end_date, and optional
          unique label. Dates are inclusive YYYY-MM-DD in the account time zone.
          A JSON array string is also accepted. Gaps are excluded from totals.
      segment_by: Optional DEVICE or physical-user COUNTRY breakdown. COUNTRY
          totals describe the user-location source, with resolved API names;
          geographic reporting can differ from campaign summary totals.
      login_customer_id: Optional manager account ID.

  Returns:
      Period totals/breakdowns, total across requested periods, account calendar
      and currency, methodology, and exact source/materialized export calls.
  """
  customer_id = _report_customer_id(customer_id)
  campaign_id = _positive_report_id(campaign_id, "campaign_id")
  normalized_periods = normalize_periods(periods)
  normalized_segment, segment_field = _comparison_segment(segment_by)
  account_rows = _settings_rows(
      customer_id,
      "customer",
      ["customer.time_zone", "customer.currency_code"],
      "",
      login_customer_id,
  )
  if not account_rows:
    raise ToolError("No customer calendar/currency settings were returned.")
  campaign_rows = _settings_rows(
      customer_id,
      "campaign",
      ["campaign.id", "campaign.name", "campaign.status"],
      f"campaign.id = {campaign_id}",
      login_customer_id,
  )
  if not campaign_rows:
    raise ToolError(f"No campaign was returned for {campaign_id}.")
  source = _daily_performance_source(
      customer_id,
      campaign_id,
      normalized_periods[0]["start_date"],
      normalized_periods[-1]["end_date"],
      segment_field,
      login_customer_id,
  )
  result = {
      "campaign_id": campaign_id,
      "campaign": campaign_rows[0],
      "account_time_zone": account_rows[0].get("customer.time_zone"),
      "currency_code": account_rows[0].get("customer.currency_code"),
      "granularity": "DAY",
      "segment_by": normalized_segment,
      "analysis_complete": True,
      "source_row_count": len(source["rows"]),
      **aggregate_periods(source["rows"], normalized_periods, segment_field),
      "bulk_export_call": _snapshot_export_call(source["snapshot_token"]),
      "bulk_export_scope": "complete_daily_source_rows_in_enclosing_date_range",
      "methodology": (
          "Inclusive account-local dates supplied by the caller; all rows "
          "in requested windows contribute exactly once. Gaps are excluded. "
          "Conversions use interaction-date reporting and can change with "
          "conversion lag or adjustments. Daily data cannot isolate a "
          "mid-day settings change; goal-switch dates are not inferred."
      ),
  }
  _add_country_names(result, customer_id, login_customer_id)
  return finalize_bounded_response(
      result, ("periods",), max_bytes=INLINE_PAGE_BYTE_LIMIT
  )


_BOUNDARY_EVENT_FIELDS = (
    "change_event.resource_name",
    "change_event.change_date_time",
    "change_event.change_resource_name",
    "change_event.change_resource_type",
    "change_event.campaign",
    "change_event.resource_change_operation",
    "change_event.changed_fields",
    "change_event.old_resource",
    "change_event.new_resource",
)
_CAMPAIGN_BOUNDARY_ROOTS = {
    "campaign_budget",
    "bidding_strategy",
    "bidding_strategy_type",
    "target_roas",
    "target_cpa",
    "maximize_conversion_value",
    "maximize_conversions",
    "manual_cpc",
    "manual_cpm",
    "manual_cpv",
    "target_cpm",
    "target_impression_share",
    "target_spend",
    "percent_cpc",
    "commission",
}
_BUDGET_BOUNDARY_ROOTS = {
    "amount_micros",
    "total_amount_micros",
    "delivery_method",
}


def _boundary_change_source(
    customer_id: str,
    resource: str,
    resource_type: str,
    start_date: str,
    end_date: str,
    login_customer_id: str | None,
) -> dict[str, Any]:
  """Fetches retained scoped events with the mandatory API result cap."""
  end_exclusive = (
      date.fromisoformat(end_date) + timedelta(days=1)
  ).isoformat()
  fields_csv = ", ".join(_BOUNDARY_EVENT_FIELDS)
  campaign_condition = (
      f"AND change_event.campaign = {gaql_quote_string(resource)} "
      if resource_type == "CAMPAIGN"
      else ""
  )
  query = (
      f"SELECT {fields_csv} FROM change_event "
      f"WHERE change_event.change_date_time >= '{start_date} 00:00:00' "
      f"AND change_event.change_date_time < '{end_exclusive} 00:00:00' "
      f"AND change_event.change_resource_type = {resource_type} "
      f"{campaign_condition}"
      "ORDER BY change_event.change_date_time ASC LIMIT 10000"
  )
  with handle_google_ads_errors():
    source = run_gaql_query_snapshot(query, customer_id, login_customer_id)
  for row in source["rows"]:
    if row.get("change_event.change_resource_type") != resource_type or (
        resource_type == "CAMPAIGN"
        and row.get("change_event.change_resource_name") != resource
    ):
      raise ToolError("Change source returned a different resource or type.")
  periods_around_changes(start_date, end_date, source["rows"])
  return source


def _supported_boundary_event(row: dict[str, Any]) -> bool:
  mask = row.get("change_event.changed_fields", {})
  paths = mask.get("paths", []) if isinstance(mask, dict) else []
  if not isinstance(paths, list) or not all(
      isinstance(path, str) for path in paths
  ):
    raise ToolError("Invalid change-event field mask.")
  roots = (
      _BUDGET_BOUNDARY_ROOTS
      if row.get("change_event.change_resource_type") == "CAMPAIGN_BUDGET"
      else _CAMPAIGN_BOUNDARY_ROOTS
  )
  return any(path.split(".")[0] in roots for path in paths)


@reporting_tool
def compare_performance_around_changes(
    customer_id: str,
    campaign_id: str,
    start_date: str,
    end_date: str,
    segment_by: str | None = None,
    login_customer_id: str | None = None,
) -> dict[str, Any]:
  """Compares daily performance around retained target/bid/budget evidence.

  Uses Google-reported campaign bidding/target/budget-link changes and budget
  changes explicitly associated with the campaign. Every boundary day is
  excluded conservatively and its complete totals are returned separately.
  Exact timestamps and old/new resources remain evidence; daily metrics cannot
  allocate performance to a timestamp or establish causality. Budget changes
  found only through today's budget link are evidence, not proven boundaries.

  Args:
      customer_id: Google Ads customer ID.
      campaign_id: Campaign to compare.
      start_date: Inclusive account-local YYYY-MM-DD within retained 30 days.
      end_date: Inclusive date before account-local today, for complete days.
      segment_by: Optional DEVICE or physical-user COUNTRY breakdown.
      login_customer_id: Optional manager account ID.

  Returns:
      Derived periods, exact change evidence and captured-source totals,
      excluded boundary-day totals, current budget association, coverage limits
      and exact exports. A capped change query disables the comparison rather
      than deriving windows from incomplete evidence. Older historical windows
      use compare_performance_periods with caller-supplied dates.
  """
  customer_id = _report_customer_id(customer_id)
  campaign_id = _positive_report_id(campaign_id, "campaign_id")
  start_date, end_date = date_range_bounds(
      {"start_date": start_date, "end_date": end_date}
  )
  normalized_segment, segment_field = _comparison_segment(segment_by)
  today, time_zone = get_account_calendar(customer_id, login_customer_id)
  oldest = (today - timedelta(days=29)).isoformat()
  if start_date < oldest or end_date >= today.isoformat():
    raise ToolError(
        f"Change comparison requires complete account-local days from {oldest} "
        "through yesterday. For older dates use compare_performance_periods "
        "with caller-supplied periods; older change evidence is unavailable."
    )
  account_rows = _settings_rows(
      customer_id,
      "customer",
      ["customer.currency_code"],
      "",
      login_customer_id,
  )
  campaign_rows = _settings_rows(
      customer_id,
      "campaign",
      [
          "campaign.id",
          "campaign.name",
          "campaign.status",
          "campaign.resource_name",
          "campaign.campaign_budget",
          "campaign.bidding_strategy",
          "campaign.bidding_strategy_type",
          "campaign_budget.explicitly_shared",
      ],
      f"campaign.id = {campaign_id}",
      login_customer_id,
  )
  if not account_rows or not campaign_rows:
    raise ToolError("No customer currency or campaign settings were returned.")
  campaign = campaign_rows[0]
  campaign_resource = f"customers/{customer_id}/campaigns/{campaign_id}"
  budget_resource = campaign.get("campaign.campaign_budget")
  sources = [
      _boundary_change_source(
          customer_id,
          campaign_resource,
          "CAMPAIGN",
          start_date,
          end_date,
          login_customer_id,
      )
  ]
  if budget_resource:
    sources.append(
        _boundary_change_source(
            customer_id,
            budget_resource,
            "CAMPAIGN_BUDGET",
            start_date,
            end_date,
            login_customer_id,
        )
    )
  result = {
      "campaign_id": campaign_id,
      "campaign": campaign,
      "account_time_zone": time_zone,
      "currency_code": account_rows[0].get("customer.currency_code"),
      "start_date": start_date,
      "end_date": end_date,
      "granularity": "DAY",
      "segment_by": normalized_segment,
      "current_budget_resource": budget_resource,
      "current_budget_association_scope": "current settings only",
      "budget_change_query_scope": (
          "all account CAMPAIGN_BUDGET events, then scoped locally; "
          "change_resource_name is not filterable in v25"
      ),
      "change_source_export_calls": [
          _snapshot_export_call(source["snapshot_token"]) for source in sources
      ],
      "captured_change_row_count": sum(
          len(source["rows"]) for source in sources
      ),
      "change_query_result_cap": 10000,
      "coverage_note": (
          "Retained campaign events and account budget events were queried. "
          "Only Google-associated campaign budget events or current-linked "
          "unassociated budget evidence are retained. A current budget link "
          "does not prove historic "
          "association; shared budgets may affect other campaigns. Portfolio "
          "strategy edits, ad-group/criterion bids, conversion-goal switches "
          "and unreported changes are outside this evidence scope. Absence "
          "of events does not prove unchanged settings. Changes may take "
          "three minutes to appear; performance can change with conversion lag."
      ),
  }
  if any(len(source["rows"]) >= 10000 for source in sources):
    result.update(
        {
            "analysis_complete": False,
            "comparison_available": False,
            "change_source_complete": False,
            "reason": (
                "A change query reached the API cap. Subdivide the dates; "
                "no periods were inferred from incomplete event evidence."
            ),
        }
    )
    return finalize_bounded_response(
        result,
        ("change_source_export_calls",),
        max_bytes=INLINE_PAGE_BYTE_LIMIT,
    )
  evidence = []
  current_link_only = []
  for source in sources:
    for row in source["rows"]:
      if not _supported_boundary_event(row):
        continue
      if row.get("change_event.change_resource_type") == "CAMPAIGN_BUDGET":
        if row.get("change_event.campaign") != campaign_resource:
          if row.get("change_event.change_resource_name") != budget_resource:
            continue
          current_link_only.append(
              {**row, "association_evidence": "current_link_only"}
          )
          continue
      evidence.append(
          {**row, "association_evidence": "Google-reported campaign"}
      )
  evidence.sort(key=lambda row: row["change_event.change_date_time"])
  periods, excluded_days = periods_around_changes(
      start_date, end_date, evidence
  )
  source = _daily_performance_source(
      customer_id,
      campaign_id,
      start_date,
      end_date,
      segment_field,
      login_customer_id,
  )
  result.update(
      {
          "analysis_complete": True,
          "comparison_available": True,
          "change_source_complete": True,
          "change_evidence": evidence,
          "current_link_only_budget_evidence": current_link_only,
          "boundary_event_count": len(evidence),
          "unproven_budget_event_count": len(current_link_only),
          "excluded_boundary_dates": excluded_days,
          "source_row_count": len(source["rows"]),
          **aggregate_periods(
              source["rows"], periods, segment_field, (start_date, end_date)
          ),
          "bulk_export_call": _snapshot_export_call(source["snapshot_token"]),
          "methodology": (
              "Exact change timestamps are evidence in the account time zone. "
              "All days containing a supported proven boundary are excluded, "
              "including midnight changes, conservatively avoiding mixed "
              "settings and exact timestamp allocation. Period plus excluded "
              "totals reconcile to captured source metrics. Periods express "
              "observed evidence boundaries, not proven stable settings or "
              "causal effects; goal switches are never inferred."
          ),
      }
  )
  for period in result["periods"]:
    period["boundary_evidence"] = "retained_google_reported_changes"
  result["excluded_boundary_row_count"] = result.pop("excluded_gap_row_count")
  result["excluded_boundary_total"] = result.pop("excluded_gap_total")
  _add_country_names(result, customer_id, login_customer_id)
  return finalize_bounded_response(
      result,
      (
          "periods",
          "change_evidence",
          "current_link_only_budget_evidence",
          "excluded_boundary_dates",
      ),
      max_bytes=INLINE_PAGE_BYTE_LIMIT,
  )
