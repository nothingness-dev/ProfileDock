from __future__ import annotations

import io
import json
import threading
import urllib.request
from typing import Any

import typer

from ..cli_contract import EXIT_USER_ERROR
from ..cli_support import display_launch_config, redact_proxy
from ..engine import session_engine
from ..interaction import INTERACTION_OPTIONS, InteractionError
from ..process.channel import operation
from ..process.errors import AutomationDisabled
from .mcp_management import MANAGEMENT_NAMES, manage


def _get_manager() -> Any:
    from ..cli import manager

    return manager()


def _resolve(manager: Any, profile_id: str) -> Any:
    return manager.resolve(profile_id)


def _start_profile(profile: Any, *, headless: bool, tabs: int | None = None) -> dict[str, Any]:
    from ..cli import runtime_path, start_controller, start_direct_chrome
    from ..launch_service import (
        build_launch_plan,
        execute_launch,
        launch_warnings,
        preview_tabs,
    )

    plan = build_launch_plan(profile, tabs=preview_tabs(profile, tabs))
    runtime = runtime_path(profile)
    if headless and plan.engine != "playwright":
        raise ValueError("headless requires the Playwright engine; launch Direct profiles explicitly")
    execute_launch(
        profile,
        plan,
        runtime,
        start_direct=start_direct_chrome,
        start_playwright=start_controller,
        headless=headless,
    )
    result = {"profile_id": profile.id, "status": "started", "tabs": plan.tabs, "engine": plan.engine}
    if launch_warnings(plan):
        result["warnings"] = launch_warnings(plan)
    try:
        _get_manager().mark_launched(profile.id, exact=True, expected=profile.identity)
    except Exception:
        result["warning"] = "browser launched but launch timestamp was not saved"
    return result


@operation(30)
def _send_ipc(
    profile: Any, cmd: str, args: dict[str, Any] | None = None, *, auto_start_headless: bool = False
) -> dict[str, Any]:
    from ..cli import runtime_path, send_controller_command
    from ..process.ipc import _encode_controller_command
    from ..process_manager import ProfileRunningError, get_status

    _encode_controller_command(cmd, args)
    runtime = runtime_path(profile)
    status = get_status(profile.data_dir, runtime_dir=runtime)
    from ..engine import resolve_engine_strict

    engine = session_engine(profile, runtime) if status == "running" else resolve_engine_strict(None, profile)
    if engine == "manual":
        raise AutomationDisabled()
    launch_result: dict[str, Any] = {}
    if status != "running":
        if status in {"stopped", "crashed"} and auto_start_headless:
            launch_result = _start_profile(profile, headless=True)
        else:
            raise ProfileRunningError(
                f"profile '{profile.id}' is {status}; launch it first or finish the current operation"
            )
    try:
        result = send_controller_command(
            profile.data_dir, cmd=cmd, args=args, runtime_dir=runtime, auto_start_headless=False
        )
    except (InteractionError, ProfileRunningError):
        raise
    except Exception:
        if cmd in {"interact_wait", "interact_dialog", "frame_interact"}:
            raise InteractionError(
                "Interaction communication failed; whether the action took effect is unknown. "
                "Do not automatically retry.",
                "transport",
                None,
            ) from None
        raise
    if "warning" in launch_result:
        result["warning"] = launch_result["warning"]
    return result


def _metadata(profile: Any, *, recover_orphan: bool = False) -> dict[str, Any]:
    from ..cli import runtime_path
    from ..engine import resolve_engine_strict
    from ..process_manager import get_status

    runtime = runtime_path(profile)
    status = get_status(profile.data_dir, clean_stale=recover_orphan, effective=True, runtime_dir=runtime)
    return {
        "id": profile.id,
        "name": profile.name,
        "engine": session_engine(profile, runtime)
        if status in {"running", "starting", "closing"}
        else resolve_engine_strict(None, profile),
        "status": status,
    }


