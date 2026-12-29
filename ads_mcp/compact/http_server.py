"""Streamable-HTTP entry point of the five-tool server."""

import signal
import sys
import weakref

from fastmcp.server.dependencies import get_context
from mcp.server.session import ServerSession

from ads_mcp import server
from ads_mcp.compact import app
from ads_mcp.compact import tools

# Results and unconfirmed changes belong to one client and go away with it.
_SESSIONS: weakref.WeakKeyDictionary[ServerSession, tools.Session] = (
    weakref.WeakKeyDictionary()
)


def _session() -> tools.Session:
  client = get_context().session
  if client not in _SESSIONS:
    _SESSIONS[client] = tools.Session()
  return _SESSIONS[client]


def main() -> None:
  """Runs the server over HTTP, set up like the full one."""
  # Once it has shut down, uvicorn repeats the signal that stopped it. By
  # default that would end the process before the saved results are deleted.
  signal.signal(signal.SIGTERM, lambda *_: sys.exit())
  server.run(app.build(_session))


if __name__ == "__main__":
  main()
