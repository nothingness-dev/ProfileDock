from __future__ import annotations

import json
from copy import deepcopy
from typing import Any, Protocol, cast

from .commands.mcp_management import MANAGEMENT_TOOLS
from .frames import validate_frame_id
from .interaction import InteractionError, validate_interaction_options
from .navigation import (
    DEFAULT_WAIT_TIMEOUT_MS,
    MAX_WAIT_TIMEOUT_MS,
    WAIT_UNTIL,
    validate_navigation_options,
)
from .process.errors import AccessRestricted, AutomationDisabled
from .redaction import redact_record, redact_sensitive_data
from .request_limits import MAX_REQUEST_BYTES, REQUEST_TOO_LARGE, encode_request, request_line_body
from .validation import validate_url
from .version import __version__

_PAGE_WAIT_PROPERTIES: dict[str, Any] = {
    "url": {"type": "string", "description": "HTTP(S) or about URL to load in the selected existing tab."},
    "wait_until": {
        "type": "string",
        "enum": list(WAIT_UNTIL),
        "description": "Page readiness to await. Navigation defaults to domcontentloaded.",
    },
    "wait_for_selector": {
        "type": "string",
        "minLength": 1,
        "maxLength": 8192,
        "description": "Playwright selector matching one element; wait for it to become visible.",
    },
    "timeout_ms": {
        "type": "integer",
        "minimum": 1,
        "maximum": MAX_WAIT_TIMEOUT_MS,
        "default": DEFAULT_WAIT_TIMEOUT_MS,
        "description": "Shared navigation and readiness/selector wait budget in milliseconds.",
    },
}

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "profile_list",
        "description": (
            "List profiles with effective engines and runtime statuses. Status checks may clean stale "
            "runtime records and terminate verified orphan browsers."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "profile_launch",
        "description": "Launch a profile session or attach to the running instance.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile_id": {"type": "string"},
                "headless": {"type": "boolean"},
                "tabs": {"type": "integer"},
            },
            "required": ["profile_id"],
        },
    },
    {
        "name": "profile_frames",
        "description": (
            "Discover a bounded frame hierarchy in an existing tab. Requires a running session; "
            "never creates tabs or starts a browser. Main-document navigation invalidates IDs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile_id": {"type": "string"},
                "tab_index": {"type": "integer"},
                "timeout_ms": deepcopy(_PAGE_WAIT_PROPERTIES["timeout_ms"]),
            },
            "required": ["profile_id"],
        },
    },
    {
        "name": "profile_read_state",
        "description": (
            "Read a tab URL, title, and Markdown content, optionally navigating and waiting first. "
            "Without frame_id, auto-starts stopped Playwright profiles "
            "headlessly with their saved preset; Direct requires explicit launch."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile_id": {"type": "string"},
                "tab_index": {"type": "integer"},
                "frame_id": {
                    "type": "string",
                    "description": "Opaque ID from profile_frames; requires the existing session.",
                },
                **deepcopy(_PAGE_WAIT_PROPERTIES),
            },
            "required": ["profile_id"],
        },
    },
    {
        "name": "profile_navigate",
        "description": (
            "Navigate an existing tab and optionally wait for page readiness or a visible selector. "
            "Invalidates snapshot refs, including same-document navigation. "
            "Without frame_id, auto-starts stopped "
            "Playwright profiles with their saved preset; Direct requires explicit launch."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile_id": {"type": "string"},
                "tab_index": {"type": "integer"},
                "frame_id": {
                    "type": "string",
                    "description": "Opaque ID from profile_frames; requires the existing session.",
                },
                **deepcopy(_PAGE_WAIT_PROPERTIES),
            },
            "required": ["profile_id", "url"],
        },
    },
    {
        "name": "profile_get_snapshot",
        "description": (
            "Compact accessibility snapshot with @eN refs, or scoped @f...eN refs when frame_id is set. "
            "Frame selection and timeout_ms require an existing session and frame_id respectively. "
            "Without frame_id, auto-starts stopped Playwright profiles with their saved preset; "
            "Direct requires explicit launch."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile_id": {"type": "string"},
                "tab_index": {"type": "integer"},
                "timeout_ms": deepcopy(_PAGE_WAIT_PROPERTIES["timeout_ms"]),
                "frame_id": {
                    "type": "string",
                    "description": "Opaque ID from profile_frames; requires the existing session.",
                },
            },
            "required": ["profile_id"],
        },
    },
    {
        "name": "profile_interact",
        "description": (
            "Click, fill, press, or select a snapshot ref (@f...eN with frame_id, otherwise @eN). "
            "Requires a running session "
            "and a current snapshot; never auto-starts. Optionally await an exact expected_url "
            "and/or visible wait_for_selector within one timeout_ms budget. "
            "Optional dialog_action handles alerts/confirms/prompts during this request only; "
            "overflow or failed recovery can close the affected tab. "
            "Never automatically repeat an action after a timeout or uncertain result."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile_id": {"type": "string"},
                "action": {"type": "string"},
                "ref": {"type": "string"},
                "value": {"type": "string"},
                "dialog_action": {
                    "type": "string",
                    "enum": ["accept", "dismiss"],
                    "description": "Handle alert/confirm/prompt dialogs during this interaction only.",
                },
                "dialog_prompt_text": {
                    "type": "string",
                    "description": "Prompt input for accept only; at most 4096 characters. Never echoed.",
                },
                "dialog_max_count": {
                    "type": "integer",
                    "description": "Maximum dialogs to handle: 1-10, default 3.",
                },
                "expected_url": {
                    "type": "string",
                    "description": "Exact absolute HTTP(S) URL expected after the action.",
                },
                "wait_for_selector": _PAGE_WAIT_PROPERTIES["wait_for_selector"],
                "timeout_ms": {
                    "type": "integer",
                    "description": "Shared interaction and outcome-wait budget, 1-25000 ms; default 20000.",
                },
                "tab_index": {"type": "integer"},
                "frame_id": {
                    "type": "string",
                    "description": "Opaque ID from profile_frames; requires the existing session.",
                },
            },
            "required": ["profile_id", "action", "ref"],
        },
    },
    {
        "name": "profile_eval",
        "description": (
            "Evaluate JavaScript in the authenticated page with a timeout. Auto-starts stopped Playwright "
            "profiles headlessly with their saved preset; Direct requires explicit launch."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile_id": {"type": "string"},
                "script": {"type": "string"},
                "tab_index": {"type": "integer"},
            },
            "required": ["profile_id", "script"],
        },
    },
    {
        "name": "profile_close",
        "description": "Gracefully terminate the session and free locks.",
        "inputSchema": {
            "type": "object",
            "properties": {"profile_id": {"type": "string"}},
            "required": ["profile_id"],
        },
    },
    {
        "name": "profile_cookies_get",
        "description": (
            "Export live session cookies. Values are redacted unless redact_values is false. "
            "Auto-starts stopped Playwright profiles headlessly with their saved preset; "
            "Direct requires explicit launch."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile_id": {"type": "string"},
                "urls": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Full-URL filters (scheme required).",
                },
                "domains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Domain filters; matches equals-or-endswith.",
                },
                "session_only": {"type": "boolean"},
                "redact_values": {"type": "boolean", "default": True},
            },
            "required": ["profile_id"],
        },
    },
    {
        "name": "profile_cookies_set",
        "description": (
            "Inject cookies into the live context without a browser restart. Auto-starts stopped "
            "Playwright profiles headlessly with their saved preset; Direct requires explicit launch."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile_id": {"type": "string"},
                "cookies": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Playwright cookie objects; each needs name, value, and url or domain.",
                },
            },
            "required": ["profile_id", "cookies"],
        },
    },
    {
        "name": "profile_cookies_delete",
        "description": (
            "Delete matching live cookies by entries (name+domain+path) or urls. Auto-starts stopped "
            "Playwright profiles headlessly with their saved preset; Direct requires explicit launch."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile_id": {"type": "string"},
                "entries": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Cookie selectors with name and domain or url.",
                },
                "urls": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Full-URL filters (scheme required).",
                },
            },
            "required": ["profile_id"],
        },
    },
    {
        "name": "profile_tabs",
        "description": (
            "List open tabs with index, title, and URL. Does not auto-start the profile. "
            "May clean stale runtime state or create an empty page when connecting to a Direct session."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"profile_id": {"type": "string"}},
            "required": ["profile_id"],
        },
    },
    {
        "name": "profile_open_tab",
        "description": (
            "Open a new tab, optionally navigating to a URL. Auto-starts stopped Playwright profiles "
            "headlessly with their saved preset; Direct requires explicit launch."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile_id": {"type": "string"},
                "url": {"type": "string"},
            },
            "required": ["profile_id"],
        },
    },
    {
        "name": "profile_close_tab",
        "description": "Close a tab by its 0-based index. Requires a running session; never auto-starts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile_id": {"type": "string"},
                "index": {"type": "integer"},
            },
            "required": ["profile_id", "index"],
        },
    },
    {
        "name": "profile_screenshot",
        "description": (
            "Capture a PNG screenshot of a tab as a base64 image content block. Auto-starts stopped "
            "Playwright profiles headlessly with their saved preset; Direct requires explicit launch."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile_id": {"type": "string"},
                "tab_index": {"type": "integer"},
                "full_page": {"type": "boolean"},
                "url": {"type": "string"},
            },
            "required": ["profile_id"],
        },
    },
    {
        "name": "profile_pdf",
        "description": (
            "Export the tab as PDF; returns a base64 resource content block. Requires headless; "
            "does not restart headed sessions. Auto-starts stopped Playwright profiles headlessly "
            "with their saved preset; Direct requires explicit launch."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile_id": {"type": "string"},
                "tab_index": {"type": "integer"},
                "url": {"type": "string"},
            },
            "required": ["profile_id"],
        },
    },
    {
        "name": "profile_coherence",
        "description": "Score the profile's egress/identity coherence (0-100) with per-deduction reasons.",
        "inputSchema": {
            "type": "object",
            "properties": {"profile_id": {"type": "string"}},
            "required": ["profile_id"],
        },
    },
    {
        "name": "profile_config_get",
        "description": "Read the profile's launch preset (proxy redacted).",
        "inputSchema": {
            "type": "object",
            "properties": {"profile_id": {"type": "string"}},
            "required": ["profile_id"],
        },
    },
    {
        "name": "profile_config_set",
        "description": "Update preset values: default-tabs, proxy, user-agent, locale, or timezone.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile_id": {"type": "string"},
                "setting": {
                    "type": "string",
                    "enum": ["default-tabs", "proxy", "user-agent", "locale", "timezone"],
                },
                "value": {"type": "string"},
            },
            "required": ["profile_id", "setting", "value"],
        },
    },
]