class MCPToolDispatcher:
    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        from ..cli import runtime_path, send_controller_command
        from ..mcp_server import validate_tool_arguments
        from ..process_manager import get_status

        args = validate_tool_arguments(name, arguments if arguments is not None else {})
        if name == "profile_launch_preview":
            from .mcp_management import launch_preview

            return launch_preview(args)
        manager = _get_manager()
        if name in MANAGEMENT_NAMES:
            return manage(manager, name, args)
        if name == "profile_list":
            profiles = [_metadata(profile, recover_orphan=True) for profile in manager.list_profiles()]
            return {"profiles": profiles}
        if name == "profile_launch":
            profile = _resolve(manager, str(args.get("profile_id", "")))
            runtime = runtime_path(profile)
            status = get_status(profile.data_dir, runtime_dir=runtime)
            if status == "running":
                attached: dict[str, Any] = {"profile_id": profile.id, "status": "attached"}
                ignored = [key for key in ("headless", "tabs") if key in args]
                if ignored:
                    attached["ignored_options"] = ignored
                if session_engine(profile, runtime) == "manual":
                    return {**attached, "engine": "manual"}
                result = send_controller_command(
                    profile.data_dir,
                    cmd="tabs",
                    runtime_dir=runtime,
                    auto_start_headless=False,
                )
                return {**attached, "tabs": result["tabs"]}
            if status not in {"stopped", "crashed"}:
                raise ValueError(f"profile is {status}; resolve its runtime state before launching")
            return _start_profile(profile, headless=args.get("headless", False), tabs=args.get("tabs"))
        if name == "profile_frames" or "frame_id" in args:
            command = {
                "profile_frames": "frames",
                "profile_read_state": "frame_read",
                "profile_get_snapshot": "frame_snapshot",
                "profile_navigate": "frame_navigate",
                "profile_interact": "frame_interact",
            }[name]
            frame_args = {key: value for key, value in args.items() if key not in {"profile_id", "tab_index"}}
            frame_args["tab"] = args.get("tab_index", 0)
            try:
                profile = _resolve(manager, args["profile_id"])
                return _send_ipc(profile, command, frame_args)
            except (InteractionError, AutomationDisabled):
                raise
            except Exception:
                if command == "frame_interact":
                    raise InteractionError(
                        "Frame interaction rejected before dispatch; check the running session.",
                        "pre_action",
                        False,
                    ) from None
                raise
        if name == "profile_interact":
            interaction_options = {key: args[key] for key in INTERACTION_OPTIONS if key in args}
            try:
                profile = _resolve(manager, args["profile_id"])
                return _send_ipc(
                    profile,
                    cmd=("interact_dialog" if "dialog_action" in interaction_options else "interact_wait")
                    if interaction_options
                    else "interact",
                    args={
                        "action": args["action"],
                        "ref": args["ref"],
                        "value": args.get("value"),
                        "tab": args.get("tab_index", 0),
                        **interaction_options,
                    },
                )
            except (InteractionError, AutomationDisabled):
                raise
            except Exception:
                if interaction_options:
                    raise InteractionError(
                        "Interaction rejected before action dispatch; check the running session.",
                        "pre_action",
                        False,
                    ) from None
                raise
        if name in {
            "profile_navigate",
            "profile_read_state",
            "profile_get_snapshot",
            "profile_eval",
        }:
            profile = _resolve(manager, str(args.get("profile_id", "")))
            tab = args.get("tab_index", 0)
            if name in {"profile_read_state", "profile_navigate"}:
                navigation_args = {
                    key: value for key, value in args.items() if key not in {"profile_id", "tab_index"}
                }
                if name == "profile_navigate":
                    command = "navigate"
                else:
                    command = "read_page_wait" if navigation_args else "read_page"
                navigation_args["tab"] = tab
                return _send_ipc(
                    profile,
                    cmd=command,
                    args=navigation_args,
                    auto_start_headless=True,
                )
            if name == "profile_get_snapshot":
                return _send_ipc(
                    profile,
                    cmd="snapshot",
                    args={"tab": tab},
                    auto_start_headless=True,
                )
            return _send_ipc(
                profile,
                cmd="eval",
                args={"script": args.get("script", ""), "tab": tab},
                auto_start_headless=True,
            )
        if name == "profile_close":
            from ..cli import close_controller

            profile = _resolve(manager, str(args.get("profile_id", "")))
            close_controller(profile.data_dir, runtime_dir=runtime_path(profile))
            return {"profile_id": profile.id, "status": "closed"}
        if name == "profile_cookies_get":
            profile = _resolve(manager, str(args.get("profile_id", "")))
            from ..commands.automation import _apply_cookie_filters

            urls = args.get("urls")
            res = _send_ipc(
                profile,
                "cookies",
                args={"urls": urls} if urls is not None else {},
                auto_start_headless=True,
            )
            cookies = _apply_cookie_filters(
                res.get("cookies", []),
                domains=args.get("domains"),
                session_only=bool(args.get("session_only", False)),
            )
            if args.get("redact_values", True):
                cookies = [{**c, "value": ""} for c in cookies]
            result = {"profile_id": profile.id, "cookies": cookies}
            if not args.get("redact_values", True):
                result["cookies"] = []
                result["values_in_text_only"] = True
                result["content"] = [
                    {
                        "type": "text",
                        "text": json.dumps({"profile_id": profile.id, "cookies": cookies}, allow_nan=False),
                    }
                ]
            if "warning" in res:
                result["warning"] = res["warning"]
            return result
        if name == "profile_cookies_set":
            profile = _resolve(manager, str(args.get("profile_id", "")))
            return _send_ipc(
                profile,
                "set_cookies",
                args={"set_cookies": args.get("cookies", [])},
                auto_start_headless=True,
            )
        if name == "profile_cookies_delete":
            profile = _resolve(manager, str(args.get("profile_id", "")))
            from ..validation import validate_cookie_url_filter

            if "entries" not in args and "urls" not in args:
                raise ValueError("Cookie deletion requires entries or URLs")
            for key in ("entries", "urls"):
                if key in args and not args[key]:
                    raise ValueError("Cookie deletion filters must not be empty")
            for url in args.get("urls", []):
                validate_cookie_url_filter(url)
            for entry in args.get("entries", []):
                for field in ("name", "domain", "url", "path"):
                    if (field == "name" or field in entry) and (
                        not isinstance(entry.get(field), str) or not entry[field].strip()
                    ):
                        raise ValueError("Invalid cookie deletion selector")
                if "url" in entry:
                    validate_cookie_url_filter(entry["url"])
            delete_args: dict[str, Any] = {}
            if args.get("entries") is not None:
                delete_args["delete_cookies"] = args["entries"]
            if args.get("urls") is not None:
                delete_args["urls"] = args["urls"]
            return _send_ipc(
                profile,
                "delete_cookies",
                args=delete_args,
                auto_start_headless=True,
            )
        if name == "profile_tabs":
            profile = _resolve(manager, str(args.get("profile_id", "")))
            return _send_ipc(
                profile,
                "tabs",
            )
        if name == "profile_open_tab":
            profile = _resolve(manager, str(args.get("profile_id", "")))
            return _send_ipc(
                profile,
                "open_tab",
                args={"url": args.get("url", "about:blank")},
                auto_start_headless=True,
            )
        if name == "profile_close_tab":
            profile = _resolve(manager, str(args.get("profile_id", "")))
            return _send_ipc(
                profile,
                "close_tab",
                args={"index": args.get("index", 0)},
            )
        if name in {"profile_screenshot", "profile_pdf"}:
            import base64
            import tempfile
            from pathlib import Path as _Path

            profile = _resolve(manager, str(args.get("profile_id", "")))
            suffix = ".png" if name == "profile_screenshot" else ".pdf"
            handle = tempfile.NamedTemporaryFile(prefix="profiledock-mcp-", suffix=suffix, delete=False)  # noqa: SIM115 - closed immediately; path handed to the controller
            output_path = handle.name
            handle.close()
            ipc_args: dict[str, Any] = {"tab": args.get("tab_index", 0), "output": output_path}
            if args.get("url"):
                ipc_args["url"] = args["url"]
            if name == "profile_screenshot":
                ipc_args["full_page"] = bool(args.get("full_page", False))
            try:
                res = _send_ipc(
                    profile,
                    "screenshot" if name == "profile_screenshot" else "pdf",
                    args=ipc_args,
                    auto_start_headless=True,
                )
                blob = _Path(output_path).read_bytes()
            finally:
                try:
                    _Path(output_path).unlink(missing_ok=True)
                except OSError:
                    pass
            encoded = base64.b64encode(blob).decode("ascii")
            content: list[dict[str, Any]]
            if name == "profile_screenshot":
                content = [{"type": "image", "data": encoded, "mimeType": "image/png"}]
            else:
                resource_block: dict[str, Any] = {
                    "uri": f"file:///{profile.id}/export.pdf",
                    "mimeType": "application/pdf",
                    "blob": encoded,
                }
                content = [{"type": "resource", "resource": resource_block}]
            result = {
                "profile_id": profile.id,
                "url": res.get("url"),
                "title": res.get("title"),
                "bytes": res.get("bytes", len(blob)),
                "content": content,
            }
            if "warning" in res:
                result["warning"] = res["warning"]
            return result
        if name == "profile_coherence":
            profile = _resolve(manager, str(args.get("profile_id", "")))
            from ..coherence import check_coherence

            cfg = getattr(profile, "launch_config", None)
            proxy = cfg.proxy if cfg else None
            report = check_coherence(
                proxy=proxy,
                configured_timezone=cfg.timezone if cfg else None,
                configured_locale=cfg.locale if cfg else None,
            )
            return report.to_dict(profile=profile.id)
        if name == "profile_config_get":
            profile = _resolve(manager, str(args.get("profile_id", "")))

            cfg = getattr(profile, "launch_config", None)
            config_dict = display_launch_config(cfg) if cfg else _default_launch_config_dict()
            return {"profile_id": profile.id, "launch_config": config_dict}
        if name == "profile_config_set":
            from ..models import LaunchConfig as _LaunchConfig

            setting = str(args.get("setting", ""))
            value = str(args.get("value", ""))
            allowed = {"default-tabs", "proxy", "user-agent", "locale", "timezone"}
            if setting not in allowed:
                raise ValueError(
                    f"setting '{setting}' is not supported (allowed: {', '.join(sorted(allowed))})"
                )
            updates: dict[str, Any] = {}
            if setting == "default-tabs":
                if not value.isdigit() or int(value) < 1:
                    raise ValueError("default-tabs must be a positive integer >= 1")
                updates["default_tabs"] = int(value)
            elif not value.strip():
                updates[setting.replace("-", "_")] = None
            elif setting == "proxy":
                if value.lower() in ("none", "unset", "clear"):
                    updates["proxy"] = None
                else:
                    updates["proxy"] = value
            elif setting == "user-agent":
                updates["user_agent"] = value
            elif setting == "locale":
                updates["locale"] = value
            else:
                updates["timezone"] = value
            updated = manager.update_launch_config(str(args.get("profile_id", "")), **updates)
            cfg = getattr(updated, "launch_config", None) or _LaunchConfig()

            config_dict = display_launch_config(cfg)
            return {"profile_id": updated.id, "launch_config": config_dict}
        raise KeyError(name)

    def read_resource(self, profile_id: str, kind: str) -> dict[str, Any]:
        manager = _get_manager()
        profile = _resolve(manager, profile_id)
        if kind == "status":
            return _metadata(profile)
        if kind == "cookies-summary":
            from ..cli import runtime_path
            from ..commands.automation import _apply_cookie_filters
            from ..process_manager import get_status

            status = get_status(
                profile.data_dir, clean_stale=False, effective=True, runtime_dir=runtime_path(profile)
            )
            if status != "running":
                # Cookie names are only observable through a live session; a
                # stopped profile has no active jar to summarize.
                return {
                    "profile_id": profile.id,
                    "status": status,
                    "total": 0,
                    "cookies": [],
                    "note": "cookie summary requires a running session",
                }
            res = _send_ipc(
                profile,
                "cookies",
            )
            cookies = _apply_cookie_filters(res.get("cookies", []), domains=None, session_only=False)
            return {
                "profile_id": profile.id,
                "status": status,
                "total": len(cookies),
                "cookies": [
                    {"name": c.get("name"), "domain": c.get("domain"), "path": c.get("path")} for c in cookies
                ],
            }
        if kind == "coherence-report":
            from ..coherence import check_coherence

            cfg = getattr(profile, "launch_config", None)
            report = check_coherence(
                proxy=cfg.proxy if cfg else None,
                configured_timezone=cfg.timezone if cfg else None,
                configured_locale=cfg.locale if cfg else None,
            )
            return report.to_dict(profile=profile.id)
        raise ValueError(f"unknown resource kind '{kind}'")


