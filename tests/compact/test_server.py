"""Tests for the five-tool server's stdio loop."""

import asyncio
import json
import os
import signal
import subprocess
import sys
import threading
import time

from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS
import mcp.types
import pytest

from ads_mcp.compact import definitions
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
        args=["-m", "ads_mcp.compact"],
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
      {"jsonrpc": "2.0", "method": "notifications/initialized"},
      {"jsonrpc": "2.0", "id": 9, "result": {}},
      _request("resources/list", 2),
      _request("ping", 3),
  )
  assert [reply["id"] for reply in replies] == [None, 2, 3]
  assert replies[0]["error"]["code"] == -32700
  assert replies[1]["error"]["code"] == -32601
  assert replies[2]["result"] == {}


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

    send(sql="SELECT 1 AS n", csv=True)
    text = json.loads(process.stdout.readline())["result"]["content"][0][
        "text"
    ]
    path = text.rpartition("All rows: ")[2]
    assert os.path.exists(path)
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
  assert not os.path.exists(os.path.dirname(path))
