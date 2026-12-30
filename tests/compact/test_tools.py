"""Tests for reading, calling and changing things through the five tools."""

import csv
import datetime
import gc
import re
from unittest import mock

from google.ads.googleads.errors import GoogleAdsException
from google.ads.googleads.v25.errors.types.errors import GoogleAdsError
from google.ads.googleads.v25.errors.types.errors import GoogleAdsFailure
from google.ads.googleads.v25.services.types.conversion_upload_service import UploadClickConversionsResponse
from google.ads.googleads.v25.services.types.customer_service import ListAccessibleCustomersResponse
from google.ads.googleads.v25.services.types.google_ads_service import MutateGoogleAdsResponse
from google.ads.googleads.v25.services.types.google_ads_service import SearchGoogleAdsStreamResponse
from google.ads.googleads.v25.services.types.keyword_plan_idea_service import GenerateKeywordForecastMetricsResponse
from google.ads.googleads.v25.services.types.keyword_plan_idea_service import GenerateKeywordIdeaResponse
from google.api_core import exceptions as google_exceptions
import pytest

from ads_mcp.compact import tools
from ads_mcp.tools import api
from ads_mcp.tools import resources

_SESSION = tools.Session()
_QUERY = "SELECT campaign.id, campaign.name, metrics.clicks FROM campaign"
_PAUSE = {
    "campaign_operation": {
        "update": {
            "resource_name": "customers/123/campaigns/1",
            "status": "PAUSED",
        },
        "update_mask": "status",
    }
}


@pytest.fixture(name="service")
def fixture_service():
  """Replaces every Google Ads service with one mock."""
  service = mock.Mock()
  client = mock.Mock()
  client.get_service.return_value = service
  service.search_stream.side_effect = lambda **_: iter([_batch()])
  with (
      mock.patch.object(api, "get_ads_client", return_value=client),
      mock.patch.object(api.time, "sleep"),
  ):
    yield service


@pytest.fixture(autouse=True)
def forget_changes():
  yield
  _SESSION.pending.clear()


def _batch(rows=((1, "Brand", 5), (2, "Shoes", 3))):
  batch = SearchGoogleAdsStreamResponse()
  batch.field_mask.paths.extend(
      ["campaign.id", "campaign.name", "metrics.clicks"]
  )
  for campaign_id, name, clicks in rows:
    batch.results.append(
        {
            "campaign": {"id": campaign_id, "name": name},
            "metrics": {"clicks": clicks},
        }
    )
  return batch


def _ads_error(message):
  failure = GoogleAdsFailure(errors=[GoogleAdsError(message=message)])
  return GoogleAdsException(mock.Mock(), mock.Mock(), failure, "request-id")


def _ok(name, **arguments) -> str:
  text, is_error = tools.run(name, arguments, _SESSION)
  assert not is_error, text
  return text


def _error(name, **arguments) -> str:
  text, is_error = tools.run(name, arguments, _SESSION)
  assert is_error, text
  return text


def _change(text) -> str:
  """Returns the line that a held change is applied with."""
  return text.splitlines()[-1]


def _name(text) -> str:
  return re.search(r"r\d+", text)[0]


def test_gaql_returns_rows_as_csv(service):
  text = _ok("gaql", customer_id="123-456-7890", query=_QUERY)
  assert text.splitlines()[1:] == [
      "campaign.id,campaign.name,metrics.clicks",
      "1,Brand,5",
      "2,Shoes,3",
  ]
  sent = service.search_stream.call_args.kwargs
  assert sent["customer_id"] == "1234567890"
  assert sent["query"].startswith(_QUERY)


