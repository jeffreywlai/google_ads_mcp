"""Stdio loop of the five-tool server.

Most sessions start this server and never use it. The loop therefore needs only
the standard library, and the Google Ads SDK loads on the first tool call.
"""

from collections.abc import Callable
from collections.abc import Iterable
import json
import os
import signal
import sys
import threading
from typing import Any

from ads_mcp.api_version import API_RELEASE
from ads_mcp.compact import definitions

# Newest first. Tool-only servers behave the same in all of these.
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
_PARSE_ERROR = -32700
_METHOD_NOT_FOUND = -32601
_STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM)


def _call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
  from ads_mcp.compact import tools  # pylint: disable=import-outside-toplevel

  text, is_error = tools.run(name, arguments)
  return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _result(method: str, params: dict[str, Any]) -> dict[str, Any] | None:
  """Returns the result for one request, or None for an unknown method."""
  if method == "initialize":
    requested = params.get("protocolVersion")
    return {
        "protocolVersion": requested
        if requested in PROTOCOL_VERSIONS
        else PROTOCOL_VERSIONS[0],
        "capabilities": {"tools": {}},
        "serverInfo": {"name": "Google Ads API", "version": API_RELEASE},
        "instructions": definitions.INSTRUCTIONS,
    }
  if method == "tools/list":
    return {"tools": definitions.TOOLS}
  if method == "tools/call":
    return _call_tool(params["name"], params.get("arguments") or {})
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
    result = _result(request["method"], request.get("params") or {})
    if request["id"] in cancelled:
      cancelled.discard(request["id"])
    elif result is None:
      error = {"code": _METHOD_NOT_FOUND, "message": "Method not found"}
      send({"id": request["id"], "error": error})
    else:
      send({"id": request["id"], "result": result})

  for line in lines:
    if not line.strip():
      continue
    try:
      message = json.loads(line)
    except ValueError:
      error = {"code": _PARSE_ERROR, "message": "Parse error"}
      send({"id": None, "error": error})
      continue
    if message.get("method") == "notifications/cancelled":
      cancelled.add(message["params"]["requestId"])
    elif "id" not in message or "method" not in message:
      continue
    elif message["method"] == "tools/call":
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
  output = sys.stdout
  # A stray print from a library would corrupt the protocol stream.
  sys.stdout = sys.stderr

  def write(text: str) -> None:
    output.write(text)
    output.flush()

  for signal_number in _STOP_SIGNALS:
    signal.signal(signal_number, _stop)
  serve(sys.stdin.buffer, write)
  _stop()
