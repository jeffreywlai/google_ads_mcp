"""Nothing the legacy server can do may be missing from the five tools."""

import asyncio
import json
import re
from unittest import mock

import pytest

from ads_mcp.compact import app
from ads_mcp.compact import describe
from ads_mcp.compact import library
from ads_mcp.compact import results
from ads_mcp.compact import tools
from ads_mcp.coordinator import mcp_server
from ads_mcp.tooling import CONTROL_TAG
from ads_mcp.tooling import MUTATE_TAG
from ads_mcp.tools import _gaql
from ads_mcp.tools import api

_ALL_TOOLS = {
    tool.name: tool
    for tool in asyncio.run(mcp_server.local_provider.list_tools())
}
_SESSION = tools.Session()


def _run(name, **arguments) -> tuple[str, bool]:
  return tools.run(name, arguments, _SESSION)


def _ok(name, **arguments) -> str:
  text, is_error = _run(name, **arguments)
  assert not is_error, text
  return text


def _error(name, **arguments) -> str:
  text, is_error = _run(name, **arguments)
  assert is_error, text
  return text


def _change(text) -> str:
  """Returns the line that a held change is applied with."""
  return text.splitlines()[-1]


def _example(schema):
  """Returns a value of the type that a JSON schema asks for."""
  schema = schema.get("anyOf", [schema])[0]
  return {
      "string": "1",
      "integer": 1,
      "boolean": True,
      "array": [_example(schema["items"])] if "items" in schema else [],
      "object": {},
  }[schema["type"]]


def _example_arguments(tool):
  properties = tool.parameters["properties"]
  return {
      name: _example(properties[name])
      for name in tool.parameters.get("required", [])
  }


@pytest.mark.parametrize("name", _ALL_TOOLS)
def test_every_tool_runs_and_changes_nothing_before_apply(name, monkeypatch):
  ran = []
  monkeypatch.setattr(
      library, "run", lambda *run: ran.append(run) or "the tool's reply"
  )
  tool = _ALL_TOOLS[name]
  arguments = _example_arguments(tool)
  text = _ok("call", method=name, request=arguments)

  if CONTROL_TAG in tool.tags:
    assert "Every change waits for apply" in text
    return
  if MUTATE_TAG not in tool.tags:
    assert text == "the tool's reply"
    assert ran == [(name, arguments)]
    return
  checks = [
      check
      for check in ("validate_only", "dry_run")
      if check in tool.parameters["properties"]
  ]
  assert ran == [(name, {**arguments, check: True}) for check in checks]
  ran.clear()
  assert _ok("apply", change=_change(text)) == "the tool's reply"
  assert ran == [(name, {**arguments, **dict.fromkeys(checks, False)})]


def test_tools_that_only_check_by_default_are_known():
  """A new kind of check-only argument has to be sent by call as well."""
  optional_checks = {
      argument
      for tool in _ALL_TOOLS.values()
      if MUTATE_TAG in tool.tags
      for argument, schema in tool.parameters["properties"].items()
      if schema.get("type") == "boolean" and schema.get("default") is True
  }
  assert optional_checks == {"validate_only", "dry_run", "partial_failure"}


@pytest.mark.parametrize("name", _ALL_TOOLS)
def test_describe_shows_every_tool_as_the_full_server_does(name):
  tool = _ALL_TOOLS[name]
  text = _ok("describe", names=[name])
  assert tool.description in text
  for argument in tool.parameters["properties"]:
    assert f'"{argument}"' in text
  if CONTROL_TAG not in tool.tags:
    assert name in re.findall(r"\w+", _ok("describe"))


def test_no_tool_hides_another_name_from_describe():
  other_names = {
      *_gaql._load_field_metadata(),  # pylint: disable=protected-access
      *describe._resources(),  # pylint: disable=protected-access
      *describe._operations(),  # pylint: disable=protected-access
  }
  assert not other_names & _ALL_TOOLS.keys()


@pytest.mark.parametrize(
    "name,arguments",
    [
        ("get_gaql_doc", {}),
        ("get_tool_guide", {"topic": "video"}),
        ("get_resource_mutation_schema", {"operation_type": "ad_operation"}),
        ("get_resource_mutation_schema", {"operation_type": "nope"}),
        (
            "execute_gaql",
            {"customer_id": "1", "query": "SELECT", "max_rows": 0},
        ),
    ],
)
def test_replies_are_those_of_the_full_server(name, arguments):
  async def ask_full_server():
    try:
      result = await mcp_server.call_tool(name, arguments)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      return str(exc), True
    return result.content[0].text, False

  def without_token(reply):
    text, is_error = reply
    return re.sub(r"snapshot-v1:\w+", "", text), is_error

  reply = _run("call", method=name, request=arguments)
  assert without_token(reply) == without_token(asyncio.run(ask_full_server()))