def test_a_target_of_another_bidding_strategy_is_missing(service):
  batch = SearchGoogleAdsStreamResponse()
  target = "campaign.maximize_conversions.target_cpa_micros"
  batch.field_mask.paths.append(target)
  # This number has no presence of its own, only its parent does.
  for campaign in ({"maximize_conversions": {}}, {"manual_cpc": {}}):
    batch.results.append({"campaign": campaign})
  service.search_stream.side_effect = lambda **_: iter([batch])
  text = _ok(
      "gaql",
      customer_id="1",
      query=f"SELECT {target} FROM campaign",
      sql=f"SELECT COUNT(*) AS campaigns, COUNT({target}) AS targets FROM t",
  )
  assert text.splitlines()[-1] == "2,1"


def test_a_missing_number_is_not_a_zero(service):
  batch = SearchGoogleAdsStreamResponse()
  score = "ad_group_criterion.quality_info.quality_score"
  batch.field_mask.paths.extend([score, "metrics.clicks"])
  for quality_info in ({"quality_score": 8}, {}, None):
    batch.results.append(
        {
            "ad_group_criterion": {"quality_info": quality_info},
            "metrics": {"clicks": 0},
        }
    )
  service.search_stream.side_effect = lambda **_: iter([batch])
  query = f"SELECT {score}, metrics.clicks FROM keyword_view"
  text = _ok("gaql", customer_id="1", query=query)
  assert text.splitlines()[2:] == ["8,0", ",0", ",0"]
  text = _ok(
      "gaql",
      customer_id="1",
      query=query,
      sql=f"SELECT AVG({score}) AS score, AVG(metrics.clicks) AS clicks FROM t",
  )
  assert text.splitlines()[-1] == "8,0"


def test_an_empty_result_still_has_its_columns(service):
  service.search_stream.side_effect = lambda **_: iter(())
  text = _ok(
      "gaql", customer_id="1", query=_QUERY, sql="SELECT campaign.id FROM t"
  )
  assert text.splitlines()[-1] == "campaign.id"


def test_several_queries_keep_their_order_and_can_be_joined(service):
  batches = {"campaign": _batch(), "ad_group": _batch(((1, "Group", 40),))}
  service.search_stream.side_effect = lambda query, **_: iter(
      [batches[re.search(r"FROM (\w+)", query)[1]]]
  )
  second = "SELECT campaign.id, campaign.name, metrics.clicks FROM ad_group"
  text = _ok(
      "gaql",
      customer_id="1",
      query=[_QUERY, second],
      sql="SELECT a.campaign.name, b.campaign.name, a.metrics.clicks AS x"
      " FROM t1 a JOIN t2 b ON a.campaign.id = b.campaign.id",
  )
  names = re.findall(r"^r(\d+): (\d+) rows", text, re.M)
  assert [count for _, count in names] == ["2", "1", "1"]
  assert [int(name) for name, _ in names] == sorted(
      int(name) for name, _ in names
  )
  assert text.splitlines()[-1] == "Brand,Group,5"


def test_a_call_keeps_its_own_results_when_disk_is_short(service, monkeypatch):
  del service
  monkeypatch.setattr(tools.results, "_MAX_KEPT_BYTES", 1)
  sql = "SELECT COUNT(*) AS n FROM t1 JOIN t2 USING (campaign.id)"
  text = _ok("gaql", customer_id="1", query=[_QUERY, _QUERY], sql=sql)
  assert text.splitlines()[-1] == "2"
  text = _ok("gaql", customer_id="1", query=[_QUERY, _QUERY])
  assert text.count("1,Brand,5") == 2
  # The newest result is over the limit too, but can still be asked about.
  text = _ok("gaql", customer_id="1", query=_QUERY)
  text = _ok("gaql", sql=f"SELECT COUNT(*) AS n FROM {_name(text)}")
  assert text.splitlines()[-1] == "2"


def test_a_sql_mistake_does_not_cost_another_query(service):
  text = _error(
      "gaql", customer_id="1", query=_QUERY, sql="SELECT nope FROM t"
  )
  name = re.search(r"rows are kept as (r\d+)\.", text)[1]
  text = _ok("gaql", sql=f"SELECT SUM(metrics.clicks) AS n FROM {name}")
  assert text.splitlines()[-1] == "8"
  assert service.search_stream.call_count == 1


