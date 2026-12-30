"""Tests for offline lookups and the native method list."""

import importlib
import json
import re

import pytest

from ads_mcp.api_version import API_VERSION
from ads_mcp.compact import definitions
from ads_mcp.compact import native
from ads_mcp.compact import tools
from ads_mcp.tools import _service


@pytest.mark.parametrize(
    "name,expected",
    [
        ("campaign", "campaign.*: aca_migration_date_time, "),
        ("campaign", "metrics.*: absolute_top_impression_percentage, "),
        ("campaign_budget", "campaign_budget.*: aligned_bidding_strategy_id"),
        ("segments.device", "ENUM CONNECTED_TV | DESKTOP | MOBILE"),
        ("segments.device", "Works FROM: ad_group, "),
        ("campaign.labels", "campaign.labels: RESOURCE_NAME (repeated)"),
        ("segments.product_channel%", "2 fields match"),
        ("*budget_lost_impression_share", "metrics.search_budget_lost_imp"),
        ("campaign_operation", "  update_mask: FieldMask"),
        ("campaign_operation", "  status: ENABLED | PAUSED | REMOVED"),
        ("KeywordPlanIdeaService", "KeywordPlanIdeaService.GenerateKeywordId"),
        (
            "KeywordPlanIdeaService.GenerateKeywordIdeas",
            "  keyword_seed: KeywordSeed {keywords: list of string}",
        ),
        ("Campaign.GeoTargetTypeSetting", "  positive_geo_target_type: "),
        ("AdvertisingChannelTypeEnum", "PERFORMANCE_MAX"),
        ("campaign.bugdet", "Similar: campaign_budget"),
        ("Nonsense", "was not found"),
    ],
)
def test_describe_finds_each_kind_of_name(name, expected):
  text, is_error = tools.run("describe", {"names": [name]}, tools.Session())
  assert not is_error
  assert expected in text


def test_describe_without_names_lists_everything():
  text, _ = tools.run("describe", {}, tools.Session())
  for name in ("search_term_view", "asset_group_signal_operation"):
    assert name in text
  for method in native.WRITE_METHODS:
    assert method in text


def test_every_listed_method_exists_on_its_client():
  for method in native.all_available_methods():
    service, attribute, _ = native.resolve_method(method)
    module = importlib.import_module(
        f"google.ads.googleads.{API_VERSION}.services.services"
        f".{native.snake_case(service)}"
    )
    assert callable(getattr(getattr(module, f"{service}Client"), attribute))


def test_methods_google_can_validate_are_never_sent_at_once():
  """A validate_only field means that the method changes something."""
  for method in native.all_available_methods():
    _, _, request_type = native.resolve_method(method)
    if "validate_only" in request_type.pb().DESCRIPTOR.fields_by_name:
      assert method in native.WRITE_METHODS


def test_the_mutate_example_is_a_valid_operation():
  description = next(
      tool["description"]
      for tool in definitions.TOOLS
      if tool["name"] == "mutate"
  )
  example = json.loads(re.search(r"^\{.*\}$", description, re.M)[0])
  request = _service.parse_service_request(
      {"customer_id": "123", "mutate_operations": [example]},
      tools.MutateGoogleAdsRequest,
  )
  (operation,) = tools.MutateGoogleAdsRequest.pb(request).mutate_operations
  assert native.plain_message(operation) == {
      "campaign_operation": {
          "update": {
              "resource_name": "customers/123/campaigns/456",
              "status": "PAUSED",
          },
          "update_mask": {"paths": ["status"]},
      }
  }