def _default_launch_config_dict() -> dict[str, Any]:
    from ..models import LaunchConfig

    return LaunchConfig().to_dict()


def mcp_serve_command(
    http: bool = typer.Option(
        False,
        "--http",
        help="Serve over Streamable HTTP on /mcp instead of stdio.",
    ),
    host: str | None = typer.Option(
        None,
        "--host",
        help="Bind address (default 127.0.0.1; non-loopback needs --allow-remote).",
    ),
    port: int = typer.Option(
        8765,
        "--port",
        min=0,
        max=65535,
        help="TCP port for the HTTP transport.",
    ),
    token: str | None = typer.Option(
        None,
        "--token",
        help="Bearer token clients must present. Generated and printed when omitted.",
    ),
    allow_remote: bool = typer.Option(
        False,
        "--allow-remote",
        help="Permit binding to a non-loopback host.",
    ),
    allow_origin: list[str] | None = typer.Option(
        None,
        "--allow-origin",
        help="Browser Origin allowed on non-loopback binds (repeatable); requires --allow-remote.",
    ),
) -> None:
    """Serve the MCP tool contract over stdio or Streamable HTTP."""
    if not http:
        from ..mcp_server import serve_stdio

        serve_stdio(MCPToolDispatcher())
        return
    import secrets
    import time

    from ..cli_support import fail_exception
    from ..mcp_http import MCPSecurityError, serve_http

    generated = token is None
    resolved_token = token if token is not None else secrets.token_urlsafe(32)
    allowed_origins = frozenset(allow_origin) if allow_origin else None
    try:
        server = serve_http(
            MCPToolDispatcher(),
            host,
            port,
            resolved_token,
            allow_remote=allow_remote,
            allowed_origins=allowed_origins,
        )
    except (MCPSecurityError, OSError, ValueError) as exc:
        fail_exception(exc)
        return
    if generated:
        typer.echo(
            "Generated bearer token (pass it to clients as 'Authorization: Bearer <token>'; "
            "it will not be shown again):",
            err=True,
        )
        typer.echo(resolved_token, err=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()


def _doctor_checks() -> list[dict[str, Any]]:
    from ..mcp_http import MCPHTTPServer
    from ..mcp_server import (
        _handle_request,
        list_prompts,
        list_resource_templates,
        list_resources,
        list_tools,
    )

    checks: list[dict[str, Any]] = []

    def record(check_id: str, ok: bool, detail: str, **extra: Any) -> None:
        entry: dict[str, Any] = {"id": check_id, "status": "ok" if ok else "failed", "detail": detail}
        entry.update(extra)
        checks.append(entry)

    dispatcher = MCPToolDispatcher()

    # 1. Version negotiation echoes a supported client version.
    response = _handle_request(
        dispatcher,
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
    )
    negotiated = (response or {}).get("result", {}).get("protocolVersion")
    record(
        "protocol_negotiation",
        negotiated == "2025-06-18",
        f"initialize negotiated protocol {negotiated}",
    )

    # 2. Tool surface discovery.
    tools = list_tools()
    record("tools_listed", len(tools) >= 18, f"{len(tools)} tools discovered", count=len(tools))

    # 3. Resource templates discoverable (concrete resources scale with
    # profile count; the template catalog is the invariant).
    templates = list_resource_templates()
    concrete = list_resources()
    record(
        "resources_listed",
        len(templates) >= 3,
        f"{len(templates)} resource templates, {len(concrete)} concrete resources",
    )

    # 4. Prompt templates discoverable.
    prompts = list_prompts()
    record("prompts_listed", len(prompts) >= 3, f"{len(prompts)} prompt templates")

    # 5. Real stdio roundtrip: feed bytes through serve_stdio and parse responses.
    stdin = io.StringIO(
        "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 10, "method": "initialize", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "id": 11, "method": "tools/list", "params": {}}),
            ]
        )
        + "\n"
    )
    stdout = io.StringIO()
    from ..mcp_server import serve_stdio

    serve_stdio(dispatcher, stdin, stdout)
    lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    roundtrip_ok = (
        len(lines) == 2
        and lines[0].get("result", {}).get("protocolVersion")
        and len(lines[1].get("result", {}).get("tools", [])) == len(tools)
    )
    record("stdio_roundtrip", bool(roundtrip_ok), "initialize + tools/list answered over stdio framing")

    # 6. HTTP transport boots on an ephemeral loopback port and answers ping.
    import secrets as _secrets

    doctor_token = _secrets.token_urlsafe(16)
    server: MCPHTTPServer | None = None
    try:
        server = MCPHTTPServer(host="127.0.0.1", port=0, token=doctor_token, dispatcher=dispatcher)
        thread = threading.Thread(target=server.serve_forever_background, daemon=True)
        thread.start()
        server.wait_until_ready()
        host_bound, port_bound = server.server_address[:2]
        request = urllib.request.Request(
            f"http://{host_bound!s}:{port_bound}/mcp",
            data=json.dumps({"jsonrpc": "2.0", "id": 20, "method": "ping"}).encode(),
            method="POST",
        )
        request.add_header("Content-Type", "application/json")
        request.add_header("Accept", "application/json")
        request.add_header("Authorization", f"Bearer {doctor_token}")
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read())
        ok = response.status == 200 and body.get("result") == {}
        record("http_transport", ok, f"HTTP transport answered ping on 127.0.0.1:{port_bound}")
    except Exception as exc:
        record("http_transport", False, f"HTTP transport failed: {redact_proxy(str(exc))}")
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()

    return checks


