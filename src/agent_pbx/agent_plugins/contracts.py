from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

MANIFEST_VERSION = "agent-pbx.agent-plugin/v1"
REQUEST_VERSION = "agent-pbx.agent-plugin-request/v1"
RESULT_VERSION = "agent-pbx.agent-plugin-result/v1"
ENTRY_POINT_GROUP = "agent_pbx.agent_plugins.v1"
MANAGED_AGENT_VERSION = "agent-pbx.managed-plugin-agent/v1"
MANAGED_AGENT_CAPABILITIES = frozenset({
    "scoped_messaging",
    "campaign_handoff",
    "project_workspace",
    "schedule",
})
SCHEDULER_SESSION_TOOLS = ("pbx_scheduler_request", "pbx_scheduler_report")
CONTINUATION_SESSION_TOOLS = (
    "pbx_plugin_record_check", "pbx_plugin_dispatch_handoff", "pbx_plugin_handoff_status",
    "pbx_plugin_start_campaign", "pbx_plugin_campaign_status",
    "pbx_plugin_workspace_request", "pbx_plugin_workspace_open", "pbx_plugin_workspace_call",
)
MAX_DOCUMENT = 65_536
PLUGIN_ID = re.compile(r"[a-z][a-z0-9]*(?:[.-][a-z0-9]+)+")
KEY = re.compile(r"[a-z][a-z0-9._-]{0,79}")
PROVIDERS = frozenset({
    "pbx.project.workerbee_catalog_summary",
    "pbx.project.opportunity_inbox",
})


class ContractError(ValueError):
    """An invalid plugin document or value."""


def _inspect(value: Any, depth: int = 0) -> None:
    if depth > 12:
        raise ContractError("JSON nesting exceeds the plugin limit")
    if value is None or type(value) in (bool, int, str):
        return
    if type(value) is float and math.isfinite(value):
        return
    if isinstance(value, list):
        for item in value:
            _inspect(item, depth + 1)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ContractError("JSON object key must be text")
            _inspect(item, depth + 1)
        return
    raise ContractError("plugin document is not finite JSON")


def encode(value: Any, *, maximum: int = MAX_DOCUMENT) -> bytes:
    _inspect(value)
    try:
        output = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True,
                            separators=(",", ":")).encode("utf-8")
    except (ValueError, UnicodeError) as exc:
        raise ContractError("invalid JSON value") from exc
    if len(output) > maximum:
        raise ContractError("JSON document is too large")
    return output


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ContractError("duplicate JSON key")
    return obj


def decode(raw: bytes, *, maximum: int = MAX_DOCUMENT) -> Any:
    if len(raw) > maximum:
        raise ContractError("JSON document is too large")
    try:
        val = json.loads(raw, object_pairs_hook=_object)
        _inspect(val)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ContractError("invalid bounded JSON") from exc
    return val


def digest(value: Any) -> str:
    return hashlib.sha256(encode(value)).hexdigest()


def text(value: Any, size: int) -> str:
    if (
        not isinstance(value, str) or not 0 < len(value) <= size or value.strip() != value
        or any(unicodedata.category(ch).startswith("C") for ch in value)
    ):
        raise ContractError("invalid plain text")
    return value


def object_fields(value: Any, *, required: set[str], optional: set[str] = frozenset()) -> dict:
    if not isinstance(value, dict) or required - value.keys() or value.keys() - required - optional:
        raise ContractError("invalid document fields")
    return value


def _safe_schema(schema: Any, depth: int = 0) -> None:
    if depth > 6 or not isinstance(schema, dict):
        raise ContractError("unsupported config schema")
    literal_keys = {
        "type", "required", "enum", "const", "minimum", "maximum", "minLength", "maxLength",
        "minItems", "maxItems", "minProperties", "maxProperties", "additionalProperties",
    }
    if schema.keys() - literal_keys - {"properties", "items"}:
        raise ContractError("unsupported config schema keyword")
    kind = schema.get("type")
    if not isinstance(kind, str) or kind not in {
        "object", "array", "string", "integer", "number", "boolean", "null",
    }:
        raise ContractError("config schema needs a finite type")
    if kind == "object" and schema.get("additionalProperties") is not False:
        raise ContractError("config objects must reject unknown fields")
    props = schema.get("properties", {})
    if not isinstance(props, dict) or len(props) > 32:
        raise ContractError("invalid config properties")
    for child in props.values():
        _safe_schema(child, depth + 1)
    if "items" in schema:
        _safe_schema(schema["items"], depth + 1)


