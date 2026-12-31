import os
import time
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from typer.testing import CliRunner

from profiledock.cli import app
from profiledock.launch_service import build_launch_plan, direct_launch_options
from profiledock.process.state import _valid_direct_state
from profiledock.process_manager import (
    ProfileRunningError,
    close_controller,
    get_status,
    send_controller_command,
    start_direct_chrome,
)


def test_manual_runtime_is_isolated(executable_stub, manager, tmp_path):
    profile = manager.create("Local", engine="manual")
    executable = tmp_path / "test browser.exe"
    executable_stub(executable)
    port_file = Path(profile.data_dir) / "DevToolsActivePort"
    port_file.write_text("stale")
    with (
        patch(
            "profiledock.process.direct.subprocess.Popen", return_value=Mock(pid=321, poll=lambda: None)
        ) as spawn,
        patch("profiledock.process_manager._get_process_create_time", return_value=12.0),
        patch("profiledock.process.direct._cdp_port_from_active_port_file", side_effect=AssertionError),
    ):
        state = start_direct_chrome(profile.data_dir, 1, executable_path=executable, manual=True)
    assert spawn.call_args.args[0] == [str(executable), f"--user-data-dir={profile.data_dir}", "about:blank"]
    assert port_file.read_text() == "stale"
    assert state["engine"] == "manual" and "cdp_port" not in state
    assert _valid_direct_state(state, profile.id)
    assert not _valid_direct_state({**state, "cdp_port": 1234}, profile.id)
    with pytest.raises(ProfileRunningError, match="AUTOMATION_DISABLED"):
        send_controller_command(profile.data_dir, "tabs")


def test_manual_stopped_no_automatic_controller(manager):
    profile = manager.create("Offline", engine="manual")
    with patch("profiledock.process.ipc.start_controller") as start:
        result = CliRunner().invoke(app, ["--data-root", str(manager.root), "read", profile.id])
    assert result.exit_code and "AUTOMATION_DISABLED" in result.output
    start.assert_not_called()


@pytest.mark.parametrize(
    "flag", ["--user-data-dir=a", "--disable-web-security", "--no-sandbox", "--bad flag"]
)
def test_custom_flags_rejected(manager, flag):
    profile = manager.create("Local")
    for mode in ("manual", "direct"):
        with pytest.raises(ValueError):
            direct_launch_options(build_launch_plan(profile, tabs=1, engine=mode), [flag])


def test_manual_conflicting_presets_require_explicit_clear(manager):
    profile = manager.create("Local", engine="manual")
    # Simulate previously persisted settings without going through the new write guard.
    from dataclasses import replace

    from profiledock.models import LaunchConfig

    profile = replace(profile, launch_config=LaunchConfig(locale="en-US"))
    with pytest.raises(ValueError, match="native"):
        build_launch_plan(profile, tabs=1)
    assert direct_launch_options(build_launch_plan(profile, tabs=1, locale="")) == {"manual": True}
    assert profile.launch_config.locale == "en-US"


@pytest.mark.browser
@pytest.mark.system_browser
def test_manual_real_lifecycle(manager):
    binary = os.environ.get("PROFILEDOCK_TEST_MANUAL_BROWSER")
    if not binary:
        pytest.skip("Set PROFILEDOCK_TEST_MANUAL_BROWSER to a test browser executable")
    profile = manager.create("Manual integration", engine="manual")
    data = profile.data_dir
    for _ in range(2):
        start_direct_chrome(data, 1, executable_path=Path(binary), manual=True)
        try:
            time.sleep(0.5)
            assert get_status(data) == "running"
            assert not (Path(data) / "DevToolsActivePort").exists()
            with pytest.raises(ProfileRunningError):
                start_direct_chrome(data, 1, executable_path=Path(binary), manual=True)
        finally:
            close_controller(data, timeout=4)
        assert get_status(data) == "stopped"


