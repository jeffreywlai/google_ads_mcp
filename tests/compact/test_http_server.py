"""Tests for serving the five tools to several clients over HTTP."""

# pylint: disable=protected-access

import asyncio
import gc
import glob
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from unittest import mock

from fastmcp.server.dependencies import get_access_token
from google.ads.googleads.v25.services.types.google_ads_service import MutateGoogleAdsResponse
from google.ads.googleads.v25.services.types.google_ads_service import SearchGoogleAdsStreamResponse
import pytest

from ads_mcp.compact import app
from ads_mcp.compact import definitions
from ads_mcp.compact import http_server
from ads_mcp.compact import results
from ads_mcp.tools import api
from tests import test_http_runtime as runtime

_QUERY = "SELECT campaign.id FROM campaign"
_PAUSE = {
    "campaign_operation": {
        "update": {
            "resource_name": "customers/123/campaigns/1",
            "status": "PAUSED",
        },
        "update_mask": "status",
    }
}
_VERIFIER = runtime._OfflineVerifier(
    {
        "owner": runtime._token("owner"),
        "rotated": runtime._token("rotated"),
        "stranger": runtime._token("stranger", subject="other-user"),
    }
)


def _serve():
  return runtime._http_runtime(_VERIFIER, app.build(http_server._session))


@pytest.fixture(name="sent")
def fixture_sent():
  """Records the token each Google Ads request would be sent with."""
  sent = []

  def search_stream(query, customer_id):
    del query, customer_id
    batch = SearchGoogleAdsStreamResponse()
    batch.field_mask.paths.append("campaign.id")
    batch.results.append({"campaign": {"id": 1}})
    return iter([batch])

  def mutate(request):
    sent.append(f"validate_only={request.validate_only}")
    return MutateGoogleAdsResponse()

  def get_ads_client(login_customer_id=None):
    del login_customer_id
    sent.append(get_access_token().token)
    service = mock.Mock(search_stream=search_stream, mutate=mutate)
    return mock.Mock(get_service=lambda name: service)

  with mock.patch.object(api, "get_ads_client", get_ads_client):
    yield sent


async def _call(client, token, session_id, name, **arguments):
  reply = runtime._result(
      await runtime._rpc(
          client,
          token,
          session_id,
          "tools/call",
          {"name": name, "arguments": arguments},
      )
  )
  return reply["content"][0]["text"], reply["isError"]


@pytest.mark.asyncio
async def test_clients_share_neither_results_nor_changes_nor_credentials(sent):
  async with _serve() as (client, _):
    owner = await runtime._initialize(client, "owner")
    stranger = await runtime._initialize(client, "stranger")

    # Queries run in worker threads, which have to use the caller's token.
    text, _ = await _call(
        client, "owner", owner, "gaql", customer_id="1", query=[_QUERY] * 3
    )
    assert text.count("campaign.id\n1") == 3
    assert sent == ["owner"] * 3
    text, is_error = await _call(
        client, "stranger", stranger, "gaql", sql="SELECT * FROM r1"
    )
    assert is_error and "Results still kept: none" in text

    sent.clear()
    text, _ = await _call(
        client,
        "owner",
        owner,
        "mutate",
        customer_id="123",
        operations=[_PAUSE],
    )
    change = text.splitlines()[-1]
    text, is_error = await _call(
        client, "stranger", stranger, "apply", change=change
    )
    assert is_error and "unknown" in text

    # A refreshed token belongs to the same session.
    text, is_error = await _call(
        client, "rotated", owner, "gaql", sql="SELECT COUNT(*) AS n FROM r1"
    )
    assert not is_error and text.endswith("n\n1\n")
    text, is_error = await _call(
        client, "rotated", owner, "apply", change=change
    )
    assert not is_error and text.startswith("Applied.")
    assert sent == [
        "owner",
        "validate_only=True",
        "rotated",
        "validate_only=False",
    ]


@pytest.mark.asyncio
async def test_ready_made_tools_use_the_token_of_the_caller(sent):
  async with _serve() as (client, _):
    session_id = await runtime._initialize(client, "stranger")
    text, is_error = await _call(
        client,
        "stranger",
        session_id,
        "call",
        method="execute_gaql",
        customer_id="1",
        request={"query": _QUERY},
    )
    assert not is_error and '"campaign.id":1' in text
    assert set(sent) == {"stranger"}
    for _ in range(3):
      text, is_error = await _call(
          client,
          "stranger",
          session_id,
          "describe",
          names=["pause a campaign"],
      )
      assert not is_error and "set_campaign_status(" in text


@pytest.mark.asyncio
async def test_the_data_of_a_client_goes_away_with_its_session(
    sent, monkeypatch
):
  del sent
  # FastMCP lets go of a closed session when its next ping is due.
  monkeypatch.setenv("FASTMCP_SERVER_PING_INTERVAL_MS", "50")
  before = set(os.listdir(results.FOLDER))
  async with _serve() as (client, _):
    session_id = await runtime._initialize(client, "owner")
    await _call(
        client, "owner", session_id, "gaql", customer_id="1", query=_QUERY
    )
    assert set(os.listdir(results.FOLDER)) - before
    deleted = await client.delete(
        "/mcp", headers=runtime._headers("owner", session_id)
    )
    assert deleted.status_code == 200
    async with asyncio.timeout(5):
      while set(os.listdir(results.FOLDER)) - before:
        gc.collect()
        await asyncio.sleep(0.02)


# The real server, except that it does not check credentials with Google.
_OFFLINE_SERVER = """
from ads_mcp.compact import http_server
http_server.server.api.get_ads_client = lambda: None
http_server.main()
"""


@pytest.mark.parametrize("stop", [signal.SIGTERM, signal.SIGINT])
def test_stopping_the_server_deletes_saved_results(stop):
  with socket.create_server(("127.0.0.1", 0)) as free:
    port = free.getsockname()[1]
  with subprocess.Popen(
      [sys.executable, "-c", _OFFLINE_SERVER],
      stdout=subprocess.DEVNULL,
      stderr=subprocess.DEVNULL,
      env={
          **os.environ,
          "FASTMCP_HOST": "127.0.0.1",
          "FASTMCP_PORT": str(port),
      },
  ) as process:
    folders = os.path.join(
        tempfile.gettempdir(), f"google_ads_mcp_session_{process.pid}_*"
    )
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
      try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        break
      except OSError:
        time.sleep(0.05)
    assert glob.glob(folders)
    process.send_signal(stop)
    process.wait(timeout=20)
  assert not glob.glob(folders)


@pytest.mark.asyncio
async def test_http_offers_what_stdio_does():
  async with _serve() as (client, _):
    session_id = await runtime._initialize(client, "owner")

    async def ask(method, **params):
      return runtime._result(
          await runtime._rpc(client, "owner", session_id, method, params)
      )

    offered = (await ask("tools/list"))["tools"]
    assert [
        {key: tool[key] for key in definitions.TOOLS[0]} for tool in offered
    ] == definitions.TOOLS
    resources = (await ask("resources/list"))["resources"]
    assert [resource["uri"] for resource in resources] == [
        resource["uri"] for resource in definitions.RESOURCES
    ]
    view = await ask("resources/read", uri="resource://views/campaign")
    assert view["contents"][0]["text"].startswith("display_name: Campaign")
    # The full server's tools are for call, which holds changes.
    refused = await ask("tools/call", name="set_campaign_status", arguments={})
    assert refused["isError"]
