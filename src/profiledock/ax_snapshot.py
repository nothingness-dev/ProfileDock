from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from .frames import FrameError, evaluate_frame

MAX_SNAPSHOT_DEPTH = 12
MAX_SNAPSHOT_NODES = 200
MAX_SNAPSHOT_NAME_CHARS = 2048
TRUNCATION_NOTE = f"... (truncated: showing first {MAX_SNAPSHOT_NODES} nodes)"
_REGISTRY = "profiledock.snapshot.refs"


def invalidate_snapshot_refs(page: Any, timeout_ms: float) -> None:
    session = page.context.new_cdp_session(page)
    try:
        result = session.send(
            "Runtime.evaluate",
            {
                "expression": (
                    f"if (!Reflect.deleteProperty(globalThis, Symbol.for('{_REGISTRY}'))) "
                    "throw new Error('could not invalidate snapshot refs')"
                ),
                "timeout": timeout_ms,
            },
        )
        if result.get("exceptionDetails"):
            raise ValueError("could not invalidate snapshot refs before navigation")
    finally:
        session.detach()


def _snapshot_entries(ax_tree: dict[str, Any], *, frame_limits: bool = False) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    stack = [(ax_tree, 0)]
    seen: set[int] = set()
    clipped = False
    while stack and len(entries) <= MAX_SNAPSHOT_NODES:
        node, depth = stack.pop()
        if depth > MAX_SNAPSHOT_DEPTH:
            clipped = True
            continue
        if not isinstance(node, dict) or id(node) in seen:
            continue
        seen.add(id(node))
        name = str(node.get("name", "")).strip()
        if name:
            if frame_limits and len(name) > MAX_SNAPSHOT_NAME_CHARS:
                node["name"] = name[:MAX_SNAPSHOT_NAME_CHARS]
                clipped = True
            entries.append(node)
        children = node.get("children", [])
        if isinstance(children, list):
            stack.extend((child, depth + 1) for child in reversed(children))
    if frame_limits:
        ax_tree["truncated"] = clipped or len(entries) > MAX_SNAPSHOT_NODES
    return entries


def render_snapshot(ax_tree: dict[str, Any], *, ref_prefix: str = "@e") -> str:
    entries = _snapshot_entries(ax_tree)
    lines = []
    for index, node in enumerate(entries[:MAX_SNAPSHOT_NODES], 1):
        name = str(node.get("name", "")).strip().replace("\\", "\\\\").replace("'", "\\'")
        name = name.replace("\n", " ").replace("\r", " ")
        ref = f"{ref_prefix}{index}: " if ref_prefix == "@e" or node.get("registered") else ""
        lines.append(f"[{ref}{node.get('role') or 'unknown'} '{name}']")
    if len(entries) > MAX_SNAPSHOT_NODES:
        lines.append(TRUNCATION_NOTE)
    return "\n".join(lines)


def resolve_ref(ax_tree: dict[str, Any], ref: str) -> dict[str, Any] | None:
    if not isinstance(ref, str) or re.fullmatch(r"@e[1-9][0-9]*", ref) is None:
        return None
    index = int(ref[2:]) - 1
    entries = _snapshot_entries(ax_tree)[:MAX_SNAPSHOT_NODES]
    return entries[index] if index < len(entries) else None


def _on_ax_node(session: Any, backend_id: Any, script: str, *args: str) -> Any:
    if not backend_id:
        return None
    obj = session.send("DOM.resolveNode", {"backendNodeId": backend_id})["object"]
    object_id = obj.get("objectId")
    if not object_id:
        return None
    try:
        response = session.send(
            "Runtime.callFunctionOn",
            {
                "objectId": object_id,
                "functionDeclaration": script,
                "arguments": [{"value": value} for value in args],
                "returnByValue": True,
            },
        )
        return response.get("result", {}).get("value")
    finally:
        session.send("Runtime.releaseObject", {"objectId": object_id})


