"""Tests for the five-tool server's stdio loop."""

import asyncio
import glob
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time

from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS
import mcp.types
import pytest

from ads_mcp.compact import definitions
from ads_mcp.compact import library
from ads_mcp.compact import server

_ENVIRONMENT = {**os.environ, "GOOGLE_ADS_CREDENTIALS": "/nonexistent"}


def _serve(*messages) -> list[dict]:
  replies = []
  lines = [
      message if isinstance(message, bytes) else json.dumps(message).encode()
      for message in messages
  ]
  server.serve(lines, lambda text: replies.append(json.loads(text)))
  return replies


def _request(method, request_id=1, **params):
  return {
      "jsonrpc": "2.0",
      "id": request_id,
      "method": method,
      "params": params,
  }


def test_official_client_can_connect_list_and_call():
  async def check():
    transport = StdioTransport(
        command=sys.executable,
        args=["-m", "ads_mcp.stdio"],
        env=_ENVIRONMENT,
        cwd=os.getcwd(),
    )
    async with Client(transport) as client:
      instructions = client.initialize_result.instructions
      tools = await client.list_tools()
      answers = await asyncio.gather(
          *(
              client.call_tool("gaql", {"sql": f"SELECT {number} AS n"})
              for number in range(5)
          )
      )
      failed = await client.call_tool("gaql", {}, raise_on_error=False)
      resources = await client.list_resources()
      templates = await client.list_resource_templates()
      (view,) = await client.read_resource("resource://views/campaign")
      (guide,) = await client.read_resource(resources[2].uri)
    assert [str(resource.uri) for resource in resources] == [
        resource["uri"] for resource in definitions.RESOURCES
    ]
    assert len(templates) == 1
    assert view.text.startswith("display_name: Campaign")
    assert "principles:" in guide.text
    assert instructions == definitions.INSTRUCTIONS
    assert [tool.name for tool in tools] == [
        "gaql",
        "describe",
        "call",
        "mutate",
        "apply",
    ]
    assert [answer.content[0].text.split("\n")[2] for answer in answers] == [
        str(number) for number in range(5)
    ]
    assert failed.is_error

  asyncio.run(check())


def test_resources_are_those_of_the_legacy_server():
  def shown(components):
    return [
        component.model_dump(mode="json", exclude_none=True, exclude={"meta"})
        for component in components
    ]

  async def list_all():
    resources = await library.SERVER.list_resources()
    templates = await library.SERVER.list_resource_templates()
    return (
        shown(resource.to_mcp_resource() for resource in resources),
        shown(template.to_mcp_template() for template in templates),
    )

  assert asyncio.run(list_all()) == (
      definitions.RESOURCES,
      definitions.RESOURCE_TEMPLATES,
  )


@pytest.mark.parametrize(
    "method,params",
    [
        ("resources/read", {"uri": "resource://nope"}),
        ("tools/call", {"name": "nope"}),
    ],
)
def test_a_failed_request_is_still_answered(method, params):
  replies = []
  answered = threading.Event()

  def write(text):
    replies.append(json.loads(text))
    answered.set()

  server.serve([json.dumps(_request(method, **params)).encode()], write)
  assert answered.wait(20)
  assert "nope" in replies[0]["error"]["message"]


def test_diagnostics_name_the_ready_made_tool_that_ran():
  request = _request(
      "tools/call", name="call", arguments={"method": "get_gaql_doc"}
  )
  with subprocess.Popen(
      [sys.executable, "-m", "ads_mcp.stdio"],
      stdin=subprocess.PIPE,
      stdout=subprocess.PIPE,
      stderr=subprocess.PIPE,
      env={**_ENVIRONMENT, "GOOGLE_ADS_MCP_DIAGNOSTICS": "1"},
  ) as process:
    process.stdin.write(json.dumps(request).encode() + b"\n")
    process.stdin.flush()
    process.stdout.readline()
    _, records = process.communicate(timeout=20)
  assert b"server_start transport=stdio" in records
  assert b"call_start id=" in records and b"tool=get_gaql_doc" in records


def test_only_apply_is_marked_as_changing_the_account():
  changing = [
      tool["name"]
      for tool in definitions.TOOLS
      if not tool["annotations"]["readOnlyHint"]
  ]
  assert changing == ["apply"]


def test_instructions_fit_claude_code():
  assert len(definitions.INSTRUCTIONS) <= 2048