def mcp_doctor_command(
    json_output: bool = typer.Option(False, "--json", help="Output doctor report in JSON format."),
) -> None:
    """Verify the MCP server setup: protocol, tool surface, and both transports."""
    from ..cli_contract import CLI_JSON_OUTPUT_VERSION

    checks = _doctor_checks()
    all_ok = all(c["status"] == "ok" for c in checks)
    if json_output:
        typer.echo(
            json.dumps(
                {
                    "output_version": CLI_JSON_OUTPUT_VERSION,
                    "command": "doctor",
                    "data": {
                        "ok": all_ok,
                        "checks": checks,
                        "setup": {
                            "stdio": [
                                "command: profiledock",
                                'args: ["--data-root", "/absolute/data/root", "mcp", "serve"]',
                            ],
                            "http": [
                                "command: profiledock",
                                "args: [--data-root, /absolute/data/root,"
                                ' "mcp", "serve", "--http", "--port", "8765"]',
                                'headers: {"Authorization": "Bearer <token>"}',
                            ],
                        },
                    },
                },
                allow_nan=False,
            )
        )
        if not all_ok:
            raise typer.Exit(EXIT_USER_ERROR)
        return
    typer.echo("ProfileDock MCP doctor")
    for check in checks:
        marker = "ok" if check["status"] == "ok" else "FAILED"
        typer.echo(f"  [{marker:>6}] {check['id']}: {check['detail']}")
    typer.echo("")
    typer.echo("Client setup (stdio):")
    typer.echo('  command: profiledock  args: ["--data-root", "/absolute/data/root", "mcp", "serve"]')
    typer.echo("Client setup (HTTP):")
    typer.echo('  args: ["--data-root", "/absolute/data/root", "mcp", "serve", "--http", "--port", "8765"]')
    typer.echo('  header: {"Authorization": "Bearer <token>"}  (token printed by mcp serve --http)')
    if not all_ok:
        raise typer.Exit(EXIT_USER_ERROR)


mcp_app = typer.Typer(help="Model Context Protocol server for AI agents.")
mcp_app.command(name="serve")(mcp_serve_command)
mcp_app.command(name="doctor")(mcp_doctor_command)
