"""Offline lookup of GAQL names and request shapes."""

import difflib
import enum
import re
from typing import Any

from google.ads.googleads.v25.services.types.google_ads_service import MutateOperation

from ads_mcp.compact import library
from ads_mcp.compact import native
from ads_mcp.tools import _gaql

_MAX_MATCHES = 150
_VIEWS = _gaql._VIEWS_METADATA_DIR  # pylint: disable=protected-access


def _resources() -> list[str]:
  return sorted(path.stem for path in _VIEWS.glob("*.yaml"))


def _operations() -> dict[str, Any]:
  return MutateOperation.pb().DESCRIPTOR.fields_by_name


def _field_line(name: str, field: dict[str, Any]) -> str:
  text = f"{name}: {field['data_type']}"
  if field.get("is_repeated"):
    text += " (repeated)"
  values = [
      value
      for value in field.get("enum_values", "").split(", ")
      if value not in ("", "UNKNOWN", "UNSPECIFIED")
  ]
  return f"{text} {' | '.join(values)}" if values else text


def _describe_resource(name: str, fields: dict[str, frozenset[str]]) -> str:
  """Lists what can be selected FROM a resource, without repeated prefixes."""
  own = sorted(
      field.removeprefix(f"{name}.")
      for field in fields["attributes"]
      if field.startswith(f"{name}.")
  )
  joined = sorted(
      {field.partition(".")[0] for field in fields["attributes"]} - {name}
  )
  lines = [f"FROM {name}", f"{name}.*: {', '.join(own)}"]
  for group in ("segments", "metrics"):
    names = sorted(field.removeprefix(f"{group}.") for field in fields[group])
    lines.append(f"{group}.*: {', '.join(names) or 'none'}")
  if joined:
    lines.append(f"Fields of these can be selected too: {', '.join(joined)}")
  return "\n".join(lines)


def _describe_field(name: str, field: dict[str, Any]) -> str:
  """Describes one field and the resources it can be selected from."""
  entry = re.compile(rf"^- {re.escape(name)}$", re.M)
  usable = [
      path.stem
      for path in sorted(_VIEWS.glob("*.yaml"))
      if entry.search(path.read_text(encoding="utf-8"))
  ]
  limits = [
      f"not {ability}"
      for ability in ("filterable", "sortable")
      if not field.get(ability)
  ]
  description = re.sub(r"<[^>]+>", "", field.get("description") or "")
  lines = [_field_line(name, field), description, ", ".join(limits)]
  lines.append(f"Works FROM: {', '.join(usable)}")
  return "\n".join(line for line in lines if line)


def _describe_pattern(pattern: str, fields: dict[str, dict[str, Any]]) -> str:
  expression = re.compile(
      ".*".join(map(re.escape, re.split(r"[%*]+", pattern.lower())))
  )
  names = [name for name in fields if expression.fullmatch(name)]
  lines = [f"{len(names)} fields match {pattern}"]
  lines += [_field_line(name, fields[name]) for name in names[:_MAX_MATCHES]]
  if len(names) > _MAX_MATCHES:
    lines.append(f"... first {_MAX_MATCHES} shown; narrow the pattern.")
  return "\n".join(lines)


def _describe_operation(name: str) -> str:
  operation = _operations()[name].message_type
  lines = [name, *native.type_lines(operation)]
  entity = operation.fields_by_name.get("create")
  entity = entity or operation.fields_by_name.get("update")
  if entity and entity.message_type:
    lines += [
        entity.message_type.name,
        *native.type_lines(entity.message_type),
    ]
  return "\n".join(lines)


def _describe_type(name: str, found: Any) -> str:
  if hasattr(found, "pb"):
    descriptor = found.pb().DESCRIPTOR
    lines = [name, *native.type_lines(descriptor)]
    for values in descriptor.enum_types:
      lines.append(
          "  "
          + " | ".join(item.name for item in values.values if item.number > 1)
      )
    return "\n".join(lines)
  if isinstance(found, type) and issubclass(found, enum.IntEnum):
    return f"{name}: {' | '.join(item.name for item in found if item > 1)}"
  return f"{name} is not a message or enum."


def _unknown(name: str, fields: dict[str, dict[str, Any]]) -> str:
  known = [*fields, *_resources(), *_operations()]
  close = difflib.get_close_matches(name.lower(), known, n=5, cutoff=0.7)
  hint = f" Similar: {', '.join(close)}." if close else ""
  return (
      f"{name} was not found.{hint} Try a pattern such as %{name}%, or say in"
      " a few words what you need."
  )


def _describe_one(name: str) -> str:
  """Describes one name, whichever kind it is."""
  name = name.strip()
  fields = _gaql._load_field_metadata()  # pylint: disable=protected-access
  if "%" in name or "*" in name:
    return _describe_pattern(name, fields)
  if " " in name:
    return library.search(name)
  if tool := library.find(name):
    return library.describe(tool)
  if name in _operations():
    return _describe_operation(name)
  if name.lower() in fields:
    return _describe_field(name.lower(), fields[name.lower()])
  if name[:1].isupper():
    service, _, method = name.partition(".")
    if service.endswith("Service") and method:
      _, _, request_type = native.resolve_method(name)
      return _describe_type(name, request_type)
    if service.endswith("Service"):
      methods = native.available_methods(service)
      return "\n".join(methods) or f"call has no methods for {service}."
    found = native.find_type(name)
    return _describe_type(name, found) if found else _unknown(name, fields)
  selectable = _gaql._load_resource_field_sets(name.lower())  # pylint: disable=protected-access
  if selectable:
    return _describe_resource(name.lower(), selectable)
  return _unknown(name, fields)


def describe(names: list[str] | str | None = None) -> str:
  """Describes each name, or lists everything there is to describe."""
  if names:
    names = [names] if isinstance(names, str) else names
    return "\n\n".join(map(_describe_one, names))
  return "\n\n".join(
      (
          f"GAQL resources: {', '.join(_resources())}",
          f"Operations for mutate: {', '.join(_operations())}",
          f"Tools for call: {', '.join(library.names())}",
          f"Methods for call: {', '.join(native.all_available_methods())}",
      )
  )
