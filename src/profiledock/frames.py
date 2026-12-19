from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urldefrag, urlsplit, urlunsplit
from uuid import uuid4

from .navigation import DEFAULT_WAIT_TIMEOUT_MS, checked_goto, validate_navigation_options
from .process.errors import AccessRestricted, BrowserLaunchError
from .request_limits import MAX_RESPONSE_BYTES

FRAME_COMMANDS = frozenset({"frames", "frame_read", "frame_navigate", "frame_snapshot", "frame_interact"})
MAX_FRAMES = 200
MAX_FRAME_DEPTH = 16
MAX_HTML_CHARS = 4_000_000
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
    if "content" in result:
        envelope = json.dumps({**result, "content": ""}, separators=(",", ":"))
        budget = MAX_RESPONSE_BYTES - len(envelope) - 1
        if len(json.dumps(result["content"])) - 2 > budget:
            # With ASCII escaping, a supplementary Unicode character takes 12 bytes.
            result["content"] = result["content"][: max(0, budget) // 12]
            result["truncated"] = True
    return result


def validate_frame_id(value: Any) -> None:
    if not isinstance(value, str) or re.fullmatch(r"f[0-9a-f]{32}\.[0-9a-f]{32}", value) is None:
        raise ValueError("frame_id must be an identifier returned by profile_frames")


def evaluate_frame(frame: Any, expression: str, timeout: float, *, arg: Any = None) -> Any:
    handle = frame.wait_for_function(expression, arg=arg, timeout=timeout, polling=25)
    try:
        return handle.json_value()
    finally:
        handle.dispose()


def root_token(page: Any, timeout: float) -> str:
    token = evaluate_frame(
        page,
        """([key, candidate]) => {
            const slot = Symbol.for(key);
            const guard = Symbol.for(key + '.guard');
            const root = document.documentElement;
            if (globalThis[guard] !== root) {
                globalThis[guard] = root;
                const clear = () => { delete globalThis[slot]; };
                addEventListener('hashchange', clear);
                addEventListener('popstate', clear);
                addEventListener('pageshow', event => { if (event.persisted) clear(); });
                globalThis.navigation?.addEventListener('navigate', clear);
            }
            let marker = globalThis[slot];
            if (!marker || !/^[0-9a-f]{32}$/.test(marker.id) ||
                marker.url !== location.href || marker.root !== root) {
                marker = globalThis[slot] = {id: candidate, url: location.href, root};
            }
            return marker.id;
        }""",
        timeout,
        arg=[_ROOT, uuid4().hex],
    )
    if not isinstance(token, str) or re.fullmatch(r"[0-9a-f]{32}", token) is None:
        raise FrameError("Frame identity unavailable.")
    return token


def owner_token(frame: Any, remaining: Callable[[], float]) -> str:
    parent = frame.parent_frame
    if parent is None:
        raise FrameError("Frame owner is unavailable; discover frames again.")
    element = frame.frame_element()
    try:
        token = evaluate_frame(
            parent,
            """([element, key, candidate]) => {
                if (!element.isConnected || !element.contentWindow) return 'detached';
                const slot = Symbol.for(key);
                let marker = element[slot];
                if (!marker || !/^[0-9a-f]{32}$/.test(marker.id) ||
                    marker.window !== element.contentWindow) {
                    marker = element[slot] = {id: candidate, window: element.contentWindow};
                }
                return marker.id;
            }""",
            remaining(),
            arg=[element, _OWNER, uuid4().hex],
        )
        if not isinstance(token, str) or re.fullmatch(r"[0-9a-f]{32}", token) is None:
            raise FrameError("Frame identity unavailable.")
        return token
    finally:
        element.dispose()


def frame_catalog(page: Any, remaining: Callable[[], float]) -> tuple[list[tuple[Any, dict[str, Any]]], bool]:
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
        try:
            token = root if parent_id is None else owner_token(frame, remaining)
        except Exception:
            if frame.is_detached():
                continue
            raise
        identifier = f"f{root}.{token}"
        parsed = urlsplit(frame.url)
        if parsed.scheme in ("http", "https"):
            netloc = parsed.netloc.rsplit("@", 1)[-1]
            url = urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))
        else:
            url = (
                "about:blank" if frame.url == "about:blank" else f"{parsed.scheme}:" if parsed.scheme else ""
            )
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
    if root_token(page, remaining()) != root:
        raise FrameError("Main document changed; discover frames again.")
    live = []
    live_ids = set()
    for frame, row in result:
        parent = row["parent_id"]
        if not frame.is_detached() and (parent is None or parent in live_ids):
            live.append((frame, row))
            live_ids.add(row["frame_id"])
    remaining()
    return live, truncated


def frame_cdp_session(
    page: Any, frame: Any, identifier: str, remaining: Callable[[], float]
) -> tuple[Any, str]:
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
        stack = [(node, 1) for node in reversed(tree.get("childFrames", []))]
        visited = 1
        owner_token_id = identifier.split(".")[1]
        while stack and visited < MAX_FRAMES:
            remaining()
            node, depth = stack.pop()
            visited += 1
            candidate = node["frame"]["id"]
            if depth < MAX_FRAME_DEPTH:
                stack.extend((child, depth + 1) for child in reversed(node.get("childFrames", [])))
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
                        "functionDeclaration": (
                            "function(key) { const marker = this[Symbol.for(key)];"
                            " if (this.isConnected && marker?.window === this.contentWindow)"
                            " return marker.id; }"
                        ),
                        "arguments": [{"value": _OWNER}],
                        "returnByValue": True,
                    },
                )
                if value.get("result", {}).get("value") == owner_token_id:
                    return session, str(candidate)
            except Exception:
                continue
            finally:
                if object_id:
                    session.send("Runtime.releaseObject", {"objectId": object_id})
        raise FrameError("Frame accessibility target is unavailable; discover frames again.")
    except Exception:
        try:
            session.detach()
        except Exception:
            pass
        raise