def test_a_reply_can_name_the_next_tool_to_call(tmp_path, monkeypatch):
  monkeypatch.setenv("GOOGLE_ADS_MCP_EXPORT_DIR", str(tmp_path))
  reply = json.loads(
      _ok(
          "call",
          method="get_resource_mutation_schema",
          request={"operation_type": "ad_operation"},
      )
  )
  following = reply["full_materialized_response_export"]["export_call"]
  file = tmp_path / "new folder" / "schema.csv"
  _ok(
      "call",
      method=following["tool"],
      request={**following["arguments"], "output_path": str(file)},
  )
  assert "responsive_search_ad" in file.read_text()


def test_a_change_is_sent_once_and_only_after_apply():
  service = mock.Mock()
  service.campaign_path = "customers/{}/campaigns/{}".format
  service.mutate_campaigns.return_value.results = [
      mock.Mock(resource_name="customers/123/campaigns/5")
  ]
  client = mock.Mock()
  client.get_service.return_value = service
  with (
      mock.patch.object(api, "get_ads_client", return_value=client),
      mock.patch(
          "ads_mcp.tools.campaigns.get_ads_client", return_value=client
      ),
  ):
    text = _ok(
        "call",
        method="set_campaign_status",
        customer_id="1-2-3",
        request={"campaign_id": "5", "status": "PAUSED"},
    )
    assert not service.mock_calls
    change = _change(text)
    # Whoever approves apply sees nothing but this line.
    for detail in ("set_campaign_status", "campaign_id: 5", "PAUSED", "123"):
      assert detail in change
    assert "customers/123/campaigns/5" in _ok("apply", change=change)
    assert "already made" in _error("apply", change=change)
  assert service.mutate_campaigns.call_count == 1


@pytest.mark.parametrize(
    "request_,expected",
    [
        ({"campaign_id": "5"}, "status: Missing required argument"),
        ({"campaign_id": "5", "status": "PAUSED", "x": 1}, "x: Unexpected"),
        (
            {"campaign_id": "5", "status": "PAUSED", "customer_id": "9"},
            "request.customer_id must match customer_id",
        ),
    ],
)
def test_wrong_arguments_are_never_held(request_, expected):
  _SESSION.pending.clear()
  text = _error(
      "call",
      method="set_campaign_status",
      customer_id="123",
      request=request_,
  )
  assert expected in text
  assert not _SESSION.pending


def test_a_failed_check_is_not_held(monkeypatch):
  _SESSION.pending.clear()
  monkeypatch.setattr(
      library, "run", mock.Mock(side_effect=library.ToolError("too low"))
  )
  text = _error(
      "call",
      method="mutate_goals",
      customer_id="1",
      request={"operations": []},
  )
  assert text == "too low"
  assert not _SESSION.pending


def test_replacing_a_file_waits_for_apply(tmp_path, monkeypatch):
  monkeypatch.setenv("GOOGLE_ADS_MCP_EXPORT_DIR", str(tmp_path))
  file = tmp_path / "clicks.csv"
  file.write_text("old")
  rows = [{"campaign.id": 1}]
  request = {
      "query": "SELECT campaign.id FROM campaign",
      "output_path": str(file),
  }
  with mock.patch.object(api, "run_gaql_query", return_value=rows) as query:
    refused = _error(
        "call", method="export_gaql_csv", customer_id="1", request=request
    )
    assert "already exists" in refused
    text = _ok(
        "call",
        method="export_gaql_csv",
        customer_id="1",
        request={**request, "overwrite": True},
    )
    assert not query.called and file.read_text() == "old"
    _ok("apply", change=_change(text))
  assert file.read_text().split() == ["campaign.id", "1"]


def test_what_tools_capture_is_deleted_with_the_server():
  app.build(tools.Session)
  snapshot = api._build_spooled_gaql_snapshot(  # pylint: disable=protected-access
      "SELECT campaign.id FROM campaign",
      "1",
      None,
      None,
      source_rows=[{"campaign.id": 1}],
  )
  assert snapshot.file_path.startswith(results.FOLDER)


def test_words_find_a_tool_and_never_ask_to_unlock():
  text = _ok("describe", names=["upload a local video file"])
  first = text.splitlines()[1]
  assert first.startswith("upload_youtube_video(file_path, title, ")
  assert "changes the account" in first
  assert "lock" not in text


@pytest.mark.parametrize("name", library.names())
def test_every_tool_is_found_by_its_own_description(name):
  summary = library.find(name).description.split(".")[0]
  assert f"\n{name}(" in _ok("describe", names=[summary])


@pytest.mark.parametrize(
    "words,name",
    [
        ("add keywords to a shared negative list", "add_shared_set_keywords"),
        ("create a new negative keyword list", "create_shared_set"),
        ("attach a negative list", "attach_shared_set_to_campaign"),
        ("remove keywords from a shared list", "remove_shared_set_keywords"),
    ],
)
def test_a_list_can_be_changed_and_not_only_listed(words, name):
  assert f"\n{name}(" in _ok("describe", names=[words])


def test_an_unknown_tool_points_to_the_search():
  assert "few words" in _error("call", method="list_everything")
