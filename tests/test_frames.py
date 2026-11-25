import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from profiledock import frames
from profiledock.commands import mcp
from profiledock.interaction import InteractionError
from profiledock.mcp_server import validate_tool_arguments
from profiledock.process import controller, direct_bridge, ipc
from test_interaction_waits import mock_connection

FID = "f" + "a" * 32 + "." + "b" * 32
REF = "@f" + "c" * 32 + "e1"


@pytest.mark.parametrize(
    "tool",
    ["profile_frames", "profile_read_state", "profile_get_snapshot", "profile_navigate", "profile_interact"],
)
@pytest.mark.parametrize(
    "options",
    [
        {"frame_id": "child"},
        {"frame_id": None},
        {"frame_id": "x" * 10000},
        {"timeout_ms": 0},
        {"timeout_ms": True},
        {"tab_index": -1},
    ],
)
def test_invalid_frames_rejected_before_profile_resolution(tool, options, monkeypatch):
    manager = MagicMock()
    monkeypatch.setattr(mcp, "_get_manager", manager)
    args = {"profile_id": "p", **options}
    if tool == "profile_navigate":
        args["url"] = "about:blank"
    if tool == "profile_interact":
        args.update(action="click", ref=REF)
    with pytest.raises(ValueError):
        mcp.MCPToolDispatcher().call_tool(tool, args)
    manager.assert_not_called()


@pytest.mark.parametrize(
    "tool",
    [
        "profile_eval",
        "profile_cookies_get",
        "profile_cookies_set",
        "profile_cookies_delete",
        "profile_screenshot",
        "profile_pdf",
        "profile_open_tab",
    ],
)
def test_other_tools_reject_frame_scope(tool):
    with pytest.raises(ValueError):
        validate_tool_arguments(tool, {"profile_id": "p", "frame_id": FID})


def test_frame_references_require_explicit_frame_scope():
    args = {"profile_id": "p", "action": "click"}
    with pytest.raises(ValueError):
        validate_tool_arguments("profile_interact", {**args, "ref": REF})
    with pytest.raises(ValueError):
        validate_tool_arguments("profile_interact", {**args, "ref": "@e1", "frame_id": FID})
    scoped = {**args, "ref": REF, "frame_id": FID}
    assert validate_tool_arguments("profile_interact", scoped) == scoped


@pytest.mark.parametrize("command", sorted(frames.FRAME_COMMANDS))
def test_stopped_ipc_frame_requests_cannot_auto_start(tmp_path, monkeypatch, command):
    start = MagicMock()
    monkeypatch.setattr(ipc, "_read_state", lambda path: None)
    monkeypatch.setattr(ipc, "start_controller", start)
    with pytest.raises(ipc.ProfileRunningError):
        ipc.send_controller_command(str(tmp_path), command, auto_start_headless=True)
    start.assert_not_called()


@pytest.mark.parametrize("command", sorted(frames.FRAME_COMMANDS))
def test_old_controller_rejects_frame_commands_without_fallback(monkeypatch, command):
    raw = json.dumps({"status": "error", "message": f"unknown command '{command}'"}).encode() + b"\n"
    connection = mock_connection(monkeypatch, raw)
    with pytest.raises(frames.BrowserLaunchError) as caught:
        ipc.send_controller_command("unused", command, {"frame_id": FID})
    assert "relaunch" in str(caught.value)
    if command == "frame_interact":
        assert caught.value.phase == "pre_action" and caught.value.action_attempted is False
    connection.sendall.assert_called_once()


def test_frame_interaction_transport_failure_stays_uncertain(monkeypatch):
    connection = mock_connection(monkeypatch, b"")
    with pytest.raises(InteractionError) as caught:
        ipc.send_controller_command("unused", "frame_interact", {"frame_id": FID})
    assert caught.value.phase == "transport" and caught.value.action_attempted is None
    connection.sendall.assert_called_once()


@pytest.mark.parametrize("engine", ["playwright", "direct"])
def test_missing_frame_tab_never_creates_page(engine, monkeypatch):
    context = MagicMock(pages=[])
    monkeypatch.setattr(
        direct_bridge, "_with_connection", lambda port, handler, **kwargs: handler(context, None)
    )
    args = {"frame_id": FID, "ref": REF, "action": "click"}
    if engine == "playwright":
        result, _ = controller._execute_ipc_command(
            {"cmd": "frame_interact", "token": "t", "args": args}, context, "t"
        )
        assert result["phase"] == "pre_action" and result["action_attempted"] is False
    else:
        with pytest.raises(InteractionError) as caught:
            direct_bridge.run_direct_cdp_command("unused", "frame_interact", args, cdp_port=9222)
        assert caught.value.phase == "pre_action" and caught.value.action_attempted is False
    context.new_page.assert_not_called()


def mock_frame(children=()):
    frame = MagicMock()
    frame.is_detached.return_value = False
    frame.url = "https://user:password@example.com/path?token=secret#fragment"
    frame.name = "n" * 300
    frame.child_frames = list(children)
    return frame


