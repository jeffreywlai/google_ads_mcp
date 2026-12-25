"""Session results: each one is a SQLite file that SQL can read.

One file per result means parallel reads and queries never share a lock, and
dropping a result is deleting a file. The folder goes away with the server.
"""

from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Sequence
import contextlib
import csv
import dataclasses
import io
import itertools
import json
import os
import pathlib
import re
import shutil
import sqlite3
import statistics
import tempfile
import threading
import time
from typing import Any

from fastmcp.exceptions import ToolError

INLINE_CHARS = 30_000
PREVIEW_CHARS = 3_000
_PREVIEW_CELL_CHARS = 200
_MAX_KEPT_BYTES = 1024**3
_SQL_SECONDS = 60

_FOLDER_PREFIX = "google_ads_mcp_session_"


def _delete_abandoned() -> None:
  """Deletes the folders of servers that were killed before cleaning up."""
  if os.name != "posix":
    return  # Elsewhere, os.kill does more than look.
  for folder in pathlib.Path(tempfile.gettempdir()).glob(f"{_FOLDER_PREFIX}*"):
    owner = folder.name.removeprefix(_FOLDER_PREFIX).partition("_")[0]
    try:
      os.kill(int(owner), 0)
    except ProcessLookupError:
      shutil.rmtree(folder, ignore_errors=True)
    except PermissionError:
      pass  # It is running as another user.


_delete_abandoned()
_DIRECTORY = tempfile.TemporaryDirectory(  # pylint: disable=consider-using-with
    prefix=f"{_FOLDER_PREFIX}{os.getpid()}_", ignore_cleanup_errors=True
)
delete_all = _DIRECTORY.cleanup
_NUMBERS = itertools.count(1)
_KEPT_LOCK = threading.Lock()

# Matches what must stay untouched first, then dotted names.
_SQL_PARTS = re.compile(
    r"""
    '(?:[^']|'')*' | "(?:[^"]|"")*" | `[^`]*` | \[[^\]]*\]
    | --[^\n]* | /\*.*?\*/
    | [A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+
    """,
    re.S | re.X,
)
_READ_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    sqlite3.SQLITE_RECURSIVE,
}

_to_json = json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).encode
# Repeated and message fields arrive as lists and dicts.
sqlite3.register_adapter(list, _to_json)
sqlite3.register_adapter(dict, _to_json)


@dataclasses.dataclass(frozen=True)
class Result:
  """One stored result."""

  name: str
  path: str
  columns: tuple[str, ...]
  row_count: int


_KEPT: dict[str, Result] = {}


def _quoted(name: str) -> str:
  return '"' + name.replace('"', '""') + '"'


def _column(name: str) -> str:
  """Declares a column, storing amounts as reals.

  Integer metrics would otherwise make clicks / impressions round to zero.
  """
  is_amount = name.startswith("metrics.") or name.endswith("_micros")
  return _quoted(name) + (" REAL" if is_amount else "")


def _unique(names: Iterable[str]) -> tuple[str, ...]:
  """Numbers repeated names, which a join can produce."""
  seen = set()
  unique = []
  for name in names:
    candidate = name
    for number in itertools.count(2):
      if candidate.lower() not in seen:
        break
      candidate = f"{name}_{number}"
    seen.add(candidate.lower())
    unique.append(candidate)
  return tuple(unique)


def _keep(result: Result) -> None:
  """Remembers a result, dropping the oldest ones past the disk limit."""
  with _KEPT_LOCK:
    _KEPT[result.name] = result
    sizes = {name: os.path.getsize(kept.path) for name, kept in _KEPT.items()}
    excess = sum(sizes.values()) - _MAX_KEPT_BYTES
    for name in list(_KEPT)[:-1]:
      if excess <= 0:
        break
      excess -= sizes[name]
      with contextlib.suppress(OSError):
        os.remove(_KEPT.pop(name).path)


def new_name() -> str:
  """Reserves a name, so parallel reads can be numbered in query order."""
  return f"r{next(_NUMBERS)}"


def save(
    name: str,
    columns: Iterable[str],
    batches: Iterable[Iterable[Sequence[Any]]],
) -> Result:
  """Stores rows as a result, or nothing if reading them fails."""
  path = os.path.join(_DIRECTORY.name, f"{name}.db")
  columns = _unique(columns)
  declared = ", ".join(map(_column, columns))
  insert = f"INSERT INTO data VALUES ({', '.join('?' * len(columns))})"
  row_count = 0
  try:
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as db:
      # Losing a temporary file only costs a rerun.
      db.execute("PRAGMA journal_mode = OFF")
      db.execute("PRAGMA synchronous = OFF")
      db.execute(f"CREATE TABLE data ({declared})")
      for batch in batches:
        db.execute("BEGIN")
        row_count += db.executemany(insert, batch).rowcount
        db.execute("COMMIT")
  except BaseException:
    with contextlib.suppress(OSError):
      os.remove(path)
    raise
  result = Result(name, path, columns, row_count)
  _keep(result)
  return result


def _open(path: str) -> sqlite3.Connection:
  return sqlite3.connect(f"{pathlib.Path(path).as_uri()}?mode=ro", uri=True)


def _quote_fields(sql: str, columns: set[str]) -> str:
  """Quotes GAQL field names, which SQL would read as table.column."""

  def quote(match: re.Match[str]) -> str:
    name = match[0]
    if name.lower() in columns:
      return _quoted(name)
    alias, _, field = name.partition(".")
    if field.lower() in columns:
      return f"{alias}.{_quoted(field)}"
    return name

  return _SQL_PARTS.sub(quote, sql)


