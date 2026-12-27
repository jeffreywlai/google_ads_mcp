"""Tests for reading, calling and changing things through the five tools."""

import datetime
import re
from unittest import mock

from google.ads.googleads.errors import GoogleAdsException
from google.ads.googleads.v25.errors.types.errors import GoogleAdsError
from google.ads.googleads.v25.errors.types.errors import GoogleAdsFailure
from google.ads.googleads.v25.services.types.conversion_upload_service import UploadClickConversionsResponse
from google.ads.googleads.v25.services.types.customer_service import ListAccessibleCustomersResponse
from google.ads.googleads.v25.services.types.google_ads_service import MutateGoogleAdsResponse
from google.ads.googleads.v25.services.types.google_ads_service import SearchGoogleAdsStreamResponse
from google.ads.googleads.v25.services.types.keyword_plan_idea_service import GenerateKeywordIdeaResponse
from google.api_core import exceptions as google_exceptions
import pytest

from ads_mcp import registry  # pylint: disable=unused-import
from ads_mcp.compact import tools
from ads_mcp.coordinator import mcp_server
from ads_mcp.tools import api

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
def forget_state():
  yield
  tools._PENDING.clear()  # pylint: disable=protected-access
  tools.results._KEPT.clear()  # pylint: disable=protected-access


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
  text, is_error = tools.run(name, arguments)
  assert not is_error, text
  return text


def _error(name, **arguments) -> str:
  text, is_error = tools.run(name, arguments)
  assert is_error, text
  return text


def _token(text) -> str:
  return re.search(r"token (\w+)\.", text)[1]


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


def test_csv_writes_every_row(service):
  del service
  text = _ok("gaql", customer_id="1", query=_QUERY, csv=True)
  with open(text.rpartition("All rows: ")[2], encoding="utf-8") as file:
    assert len(file.readlines()) == 3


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


def test_messages_never_name_tools_this_server_lacks(service):
  provider = mcp_server._local_provider  # pylint: disable=protected-access
  other_tools = {
      component.name
      for key, component in provider._components.items()  # pylint: disable=protected-access
      if key.startswith("tool:")
  }
  assert "get_reporting_view_doc" in other_tools
  queries = [
      "SELECT campaign.id, segments.product_item_id FROM ad_schedule_view",
      "SELECT campaign.nam FROM campaign",
      "SELECT SUM(metrics.clicks) FROM campaign GROUP BY campaign.id",
      "SELECT campaign.id FROM campaign WHERE campaign.id = 1 OR 2 = 2",
      "SELECT customer_lifecycle_goal.id FROM customer_lifecycle_goal",
      "SELECT change_event.user_email FROM change_event LIMIT 5",
      "SELECT change_event.user_email FROM change_event WHERE"
      " change_event.change_date_time > '2026-01-01' LIMIT 5",
  ]
  texts = [
      tools.run("gaql", {"customer_id": "1", "query": query})[0]
      for query in queries
  ]
  for message in (
      "UNRECOGNIZED_FIELD Unrecognized field in the query: 'campaign.nam'",
      "PROHIBITED_RESOURCE_TYPE_IN_SELECT",
      "USER_PERMISSION_DENIED",
  ):
    service.search_stream.side_effect = _ads_error(message)
    texts.append(_error("gaql", customer_id="1", query=_QUERY))
  for text in texts:
    assert not set(re.findall(r"[a-z_]+", text)) & other_tools, text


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

  assert "customers/123/campaigns/1" in _ok("apply", token=_token(text))
  assert sent[1] == {**sent[0], "validate_only": False}

  assert "already used" in _error("apply", token=_token(text))
  assert len(sent) == 2


def test_a_rejected_change_cannot_be_applied(service):
  service.mutate.side_effect = _ads_error("Budget too low")
  text = _error("mutate", customer_id="123", operations=[_PAUSE])
  assert "Budget too low" in text
  assert not tools._PENDING  # pylint: disable=protected-access


def test_an_expired_token_changes_nothing(service, monkeypatch):
  service.mutate.return_value = MutateGoogleAdsResponse()
  text = _ok("mutate", customer_id="123", operations=[_PAUSE])
  later = tools.time.monotonic() + 31 * 60
  monkeypatch.setattr(tools.time, "monotonic", lambda: later)
  assert "expired" in _error("apply", token=_token(text))
  assert service.mutate.call_count == 1


def test_a_lost_connection_during_apply_is_not_retried(service):
  service.mutate.return_value = MutateGoogleAdsResponse()
  token = _token(_ok("mutate", customer_id="123", operations=[_PAUSE]))
  service.mutate.side_effect = google_exceptions.ServiceUnavailable("gone")
  assert "may or may not have been made" in _error("apply", token=token)
  assert "already used" in _error("apply", token=token)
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
  service.dismiss_recommendation.return_value = MutateGoogleAdsResponse()
  _ok("apply", token=_token(text))
  assert service.dismiss_recommendation.call_count == 1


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
  _ok("apply", token=_token(text))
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
