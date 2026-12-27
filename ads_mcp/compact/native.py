"""Finds, describes and unpacks the API's own message types."""

from collections.abc import Iterator
import functools
import importlib
import json
import pkgutil
import re
from types import ModuleType
from typing import Any

from fastmcp.exceptions import ToolError
from google.protobuf.descriptor import FieldDescriptor
from google.protobuf.json_format import MessageToDict
import proto

from ads_mcp.api_version import API_VERSION

_READ_METHOD = re.compile(r"(Fetch|Generate|Get|List|Search|Suggest)[A-Z]")
# Resource changes go through mutate. What is left out beyond that is account
# administration, such as user access, billing and account creation. Three
# Generate methods belong here because they create something: a saved report, a
# link that others can open, and a draft campaign.
WRITE_METHODS = frozenset(
    {
        "AudienceInsightsService.GenerateInsightsFinderReport",
        "CampaignGoalConfigService.MutateCampaignGoalConfigs",
        "ConversionUploadService.UploadCallConversions",
        "ConversionUploadService.UploadClickConversions",
        "GoalService.MutateGoals",
        "IncentiveService.ApplyIncentive",
        "ProductLinkInvitationService.CreateProductLinkInvitation",
        "RecommendationService.ApplyRecommendation",
        "RecommendationService.DismissRecommendation",
        "RecommendationSubscriptionService.MutateRecommendationSubscription",
        "ShareablePreviewService.GenerateShareablePreviews",
        "SmartCampaignSettingService.GeneratePMaxDraftCampaign",
    }
)
_TYPE_PACKAGES = ("resources", "common", "enums", "services.types")
_SCALARS = {
    FieldDescriptor.TYPE_BOOL: "boolean",
    FieldDescriptor.TYPE_BYTES: "bytes",
    FieldDescriptor.TYPE_DOUBLE: "number",
    FieldDescriptor.TYPE_FLOAT: "number",
    FieldDescriptor.TYPE_STRING: "string",
}
_PACKED = "google.protobuf.Any"
_ENUM_VALUES_SHOWN = 30
_INLINE_FIELDS = 6


def _package(name: str) -> ModuleType:
  return importlib.import_module(f"google.ads.googleads.{API_VERSION}.{name}")


def snake_case(name: str) -> str:
  return re.sub(
      r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", name
  ).lower()


def request_types(service: str) -> dict[str, type[proto.Message]]:
  """Maps the method names of a service to their request types."""
  try:
    types = _package(f"services.types.{snake_case(service)}")
  except ImportError:
    return {}
  return {
      name.removesuffix("Request"): getattr(types, name)
      for name in dir(types)
      if name.endswith("Request")
  }


def is_available(method: str) -> bool:
  return method in WRITE_METHODS or bool(
      _READ_METHOD.match(method.partition(".")[2])
  )


def available_methods(service: str) -> list[str]:
  """Lists the methods of one service that call accepts."""
  names = (f"{service}.{name}" for name in request_types(service))
  return [name for name in names if is_available(name)]


@functools.cache
def all_available_methods() -> tuple[str, ...]:
  """Lists every Service.Method that call accepts."""
  modules = pkgutil.iter_modules(_package("services.types").__path__)
  services = (module.name.title().replace("_", "") for module in modules)
  return tuple(
      method
      for service in services
      if service != "GoogleAdsService"
      for method in available_methods(service)
  )


def resolve_method(method: str) -> tuple[str, str, type[proto.Message]]:
  """Returns the service, client method and request type of Service.Method."""
  service, _, name = method.partition(".")
  if service == "GoogleAdsService" or (
      name.startswith("Mutate") and method not in WRITE_METHODS
  ):
    raise ToolError(
        "Use gaql to read, and mutate to change resources. describe() lists"
        " the operations mutate accepts."
    )
  request_type = request_types(service).get(name)
  if request_type is None:
    raise ToolError(
        f"{method} does not exist. describe([{json.dumps(service)}]) lists the"
        " methods of a service, and describe() lists everything available."
    )
  if not is_available(method):
    raise ToolError(
        f"{method} is not available here. Methods that change something are"
        f" limited to: {', '.join(sorted(WRITE_METHODS))}."
    )
  return service, snake_case(name), request_type


def find_type(name: str) -> Any | None:
  """Finds a message or enum by its API name, such as Campaign."""
  outer, *inner = name.split(".")
  for package in _TYPE_PACKAGES:
    found = getattr(_package(package), outer, None)
    if found is not None:
      try:
        return functools.reduce(getattr, inner, found)
      except AttributeError:
        return None
  return None


def _type_text(field: FieldDescriptor, expand: bool) -> str:
  """Describes one field's type, opening up small nested messages."""
  message = field.message_type
  if message and message.GetOptions().map_entry:
    return "map"
  if message:
    text = re.sub(r"^.*?\.(?=[A-Z])", "", message.full_name)
    if expand and len(message.fields) <= _INLINE_FIELDS:
      inner = ", ".join(
          f"{child.name}: {_type_text(child, False)}"
          for child in message.fields
      )
      text += f" {{{inner}}}"
  elif field.enum_type:
    # The first two are always UNSPECIFIED and UNKNOWN.
    values = [
        value.name for value in field.enum_type.values if value.number > 1
    ]
    text = " | ".join(values[:_ENUM_VALUES_SHOWN])
    if len(values) > _ENUM_VALUES_SHOWN:
      text += f" | ... {len(values)} in {field.enum_type.containing_type.name}"
  else:
    text = _SCALARS.get(field.type, "integer")
  return f"list of {text}" if field.is_repeated else text


def type_lines(descriptor: Any) -> Iterator[str]:
  """Describes each field of a message on its own line."""
  for field in descriptor.fields:
    choice = field.containing_oneof
    suffix = (
        f"  (only one {choice.name})"
        if choice and len(choice.fields) > 1
        else ""
    )
    yield f"  {field.name}: {_type_text(field, True)}{suffix}"


def _plain_value(field: FieldDescriptor, value: Any) -> Any:
  if field.message_type and field.message_type.full_name == _PACKED:
    # Uploads report the errors of individual rows this way.
    return MessageToDict(value, preserving_proto_field_name=True)
  if field.message_type:
    return plain_message(value)
  if field.enum_type:
    known = field.enum_type.values_by_number.get(value)
    return known.name if known else value
  return value.hex() if isinstance(value, bytes) else value


def _plain_field(field: FieldDescriptor, value: Any) -> Any:
  if field.message_type and field.message_type.GetOptions().map_entry:
    item = field.message_type.fields_by_name["value"]
    return {key: _plain_value(item, value[key]) for key in value}
  if field.is_repeated:
    return [_plain_value(field, item) for item in value]
  return _plain_value(field, value)


def plain_message(message: Any) -> dict[str, Any]:
  """Converts a native message to plain values, keeping numbers as numbers.

  Fields that Google did not set are left out rather than shown as zero.
  """
  return {
      field.name: _plain_field(field, value)
      for field, value in message.ListFields()
  }


def read_field(row: proto.Message, path: str) -> Any:
  """Reads one GAQL field, or None when Google did not set it."""
  value = proto.Message.pb(row)
  for name in path.split("."):
    fields = value.DESCRIPTOR.fields_by_name
    # The SDK renames fields that shadow Python names, as in type_.
    field = fields.get(name) or fields[f"{name}_"]
    if field.has_presence and not value.HasField(field.name):
      return None
    value = getattr(value, field.name)
  return _plain_field(field, value)