def test_catalog_bounds_and_metadata_redaction(monkeypatch):
    root = mock_frame(mock_frame() for _ in range(250))
    monkeypatch.setattr(frames, "root_token", lambda page, timeout: "a" * 32)
    tokens = iter(f"{index:032x}" for index in range(250))
    monkeypatch.setattr(frames, "owner_token", lambda frame, remaining: next(tokens))
    rows, truncated = frames.frame_catalog(SimpleNamespace(main_frame=root), lambda: 1000)
    assert len(rows) == frames.MAX_FRAMES and truncated is True
    assert rows[0][1]["parent_id"] is None
    for _, row in rows:
        frames.validate_frame_id(row["frame_id"])
        assert row["url"] == "https://example.com/path"
        assert len(row["name"]) == 256


def test_catalog_depth_limit_and_main_navigation_race(monkeypatch):
    root = mock_frame()
    for _ in range(25):
        root = mock_frame([root])
    monkeypatch.setattr(frames, "owner_token", lambda frame, remaining: "b" * 32)
    monkeypatch.setattr(frames, "root_token", lambda page, timeout: "a" * 32)
    page = SimpleNamespace(main_frame=root)
    rows, truncated = frames.frame_catalog(page, lambda: 1000)
    assert len(rows) == frames.MAX_FRAME_DEPTH + 1 and truncated
    tokens = iter(["a" * 32, "c" * 32])
    monkeypatch.setattr(frames, "root_token", lambda page, timeout: next(tokens))
    with pytest.raises(frames.FrameError, match="Main document changed"):
        frames.frame_catalog(page, lambda: 1000)


def test_resolution_and_navigation_share_deadline(monkeypatch):
    page, selected = MagicMock(), mock_frame()
    clock = [10.0]
    monkeypatch.setattr(frames.time, "monotonic", lambda: clock[0])

    def catalog(page, remaining):
        clock[0] += 0.7
        assert remaining() == pytest.approx(300)
        return [(selected, {"frame_id": FID})], False

    monkeypatch.setattr(frames, "frame_catalog", catalog)
    monkeypatch.setattr(frames, "root_token", lambda page, timeout: "a" * 32)
    selected.wait_for_function.return_value.json_value.side_effect = [
        {"cleared": True},
        {"url": "about:blank", "title": "Title", "html": "", "truncated": False},
    ]
    frames.run_frame_command(
        page, "frame_navigate", {"frame_id": FID, "url": "about:blank", "timeout_ms": 1000}
    )
    assert selected.goto.call_args.kwargs["timeout"] == pytest.approx(300)
    page.goto.assert_not_called()


def test_expired_resolution_cannot_dispatch_action(monkeypatch):
    page = MagicMock()
    clock = [0.0]
    monkeypatch.setattr(frames.time, "monotonic", lambda: clock[0])

    def catalog(page, remaining):
        clock[0] = 2
        remaining()

    monkeypatch.setattr(frames, "frame_catalog", catalog)
    with pytest.raises(InteractionError) as caught:
        frames.run_frame_command(
            page, "frame_interact", {"frame_id": FID, "ref": REF, "action": "click", "timeout_ms": 1000}
        )
    assert caught.value.phase == "pre_action" and caught.value.action_attempted is False
    page.wait_for_function.assert_not_called()


def test_interaction_rechecks_main_document_after_resolving_the_ref(monkeypatch):
    page, selected = MagicMock(), mock_frame()
    monkeypatch.setattr(frames, "frame_catalog", lambda *args: ([(selected, {"frame_id": FID})], False))
    monkeypatch.setattr(frames, "root_token", lambda page, timeout: "c" * 32)
    handle = selected.wait_for_function.return_value
    target = handle.as_element.return_value
    with pytest.raises(InteractionError) as caught:
        frames.run_frame_command(page, "frame_interact", {"frame_id": FID, "ref": REF, "action": "click"})
    assert caught.value.phase == "pre_action" and caught.value.action_attempted is False
    target.click.assert_not_called()
    handle.dispose.assert_called_once()


@pytest.mark.parametrize("command", sorted(frames.FRAME_COMMANDS))
def test_invalid_raw_timeout_is_sanitized(command):
    with pytest.raises(frames.BrowserLaunchError) as caught:
        frames.run_frame_command(MagicMock(), command, {"timeout_ms": "private-value"})
    assert "private-value" not in str(caught.value)


def test_frame_output_limits_are_explicit(monkeypatch):
    monkeypatch.setattr(frames, "MAX_CONTENT_CHARS", 10)
    monkeypatch.setattr(frames, "MAX_METADATA_CHARS", 5)
    monkeypatch.setattr(frames, "MAX_LINKS", 2)
    result = frames._bound_result(
        {
            "content": "c" * 11,
            "url": "u" * 6,
            "title": "t" * 6,
            "links": [{"index": i, "url": "x" * 6, "text": "y" * 6} for i in range(3)],
        }
    )
    assert result["truncated"] is True
    assert result["content"] == "c" * 10
    assert result["url"] == "u" * 5 and result["title"] == "t" * 5
    assert len(result["links"]) == 2
    assert result["links"][1] == {"index": 1, "url": "x" * 5, "text": "y" * 5}