def _read_document(frame: Any, timeout: float, *, include_html: bool = False) -> dict[str, Any]:
    document: dict[str, Any] = evaluate_frame(
        frame,
        """limit => {
            const html = limit ? (document.documentElement?.outerHTML ?? '') : '';
            return {
                url: location.href,
                title: document.title,
                html: html.slice(0, limit),
                truncated: html.length > limit,
            };
        }""",
        timeout,
        arg=MAX_HTML_CHARS if include_html else 0,
    )
    return document


def _navigate_child(page: Any, frame: Any, url: str, wait_until: str, remaining: Callable[[], float]) -> None:
    from playwright.sync_api import Error as PlaywrightError

    previous_url = frame.url
    requested_url = urldefrag(url.strip()).url
    destinations = {requested_url}

    def observe_response(response: Any) -> None:
        request = response.request
        if not request.is_navigation_request():
            return
        try:
            if request.frame != frame:
                return
        except PlaywrightError:
            return
        while request.redirected_from is not None:
            request = request.redirected_from
        if request.url == requested_url:
            destinations.add(response.url)

    page.on("response", observe_response)
    try:
        checked_goto(frame, url, wait_until=wait_until, timeout=remaining())
    except PlaywrightError as exc:
        if exc.name != "TargetClosedError" or frame.is_detached() or page.is_closed():
            raise
        # A renderer swap can close the CDP session before it acknowledges the navigation.
        frame.wait_for_url(
            lambda committed: (
                committed != previous_url
                and (committed == url.strip() or urldefrag(committed).url in destinations)
            ),
            wait_until=wait_until,
            timeout=remaining(),
        )
    finally:
        page.remove_listener("response", observe_response)


def run_frame_command(page: Any, command: str, args: dict[str, Any]) -> dict[str, Any]:
    from .ax_snapshot import _REGISTRY, _capture_tree, render_snapshot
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
        by_id = {row["frame_id"]: frame for frame, row in catalog}
        if len(by_id) != len(catalog):
            raise FrameError("Ambiguous frame identity; discover frames again.")
        if command == "frames":
            return {
                "status": "ok",
                "frames": [row for _, row in catalog],
                "truncated": truncated,
                "limits": {"frames": MAX_FRAMES, "depth": MAX_FRAME_DEPTH},
            }
        selected = by_id.get(args["frame_id"])
        if selected is None:
            raise FrameError("Unknown or stale frame identifier; discover frames again.")
        root_id = args["frame_id"][1:].split(".", 1)[0]

        def check_target() -> None:
            if selected.is_detached() or root_token(page, remaining()) != root_id:
                raise FrameError("Frame target changed; discover frames again.")

        remaining()
        if command == "frame_interact":
            result = interact_and_wait(
                selected, args, deadline=deadline, owner_page=page, check_target=check_target
            )
            result["frame_id"] = args["frame_id"]
            return result
        elif command in {"frame_read", "frame_navigate"}:

            def invalidate(timeout: float) -> None:
                invalidation = evaluate_frame(
                    selected,
                    "key => ({cleared: Reflect.deleteProperty(globalThis, Symbol.for(key))})",
                    timeout=timeout,
                    arg=_REGISTRY,
                )
                if not invalidation["cleared"]:
                    raise FrameError("Could not invalidate snapshot refs before navigation.")
                check_target()

            def navigate_child(url: str, wait_until: str) -> None:
                _navigate_child(page, selected, url, wait_until, remaining)

            navigate_and_wait(
                selected,
                args,
                require_url=command == "frame_navigate",
                deadline=deadline,
                invalidate_refs=invalidate,
                navigate=navigate_child if selected != page.main_frame else None,
            )
            document = _read_document(selected, remaining(), include_html=command == "frame_read")
            if not args.get("url") or selected != page.main_frame:
                check_target()
            if command == "frame_navigate":
                result = {"status": "ok", "url": document["url"], "title": document["title"]}
            else:
                extracted = extract_page_markdown(document["html"], base_url=document["url"])
                result = {
                    "status": "ok",
                    "url": document["url"],
                    "title": extracted["title"] or document["title"],
                    "content": extracted["content"],
                    "links": extracted["links"],
                    "truncated": document["truncated"],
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
                check_target()
                result = {
                    "status": "ok",
                    "url": tree["document"]["url"],
                    "title": tree["document"]["title"],
                    "snapshot": render_snapshot(tree, ref_prefix=prefix),
                    "truncated": tree.get("truncated", False),
                }
            finally:
                session.detach()
        else:
            raise FrameError("Unsupported frame command.")
        result["frame_id"] = args["frame_id"]
        bounded = _bound_result(result)
        remaining()
        return bounded
    except (InteractionError, AccessRestricted):
        raise
    except Exception as exc:
        if command == "frame_interact":
            raise InteractionError(
                "Frame interaction rejected before action dispatch; discover frames again.",
                "pre_action",
                False,
            ) from None
        if isinstance(exc, FrameError):
            raise
        raise FrameError(
            "Frame operation failed; check the target, options, and timeout, then discover frames again."
        ) from None
