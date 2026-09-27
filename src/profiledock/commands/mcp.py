from __future__ import annotations

import io
import json
import threading
import urllib.request
from typing import Any

import typer

from ..cli_contract import EXIT_USER_ERROR
from ..cli_support import redact_proxy


def _get_manager() -> Any:
    from ..cli import manager

    return manager()


def _resolve(manager: Any, profile_id: str) -> Any:
    return manager.resolve(profile_id)


def _identity_kwargs(profile: Any) -> dict[str, Any]:
    cfg = getattr(profile, "launch_config", None)
    kwargs: dict[str, Any] = {}
    if cfg is not None:
        for field in ("proxy", "user_agent", "locale", "timezone"):
            value = getattr(cfg, field, None)
            if value:
                kwargs[field] = value
    return kwargs


def _send_ipc(data_dir: str, cmd: str, args: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    from ..cli import send_controller_command

    return send_controller_command(data_dir, cmd=cmd, args=args, **kwargs)


class MCPToolDispatcher:
    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        from ..cli import runtime_path, send_controller_command
        from ..cli_support import resolve_engine_strict
        from ..mcp_server import validate_tool_arguments
        from ..process_manager import get_status

        args = validate_tool_arguments(name, arguments if arguments is not None else {})
        manager = _get_manager()
        if name == "profile_list":
            profiles = [
                {
                    "id": profile.id,
                    "name": profile.name,
                    "engine": resolve_engine_strict(None, profile),
                    "status": get_status(profile.data_dir, runtime_dir=runtime_path(profile)),
                }
                for profile in manager.list_profiles()
            ]
            return {"profiles": profiles}
        if name == "profile_launch":
            profile = _resolve(manager, str(args.get("profile_id", "")))
            from ..cli import start_controller, start_direct_chrome
            from ..launch_service import (
                build_launch_plan,
                controller_launch_options,
                direct_launch_options,
                resolve_launch_tabs,
            )

            runtime = runtime_path(profile)
            status = get_status(profile.data_dir, runtime_dir=runtime)
            if status == "running":
                result = send_controller_command(
                    profile.data_dir,
                    cmd="tabs",
                    runtime_dir=runtime,
                    auto_start_headless=False,
                )
                return {"profile_id": profile.id, "status": "attached", "tabs": result["tabs"]}
            if status in {"starting", "closing"}:
                raise ValueError(f"profile is {status}; retry after the operation finishes")
            headless = args.get("headless", False)
            tabs = resolve_launch_tabs(profile, args.get("tabs")) or 1
            plan = build_launch_plan(profile, tabs=tabs)
            if plan.engine == "direct":
                if headless:
                    raise ValueError("headless requires the Playwright engine")
                start_direct_chrome(
                    profile.data_dir, plan.tabs, runtime_dir=runtime, **direct_launch_options(plan)
                )
            else:
                start_controller(
                    profile.data_dir,
                    plan.tabs,
                    runtime_dir=runtime,
                    headless=headless,
                    **controller_launch_options(plan),
                )
            result = {"profile_id": profile.id, "status": "started", "tabs": plan.tabs, "engine": plan.engine}
            try:
                manager.mark_launched(profile.id)
            except Exception:
                result["warning"] = "browser launched but launch timestamp was not saved"
            return result
        if name in {"profile_read_state", "profile_get_snapshot", "profile_eval", "profile_interact"}:
            profile = _resolve(manager, str(args.get("profile_id", "")))
            tab = args.get("tab_index", 0)
            # The primary agent read path must behave like the CLI read/eval
            # commands: a stopped profile auto-starts headlessly with its
            # identity preset, instead of erroring with "not running".
            if name == "profile_read_state":
                return _send_ipc(
                    profile.data_dir,
                    "read_page",
                    args={"tab": tab},
                    runtime_dir=runtime_path(profile),
                    auto_start_headless=True,
                    **_identity_kwargs(profile),
                )
            if name == "profile_get_snapshot":
                return _send_ipc(
                    profile.data_dir,
                    "snapshot",
                    args={"tab": tab},
                    runtime_dir=runtime_path(profile),
                    auto_start_headless=True,
                    **_identity_kwargs(profile),
                )
            if name == "profile_eval":
                return _send_ipc(
                    profile.data_dir,
                    "eval",
                    args={"script": args.get("script", ""), "tab": tab},
                    runtime_dir=runtime_path(profile),
                    auto_start_headless=True,
                    **_identity_kwargs(profile),
                )
            return _send_ipc(
                profile.data_dir,
                "interact",
                args={
                    "action": args.get("action", ""),
                    "ref": args.get("ref", ""),
                    "value": args.get("value"),
                    "tab": tab,
                },
                runtime_dir=runtime_path(profile),
                auto_start_headless=True,
                **_identity_kwargs(profile),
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
                profile.data_dir,
                "cookies",
                args={"urls": urls} if urls is not None else {},
                runtime_dir=runtime_path(profile),
                auto_start_headless=True,
                **_identity_kwargs(profile),
            )
            cookies = _apply_cookie_filters(
                res.get("cookies", []),
                domains=args.get("domains"),
                session_only=bool(args.get("session_only", False)),
            )
            if args.get("redact_values", True):
                cookies = [{**c, "value": ""} for c in cookies]
                return {"profile_id": profile.id, "cookies": cookies}
            # Unredacted values are credential material: hand them to the
            # client once, in the text block only, and never mirror them into
            # structuredContent (which agents may persist or re-serialize).
            return {
                "profile_id": profile.id,
                "cookies": [],
                "values_in_text_only": True,
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {"profile_id": profile.id, "cookies": cookies},
                            allow_nan=False,
                        ),
                    }
                ],
            }
        if name == "profile_cookies_set":
            profile = _resolve(manager, str(args.get("profile_id", "")))
            return _send_ipc(
                profile.data_dir,
                "set_cookies",
                args={"set_cookies": args.get("cookies", [])},
                runtime_dir=runtime_path(profile),
                auto_start_headless=True,
                **_identity_kwargs(profile),
            )
        if name == "profile_cookies_delete":
            profile = _resolve(manager, str(args.get("profile_id", "")))
            delete_args: dict[str, Any] = {}
            if args.get("entries") is not None:
                delete_args["delete_cookies"] = args["entries"]
            if args.get("urls") is not None:
                delete_args["urls"] = args["urls"]
            return _send_ipc(
                profile.data_dir,
                "delete_cookies",
                args=delete_args,
                runtime_dir=runtime_path(profile),
                auto_start_headless=True,
                **_identity_kwargs(profile),
            )
        if name == "profile_tabs":
            profile = _resolve(manager, str(args.get("profile_id", "")))
            return _send_ipc(
                profile.data_dir,
                "tabs",
                runtime_dir=runtime_path(profile),
                auto_start_headless=False,
            )
        if name == "profile_open_tab":
            profile = _resolve(manager, str(args.get("profile_id", "")))
            return _send_ipc(
                profile.data_dir,
                "open_tab",
                args={"url": args.get("url", "about:blank")},
                runtime_dir=runtime_path(profile),
                auto_start_headless=True,
                **_identity_kwargs(profile),
            )
        if name == "profile_close_tab":
            profile = _resolve(manager, str(args.get("profile_id", "")))
            return _send_ipc(
                profile.data_dir,
                "close_tab",
                args={"index": args.get("index", 0)},
                runtime_dir=runtime_path(profile),
                auto_start_headless=False,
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
                    profile.data_dir,
                    "screenshot" if name == "profile_screenshot" else "pdf",
                    args=ipc_args,
                    runtime_dir=runtime_path(profile),
                    auto_start_headless=True,
                    **_identity_kwargs(profile),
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
            return {
                "profile_id": profile.id,
                "url": res.get("url"),
                "title": res.get("title"),
                "bytes": res.get("bytes", len(blob)),
                "content": content,
            }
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
            from ..cli_support import redact_proxy

            cfg = getattr(profile, "launch_config", None)
            config_dict = cfg.to_dict() if cfg else _default_launch_config_dict()
            config_dict["proxy"] = redact_proxy(config_dict.get("proxy"))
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
            from ..cli_support import redact_proxy

            config_dict = cfg.to_dict()
            config_dict["proxy"] = redact_proxy(config_dict.get("proxy"))
            return {"profile_id": updated.id, "launch_config": config_dict}
        raise KeyError(name)

    def read_resource(self, profile_id: str, kind: str) -> dict[str, Any]:
        manager = _get_manager()
        profile = _resolve(manager, profile_id)
        if kind == "status":
            from ..cli import runtime_path
            from ..cli_support import resolve_engine_strict
            from ..process_manager import get_status

            return {
                "id": profile.id,
                "name": profile.name,
                "engine": resolve_engine_strict(None, profile),
                "status": get_status(profile.data_dir, runtime_dir=runtime_path(profile)),
            }
        if kind == "cookies-summary":
            from ..cli import runtime_path
            from ..cli_support import resolve_engine_strict
            from ..commands.automation import _apply_cookie_filters
            from ..process_manager import get_status

            status = get_status(profile.data_dir, runtime_dir=runtime_path(profile))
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
                profile.data_dir,
                "cookies",
                runtime_dir=runtime_path(profile),
                auto_start_headless=False,
                **_identity_kwargs(profile),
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
