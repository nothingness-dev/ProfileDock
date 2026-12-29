import json
from unittest.mock import MagicMock

import pytest

from profiledock import process_manager
from profiledock.process import controller, direct_bridge, ipc
from profiledock.process.errors import ProfileRunningError
from profiledock.process.tabs import (
    CLOSE_SELECTED_TAB,
    READ_SELECTED_TAB,
    SCREENSHOT_SELECTED_TAB,
    SELECTABLE_TABS,
    StaleTabError,
    TabCommandError,
    playwright_tab_scope,
)


@pytest.fixture(params=["playwright", "direct"])
def browser_request(request, tmp_path, monkeypatch):
    data_dir = str(tmp_path / "browser-data")

    class Browser:
        session = "one-session"
        context = MagicMock()
        context.pages = []
        engine = request.param
        attachments = 0

        def page(self, target_id):
            page = MagicMock(url="https://same.example/")
            page.is_closed.return_value = False
            page.title.return_value = "Same title"
            page.content.return_value = f"<title>Same title</title><p>Content of {target_id}</p>"
            page.target_id = target_id
            page.close.side_effect = lambda: self.context.pages.remove(page)
            return page

        def cdp_session(self, page):
            session = MagicMock()
            session.send.return_value = {"targetInfo": {"targetId": page.target_id, "title": page.title()}}
            return session

        def direct_targets(self, port, timeout):
            return [
                {"id": page.target_id, "url": page.url, "title": page.title()} for page in self.context.pages
            ]

        def connect(self, port, handler, *, guarded):
            assert guarded
            self.attachments += 1
            return handler(self.context, None)

        def send(self, command, args=None):
            if request.param == "direct":
                return direct_bridge.run_direct_cdp_command(
                    data_dir, command, args, cdp_port=12345, session_scope=self.session
                )
            result, _ = controller._execute_ipc_command(
                {
                    "cmd": command,
                    "args": {**(args or {}), "session_scope": playwright_tab_scope(data_dir, self.session)},
                    "token": self.session,
                },
                self.context,
                token=self.session,
                data_dir=data_dir,
            )
            if result["status"] == "error":
                if result.get("category") == "stale_tab":
                    raise StaleTabError
                raise TabCommandError(result["message"])
            return result

    browser = Browser()
    browser.context.pages = [browser.page("target-0"), browser.page("target-1")]
    browser.context.new_cdp_session.side_effect = browser.cdp_session
    monkeypatch.setattr(direct_bridge, "_direct_targets", browser.direct_targets)
    monkeypatch.setattr(direct_bridge, "_with_connection", browser.connect)
    return browser


def selection(tab, **options):
    return {"tab": tab["index"], "tab_ref": tab["tab_ref"], **options}


def test_selected_actions_use_the_verified_page_with_duplicate_labels(browser_request, tmp_path):
    browser = browser_request
    first, second = browser.context.pages
    listing = browser.send(SELECTABLE_TABS)["tabs"]
    assert browser.attachments == 0
    assert [(tab["index"], tab["title"], tab["url"]) for tab in listing] == [
        (0, "Same title", "https://same.example/"),
        (1, "Same title", "https://same.example/"),
    ]
    assert listing[0]["tab_ref"] != listing[1]["tab_ref"]
    assert browser.send(SELECTABLE_TABS)["tabs"] == listing
    if browser.engine == "direct":
        first, second = browser.page(first.target_id), browser.page(second.target_id)
        browser.context.pages = [first, second]

    chosen = selection(listing[1])
    assert "Content of target-1" in browser.send(READ_SELECTED_TAB, chosen)["content"]
    output = str(tmp_path / "capture.png")
    browser.send(SCREENSHOT_SELECTED_TAB, {**chosen, "output": output, "full_page": True})
    second.screenshot.assert_called_once_with(path=output, full_page=True)
    assert browser.send(CLOSE_SELECTED_TAB, chosen)["remaining_tabs"] == 1
    second.close.assert_called_once()
    assert browser.context.pages == [first]
    first.content.assert_not_called()
    first.screenshot.assert_not_called()
    first.close.assert_not_called()
    browser.context.new_page.assert_not_called()


