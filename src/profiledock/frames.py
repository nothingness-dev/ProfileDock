from __future__ import annotations

import re
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from .navigation import DEFAULT_WAIT_TIMEOUT_MS, validate_navigation_options
from .process.errors import BrowserLaunchError

FRAME_COMMANDS = frozenset({"frames", "frame_read", "frame_navigate", "frame_snapshot", "frame_interact"})
MAX_FRAMES = 200
MAX_FRAME_DEPTH = 16
MAX_CONTENT_CHARS = 1_000_000
MAX_LINKS = 200
MAX_METADATA_CHARS = 2048
_ROOT = "profiledock.frames.root"
_OWNER = "profiledock.frames.owner"


class FrameError(BrowserLaunchError):
    pass


def _bound_result(result: dict[str, Any]) -> dict[str, Any]:
    truncated = result.get("truncated", False)
    for key, limit in (
        ("content", MAX_CONTENT_CHARS),
        ("url", MAX_METADATA_CHARS),
        ("title", MAX_METADATA_CHARS),
    ):
        if key in result:
            truncated = truncated or len(result[key]) > limit
            result[key] = result[key][:limit]
    if "links" in result:
        truncated = truncated or len(result["links"]) > MAX_LINKS
        links = []
        for link in result["links"][:MAX_LINKS]:
            bounded = {}
            for key, value in link.items():
                if isinstance(value, str):
                    truncated = truncated or len(value) > MAX_METADATA_CHARS
                    value = value[:MAX_METADATA_CHARS]
                bounded[key] = value
            links.append(bounded)
        result["links"] = links
    result["truncated"] = truncated
    return result


def validate_frame_id(value: Any) -> None:
    if not isinstance(value, str) or re.fullmatch(r"f[0-9a-f]{32}\.[0-9a-f]{32}", value) is None:
        raise ValueError("frame_id must be an identifier returned by profile_frames")


def root_token(page: Any, timeout: float) -> str:
    handle = page.wait_for_function(
        "([key, candidate]) => { const slot=Symbol.for(key); const guard=Symbol.for(key+'.guard');"
        " if(!globalThis[guard]) { globalThis[guard]=true; const clear=()=>{delete globalThis[slot]};"
        " addEventListener('hashchange',clear); addEventListener('popstate',clear);"
        " addEventListener('pageshow',e=>{if(e.persisted)clear()});"
        " globalThis.navigation?.addEventListener('navigate',clear); }"
        " let value=globalThis[slot];"
        " if(!value || !/^[0-9a-f]{32}$/.test(value.id) || value.url!==location.href)"
        " globalThis[slot]=value={id:candidate,url:location.href}; return value.id; }",
        arg=[_ROOT, uuid4().hex],
        timeout=timeout,
    )
    try:
        token = handle.json_value()
        if not isinstance(token, str) or re.fullmatch(r"[0-9a-f]{32}", token) is None:
            raise FrameError("Frame identity unavailable.")
        return token
    finally:
        handle.dispose()


def owner_token(frame: Any) -> str:
    element = frame.frame_element()
    try:
        return str(
            element.evaluate(
                "(element,[key,candidate])=>{if(!element.isConnected)throw new Error('detached');"
                " const slot=Symbol.for(key); let value=element[slot];"
                " if(!value || !/^[0-9a-f]{32}$/.test(value.id) || value.window!==element.contentWindow)"
                " element[slot]=value={id:candidate,window:element.contentWindow}; return value.id;}",
                [_OWNER, uuid4().hex],
            )
        )
    finally:
        element.dispose()


def frame_catalog(page: Any, remaining: Any) -> tuple[list[tuple[Any, dict[str, Any]]], bool]:
    remaining()
    root = root_token(page, remaining())
    stack: list[tuple[Any, str | None, int]] = [(page.main_frame, None, 0)]
    result: list[tuple[Any, dict[str, Any]]] = []
    truncated = False
    while stack:
        remaining()
        if len(result) >= MAX_FRAMES:
            truncated = True
            break
        frame, parent_id, depth = stack.pop()
        if frame.is_detached():
            continue
        ready = frame.wait_for_function("() => true", timeout=remaining())
        ready.dispose()
        token = root if parent_id is None else owner_token(frame)
        identifier = f"f{root}.{token}"
        parsed = urlsplit(frame.url)
        if parsed.scheme in ("http", "https"):
            netloc = parsed.netloc.rsplit("@", 1)[-1]
            url = urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))
        else:
            url = "about:blank" if frame.url == "about:blank" else parsed.scheme + ":"
        name = frame.name
        truncated = truncated or len(name) > 256 or len(url) > 2048
        result.append(
            (
                frame,
                {
                    "frame_id": identifier,
                    "parent_id": parent_id,
                    "is_main": parent_id is None,
                    "name": name[:256],
                    "url": url[:2048],
                    "depth": depth,
                },
            )
        )
        children = [child for child in frame.child_frames if not child.is_detached()]
        if depth >= MAX_FRAME_DEPTH:
            truncated = truncated or bool(children)
        else:
            stack.extend((child, identifier, depth + 1) for child in reversed(children))
    remaining()
    if root_token(page, remaining()) != root:
        raise FrameError("Main document changed; discover frames again.")
    return result, truncated