TOOL_SPECS.extend(MANAGEMENT_TOOLS)
_TOOL_NAMES = frozenset(spec["name"] for spec in TOOL_SPECS)

# Protocol versions this server can honor. A client proposing one of these
# gets it echoed back; anything else (including future versions) downgrades
# to the server's latest supported version per the MCP negotiation rules.
SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18"})
SERVER_PROTOCOL_VERSION = max(SUPPORTED_PROTOCOL_VERSIONS)

# Text mirrors of successful tool results are capped; the full payload always
# lives in structuredContent. Prevents doubling large results on the wire.
_TEXT_MIRROR_LIMIT = 200_000


def negotiate_protocol_version(client_version: Any) -> str:
    if isinstance(client_version, str) and client_version in SUPPORTED_PROTOCOL_VERSIONS:
        return client_version
    return SERVER_PROTOCOL_VERSION


# --- resources ---------------------------------------------------------------

RESOURCE_KINDS = ("status", "cookies-summary", "coherence-report")

RESOURCE_TEMPLATES: list[dict[str, Any]] = [
    {
        "uriTemplate": "profiledock://profiles/{profile_id}/status",
        "name": "Profile status",
        "description": "Identity, effective engine, and runtime status for one profile.",
        "mimeType": "application/json",
    },
    {
        "uriTemplate": "profiledock://profiles/{profile_id}/cookies-summary",
        "name": "Cookie summary",
        "description": "Cookie names and scope for one profile. Values are always redacted.",
        "mimeType": "application/json",
    },
    {
        "uriTemplate": "profiledock://profiles/{profile_id}/coherence-report",
        "name": "Coherence report",
        "description": "Egress/identity coherence score with per-deduction reasons.",
        "mimeType": "application/json",
    },
]