def _regexp(pattern: str, value: Any) -> bool:
  return value is not None and re.search(pattern, str(value)) is not None


class _Median:
  """median(), which not every SQLite build includes."""

  def __init__(self):
    self.values = []

  def step(self, value: Any) -> None:
    if value is not None:
      self.values.append(value)

  def finalize(self) -> float | None:
    return statistics.median(self.values) if self.values else None


def _explain(error: sqlite3.Error, tables: dict[str, Result]) -> str:
  if "interrupted" in str(error):
    return (
        f"The SQL ran for more than {_SQL_SECONDS} seconds. Check the join"
        " conditions."
    )
  lines = [f"SQL error: {error}"]
  if "user-defined function" in str(error):
    lines.append("REGEXP patterns use Python syntax; median() needs numbers.")
  for name, result in tables.items():
    lines.append(f"{name} has columns: {', '.join(result.columns)}")
  if "no such table" in str(error):
    known = ", ".join(_KEPT) or "none"
    lines.append(f"Results still kept: {known}. Rerun the query for others.")
  return "\n".join(lines)


def run_sql(sql: str, tables: dict[str, Result]) -> Result:
  """Runs one read-only statement over the named and the kept results."""
  words = set(re.findall(r"\w+", sql.lower()))
  used = {
      name: result
      for name, result in {**_KEPT, **tables}.items()
      if name in words
  }
  columns = {
      column.lower() for result in used.values() for column in result.columns
  }
  with contextlib.closing(
      sqlite3.connect(":memory:", isolation_level=None, uri=True)
  ) as db:
    # Without this, a misspelled quoted column is silently a string.
    db.setconfig(sqlite3.SQLITE_DBCONFIG_DQS_DML, False)
    db.create_function("regexp", 2, _regexp, deterministic=True)
    db.create_aggregate("median", 1, _Median)
    deadline = time.monotonic() + _SQL_SECONDS
    db.set_progress_handler(lambda: time.monotonic() > deadline, 100_000)
    try:
      for number, (name, result) in enumerate(used.items()):
        uri = f"{pathlib.Path(result.path).as_uri()}?mode=ro"
        db.execute(f"ATTACH ? AS db{number}", (uri,))
        db.execute(
            f"CREATE TEMP VIEW {_quoted(name)} AS SELECT * FROM db{number}.data"
        )
      # From here on only reads work: no ATTACH, PRAGMA or writes.
      db.set_authorizer(
          lambda action, *_: sqlite3.SQLITE_OK
          if action in _READ_ACTIONS
          else sqlite3.SQLITE_DENY
      )
      cursor = db.execute(_quote_fields(sql, columns))
      if cursor.description is None:
        raise ToolError("sql must be a SELECT.")
      return save(
          new_name(), [column[0] for column in cursor.description], [cursor]
      )
    except sqlite3.Error as exc:
      raise ToolError(_explain(exc, used)) from exc


def _cell(value: Any) -> Any:
  """Drops float noise, which costs tokens without adding information."""
  if not isinstance(value, float):
    return value
  if value.is_integer() and abs(value) < 2**53:
    return int(value)
  return f"{value:.12g}"


def _short_cell(value: Any) -> Any:
  value = _cell(value)
  if isinstance(value, str) and len(value) > _PREVIEW_CELL_CHARS:
    return value[:_PREVIEW_CELL_CHARS] + "..."
  return value


def _rows(result: Result) -> Iterator[tuple[Any, ...]]:
  with contextlib.closing(_open(result.path)) as db:
    yield from db.execute("SELECT * FROM data")


def _lines(rows: Iterable[Iterable[Any]]) -> Iterator[str]:
  for row in rows:
    text = io.StringIO()
    csv.writer(text, lineterminator="\n").writerow(row)
    yield text.getvalue()


def _fitting_lines(lines: Iterable[str], limit: int) -> tuple[list[str], bool]:
  """Returns the leading lines that fit, and whether that was all of them."""
  kept = []
  for line in lines:
    limit -= len(line)
    if limit < 0:
      return kept, False
    kept.append(line)
  return kept, True


def render(result: Result, limit: int = INLINE_CHARS) -> str:
  """Shows a whole result as CSV, or a preview when it is over the limit."""
  title = f"{result.name}: {result.row_count:,} rows"
  header = next(_lines([result.columns]))
  lines, complete = _fitting_lines(
      _lines(map(_cell, row) for row in _rows(result)), limit
  )
  if complete:
    return f"{title}\n{header}{''.join(lines)}"
  lines, _ = _fitting_lines(
      _lines(map(_short_cell, row) for row in _rows(result)), PREVIEW_CHARS
  )
  return (
      f"{title}, too long to show. Preview of the first {len(lines)}; use sql"
      f" on {result.name} for the part you need.\n{header}{''.join(lines)}"
  )


def write_csv(result: Result) -> str:
  """Writes every row next to the result and returns the path."""
  path = os.path.join(_DIRECTORY.name, f"{result.name}.csv")
  with open(path, "w", newline="", encoding="utf-8") as file:
    writer = csv.writer(file)
    writer.writerow(result.columns)
    writer.writerows(map(_cell, row) for row in _rows(result))
  return path
