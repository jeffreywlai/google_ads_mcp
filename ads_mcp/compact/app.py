"""The five tools as one FastMCP server, which both transports serve."""

from collections.abc import Callable
from typing import Any

import anyio
from fastmcp import FastMCP
from fastmcp.server.providers import AggregateProvider
from fastmcp.tools.tool import Tool
from fastmcp.tools.tool import ToolResult

from ads_mcp import diagnostics
from ads_mcp.api_version import API_RELEASE
from ads_mcp.compact import definitions
from ads_mcp.compact import library
from ads_mcp.compact import results
from ads_mcp.compact import tools
from ads_mcp.coordinator import mcp_server
from ads_mcp.tools import api


class _SessionTool(Tool):
  """One of the five tools, run with the data of the client that calls it."""

  get_session: Callable[[], tools.Session]

  async def run(self, arguments: dict[str, Any]) -> ToolResult:
    text, is_error = await anyio.to_thread.run_sync(
        tools.run, self.name, arguments, self.get_session()
    )
    return ToolResult(content=text, is_error=is_error)


def build(get_session: Callable[[], tools.Session]) -> FastMCP:
  """Builds the server. get_session returns the calling client's session."""
  # What the ready-made tools capture goes away with this server too.
  api.SNAPSHOT_FOLDER = results.FOLDER
  if diagnostics.is_enabled():
    # Records then name the ready-made tool that a call ran.
    library.SERVER.add_middleware(diagnostics.ToolDiagnostics())
  # The full server's resources are served as they are, its tools by call.
  resources = AggregateProvider([mcp_server.local_provider])
  resources.disable(components={"tool"})
  server = FastMCP(
      name="Google Ads API",
      version=API_RELEASE,
      instructions=definitions.INSTRUCTIONS,
      providers=[resources],
      mask_error_details=False,
      client_log_level="error",
  )
  for tool in definitions.TOOLS:
    server.add_tool(
        _SessionTool(
            name=tool["name"],
            description=tool["description"],
            parameters=tool["inputSchema"],
            annotations=tool["annotations"],
            get_session=get_session,
        )
    )
  return server
