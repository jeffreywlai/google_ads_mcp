"""Tests for stored results and the SQL that runs over them."""

import csv
import os
import re
import subprocess
import sys

from fastmcp.exceptions import ToolError
import pytest

from ads_mcp.compact import results


@pytest.fixture(autouse=True)
def forget_results():
  yield
  results._KEPT.clear()  # pylint: disable=protected-access


def _save(columns, rows):
  return results.save(results.new_name(), columns, [rows])


def _campaigns():
  return _save(
      [
          "campaign.id",
          "campaign.name",
          "metrics.clicks",
          "metrics.impressions",
      ],
      [(1, "Brand", 5, 100), (2, "Shoes", 3, 200), (3, None, 0, 0)],
  )


def _table(result) -> list[str]:
  """Returns the CSV lines of a result, without its title."""
  return results.render(result).splitlines()[1:]


def test_sql_uses_gaql_names_with_and_without_an_alias():
  result = results.run_sql(
      "SELECT campaign.name, x.metrics.clicks AS clicks FROM t AS x"
      " WHERE x.campaign.id < 3 ORDER BY Metrics.Clicks -- campaign.id",
      {"t": _campaigns()},
  )
  assert _table(result) == ["campaign.name,clicks", "Shoes,3", "Brand,5"]


def test_sql_leaves_quoted_text_alone():
  table = _save(["campaign.name"], [("campaign.name",), ("other",)])
  result = results.run_sql(
      "SELECT COUNT(*) AS n FROM t WHERE \"campaign.name\" = 'campaign.name'",
      {"t": table},
  )
  assert _table(result) == ["n", "1"]


def test_dividing_integer_metrics_keeps_the_fraction():
  result = results.run_sql(
      "SELECT metrics.clicks / metrics.impressions AS ctr FROM t"
      " WHERE campaign.id = 1",
      {"t": _campaigns()},
  )
  assert _table(result) == ["ctr", "0.05"]


def test_numbers_are_exact_and_short():
  table = _save(
      ["campaign.id", "metrics.cost_micros", "metrics.ctr", "metrics.value"],
      [(9007199254740993, 123456789012345, 0.1 + 0.2, None)],
  )
  assert _table(table)[1] == "9007199254740993,123456789012345,0.3,"


def test_results_stay_available_by_name():
  first = _campaigns()
  second = results.run_sql(
      f"SELECT campaign.id AS id, metrics.clicks AS clicks FROM {first.name}",
      {},
  )
  joined = results.run_sql(
      f"SELECT SUM(b.clicks) AS n FROM {first.name} a"
      f" JOIN {second.name} b ON a.campaign.id = b.id",
      {},
  )
  assert _table(joined) == ["n", "8"]


def test_joined_columns_with_one_name_are_all_kept():
  table = _campaigns()
  result = results.run_sql(
      "SELECT a.campaign.name, b.campaign.name FROM t1 a JOIN t2 b"
      " ON a.campaign.id = b.campaign.id + 1 ORDER BY 1 DESC LIMIT 1",
      {"t1": table, "t2": table},
  )
  assert _table(result) == ["campaign.name,campaign.name_2", "Shoes,Brand"]


def test_regexp_median_and_json():
  table = _save(
      ["campaign.name", "metrics.clicks", "campaign.labels"],
      [("Custom Suits", 1, [{"id": 7}]), ("Shirts", 9, []), ("custom", 4, [])],
  )
  result = results.run_sql(
      "SELECT median(metrics.clicks) AS mid, (SELECT value->>'id' FROM t,"
      " json_each(campaign.labels)) AS label FROM t"
      " WHERE campaign.name REGEXP '(?i)^custom'",
      {"t": table},
  )
  assert _table(result) == ["mid,label", "2.5,7"]


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM t",
        "UPDATE t SET metrics.clicks = 0",
        "CREATE TABLE x (y)",
        "ATTACH '/etc/hosts' AS stolen",
        "PRAGMA writable_schema = ON",
        "SELECT 1; SELECT 2",
        "SELECT load_extension('x')",
    ],
)
def test_sql_can_only_read(sql):
  table = _campaigns()
  with pytest.raises(ToolError):
    results.run_sql(sql, {"t": table})
  assert len(_table(table)) == 4