def test_a_retried_read_has_no_duplicate_rows(service):
  def broken_stream():
    yield _batch()
    raise _ads_error("INTERNAL_ERROR")

  service.search_stream.side_effect = [broken_stream(), iter([_batch()])]
  text = _ok("gaql", customer_id="1", query=_QUERY)
  assert re.search(r"r\d+: 2 rows", text)


@pytest.mark.parametrize("path", [None, "new folder/clicks.csv"])
def test_a_csv_file_outlives_the_session(service, tmp_path, monkeypatch, path):
  del service
  monkeypatch.setenv("GOOGLE_ADS_MCP_EXPORT_DIR", str(tmp_path))
  monkeypatch.setattr(tools.api.tempfile, "gettempdir", lambda: str(tmp_path))
  path = path and str(tmp_path / path)
  session = tools.Session()
  text, _ = tools.run(
      "gaql",
      {
          "customer_id": "1",
          "query": _QUERY,
          "sql": "SELECT campaign.name, metrics.clicks / 3 AS third FROM t",
          "csv": path or True,
      },
      session,
  )
  saved = text.rpartition("All rows: ")[2]
  assert path in (None, saved)
  del session
  gc.collect()
  with open(saved, encoding="utf-8", newline="") as file:
    rows = list(csv.reader(file))
  assert rows == [
      ["campaign.name", "third"],
      ["Brand", str(5 / 3)],
      ["Shoes", "1"],
  ]


@pytest.mark.parametrize(
    "path,expected",
    [
        ("taken.csv", "already exists. Use another name, or replace it"),
        ("../elsewhere.csv", "csv must be inside GOOGLE_ADS_MCP_EXPORT_DIR"),
    ],
)
def test_a_csv_path_is_checked_before_reading(
    service, tmp_path, monkeypatch, path, expected
):
  monkeypatch.setenv("GOOGLE_ADS_MCP_EXPORT_DIR", str(tmp_path))
  (tmp_path / "taken.csv").write_text("keep")
  text = _error(
      "gaql", customer_id="1", query=_QUERY, csv=str(tmp_path / path)
  )
  assert expected in text
  assert not service.search_stream.called
  assert (tmp_path / "taken.csv").read_text() == "keep"


def test_message_fields_hold_only_what_google_set(service):
  batch = SearchGoogleAdsStreamResponse()
  batch.field_mask.paths.extend(
      ["change_event.old_resource", "change_event.new_resource"]
  )
  batch.results.append(
      {
          "change_event": {
              "new_resource": {"campaign": {"target_roas": {"target_roas": 4}}}
          }
      }
  )
  service.search_stream.side_effect = lambda **_: iter([batch])
  text = _ok("gaql", customer_id="1", query=_QUERY)
  assert (
      text.splitlines()[-1]
      == ',"{""campaign"":{""target_roas"":{""target_roas"":4.0}}}"'
  )


@pytest.mark.parametrize(
    "dates,read,note",
    [
        ("'2026-01-01' AND '2026-03-10'", True, "so 2026-02-10 00:00:00 to"),
        ("'2025-01-01' AND '2025-02-01'", False, "Nothing was read"),
    ],
)
def test_old_change_events_are_explained(service, dates, read, note):
  query = (
      "SELECT change_event.change_date_time FROM change_event WHERE"
      f" change_event.change_date_time BETWEEN {dates} LIMIT 100"
  )
  with mock.patch.object(
      api,
      "get_account_calendar",
      return_value=(datetime.date(2026, 3, 11), "America/New_York"),
  ):
    text = _ok("gaql", customer_id="1", query=query)
  assert note in text
  assert service.search_stream.called is read