def frame_cdp_session(page: Any, frame: Any, identifier: str, remaining: Any) -> tuple[Any, str]:
    owner = frame
    session = None
    while owner.parent_frame is not None:
        remaining()
        try:
            session = page.context.new_cdp_session(owner)
            break
        except Exception:
            owner = owner.parent_frame
    if session is None:
        session = page.context.new_cdp_session(page)
        owner = page.main_frame
    try:
        remaining()
        tree = session.send("Page.getFrameTree")["frameTree"]
        if owner == frame:
            return session, str(tree["frame"]["id"])
        stack = list(tree.get("childFrames", []))
        visited = 0
        while stack and visited < MAX_FRAMES:
            remaining()
            node = stack.pop()
            visited += 1
            candidate = node["frame"]["id"]
            stack.extend(node.get("childFrames", []))
            object_id = None
            try:
                backend = session.send("DOM.getFrameOwner", {"frameId": candidate})["backendNodeId"]
                obj = session.send("DOM.resolveNode", {"backendNodeId": backend})["object"]
                object_id = obj.get("objectId")
                if not object_id:
                    continue
                value = session.send(
                    "Runtime.callFunctionOn",
                    {
                        "objectId": object_id,
                        "functionDeclaration": "function(key){return this[Symbol.for(key)]?.id}",
                        "arguments": [{"value": _OWNER}],
                        "returnByValue": True,
                    },
                )
                if value.get("result", {}).get("value") == identifier.split(".")[1]:
                    return session, str(candidate)
            except Exception:
                continue
            finally:
                if object_id:
                    session.send("Runtime.releaseObject", {"objectId": object_id})
        raise FrameError("Frame accessibility target is unavailable; discover frames again.")
    except Exception:
        session.detach()
        raise


def run_frame_command(page: Any, command: str, args: dict[str, Any]) -> dict[str, Any]:
    from .ax_snapshot import _capture_tree, render_snapshot
    from .interaction import InteractionError, interact_and_wait, validate_interaction_options
    from .navigation import navigate_and_wait
    from .page_reader import extract_page_markdown

    def remaining() -> float:
        budget = (deadline - time.monotonic()) * 1000
        if budget <= 0:
            raise FrameError("Frame operation timed out.")
        return budget

    try:
        validate_navigation_options({key: args[key] for key in ("timeout_ms",) if key in args})
        timeout: int = args.get("timeout_ms", DEFAULT_WAIT_TIMEOUT_MS)
        deadline = time.monotonic() + timeout / 1000
        if command != "frames":
            validate_frame_id(args.get("frame_id"))
        if command == "frame_interact":
            validate_interaction_options(args)
        elif command in {"frame_read", "frame_navigate"}:
            validate_navigation_options(args, require_url=command == "frame_navigate")
        catalog, truncated = frame_catalog(page, remaining)
        if command == "frames":
            return {
                "status": "ok",
                "frames": [row for _, row in catalog],
                "truncated": truncated,
                "limits": {"frames": MAX_FRAMES, "depth": MAX_FRAME_DEPTH},
            }
        selected = next((frame for frame, row in catalog if row["frame_id"] == args["frame_id"]), None)
        if selected is None:
            raise FrameError("Unknown or stale frame identifier; discover frames again.")
        remaining()
        if command == "frame_interact":
            result = interact_and_wait(selected, args, deadline=deadline, owner_page=page)
            result["frame_id"] = args["frame_id"]
            return result
        elif command in {"frame_read", "frame_navigate"}:

            def invalidate(timeout: float) -> None:
                handle = selected.wait_for_function(
                    "()=>{if(!Reflect.deleteProperty(globalThis,Symbol.for('profiledock.snapshot.refs')))"
                    "throw new Error('refs unavailable');return true}",
                    timeout=timeout,
                    polling=25,
                )
                handle.dispose()

            navigate_and_wait(
                selected,
                args,
                require_url=command == "frame_navigate",
                deadline=deadline,
                invalidate_refs=invalidate,
            )
            remaining()
            if command == "frame_navigate":
                result = {"status": "ok", "url": selected.url, "title": selected.title()}
            else:
                extracted = extract_page_markdown(selected.content(), base_url=selected.url)
                result = {
                    "status": "ok",
                    "url": selected.url,
                    "title": extracted["title"] or selected.title(),
                    "content": extracted["content"],
                    "links": extracted["links"],
                }
        elif command == "frame_snapshot":
            session, cdp_id = frame_cdp_session(page, selected, args["frame_id"], remaining)
            try:
                prefix = "@f" + uuid4().hex + "e"
                tree = _capture_tree(
                    selected,
                    session=session,
                    frame_cdp_id=cdp_id,
                    ref_prefix=prefix,
                    frame_id=args["frame_id"],
                    check=remaining,
                )
                result = {
                    "status": "ok",
                    "url": selected.url,
                    "title": selected.title(),
                    "snapshot": render_snapshot(tree, ref_prefix=prefix),
                    "truncated": tree.get("truncated", False),
                }
            finally:
                session.detach()
        else:
            raise FrameError("Unsupported frame command.")
        remaining()
        result["frame_id"] = args["frame_id"]
        return _bound_result(result)
    except InteractionError:
        raise
    except Exception:
        if command == "frame_interact":
            raise InteractionError(
                "Frame interaction rejected before action dispatch; discover frames again.",
                "pre_action",
                False,
            ) from None
        raise FrameError(
            "Frame operation failed; check the target, options, and timeout, then discover frames again."
        ) from None