@pytest.mark.parametrize("statement", ["VACUUM INTO", "ATTACH"])
def test_sql_cannot_create_files(statement, tmp_path):
  target = tmp_path / "copy.db"
  suffix = " AS x" if statement == "ATTACH" else ""
  with pytest.raises(ToolError):
    results.run_sql(f"{statement} '{target}'{suffix}", {})
  assert not target.exists()


@pytest.mark.parametrize(
    "sql,expected",
    [
        ('SELECT "metrics.clickz" FROM t', "t has columns: campaign.id, "),
        ("SELECT metrics.clickz FROM t", "t has columns: campaign.id, "),
        ("SELECT * FROM r999999", "Results still kept: r"),
        ("SELECT 'a' REGEXP '('", "Python syntax"),
    ],
)
def test_sql_mistakes_explain_themselves(sql, expected):
  with pytest.raises(ToolError, match=re.escape(expected)):
    results.run_sql(sql, {"t": _campaigns()})


def test_runaway_sql_is_stopped(monkeypatch):
  monkeypatch.setattr(results, "_SQL_SECONDS", 0.05)
  with pytest.raises(ToolError, match="more than 0.05 seconds"):
    results.run_sql(
        "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n)"
        " SELECT COUNT(*) FROM n",
        {},
    )


def test_long_results_are_previewed_but_saved_in_full():
  rows = [(number, "x" * 500, number) for number in range(1000)]
  result = _save(["campaign.id", "campaign.name", "metrics.clicks"], rows)
  text = results.render(result)
  assert text.startswith(f"{result.name}: 1,000 rows, too long to show.")
  assert len(text) < results.PREVIEW_CHARS + 500
  assert "x" * 200 + "..." in text and "x" * 201 not in text
  with open(results.write_csv(result), encoding="utf-8", newline="") as file:
    saved = list(csv.reader(file))
  assert saved[0] == ["campaign.id", "campaign.name", "metrics.clicks"]
  assert saved[1:] == [[str(a), b, str(c)] for a, b, c in rows]


def test_a_result_that_fits_is_never_shortened():
  result = _save(["campaign.name"], [("y" * 5000,)])
  assert "y" * 5000 in results.render(result)


def test_oldest_results_go_first_when_disk_is_short(monkeypatch):
  first, second = _campaigns(), _campaigns()
  size = os.path.getsize(first.path)
  monkeypatch.setattr(results, "_MAX_KEPT_BYTES", 2 * size)
  third = _campaigns()
  assert not os.path.exists(first.path)
  assert len(_table(second)) == len(_table(third)) == 4
  with pytest.raises(ToolError, match=f"{second.name}, {third.name}"):
    results.run_sql(f"SELECT * FROM {first.name}", {})


def test_only_folders_of_dead_servers_are_deleted(tmp_path, monkeypatch):
  monkeypatch.setattr(results.tempfile, "gettempdir", lambda: str(tmp_path))
  with subprocess.Popen([sys.executable, "-c", ""]) as finished:
    pass
  for owner in (finished.pid, os.getpid()):
    folder = tmp_path / f"google_ads_mcp_session_{owner}_x"
    folder.mkdir()
    (folder / "r1.db").touch()
  results._delete_abandoned()  # pylint: disable=protected-access
  assert [folder.name for folder in tmp_path.iterdir()] == [
      f"google_ads_mcp_session_{os.getpid()}_x"
  ]


def test_an_interrupted_read_leaves_nothing_behind():
  def batches():
    yield [(1,)]
    raise ConnectionError("stream broke")

  name = results.new_name()
  with pytest.raises(ConnectionError):
    results.save(name, ["campaign.id"], batches())
  directory = results._DIRECTORY.name  # pylint: disable=protected-access
  assert f"{name}.db" not in os.listdir(directory)
  assert name not in results._KEPT  # pylint: disable=protected-access