def test_read_only_preview_and_capabilities(manager):
    import json

    profile = manager.create("Preview", engine="manual")
    manager.update_launch_config(profile, default_tabs=1, start_urls=["https://example.com/?secret=hidden"])
    root = manager.root
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    for cmd in [["launch", profile.id, "--dry-run"], ["capabilities", profile.id]]:
        result = CliRunner().invoke(app, ["--data-root", str(root), *cmd, "--json"])
        assert result.exit_code == 0, result.output
        assert "hidden" not in result.output
        data = json.loads(result.stdout)["data"]
        assert data["engine"] == "manual"
        assert not data["supported"]["browser_control"]
    assert before == {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_manual_cli_batch(manager, monkeypatch):
    from profiledock import cli

    profile = manager.create("Local", engine="manual")
    spawn = Mock(return_value={"pid": 42})
    monkeypatch.setattr(cli, "start_direct_chrome", spawn)
    result = CliRunner().invoke(app, ["--data-root", str(manager.root), "launch", "--all", "--tabs", "1"])
    assert result.exit_code == 0, result.output
    spawn.assert_called_once_with(
        profile.data_dir, 1, runtime_dir=manager.runtime_path(profile.id), manual=True
    )


def test_stopped_direct_does_not_start_playwright(manager):
    profile = manager.create("Direct", engine="direct")
    with patch("profiledock.process.ipc.start_controller") as start:
        result = CliRunner().invoke(app, ["--data-root", str(manager.root), "read", profile.id])
    start.assert_not_called()
    assert result.exit_code != 0


@pytest.mark.browser
@pytest.mark.system_browser
def test_manual_cookie_and_storage_survive_close(manager):
    _check_persistence(manager, "manual")


@pytest.mark.browser
@pytest.mark.system_browser
def test_direct_cookie_and_storage_survive_close(manager):
    _check_persistence(manager, "direct")


def _check_persistence(manager, engine):
    """Use a loopback test page. No browser control channel is involved."""
    import queue
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    binary = os.environ.get("PROFILEDOCK_TEST_MANUAL_BROWSER")
    if not binary:
        pytest.skip("Set PROFILEDOCK_TEST_MANUAL_BROWSER to a test browser executable")
    reports = {step: queue.Queue() for step in ("initial", "reopen", "separate")}
    requested = {step: threading.Event() for step in reports}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            step = self.path.removeprefix("/")
            if step not in reports:
                self.send_response(204)
                self.end_headers()
                parts = self.path.split("/")
                if len(parts) == 5 and parts[1] == "report" and parts[2] in reports:
                    reports[parts[2]].put("/".join(parts[3:]))
                return
            requested[step].set()
            self.send_response(200)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"""<title>Storage test</title><script>
                const stored = localStorage.getItem('fixture') === 'ok';
                const cookie = document.cookie.includes('fixture=ok');
                localStorage.setItem('fixture','ok');
                document.cookie='fixture=ok; Max-Age=3600; SameSite=Lax';
                fetch('/report' + location.pathname + '/' + stored + '/' + cookie);
            </script>""")

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        url = f"http://127.0.0.1:{server.server_port}/"
        first = manager.create("Primary", engine=engine)
        second = manager.create("Separate", engine=engine)
        if engine == "manual":
            # Headed Chrome can wait for first-run UI before opening the test page.
            # Seed only these fresh test directories, without adding Manual flags.
            for profile in (first, second):
                (Path(profile.data_dir) / "First Run").touch(exist_ok=False)
        thread.start()
        try:
            for step, profile, expected in [
                ("initial", first, "false/false"),
                ("reopen", first, "true/true"),
                ("separate", second, "false/false"),
            ]:
                start_direct_chrome(
                    profile.data_dir,
                    1,
                    executable_path=Path(binary),
                    manual=engine == "manual",
                    start_urls=[url + step],
                )
                try:
                    try:
                        actual = reports[step].get(timeout=10)
                    except queue.Empty:
                        pytest.fail(
                            f"{engine} {step}: missing storage report, "
                            f"page requested={requested[step].is_set()}, status={get_status(profile.data_dir)}"
                        )
                    assert actual == expected, step
                    time.sleep(1)
                finally:
                    close_controller(profile.data_dir, timeout=5)
        finally:
            server.shutdown()
            thread.join(timeout=3)
