"""Stdio loop of the five-tool server.

Most sessions start this server and never use it. The loop therefore answers
what a client asks at the start from plain data. The Google Ads SDK loads on
the first tool call.
"""

from collections.abc import Callable
from collections.abc import Iterable
import functools
import json
import os
import signal
import sys
import threading
import traceback
from typing import Any

from ads_mcp.api_version import API_RELEASE
from ads_mcp.compact import definitions

# Newest first. Tool-only servers behave the same in all of these.
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
_PARSE_ERROR = -32700
_INVALID_REQUEST = -32600
_METHOD_NOT_FOUND = -32601
_INTERNAL_ERROR = -32603
_STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM)
# These can take long, so they must not hold up other messages.
_SLOW_METHODS = ("tools/call", "resources/read")
_LOADING = threading.Lock()

# pylint: disable=import-outside-toplevel


@functools.cache
def _load() -> Any:
  """Loads the Google Ads SDK and the tools."""
  from ads_mcp import diagnostics
  from ads_mcp.compact import app
  from ads_mcp.compact import tools
  from ads_mcp.scripts import generate_views

  generate_views.refresh_view_docs_for_startup()
  session = tools.Session()
  server = app.build(lambda: session)
  diagnostics.enable_diagnostics(server, "stdio")
  return server


def _server() -> Any:
  with _LOADING:
    return _load()


def _call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
  import asyncio

  result = asyncio.run(_server().call_tool(name, arguments))
  return {
      "content": [
          {"type": "text", "text": block.text} for block in result.content
      ],
      "isError": result.is_error,
  }


def _read_resource(uri: str) -> dict[str, Any]:
  import asyncio

  result = asyncio.run(_server().read_resource(uri)).to_mcp_result(uri)
  return result.model_dump(mode="json", by_alias=True, exclude_none=True)


def _result(method: str, params: dict[str, Any]) -> dict[str, Any] | None:
  """Returns the result for one request, or None for an unknown method."""
  if method == "initialize":
    requested = params.get("protocolVersion")
    return {
        "protocolVersion": requested
        if requested in PROTOCOL_VERSIONS
        else PROTOCOL_VERSIONS[0],
        "capabilities": {"tools": {}, "resources": {}},
        "serverInfo": {"name": "Google Ads API", "version": API_RELEASE},
        "instructions": definitions.INSTRUCTIONS,
    }
  if method == "tools/list":
    return {"tools": definitions.TOOLS}
  if method == "tools/call":
    return _call_tool(params["name"], params.get("arguments") or {})
  if method == "resources/list":
    return {"resources": definitions.RESOURCES}
  if method == "resources/templates/list":
    return {"resourceTemplates": definitions.RESOURCE_TEMPLATES}
  if method == "resources/read":
    return _read_resource(params["uri"])
  if method == "ping":
    return {}
  return None


def serve(lines: Iterable[bytes], write: Callable[[str], None]) -> None:
  """Answers JSON-RPC messages until the client closes the connection."""
  write_lock = threading.Lock()
  cancelled = set()

  def send(message: dict[str, Any]) -> None:
    text = json.dumps({"jsonrpc": "2.0", **message}, separators=(",", ":"))
    with write_lock:
      write(text + "\n")

  def answer(request: dict[str, Any]) -> None:
    try:
      result = _result(request["method"], request.get("params") or {})
      reply = {"result": result}
      if result is None:
        reply = {
            "error": {"code": _METHOD_NOT_FOUND, "message": "Method not found"}
        }
    except Exception as exc:  # pylint: disable=broad-exception-caught
      # The client waits for an answer, so a failure must still produce one.
      traceback.print_exc()
      message = f"{type(exc).__name__}: {exc}"
      reply = {"error": {"code": _INTERNAL_ERROR, "message": message}}
    if request["id"] in cancelled:
      cancelled.discard(request["id"])
    else:
      send({"id": request["id"], **reply})

  for line in lines:
    if not line.strip():
      continue
    try:
      message = json.loads(line)
    except ValueError:
      error = {"code": _PARSE_ERROR, "message": "Parse error"}
      send({"id": None, "error": error})
      continue
    if not isinstance(message, dict):
      error = {"code": _INVALID_REQUEST, "message": "Invalid Request"}
      send({"id": None, "error": error})
      continue
    if message.get("method") == "notifications/cancelled":
      cancelled.add((message.get("params") or {}).get("requestId"))
    elif "id" not in message or "method" not in message:
      continue
    elif message["method"] in _SLOW_METHODS:
      # Daemon threads let the process exit while a long read is running.
      threading.Thread(target=answer, args=(message,), daemon=True).start()
    else:
      answer(message)


def _stop(*_: Any) -> None:
  """Deletes saved results and exits without waiting for running reads.

  Claude Code sends SIGINT, SIGTERM a tenth of a second later, then kills.
  """
  for signal_number in _STOP_SIGNALS:
    signal.signal(signal_number, signal.SIG_IGN)
  try:
    if results := sys.modules.get("ads_mcp.compact.results"):
      results.delete_all()
  finally:
    os._exit(0)  # pylint: disable=protected-access


def main() -> None:
  """Runs the server on stdin and stdout."""
  import dotenv

  dotenv.load_dotenv()
  output = sys.stdout
  # A stray print from a library would corrupt the protocol stream.
  sys.stdout = sys.stderr

  def write(text: str) -> None:
    output.write(text)
    output.flush()

  for signal_number in _STOP_SIGNALS:
    signal.signal(signal_number, _stop)
  if os.getenv("GOOGLE_ADS_MCP_DIAGNOSTICS") == "1":
    _server()  # Records of a connection problem begin with the start.
  serve(sys.stdin.buffer, write)
  _stop()