def list_resources(dispatcher: Any = None) -> list[dict[str, Any]]:
    # MCP spec: resources/list returns concrete Resource objects (with uri);
    # parameterized shapes belong in resources/templates/list.
    if dispatcher is None:
        from .commands.mcp import MCPToolDispatcher

        dispatcher = MCPToolDispatcher()
    resources: list[dict[str, Any]] = []
    if dispatcher is None:
        return resources
    try:
        profiles = dispatcher.call_tool("profile_list", {})
    except Exception:
        return resources
    for profile in profiles.get("profiles", []):
        profile_id = profile.get("id")
        if not isinstance(profile_id, str) or not profile_id:
            continue
        for template in RESOURCE_TEMPLATES:
            entry = deepcopy(template)
            entry["uri"] = template["uriTemplate"].replace("{profile_id}", profile_id)
            del entry["uriTemplate"]
            resources.append(entry)
    return resources


def list_resource_templates() -> list[dict[str, Any]]:
    return deepcopy(RESOURCE_TEMPLATES)


def parse_resource_uri(uri: str) -> tuple[str, str]:
    """Split a profiledock:// URI into (profile_id, kind)."""
    prefix = "profiledock://profiles/"
    if not isinstance(uri, str) or not uri.startswith(prefix):
        raise ValueError("unknown resource URI scheme")
    remainder = uri[len(prefix) :]
    profile_id, _, kind = remainder.partition("/")
    if not profile_id or kind not in RESOURCE_KINDS:
        raise ValueError("unknown resource URI")
    return profile_id, kind


