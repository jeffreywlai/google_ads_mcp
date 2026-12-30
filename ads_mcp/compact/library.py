"""The ready-made tools, which call runs and describe explains by name."""

import asyncio
from collections.abc import Coroutine
import functools
import json
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.exceptions import ValidationError
from fastmcp.tools.tool import Tool
from fastmcp.tools.tool import ToolResult

from ads_mcp import registry  # pylint: disable=unused-import
from ads_mcp.coordinator import mcp_server
from ads_mcp.coordinator import SEARCH
from ads_mcp.routing import resolve_intent
from ads_mcp.tooling import compact_search_result_serializer
from ads_mcp.tooling import CONTROL_TAG
from ads_mcp.tooling import MUTATE_TAG

_TOOLS = mcp_server.local_provider

# The ready-made tools without the legacy server's session lock. call holds
# whatever changes something until apply, so there is nothing to unlock.
SERVER = FastMCP(
    name="Google Ads API library",
    providers=[_TOOLS],
    mask_error_details=False,
)


def find(name: str) -> Tool | None:
  """Returns a tool by its name."""
  return asyncio.run(_TOOLS.get_tool(name))


def _all_tools() -> list[Tool]:
  """Returns every tool that call runs."""
  tools = asyncio.run(_TOOLS.list_tools())
  return [tool for tool in tools if CONTROL_TAG not in tool.tags]


def names() -> list[str]:
  """Lists every tool that call runs."""
  return sorted(tool.name for tool in _all_tools())


def changes_something(tool: Tool, arguments: dict[str, Any]) -> bool:
  """Returns whether a tool would change the account or replace a file."""
  return MUTATE_TAG in tool.tags or bool(arguments.get("overwrite"))


def _reply(name: str, call: Coroutine[Any, Any, ToolResult]) -> str:
  """Waits for a tool's reply and explains arguments it does not accept."""
  try:
    result = asyncio.run(call)
  except ValidationError as exc:
    problems = "; ".join(
        f"{'.'.join(map(str, problem['loc']))}: {problem['msg']}"
        for problem in exc.__cause__.errors(include_url=False)
    )
    raise ToolError(f"{problems}\n{_arguments(find(name))}") from exc
  return "\n".join(block.text for block in result.content)


def run(name: str, arguments: dict[str, Any]) -> str:
  """Runs a tool and returns its reply."""
  return _reply(name, SERVER.call_tool(name, arguments))


def check_arguments(tool: Tool, arguments: dict[str, Any]) -> None:
  """Raises for arguments the tool would refuse, without running it."""
  nothing = functools.wraps(tool.fn)(lambda **_: None)
  stub = Tool.from_function(nothing, name=tool.name, output_schema=None)
  _reply(tool.name, stub.run(arguments))


def _arguments(tool: Tool) -> str:
  return f"Arguments: {json.dumps(tool.parameters, ensure_ascii=False)}"


def describe(tool: Tool) -> str:
  """Explains a tool and its arguments."""
  lines = [f"{tool.name}, a tool for call: {tool.description}"]
  if MUTATE_TAG in tool.tags:
    lines.append("It changes something, so call holds it until apply.")
  return "\n".join([*lines, _arguments(tool)])


def search(words: str) -> str:
  """Finds tools by what they do.

  Unlike the legacy server's search, this hides no tool that changes something,
  because call holds it until apply.
  """
  found = SEARCH.find(_all_tools(), words, resolve_intent(words))
  lines = ["Tools for call:"]
  for tool in compact_search_result_serializer(asyncio.run(found)):
    arguments = tool.get("required_args", []) + [
        f"[{name}]" for name in tool.get("optional_args", [])
    ]
    effect = "changes the account. " if tool["mode"] == MUTATE_TAG else ""
    lines.append(
        f"{tool['name']}({', '.join(arguments)}): {effect}{tool['summary']}"
    )
  return "\n".join(lines) if lines[1:] else f"No tool matches {words!r}."