def _capture_tree(
    page: Any,
    *,
    session: Any = None,
    frame_cdp_id: str | None = None,
    ref_prefix: str = "@e",
    frame_id: str | None = None,
    check: Callable[[], float] | None = None,
) -> dict[str, Any]:
    own_session = session is None
    if own_session:
        session = page.context.new_cdp_session(page)
    try:
        document = None
        if frame_id is not None:
            if check is None:
                raise ValueError("frame snapshots require a deadline")
            document = evaluate_frame(
                page,
                """([key, frameId, prefix]) => {
                    const slot = Symbol.for(key);
                    const guard = Symbol.for(key + '.frame-navigation');
                    const root = document.documentElement;
                    if (globalThis[guard] !== root) {
                        globalThis[guard] = root;
                        const clear = () => { delete globalThis[slot]; };
                        addEventListener('hashchange', clear);
                        addEventListener('popstate', clear);
                        addEventListener('pageshow', event => { if (event.persisted) clear(); });
                        globalThis.navigation?.addEventListener('navigate', clear);
                    }
                    globalThis[slot] = Object.assign(new Map(), {
                        frame_id: frameId, prefix, url: location.href, root,
                    });
                    return {url: location.href, title: document.title};
                }""",
                check(),
                arg=[_REGISTRY, frame_id, ref_prefix],
            )
            check()
        nodes = (
            session.send(
                "Accessibility.getFullAXTree",
                {"frameId": frame_cdp_id, "depth": MAX_SNAPSHOT_DEPTH + 1},
            )
            if frame_cdp_id is not None
            else session.send("Accessibility.getFullAXTree")
        )["nodes"]
        by_id = {
            node["nodeId"]: {
                "role": node.get("role", {}).get("value", "unknown"),
                "name": "" if node.get("ignored") else node.get("name", {}).get("value", ""),
                "backend_id": node.get("backendDOMNodeId"),
                "children": [],
            }
            for node in nodes
        }
        for node in nodes:
            by_id[node["nodeId"]]["children"] = [
                by_id[child] for child in node.get("childIds", []) if child in by_id
            ]
        tree = by_id[nodes[0]["nodeId"]] if nodes else {}
        if frame_id is not None and check is not None:
            _register_frame_refs(page, session, tree, ref_prefix, check)
            tree["document"] = document
        else:
            page.evaluate(
                "(key) => { const registry = new Map(); registry.url = location.href;"
                " globalThis[Symbol.for(key)] = registry;"
                " const guard = Symbol.for(key + '.navigation');"
                " if (!globalThis[guard]) { globalThis[guard] = true;"
                " const clear = () => globalThis[Symbol.for(key)]?.clear();"
                " addEventListener('hashchange', clear); addEventListener('popstate', clear);"
                " addEventListener('pageshow', clear);"
                " globalThis.navigation?.addEventListener('navigate', clear); } }",
                _REGISTRY,
            )
            for index, node in enumerate(_snapshot_entries(tree)[:MAX_SNAPSHOT_NODES], 1):
                _on_ax_node(
                    session,
                    node.get("backend_id"),
                    "function(key, ref) { const registry = this.ownerDocument?.defaultView"
                    "?.[Symbol.for(key)]; if (registry) registry.set(ref, this); }",
                    _REGISTRY,
                    f"{ref_prefix}{index}",
                )
        return tree
    finally:
        if own_session:
            session.detach()


def _register_frame_refs(
    frame: Any, session: Any, tree: dict[str, Any], prefix: str, check: Callable[[], float]
) -> None:
    from playwright.sync_api import Error as PlaywrightError

    check()
    if tree and not _on_ax_node(
        session,
        tree.get("backend_id"),
        """function(key, prefix) {
            const doc = this.nodeType === 9 ? this : this.ownerDocument;
            const registry = doc?.defaultView?.[Symbol.for(key)];
            return registry?.prefix === prefix && registry.root === doc.documentElement;
        }""",
        _REGISTRY,
        prefix,
    ):
        raise FrameError("Accessibility snapshot did not match the selected document.")
    for index, node in enumerate(_snapshot_entries(tree, frame_limits=True)[:MAX_SNAPSHOT_NODES], 1):
        check()
        try:
            node["registered"] = (
                _on_ax_node(
                    session,
                    node.get("backend_id"),
                    """function(key, prefix, ref) {
                    const doc = this.ownerDocument;
                    const registry = doc?.defaultView?.[Symbol.for(key)];
                    if (this.nodeType !== 1 || !this.isConnected ||
                        registry?.prefix !== prefix || registry.root !== doc.documentElement) return false;
                    registry.set(ref, this);
                    return true;
                }""",
                    _REGISTRY,
                    prefix,
                    f"{prefix}{index}",
                )
                is True
            )
        except PlaywrightError:
            # A node can disappear between the AX capture and DOM lookup.
            node["registered"] = False
    live = evaluate_frame(
        frame,
        """([key, prefix]) => {
            const registry = globalThis[Symbol.for(key)];
            return {ok: registry?.prefix === prefix &&
                registry.root === document.documentElement && registry.url === location.href};
        }""",
        check(),
        arg=[_REGISTRY, prefix],
    )
    if not live["ok"]:
        raise FrameError("Frame document changed during snapshot; request a new snapshot.")


def execute_snapshot_command(page: Any, cmd: str, args: dict[str, Any]) -> dict[str, Any]:
    if cmd == "snapshot":
        tree = _capture_tree(page)
        return {"status": "ok", "url": page.url, "title": page.title(), "snapshot": render_snapshot(tree)}
    action, ref, value = args.get("action"), args.get("ref"), args.get("value")
    if not isinstance(action, str) or action not in {"click", "fill", "press", "select"}:
        raise ValueError("unsupported interaction action")
    if not isinstance(ref, str) or re.fullmatch(r"@e[1-9][0-9]*", ref) is None:
        raise ValueError("ref must be a snapshot @eN reference")
    if action in {"fill", "select"} and not isinstance(value, str):
        raise ValueError(f"{action} requires a string value")
    if action == "press":
        value = "Enter" if value is None else value
        if not isinstance(value, str) or not value:
            raise ValueError("press requires a non-empty string value")
    handle = page.evaluate_handle(
        "([key, ref]) => { const registry = globalThis[Symbol.for(key)];"
        " const node = registry?.url === location.href ? registry.get(ref) : null;"
        " return node?.isConnected ? node : null; }",
        [_REGISTRY, ref],
    )
    try:
        target = handle.as_element()
        if target is None:
            raise ValueError(f"unknown or stale snapshot ref: {ref}; request a new snapshot")
        if action == "click":
            target.click(timeout=10000)
        elif action == "fill":
            target.fill(value, timeout=10000)
        elif action == "press":
            target.press(value, timeout=10000)
        else:
            target.select_option(value, timeout=10000)
        return {"status": "ok", "action": action, "ref": ref}
    finally:
        handle.dispose()