def test_frame_read_fits_the_controller_response_limit_after_json_encoding():
    wide = "\U0001f642"
    long_field = wide * frames.MAX_METADATA_CHARS
    result = frames._bound_result(
        {
            "status": "ok",
            "frame_id": FID,
            "content": wide * frames.MAX_CONTENT_CHARS,
            "url": "https://example.com/",
            "title": long_field,
            "links": [{"index": index, "url": long_field, "text": long_field} for index in range(200)],
        }
    )
    assert result["truncated"]
    assert len(result["links"]) == 200
    assert result["content"]
    assert json.loads(controller._encode_ipc_response(result))["status"] == "ok"


def test_frame_snapshot_search_uses_the_same_prefix_of_a_wide_tree_as_discovery(monkeypatch):
    monkeypatch.setattr(frames, "MAX_FRAMES", 3)
    root, selected, page = mock_frame(), mock_frame(), MagicMock()
    root.parent_frame = None
    selected.parent_frame = root
    page.main_frame = root
    session = MagicMock()

    def open_session(target):
        if target is page:
            return session
        raise RuntimeError("Frame has no separate CDP target")

    def send(method, params=None):
        if method == "Page.getFrameTree":
            return {"frameTree": {"childFrames": [{"frame": {"id": str(index)}} for index in range(5)]}}
        if method == "DOM.getFrameOwner":
            return {"backendNodeId": params["frameId"]}
        if method == "DOM.resolveNode":
            return {"object": {"objectId": params["backendNodeId"]}}
        if method == "Runtime.callFunctionOn" and params["objectId"] == "0":
            return {"result": {"value": FID.split(".")[1]}}
        return {}

    page.context.new_cdp_session.side_effect = open_session
    session.send.side_effect = send
    assert frames.frame_cdp_session(page, selected, FID, lambda: 1000) == (session, "0")


def test_discovery_does_not_evaluate_the_document_in_an_unselected_leaf(monkeypatch):
    leaf = mock_frame()
    leaf.wait_for_function.side_effect = TimeoutError
    monkeypatch.setattr(frames, "root_token", lambda page, timeout: "a" * 32)
    monkeypatch.setattr(frames, "owner_token", lambda *args: "b" * 32)
    rows, _ = frames.frame_catalog(SimpleNamespace(main_frame=mock_frame([leaf])), lambda: 1000)
    assert rows[1][1]["frame_id"] == FID
    leaf.wait_for_function.assert_not_called()


def test_ambiguous_frame_identity_is_rejected_before_targeting(monkeypatch):
    page, first, second = MagicMock(), mock_frame(), mock_frame()
    monkeypatch.setattr(
        frames,
        "frame_catalog",
        lambda *args: ([(first, {"frame_id": FID}), (second, {"frame_id": FID})], False),
    )
    for frame in (first, second):
        frame.title.return_value = "Title"
    with pytest.raises(frames.FrameError, match="Ambiguous"):
        frames.run_frame_command(page, "frame_navigate", {"frame_id": FID, "url": "about:blank"})
    first.goto.assert_not_called()
    second.goto.assert_not_called()


def test_catalog_omits_retained_detached_objects(monkeypatch):
    detached = mock_frame()
    detached.is_detached.return_value = True
    root = mock_frame([detached])
    monkeypatch.setattr(frames, "root_token", lambda page, timeout: "a" * 32)
    rows, truncated = frames.frame_catalog(SimpleNamespace(main_frame=root), lambda: 1000)
    assert len(rows) == 1
    assert truncated is True  # The root's long name is clipped.


def test_snapshot_depth_and_name_clipping_are_reported():
    from profiledock.ax_snapshot import MAX_SNAPSHOT_DEPTH, _capture_tree

    nodes = [
        {
            "nodeId": str(i),
            "name": {"value": "n" * 2050 if i == 0 else "node"},
            "childIds": [str(i + 1)],
            "backendDOMNodeId": i + 1,
        }
        for i in range(15)
    ]
    session = MagicMock()
    session.send.return_value = {"nodes": nodes, "object": {"objectId": "node"}, "result": {"value": True}}
    tree = _capture_tree(
        MagicMock(), session=session, frame_cdp_id="selected", frame_id=FID, check=lambda: 1000
    )
    assert tree["truncated"] is True
    assert len(tree["name"]) == 2048
    session.send.assert_any_call(
        "Accessibility.getFullAXTree", {"frameId": "selected", "depth": MAX_SNAPSHOT_DEPTH + 1}
    )


def test_snapshot_never_returns_accessibility_content_from_the_wrong_document():
    from profiledock.ax_snapshot import _capture_tree

    session = MagicMock()
    session.send.return_value = {
        "nodes": [{"nodeId": "root", "backendDOMNodeId": 1, "name": {"value": "Unrelated heading"}}],
        "object": {"objectId": "other_document"},
        "result": {"value": False},
    }
    with pytest.raises(frames.FrameError, match="selected document"):
        _capture_tree(MagicMock(), session=session, frame_cdp_id="selected", frame_id=FID, check=lambda: 1000)