@pytest.mark.parametrize(
    "query,is_noted",
    [
        (
            "SELECT change_status.resource_type FROM change_status WHERE"
            " change_status.last_change_date_time DURING LAST_14_DAYS LIMIT 2",
            True,
        ),
        (
            "SELECT change_status.resource_type FROM change_status WHERE"
            " change_status.last_change_date_time DURING LAST_14_DAYS LIMIT 3",
            False,
        ),
        (
            "SELECT change_event.user_email FROM change_event WHERE"
            " change_event.change_date_time BETWEEN '2026-03-01' AND"
            " '2026-03-10' LIMIT 2",
            True,
        ),
        (f"{_QUERY} LIMIT 2", False),
    ],
)
def test_a_capped_change_history_says_so(service, query, is_noted):
  del service
  with mock.patch.object(
      api,
      "get_account_calendar",
      return_value=(datetime.date(2026, 3, 11), "America/New_York"),
  ):
    text = _ok("gaql", customer_id="1", query=query)
  assert ("probably incomplete" in text) is is_noted
  assert ("export_change_history_csv" in text) is is_noted


@pytest.mark.parametrize(
    "arguments,expected",
    [
        ({}, "Pass query, sql, or both"),
        ({"query": _QUERY}, "customer_id is required"),
        ({"customer_id": "abc", "query": _QUERY}, "must be numeric"),
        (
            {"customer_id": "1", "query": [_QUERY, _QUERY], "csv": True},
            "csv writes one result",
        ),
        ({"customer": "1", "query": _QUERY}, "Unknown: customer."),
    ],
)
def test_wrong_arguments_send_nothing(service, arguments, expected):
  assert expected in _error("gaql", **arguments)
  assert not service.search_stream.called


def test_messages_suggest_describe_for_field_names(service):
  longer_tools = {
      "get_reporting_view_doc",
      "get_resource_metadata",
      "search_google_ads_fields",
  }
  queries = [
      "SELECT campaign.id, segments.product_item_id FROM ad_schedule_view",
      "SELECT campaign.nam FROM campaign",
      "SELECT SUM(metrics.clicks) FROM campaign GROUP BY campaign.id",
      "SELECT campaign.id FROM campaign WHERE campaign.id = 1 OR 2 = 2",
  ]
  texts = [
      tools.run("gaql", {"customer_id": "1", "query": query}, _SESSION)[0]
      for query in queries
  ]
  for message in (
      "UNRECOGNIZED_FIELD Unrecognized field in the query: 'campaign.nam'",
      "PROHIBITED_RESOURCE_TYPE_IN_SELECT",
      "USER_PERMISSION_DENIED",
  ):
    service.search_stream.side_effect = _ads_error(message)
    texts.append(_error("gaql", customer_id="1", query=_QUERY))
  assert "describe" in texts[0]
  for text in texts:
    assert not set(re.findall(r"[a-z_]+", text)) & longer_tools, text


def test_mutate_checks_first_and_apply_sends_the_same_change_once(service):
  sent = []

  def record(request):
    sent.append(type(request).to_dict(request))
    return MutateGoogleAdsResponse(
        mutate_operation_responses=[
            {"campaign_result": {"resource_name": "customers/123/campaigns/1"}}
        ]
    )

  service.mutate.side_effect = record
  text = _ok("mutate", customer_id="123", operations=[_PAUSE])
  assert '"status": "PAUSED"' in text
  assert [request["validate_only"] for request in sent] == [True]

  # Whoever approves apply sees nothing but this line.
  change = _change(text)
  for detail in ("1 operation in 123", "customers/123/campaigns/1", "PAUSED"):
    assert detail in change
  other = change.replace("PAUSED", "ENABLED")
  assert change in _error("apply", change=other)
  assert change in _error("apply", change=change.split()[0])
  assert len(sent) == 1

  assert "customers/123/campaigns/1" in _ok("apply", change=f" {change}\n")
  assert sent[1] == {**sent[0], "validate_only": False}

  assert "already made" in _error("apply", change=change)
  assert len(sent) == 2


