from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

MAX_SNAPSHOT_DEPTH = 12
MAX_SNAPSHOT_NODES = 200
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


def _snapshot_entries(ax_tree: dict[str, Any]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    stack = [(ax_tree, 0)]
    seen: set[int] = set()
    while stack and len(entries) <= MAX_SNAPSHOT_NODES:
        node, depth = stack.pop()
        if not isinstance(node, dict) or depth > MAX_SNAPSHOT_DEPTH or id(node) in seen:
            continue
        seen.add(id(node))
        if str(node.get("name", "")).strip():
            entries.append(node)
        children = node.get("children", [])
        if isinstance(children, list):
            stack.extend((child, depth + 1) for child in reversed(children))
    return entries


def render_snapshot(ax_tree: dict[str, Any], *, ref_prefix: str = "@e") -> str:
    entries = _snapshot_entries(ax_tree)
    lines = []
    for index, node in enumerate(entries[:MAX_SNAPSHOT_NODES], 1):
        name = str(node.get("name", "")).strip().replace("\\", "\\\\").replace("'", "\\'")
        name = name.replace("\n", " ").replace("\r", " ")
        lines.append(f"[{ref_prefix}{index}: {node.get('role') or 'unknown'} '{name}']")
    if len(entries) > MAX_SNAPSHOT_NODES:
        lines.append(TRUNCATION_NOTE)
    return "\n".join(lines)


def resolve_ref(ax_tree: dict[str, Any], ref: str) -> dict[str, Any] | None:
    if not isinstance(ref, str) or re.fullmatch(r"@e[1-9][0-9]*", ref) is None:
        return None
    index = int(ref[2:]) - 1
    entries = _snapshot_entries(ax_tree)[:MAX_SNAPSHOT_NODES]
    return entries[index] if index < len(entries) else None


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
        if check is not None:
            check()
        nodes = (
            session.send("Accessibility.getFullAXTree", {"frameId": frame_cdp_id})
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
        if frame_id is not None:
            truncated = any(len(str(node["name"])) > 2048 for node in by_id.values())
            for node in by_id.values():
                node["name"] = str(node["name"])[:2048]
            stack = [(tree, 0)]
            seen: set[int] = set()
            named = 0
            while stack:
                entry, depth = stack.pop()
                if id(entry) in seen:
                    continue
                seen.add(id(entry))
                if depth > MAX_SNAPSHOT_DEPTH:
                    truncated = True
                    continue
                if str(entry.get("name", "")).strip():
                    named += 1
                if named > MAX_SNAPSHOT_NODES:
                    truncated = True
                    break
                stack.extend((child, depth + 1) for child in entry.get("children", []))
            tree["truncated"] = truncated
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
        if frame_id is not None:
            page.evaluate("([key,id])=>{globalThis[Symbol.for(key)].frame_id=id}", [_REGISTRY, frame_id])
        for index, node in enumerate(_snapshot_entries(tree)[:MAX_SNAPSHOT_NODES], 1):
            if check is not None:
                check()
            if not node.get("backend_id"):
                continue
            obj = session.send("DOM.resolveNode", {"backendNodeId": node["backend_id"]})["object"]
            object_id = obj.get("objectId")
            if not object_id:
                continue
            try:
                session.send(
                    "Runtime.callFunctionOn",
                    {
                        "objectId": object_id,
                        "functionDeclaration": (
                            "function(key, ref) { const registry = this.ownerDocument?.defaultView"
                            "?.[Symbol.for(key)]; if (registry) registry.set(ref, this); }"
                        ),
                        "arguments": [{"value": _REGISTRY}, {"value": f"{ref_prefix}{index}"}],
                    },
                )
            finally:
                session.send("Runtime.releaseObject", {"objectId": object_id})
        return tree
    finally:
        if own_session:
            session.detach()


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