# --- prompts ------------------------------------------------------------------

PROMPT_TEMPLATES: list[dict[str, Any]] = [
    {
        "name": "login-and-persist",
        "description": "Open a session, let the operator log in, and verify the cookies persisted.",
        "arguments": [
            {"name": "profile", "description": "Profile name or ID to use.", "required": True},
        ],
    },
    {
        "name": "verify-coherence",
        "description": "Run the coherence report for a profile and explain each deduction.",
        "arguments": [
            {"name": "profile", "description": "Profile name or ID to audit.", "required": True},
        ],
    },
    {
        "name": "fleet-sweep",
        "description": "Read the state of every profile in the fleet and summarize which are live.",
        "arguments": [],
    },
]


def list_prompts() -> list[dict[str, Any]]:
    return deepcopy(PROMPT_TEMPLATES)


def _prompt_text(name: str, arguments: dict[str, Any]) -> str:
    if name == "login-and-persist":
        profile = str(arguments.get("profile", ""))
        return (
            f"Persistent-login workflow for profile '{profile}':\n"
            f"1. Call profile_launch with profile_id='{profile}'.\n"
            "2. Ask the operator to complete the login in the opened window.\n"
            "3. Call profile_tabs to confirm the session tab is open.\n"
            "4. Call profile_get_snapshot and read the page state to confirm the logged-in view.\n"
            f"5. Call profile_cookies_get with profile_id='{profile}' (keep redaction on) to "
            "confirm session cookies exist; report names and scope, never values.\n"
            "6. When the operator asks to stop, call profile_close. The cookies persist on disk "
            "and the next launch is already logged in."
        )
    if name == "verify-coherence":
        profile = str(arguments.get("profile", ""))
        return (
            f"Coherence audit workflow for profile '{profile}':\n"
            f"1. Call profile_coherence with profile_id='{profile}'.\n"
            "2. Report the score, egress IP, and each deduction's id and reason.\n"
            "3. If any timezone/locale deduction appears, explain the mismatch and suggest "
            "the operator run 'profiledock coherence <profile> --fix' (or apply "
            "profile_config_set with the detected timezone/locale values).\n"
            "4. Re-run profile_coherence after any fix to confirm is_coherent is true."
        )
    if name == "fleet-sweep":
        return (
            "Fleet sweep workflow:\n"
            "1. Call profile_list and note each profile's status.\n"
            "2. For every running profile, call profile_tabs to enumerate open tabs.\n"
            "3. For one representative tab per running profile, call profile_read_state "
            "(tab_index 0) and summarize the page title and URL.\n"
            "4. Summarize the fleet: which profiles are running, which are stopped, and any "
            "session that looks stale. Do not close or modify anything unless asked."
        )
    raise ValueError("unknown prompt")