def test_the_line_of_a_change_shows_texts_as_they_are(service):
  service.mutate.return_value = MutateGoogleAdsResponse()
  headline = '{KeyWord:Shirts} 6" \\ more'
  create = {
      "ad": {"responsive_search_ad": {"headlines": [{"text": headline}]}}
  }
  text = _ok(
      "mutate",
      customer_id="123",
      operations=[{"ad_group_ad_operation": {"create": create}}],
  )
  assert f"headlines: [text: {headline}]" in _change(text)
  _ok("apply", change=_change(text))


def test_a_long_change_has_a_line_that_can_be_repeated(service):
  service.mutate.return_value = MutateGoogleAdsResponse()
  text = _ok("mutate", customer_id="123", operations=[_PAUSE] * 50)
  assert "50 operations in 123" in _change(text)
  assert len(_change(text)) < 310
  _ok("apply", change=_change(text))
  assert (
      len(service.mutate.call_args.kwargs["request"].mutate_operations) == 50
  )


def _partial_failure(*messages):
  """Returns a response that rejects the operations with a message."""
  errors = [
      GoogleAdsError(
          message=message,
          location={
              "field_path_elements": [
                  {"field_name": "mutate_operations", "index": index},
                  {"field_name": "campaign_operation"},
              ]
          },
      )
      for index, message in enumerate(messages)
      if message
  ]
  response = MutateGoogleAdsResponse()
  native = MutateGoogleAdsResponse.pb(response)
  native.partial_failure_error.message = "Multiple errors in 'details'."
  native.partial_failure_error.details.add().Pack(
      GoogleAdsFailure.pb(GoogleAdsFailure(errors=errors))
  )
  return response


def test_valid_operations_can_be_applied_without_the_rejected_ones(service):
  sent = []
  service.mutate.side_effect = lambda request: (
      sent.append((request.partial_failure, request.validate_only))
      or _partial_failure(None, "Budget too low")
  )
  text = _ok(
      "mutate", customer_id="1", operations=[_PAUSE] * 2, partial_failure=True
  )
  verdict = (
      "Google accepted 1 of 2 operations.\n"
      "Operation 2 was rejected: Budget too low"
  )
  assert text.startswith(verdict)
  assert "2 operations in 1, only those Google accepts:" in _change(text)
  assert f"Applied. {verdict}" in _ok("apply", change=_change(text))
  assert sent == [(True, True), (True, False)]


def test_nothing_is_held_when_every_operation_is_rejected(service):
  service.mutate.return_value = _partial_failure("Too low", "Too high")
  text = _error(
      "mutate", customer_id="1", operations=[_PAUSE] * 2, partial_failure=True
  )
  assert "Too low" in text and "Too high" in text
  assert not _SESSION.pending


def test_a_rejected_change_cannot_be_applied(service):
  service.mutate.side_effect = _ads_error("Budget too low")
  text = _error("mutate", customer_id="123", operations=[_PAUSE])
  assert "Budget too low" in text
  assert not _SESSION.pending


def test_an_expired_change_is_not_made(service, monkeypatch):
  service.mutate.return_value = MutateGoogleAdsResponse()
  text = _ok("mutate", customer_id="123", operations=[_PAUSE])
  later = tools.time.monotonic() + 31 * 60
  monkeypatch.setattr(tools.time, "monotonic", lambda: later)
  assert "expired" in _error("apply", change=_change(text))
  assert service.mutate.call_count == 1


@pytest.mark.parametrize("change", ["", "  ", "12345678", "12345678 pause it"])
def test_an_unknown_change_is_refused(service, change):
  assert "unknown" in _error("apply", change=change)
  assert not service.mock_calls