def test_an_unused_server_loads_no_sdk():
  script = """
import json, sys
from ads_mcp.compact import server
lines = [json.dumps({"id": 1, "method": method}).encode()
         for method in ("initialize", "tools/list", "ping")]
server.serve(lines, lambda text: None)
heavy = {"google", "grpc", "fastmcp", "mcp", "pydantic", "yaml", "sqlite3"}
print(sorted(heavy & {name.partition(".")[0] for name in sys.modules}))
"""
  output = subprocess.run(
      [sys.executable, "-c", script],
      check=True,
      capture_output=True,
      text=True,
  ).stdout
  assert output.strip() == "[]"


def test_supports_every_protocol_version_the_sdk_supports():
  assert set(server.PROTOCOL_VERSIONS) == set(SUPPORTED_PROTOCOL_VERSIONS)
  assert server.PROTOCOL_VERSIONS[0] == mcp.types.LATEST_PROTOCOL_VERSION


@pytest.mark.parametrize(
    "requested,answered",
    [
        ("2025-03-26", "2025-03-26"),
        ("1999-01-01", server.PROTOCOL_VERSIONS[0]),
    ],
)
def test_protocol_version_negotiation(requested, answered):
  (reply,) = _serve(_request("initialize", protocolVersion=requested))
  assert reply["result"]["protocolVersion"] == answered


def test_bad_input_does_not_stop_the_server():
  replies = _serve(
      b"{not json",
      b"\n",
      b"null",
      [_request("ping", 8)],
      {"method": "notifications/cancelled"},
      {"jsonrpc": "2.0", "method": "notifications/initialized"},
      {"jsonrpc": "2.0", "id": 9, "result": {}},
      _request("prompts/list", 2),
      _request("ping", 3),
  )
  assert [reply["id"] for reply in replies] == [None, None, None, 2, 3]
  codes = [reply["error"]["code"] for reply in replies[:-1]]
  assert codes == [-32700, -32600, -32600, -32601]
  assert replies[-1]["result"] == {}


def test_a_running_call_blocks_nothing_and_can_be_cancelled(monkeypatch):
  release = threading.Event()
  finished = threading.Semaphore(0)

  def slow_call(name, arguments):
    del arguments
    release.wait(10)
    finished.release()
    return {"content": [], "isError": False, "name": name}

  monkeypatch.setattr(server, "_call_tool", slow_call)
  replies = []
  written = threading.Semaphore(0)

  def write(text):
    replies.append(json.loads(text))
    written.release()

  lines = [
      _request("tools/call", 1, name="kept"),
      _request("tools/call", 2, name="cancelled"),
      _request("ping", 3),
      {"method": "notifications/cancelled", "params": {"requestId": 2}},
  ]
  server.serve((json.dumps(line).encode() for line in lines), write)
  assert [reply["id"] for reply in replies] == [3]
  release.set()
  for _ in range(2):
    assert finished.acquire(timeout=10)
  assert written.acquire(timeout=10) and written.acquire(timeout=10)
  assert not written.acquire(timeout=0.2)
  assert [reply["id"] for reply in replies] == [3, 1]


# A server whose reads from Google never finish.
_STUCK_SERVER = """
import time
from ads_mcp.compact import server
from ads_mcp.tools import api
api.iter_gaql_batches = lambda *_: iter(lambda: time.sleep(600), 0)
server.main()
"""


@pytest.mark.parametrize("stop", ["close", "SIGTERM", "claude"])
def test_stopping_deletes_saved_results_during_a_read(stop):
  with subprocess.Popen(
      [sys.executable, "-c", _STUCK_SERVER],
      stdin=subprocess.PIPE,
      stdout=subprocess.PIPE,
      stderr=subprocess.DEVNULL,
      env=_ENVIRONMENT,
  ) as process:

    def send(**arguments):
      message = _request("tools/call", name="gaql", arguments=arguments)
      process.stdin.write(json.dumps(message).encode() + b"\n")
      process.stdin.flush()

    send(sql="SELECT 1 AS n")
    process.stdout.readline()
    folders = os.path.join(
        tempfile.gettempdir(), f"google_ads_mcp_session_{process.pid}_*"
    )
    assert glob.glob(folders)
    send(customer_id="1", query="SELECT campaign.id FROM campaign")
    time.sleep(0.5)
    if stop == "close":
      process.stdin.close()
    elif stop == "SIGTERM":
      process.send_signal(signal.SIGTERM)
    else:
      # Claude Code's sequence. The second signal must not stop the cleanup.
      for _ in range(20):
        process.send_signal(signal.SIGINT)
        process.send_signal(signal.SIGTERM)
    assert process.wait(timeout=20) == 0
  assert not glob.glob(folders)