@pytest.mark.parametrize("change", ["index", "replace", "restart"])
@pytest.mark.parametrize("command", [READ_SELECTED_TAB, SCREENSHOT_SELECTED_TAB, CLOSE_SELECTED_TAB])
def test_stale_selection_never_touches_a_tab_or_output(browser_request, tmp_path, change, command):
    browser = browser_request
    first, second = browser.context.pages
    chosen = browser.send(SELECTABLE_TABS)["tabs"][1]
    if change == "index":
        browser.context.pages = [second]
    elif change == "replace":
        browser.context.pages = [first, browser.page("replacement")]
    else:
        browser.session = "new-session"
    output = tmp_path / "capture.png"
    output.write_bytes(b"existing capture")
    with pytest.raises(StaleTabError, match="Choose a tab again") as error:
        browser.send(command, selection(chosen, output=str(output), url="https://same.example/x"))
    assert chosen["tab_ref"] not in str(error.value)
    assert browser.attachments == 0
    assert output.read_bytes() == b"existing capture"
    for page in [second, *browser.context.pages]:
        page.goto.assert_not_called()
        page.content.assert_not_called()
        page.screenshot.assert_not_called()
        page.close.assert_not_called()
    browser.context.new_page.assert_not_called()


def test_selection_rechecked_after_cdp_lookup(browser_request):
    browser = browser_request
    chosen = browser.send(SELECTABLE_TABS)["tabs"][1]
    first, second = browser.context.pages

    def cdp_session(page):
        if page is second:
            browser.context.pages = [second]
        return browser.cdp_session(page)

    browser.context.new_cdp_session.side_effect = cdp_session
    with pytest.raises(StaleTabError):
        browser.send(CLOSE_SELECTED_TAB, selection(chosen))
    first.close.assert_not_called()
    second.close.assert_not_called()


def test_empty_listing_does_not_create_a_tab(browser_request):
    browser = browser_request
    browser.context.pages = []
    assert browser.send(SELECTABLE_TABS)["tabs"] == []
    assert browser.attachments == 0
    browser.context.new_page.assert_not_called()


@pytest.mark.parametrize("command", [SELECTABLE_TABS, CLOSE_SELECTED_TAB])
def test_older_controller_rejects_guarded_commands_without_fallback(tmp_path, monkeypatch, command):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    data_dir = tmp_path / "example" / "browser-data"
    token = "s" * 32
    state = {
        "protocol_version": 2,
        "engine": "playwright",
        "profile_id": "example",
        "controller_pid": 12345,
        "controller_started_at": "2026-01-01T00:00:00+00:00",
        "port": 12345,
        "token": token,
        "tabs": 1,
        "status": "running",
    }
    state_file = runtime / "running.json"
    state_file.write_text(json.dumps(state), encoding="utf-8")
    original = state_file.read_bytes()
    monkeypatch.setattr(process_manager, "_controller_available", lambda state, **kwargs: True)
    connect = MagicMock()
    connection = connect.return_value.__enter__.return_value
    connection.recv.return_value = (
        json.dumps({"status": "error", "message": f"unknown command '{command}'"}).encode() + b"\n"
    )
    restart = MagicMock()
    monkeypatch.setattr(ipc.channel, "connect", connect)
    monkeypatch.setattr(ipc, "start_controller", restart)

    args = {"tab": 0, "tab_ref": "a" * 64} if command == CLOSE_SELECTED_TAB else {}
    with pytest.raises(TabCommandError, match="Close and relaunch") as error:
        ipc.send_controller_command(str(data_dir), command, args, runtime_dir=runtime)
    assert token not in str(error.value) and "a" * 64 not in str(error.value)
    connect.assert_called_once()
    connection.sendall.assert_called_once()
    assert json.loads(connection.sendall.call_args.args[0])["cmd"] == command
    restart.assert_not_called()
    assert state_file.read_bytes() == original


@pytest.mark.parametrize("args", [{}, {"tab": True, "tab_ref": "a" * 64}, {"tab": 0, "tab_ref": "secret"}])
def test_malformed_selection_rejected_before_runtime_access(tmp_path, monkeypatch, args):
    read = MagicMock()
    monkeypatch.setattr(ipc, "_read_state", read)
    with pytest.raises(ValueError, match="valid tab selection"):
        ipc.send_controller_command(str(tmp_path), CLOSE_SELECTED_TAB, args)
    read.assert_not_called()


@pytest.mark.parametrize("command", [SELECTABLE_TABS, CLOSE_SELECTED_TAB])
def test_guarded_commands_never_start_a_stopped_profile(tmp_path, monkeypatch, command):
    start = MagicMock()
    monkeypatch.setattr(ipc, "start_controller", start)
    if command == CLOSE_SELECTED_TAB:
        args = {"tab": 0, "tab_ref": "a" * 64}
        error = StaleTabError
    else:
        args = {}
        error = ProfileRunningError
    with pytest.raises(error):
        ipc.send_controller_command(str(tmp_path / "browser-data"), command, args, runtime_dir=tmp_path)
    start.assert_not_called()
    assert not list(tmp_path.iterdir())