def manifest(value: Any) -> dict:
    encode(value, maximum=16_384)
    obj = object_fields(value, required={
        "api_version", "plugin_id", "display", "requested_capabilities", "config_schema",
    }, optional={"managed_agent", "help"})
    plugin_id = obj["plugin_id"]
    if obj["api_version"] != MANIFEST_VERSION or not PLUGIN_ID.fullmatch(text(plugin_id, 100)):
        raise ContractError("unsupported plugin manifest or ID")
    display = object_fields(obj["display"], required={"name", "badge", "accent"})
    text(display["name"], 80)
    if not re.fullmatch(r"[A-Z0-9]{2,10}", text(display["badge"], 10)):
        raise ContractError("invalid plugin badge")
    if not re.fullmatch(r"#[A-Fa-f0-9]{6}", text(display["accent"], 7)):
        raise ContractError("invalid plugin accent")
    caps = obj["requested_capabilities"]
    if (
        not isinstance(caps, list) or len(caps) > len(PROVIDERS)
        or any(not isinstance(cap, str) or cap not in PROVIDERS for cap in caps)
        or len(set(caps)) != len(caps)
    ):
        raise ContractError("unsupported plugin capability")
    schema = obj["config_schema"]
    _safe_schema(schema)
    if schema["type"] != "object":
        raise ContractError("plugin configuration must be an object")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise ContractError("invalid plugin config schema") from exc
    if "managed_agent" in obj:
        managed_agent(obj["managed_agent"])
    if "help" in obj:
        guide = object_fields(obj["help"], required={"summary", "examples"})
        text(guide["summary"], 600)
        examples = guide["examples"]
        if not isinstance(examples, list) or len(examples) > 8:
            raise ContractError("expected at most eight plugin help examples")
        for example in examples:
            item = object_fields(example, required={"prompt", "description"})
            text(item["prompt"], 240)
            text(item["description"], 200)
        if any(command["name"] == "help" for command in obj.get("managed_agent", {}).get("commands", ())):
            raise ContractError("help is host-owned when a plugin includes a guide")
    return obj


def managed_agent(value: Any) -> dict:
    descriptor = object_fields(value, required={
        "api_version", "namespace", "workspace_kind", "capabilities", "commands",
    })
    if descriptor["api_version"] != MANAGED_AGENT_VERSION:
        raise ContractError("unsupported managed Agent manifest")
    namespace = text(descriptor["namespace"], 32)
    if not re.fullmatch(r"[a-z][a-z0-9-]*", namespace):
        raise ContractError("invalid managed Agent namespace")
    if descriptor["workspace_kind"] not in ("project", "owner-local"):
        raise ContractError("unsupported managed Agent workspace kind")
    caps = descriptor["capabilities"]
    if (
        not isinstance(caps, list) or len(caps) > len(MANAGED_AGENT_CAPABILITIES)
        or any(not isinstance(cap, str) or cap not in MANAGED_AGENT_CAPABILITIES for cap in caps)
        or len(set(caps)) != len(caps)
    ):
        raise ContractError("unsupported managed Agent capability")
    commands = descriptor["commands"]
    if not isinstance(commands, list) or len(commands) > 12:
        raise ContractError("expected a bounded list of managed Agent commands")
    names = set()
    for item in commands:
        command = object_fields(item, required={"name", "description", "view"})
        name = text(command["name"], 32)
        if not re.fullmatch(r"[a-z][a-z0-9-]*", name) or name in names:
            raise ContractError("invalid or duplicate managed Agent command")
        names.add(name)
        text(command["description"], 100)
        if command["view"] not in ("status", "schedule", "history", "acceptance", "inbox"):
            raise ContractError("unsupported managed Agent command view")
    return descriptor


def config_for(plugin_manifest: dict, value: Any) -> dict:
    encode(value, maximum=16_384)
    if not Draft202012Validator(plugin_manifest["config_schema"]).is_valid(value):
        raise ContractError("configuration violates the approved schema")
    return value


def request(value: Any) -> dict:
    encode(value)
    obj = object_fields(value, required={
        "api_version", "run_id", "instance_id", "project_id", "trigger",
        "scheduled_for_utc", "deadline_utc", "config", "inputs",
    })
    if obj["api_version"] != REQUEST_VERSION or obj["trigger"] not in ("manual", "schedule"):
        raise ContractError("unsupported request contract")
    for key in ("run_id", "instance_id", "project_id"):
        text(obj[key], 120)
    due = obj["scheduled_for_utc"]
    if (due is None) != (obj["trigger"] == "manual") or (due is not None and type(due) is not int):
        raise ContractError("invalid scheduled occurrence")
    if type(obj["deadline_utc"]) is not int or not isinstance(obj["config"], dict):
        raise ContractError("invalid run deadline or config")
    if not isinstance(obj["inputs"], dict) or obj["inputs"].keys() - PROVIDERS:
        raise ContractError("invalid plugin inputs")
    return obj


def result(value: Any) -> dict:
    encode(value)
    obj = object_fields(value, required={"api_version", "level", "summary"},
                        optional={"alert_key", "resolved_alert_keys", "data"})
    if obj["api_version"] != RESULT_VERSION or obj["level"] not in ("ok", "info", "warning", "error"):
        raise ContractError("unsupported result contract")
    text(obj["summary"], 500)
    if "alert_key" in obj and not KEY.fullmatch(text(obj["alert_key"], 80)):
        raise ContractError("invalid alert key")
    resolved = obj.get("resolved_alert_keys", [])
    if (
        not isinstance(resolved, list) or len(resolved) > 16
        or any(not KEY.fullmatch(text(key, 80)) for key in resolved)
        or len(set(resolved)) != len(resolved) or obj.get("alert_key") in resolved
    ):
        raise ContractError("invalid resolved alert keys")
    if "data" in obj and not isinstance(obj["data"], dict):
        raise ContractError("result data must be an object")
    return obj