class ToolDispatcher(Protocol):
    def call_tool(self, name: str, arguments: dict[str, Any]) -> Any: ...


def list_tools() -> list[dict[str, Any]]:
    tools = deepcopy(TOOL_SPECS)
    # Even report tools can migrate metadata and replace backups during profile loading.
    for spec in tools:
        spec["annotations"] = {"readOnlyHint": False, "destructiveHint": True}
    return tools


def render_snapshot(ax_tree: dict[str, Any]) -> str:
    from .ax_snapshot import render_snapshot as render

    return render(ax_tree)


def validate_tool_arguments(name: str, arguments: Any) -> dict[str, Any]:
    if not isinstance(name, str) or name not in _TOOL_NAMES:
        raise ValueError("unknown tool")
    if not isinstance(arguments, dict):
        raise ValueError("tool arguments must be an object")
    encode_request(arguments)
    schema = next(spec["inputSchema"] for spec in TOOL_SPECS if spec["name"] == name)
    properties = schema["properties"]
    if set(arguments) - set(properties):
        raise ValueError("unknown tool argument")
    if any(key not in arguments for key in schema.get("required", [])):
        raise ValueError("missing required tool argument")
    types = {"string": str, "integer": int, "boolean": bool, "array": list}
    item_types = {"string": str, "object": dict, "integer": int}
    for key, value in arguments.items():
        prop = properties[key]
        if type(value) is not types[prop["type"]]:
            raise ValueError(f"invalid type for {key}")
        if prop["type"] == "array" and "items" in prop:
            expected_item = item_types[prop["items"]["type"]]
            items = cast("list[Any]", value)
            if any(type(item) is not expected_item for item in items):
                raise ValueError(f"invalid item type in {key}")
        if "enum" in prop and value not in prop["enum"]:
            raise ValueError(f"invalid value for {key}")
    if "profile_id" in arguments and not arguments["profile_id"].strip():
        raise ValueError("profile_id must not be empty")
    if "tabs" in arguments and arguments["tabs"] < 1:
        raise ValueError("tabs must be at least 1")
    if "tab_index" in arguments and arguments["tab_index"] < 0:
        raise ValueError("tab_index must not be negative")
    if "index" in arguments and arguments["index"] < 0:
        raise ValueError("index must not be negative")
    if name in {"profile_navigate", "profile_read_state"}:
        if "url" in arguments:
            validate_url(arguments["url"])
        validate_navigation_options(arguments, require_url=name == "profile_navigate")
    if "frame_id" in arguments:
        validate_frame_id(arguments["frame_id"])
    if name in {"profile_frames", "profile_get_snapshot"}:
        validate_navigation_options({key: arguments[key] for key in ("timeout_ms",) if key in arguments})
    if name == "profile_get_snapshot" and "timeout_ms" in arguments and "frame_id" not in arguments:
        raise ValueError("snapshot timeout_ms requires frame_id")
    if name == "profile_interact":
        validate_interaction_options(arguments)
    return dict(arguments)