@pytest.mark.parametrize("through", ["mutate", "call"])
def test_a_lost_connection_during_apply_is_not_retried(
    service, monkeypatch, through
):
  monkeypatch.setattr(resources, "get_ads_client", api.get_ads_client)
  service.mutate.return_value = MutateGoogleAdsResponse()
  if through == "mutate":
    text = _ok("mutate", customer_id="123", operations=[_PAUSE])
  else:
    # The ready-made tool has to give the same warning.
    text = _ok(
        "call",
        method="mutate_ads_resources",
        customer_id="123",
        request={"operations": [_PAUSE]},
    )
  service.mutate.side_effect = google_exceptions.ServiceUnavailable("gone")
  change = _change(text)
  assert "may or may not have been made" in _error("apply", change=change)
  assert "already made" in _error("apply", change=change)
  assert service.mutate.call_count == 2


def test_call_turns_every_page_into_a_table(service):
  pages = [
      GenerateKeywordIdeaResponse(
          results=[
              {
                  "text": text,
                  "keyword_idea_metrics": {"avg_monthly_searches": volume},
              }
          ],
          next_page_token="more",
      )
      for text, volume in (("suit", 10), ("shirt", 30))
  ]
  service.generate_keyword_ideas.return_value = mock.Mock(pages=pages)
  text = _ok(
      "call",
      customer_id="123",
      method="KeywordPlanIdeaService.GenerateKeywordIdeas",
      request={"keyword_seed": {"keywords": ["suit"]}},
  )
  request = service.generate_keyword_ideas.call_args.kwargs["request"]
  assert request.customer_id == "123"
  text = _ok(
      "gaql",
      sql="SELECT SUM(keyword_idea_metrics.avg_monthly_searches) AS n"
      f" FROM {_name(text)}",
  )
  assert text.splitlines()[-1] == "40"


def test_call_without_an_account(service):
  service.list_accessible_customers.return_value = (
      ListAccessibleCustomersResponse(resource_names=["customers/1"])
  )
  text = _ok(
      "call", method="CustomerService.ListAccessibleCustomers", request={}
  )
  assert text.splitlines()[1:] == ["resource_names", "customers/1"]


def test_call_only_sends_a_write_after_apply(service):
  text = _ok(
      "call",
      customer_id="123",
      method="RecommendationService.DismissRecommendation",
      request={
          "operations": [{"resource_name": "customers/123/recommendations/1"}]
      },
  )
  assert "no way to check" in text
  assert not service.dismiss_recommendation.called
  assert "customers/123/recommendations/1" in _change(text)
  service.dismiss_recommendation.return_value = MutateGoogleAdsResponse()
  _ok("apply", change=_change(text))
  assert service.dismiss_recommendation.call_count == 1


@pytest.mark.parametrize(
    "method,items,request_fields",
    [
        (
            "add_shared_set_keywords",
            "keywords",
            {
                "shared_set_id": "9",
                "keywords": [{"text": "free shirt", "match_type": "EXACT"}],
            },
        ),
        (
            "ConversionUploadService.UploadClickConversions",
            "conversions",
            {"conversions": [{"gclid": "a"}], "partial_failure": True},
        ),
    ],
)
def test_a_cut_line_still_says_how_many_items_change(
    service, method, items, request_fields
):
  service.upload_click_conversions.return_value = (
      UploadClickConversionsResponse()
  )
  request_fields = {**request_fields, items: request_fields[items] * 100}
  text = _ok("call", customer_id="123", method=method, request=request_fields)
  change = _change(text)
  assert f"{method} (100 {items})" in change
  assert len(change) < 310


def test_a_cut_line_still_shows_which_file_is_replaced():
  query = f"SELECT {', '.join(['campaign.id'] * 40)} FROM campaign"
  text = _ok(
      "call",
      customer_id="1",
      method="export_gaql_csv",
      request={
          "query": query,
          "output_path": "/tmp/report.csv",
          "overwrite": True,
      },
  )
  assert "output_path: /tmp/report.csv" in _change(text)