def _handle_request(dispatcher: Any, request: Any) -> dict[str, Any] | None:
    envelope: dict[str, Any] = {"jsonrpc": "2.0", "id": None}
    if not isinstance(request, dict):
        return {**envelope, "error": {"code": -32600, "message": "invalid request"}}
    if "id" in request and type(request["id"]) not in (int, str):
        return {**envelope, "error": {"code": -32600, "message": "invalid request ID"}}
    envelope["id"] = request.get("id")
    method = request.get("method")
    if request.get("jsonrpc") != "2.0" or not isinstance(method, str):
        return {**envelope, "error": {"code": -32600, "message": "invalid request"}}
    if "id" not in request:
        # Notifications never produce responses, regardless of method or params.
        return None
    params = request.get("params", {})
    if not isinstance(params, dict):
        return {**envelope, "error": {"code": -32602, "message": "params must be an object"}}
    if method == "initialize":
        return {
            **envelope,
            "result": {
                "protocolVersion": negotiate_protocol_version(params.get("protocolVersion")),
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                    "prompts": {"listChanged": False},
                },
                "serverInfo": {"name": "profiledock", "version": __version__},
            },
        }
    if method == "ping":
        return {**envelope, "result": {}}
    if method == "tools/list":
        return {**envelope, "result": {"tools": list_tools()}}
    if method == "resources/list":
        return {**envelope, "result": {"resources": list_resources(dispatcher)}}
    if method == "resources/templates/list":
        return {**envelope, "result": {"resourceTemplates": list_resource_templates()}}
    if method == "resources/read":
        uri = params.get("uri")
        try:
            profile_id, kind = parse_resource_uri(uri if isinstance(uri, str) else "")
        except ValueError as exc:
            return {**envelope, "error": {"code": -32602, "message": redact_sensitive_data(str(exc))}}
        try:
            content = dispatcher.read_resource(profile_id, kind)
            content_text = json.dumps(content, allow_nan=False)
        except Exception as exc:
            # Withhold ambiguous credentials, including schemeless forms.
            message = redact_sensitive_data(str(exc)) or "resource read failed"
            if "@" in message and any(marker in message for marker in (":", "%", "://")):
                message = "resource read failed (details withheld)"
            return {**envelope, "error": {"code": -32603, "message": message}}
        return {
            **envelope,
            "result": {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": content_text,
                    }
                ]
            },
        }
    if method == "prompts/list":
        return {**envelope, "result": {"prompts": list_prompts()}}
    if method == "prompts/get":
        name = params.get("name")
        template = next((p for p in PROMPT_TEMPLATES if p["name"] == name), None)
        if not isinstance(name, str) or template is None:
            return {**envelope, "error": {"code": -32602, "message": "unknown prompt"}}
        prompt_args = params.get("arguments", {})
        if not isinstance(prompt_args, dict):
            return {**envelope, "error": {"code": -32602, "message": "arguments must be an object"}}
        for argument in template["arguments"]:
            value = prompt_args.get(argument["name"], "")
            if not isinstance(value, str):
                return {
                    **envelope,
                    "error": {
                        "code": -32602,
                        "message": f"prompt argument must be a string: {argument['name']}",
                    },
                }
            if argument.get("required") and not value.strip():
                return {
                    **envelope,
                    "error": {"code": -32602, "message": f"missing prompt argument: {argument['name']}"},
                }
        text = _prompt_text(name, prompt_args)
        return {
            **envelope,
            "result": {
                "description": template["description"],
                "messages": [
                    {
                        "role": "user",
                        "content": {"type": "text", "text": text},
                    }
                ],
            },
        }
    if method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or name not in _TOOL_NAMES:
            return {**envelope, "error": {"code": -32602, "message": "unknown tool"}}
        try:
            arguments = validate_tool_arguments(name, params.get("arguments", {}))
        except ValueError as exc:
            return {**envelope, "error": {"code": -32602, "message": redact_sensitive_data(str(exc))}}
        try:
            result = dispatcher.call_tool(name, arguments)
            blocks: list[dict[str, Any]]
            structured: dict[str, Any] | None
            if isinstance(result, dict) and isinstance(result.get("content"), list):
                structured = {key: value for key, value in result.items() if key != "content"}
                blocks = [{"type": "text", "text": json.dumps(structured, allow_nan=False)}]
                blocks.extend(result["content"])
            else:
                structured = result
                payload_text = json.dumps(result, allow_nan=False)
                # structuredContent already carries the full payload; the text
                # mirror is a fallback for text-only clients, so cap it to
                # avoid doubling large results (big cookie jars, long pages).
                if len(payload_text) > _TEXT_MIRROR_LIMIT:
                    payload_text = (
                        payload_text[:_TEXT_MIRROR_LIMIT]
                        + "... [truncated; full result in structuredContent]"
                    )
                blocks = [{"type": "text", "text": payload_text}]
            failed = False
        except AccessRestricted as exc:
            structured = {"error": {"code": exc.category, "message": str(exc), "retryable": False}}
            blocks = [{"type": "text", "text": str(exc)}]
            failed = True
        except AutomationDisabled as exc:
            structured = {
                "error": {
                    "code": "AUTOMATION_DISABLED",
                    "engine": "manual",
                    "message": str(exc),
                    "retryable": False,
                }
            }
            blocks = [{"type": "text", "text": str(exc)}]
            failed = True
        except Exception as exc:
            content = redact_sensitive_data(str(exc)) or "tool execution failed"
            blocks = [{"type": "text", "text": content}]
            structured = redact_record(exc.to_result()) if isinstance(exc, InteractionError) else None
            failed = True
        result_body: dict[str, Any] = {
            "content": blocks,
            "isError": failed,
        }
        if structured is not None:
            result_body["structuredContent"] = structured
        return {**envelope, "result": result_body}
    return {**envelope, "error": {"code": -32601, "message": "unknown method"}}


def serve_stdio(dispatcher: Any, stdin: Any = None, stdout: Any = None) -> None:
    import sys

    if stdin is None:
        stdin = sys.stdin
        if hasattr(stdin, "reconfigure"):
            stdin.reconfigure(encoding="utf-8")
    if stdout is None:
        stdout = sys.stdout
        if hasattr(stdout, "reconfigure"):
            stdout.reconfigure(encoding="utf-8")
    reader = getattr(stdin, "buffer", stdin)
    response: dict[str, Any] | None = None
    while True:
        raw = reader.readline(MAX_REQUEST_BYTES + 3)
        if not raw:
            break
        try:
            body = request_line_body(raw)
            if len(body) > MAX_REQUEST_BYTES:
                delimiter = b"\n" if isinstance(raw, bytes) else "\n"
                while raw and not raw.endswith(delimiter):
                    raw = reader.readline(MAX_REQUEST_BYTES + 3)
                response = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": REQUEST_TOO_LARGE},
                }
            elif not body.strip():
                continue
            else:
                request = json.loads(body.decode("utf-8"))
                response = _handle_request(dispatcher, request)
        except (json.JSONDecodeError, ValueError, TypeError, UnicodeError, RecursionError):
            response = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "parse error"},
            }
        if response is not None:
            stdout.write(json.dumps(response, separators=(",", ":")) + "\n")
            stdout.flush()