def test_a_response_with_nothing_in_it_is_said_to_be_empty(service):
  service.generate_keyword_forecast_metrics.return_value = (
      GenerateKeywordForecastMetricsResponse(campaign_forecast_metrics={})
  )
  text = _ok(
      "call",
      customer_id="123",
      method="KeywordPlanIdeaService.GenerateKeywordForecastMetrics",
      request={},
  )
  assert text == "Google returned an empty response."


def test_apply_shows_why_google_rejected_every_operation(service):
  rejected = MutateGoogleAdsResponse(mutate_operation_responses=[{}, {}])
  native = MutateGoogleAdsResponse.pb(rejected)
  native.partial_failure_error.message = "Multiple errors in 'details'."
  native.partial_failure_error.details.add().Pack(
      GoogleAdsFailure.pb(
          GoogleAdsFailure(errors=[GoogleAdsError(message="Budget is shared")])
      )
  )
  service.mutate.side_effect = [MutateGoogleAdsResponse(), rejected]
  text = _ok(
      "mutate",
      customer_id="123",
      operations=[_PAUSE] * 2,
      partial_failure=True,
  )
  text = _ok("apply", change=_change(text))
  assert "Budget is shared" in text
  assert "mutate_operation_responses: 2, all empty." in text


def test_every_rejected_upload_row_is_readable(service):
  response = UploadClickConversionsResponse()
  native = UploadClickConversionsResponse.pb(response)
  native.partial_failure_error.message = "Multiple errors in 'details'."
  native.partial_failure_error.details.add().Pack(
      GoogleAdsFailure.pb(
          GoogleAdsFailure(
              errors=[
                  GoogleAdsError(message="Click too old"),
                  GoogleAdsError(message="Unknown click ID"),
              ]
          )
      )
  )
  service.upload_click_conversions.return_value = response
  text = _ok(
      "call",
      customer_id="123",
      method="ConversionUploadService.UploadClickConversions",
      request={"conversions": [{"gclid": "a"}], "partial_failure": True},
  )
  assert "Click too old" in text and "Unknown click ID" in text


@pytest.mark.parametrize(
    "method,attribute,request_fields",
    [
        (
            "ConversionUploadService.UploadClickConversions",
            "upload_click_conversions",
            {"conversions": [{"gclid": "a"}], "partial_failure": True},
        ),
        (
            "SmartCampaignSettingService.GeneratePMaxDraftCampaign",
            "generate_p_max_draft_campaign",
            {"resource_name": "customers/123/smartCampaignSettings/1"},
        ),
    ],
)
def test_call_validates_a_write_when_google_can(
    service, method, attribute, request_fields
):
  validated = []
  getattr(service, attribute).side_effect = lambda request: (
      validated.append(request.validate_only) or MutateGoogleAdsResponse()
  )
  text = _ok("call", customer_id="123", method=method, request=request_fields)
  assert validated == [True]
  _ok("apply", change=_change(text))
  assert validated == [True, False]


@pytest.mark.parametrize(
    "method,expected",
    [
        ("CustomerService.CreateCustomerClient", "not available here"),
        ("CampaignService.MutateCampaigns", "mutate to change resources"),
        ("GoogleAdsService.Mutate", "mutate to change resources"),
        ("GoogleAdsService.SearchGoogleAds", "Use gaql to read"),
        (
            "CustomerUserAccessService.MutateCustomerUserAccess",
            "mutate to change resources",
        ),
        ("KeywordPlanIdeaService.Nope", "does not exist"),
        ("os.system", "does not exist"),
        ("__import__", "There is no tool"),
    ],
)
def test_call_refuses_other_methods(service, method, expected):
  assert expected in _error("call", customer_id="1", method=method, request={})
  assert not service.mock_calls


def test_an_unexpected_failure_still_answers(service):
  service.search_stream.side_effect = ZeroDivisionError("bug")
  assert _error("gaql", customer_id="1", query=_QUERY) == (
      "ZeroDivisionError: bug"
  )
