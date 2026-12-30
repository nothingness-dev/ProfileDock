import json
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from profiledock import cli
from profiledock.commands import mcp
from profiledock.doctor import check_profile_engines


def invoke(manager, *args):
    return CliRunner().invoke(cli.app, ["--data-root", str(manager.root), *args])


@pytest.mark.parametrize(
    ("key", "value"),
    [("proxy", "http://localhost:9000"), ("locale", "en-US"), ("user-agent", "Agent"), ("timezone", "UTC")],
)
def test_manual_rejects_writes(manager, monkeypatch, key, value):
    p = manager.create("Local", engine="manual")
    before = manager.profiles_file.read_bytes()
    result = invoke(manager, "config", "set", p.id, key, value)
    assert result.exit_code == 1 and key in result.output
    monkeypatch.setattr(mcp, "_get_manager", lambda: manager)
    with pytest.raises(ValueError, match=key):
        mcp.MCPToolDispatcher().call_tool(
            "profile_config_set", dict(profile_id=p.id, setting=key, value=value)
        )
    assert manager.profiles_file.read_bytes() == before


def test_switch_respects_preset(manager):
    p = manager.create("Local", engine="direct")
    manager.update_launch_config(p, timezone="UTC")
    before = manager.profiles_file.read_bytes()
    assert invoke(manager, "set-engine", p.id, "manual").exit_code == 1
    assert manager.profiles_file.read_bytes() == before
    manager.update_launch_config(p, engine="playwright")
    manager.set_engine(p, "manual")
    with pytest.raises(ValueError, match="timezone"):
        manager.update_launch_config(p, engine=None)


@pytest.mark.parametrize("engine", ["manual", "direct", "playwright"])
def test_preview(executable_stub, manager, monkeypatch, engine, tmp_path):
    p = manager.create("Local", engine=engine)
    monkeypatch.setattr("profiledock.commands.diagnostics.selected_paths", lambda **kwargs: manager.paths)
    before = manager.profiles_file.read_bytes()

    def preview(*args):
        return invoke(manager, "launch", p.id, "--dry-run", "--json", *args)

    expected = mcp.MCPToolDispatcher().call_tool("profile_launch_preview", dict(profile_id=p.id))
    assert json.loads(preview().output)["data"] == expected
    for invalid in ("0", "-1"):
        assert preview("--tabs", invalid).exit_code != 0
    assert preview("--headless").exit_code == (0 if engine == "playwright" else 1)
    assert manager.profiles_file.read_bytes() == before
    path = executable_stub(tmp_path / "MixedCase.exe")
    manager.update_launch_config(p, browser=str(path), default_tabs=2)
    path.write_text("plain text")
    path.chmod(0o755)
    result = json.loads(preview().output)["data"]
    assert result["tabs"] == 2 and result["browser_found"] is False
    assert check_profile_engines(manager.paths)[0].status == "warning"


@pytest.mark.parametrize("selector", [["--all"], ["--tag", "group"]])
@pytest.mark.parametrize("machine", [True, False])
@pytest.mark.parametrize("failed", [0, 1, 2])
def test_batch_contract(manager, selector, machine, failed):
    for name in ("One", "Two"):
        p = manager.create(name, engine="manual")
        manager.set_tags(p.id, ["group"])
    with patch.object(
        cli,
        "start_direct_chrome",
        side_effect=[ValueError("http://x:SECRET@localhost:8000")] * failed + [{"pid": 42}] * (2 - failed),
    ) as spawn:
        result = invoke(manager, "launch", *selector, "--tabs", "1", *(["--json"] if machine else []))
    assert result.exit_code == 0 and spawn.call_count == 2
    assert "SECRET" not in result.output
    if machine:
        data = json.loads(result.output)["data"]
        assert (data["started"], data["failed"]) == (2 - failed, failed)
    else:
        assert f"{2 - failed} started, {failed} failed." in result.output


def test_auto_start_uses_saved_plan(manager):
    from profiledock.process.errors import BrowserLaunchError

    profile = manager.create("Auto", engine="playwright")
    manager.update_launch_config(
        profile,
        default_tabs=2,
        browser="chromium",
        start_urls=["about:blank"],
        window_width=1200,
        window_height=720,
        locale="en-US",
    )
    with patch(
        "profiledock.process.ipc.start_controller", side_effect=BrowserLaunchError("test stop")
    ) as start:
        result = invoke(manager, "read", profile.id)
    assert result.exit_code == 1
    start.assert_called_once_with(
        profile.data_dir,
        2,
        runtime_dir=manager.runtime_path(profile.id),
        browser_channel="chromium",
        headless=True,
        start_urls=["about:blank"],
        window_width=1200,
        window_height=720,
        locale="en-US",
    )


def test_legacy_recovery(manager):
    p = manager.create("Old", engine="direct")
    manager.update_launch_config(p, locale="en-US", timezone="UTC")
    doc = json.loads(manager.profiles_file.read_text())
    doc["profiles"][0]["engine"] = "manual"
    manager.profiles_file.write_text(json.dumps(doc))
    assert invoke(manager, "config", "set", p.id, "locale", "").exit_code == 0
    assert manager.get_launch_config(p.id).timezone == "UTC"
    assert invoke(manager, "config", "set", p.id, "timezone", "").exit_code == 0
    assert invoke(manager, "launch", p.id, "--dry-run").exit_code == 0


def test_browser_alias_and_path(manager, tmp_path, monkeypatch):
    from profiledock.validation import normalize_browser_choice

    monkeypatch.chdir(tmp_path)
    (tmp_path / "chrome").write_text("no")
    assert normalize_browser_choice("Chrome") == "chrome"
    missing = tmp_path / "Missing"
    assert normalize_browser_choice(str(missing)) == str(missing)
    p = manager.create("Browser", engine="direct")
    for path in [tmp_path, missing, tmp_path / "chrome"]:
        with patch.object(cli, "start_direct_chrome") as start:
            assert invoke(manager, "launch", p.id, "--tabs", "1", "--browser", str(path)).exit_code == 1
            start.assert_not_called()


def test_override_and_urls(manager):
    p = manager.create("Direct", engine="direct")
    manager.update_launch_config(p, locale="en-US", start_urls=["about:blank"] * 2)
    assert invoke(manager, "launch", p.id, "--dry-run", "--tabs", "1").exit_code == 1
    assert (
        invoke(
            manager, "launch", p.id, "--dry-run", "--tabs", "2", "--engine", "manual", "--locale", ""
        ).exit_code
        == 0
    )
    assert manager.get_launch_config(p.id).locale == "en-US"


def test_mcp_preview_does_not_migrate(manager, monkeypatch):
    p = manager.create("Legacy", engine="manual")
    before = json.dumps([p.to_dict()]).encode()
    manager.profiles_file.write_bytes(before)
    monkeypatch.setattr(mcp, "_get_manager", lambda: manager)
    monkeypatch.setattr("profiledock.commands.diagnostics.selected_paths", lambda **kwargs: manager.paths)
    mcp.MCPToolDispatcher().call_tool("profile_launch_preview", dict(profile_id=p.id))
    assert manager.profiles_file.read_bytes() == before


def test_manual_proxy_and_coherence_atomic(manager):
    p = manager.create("Local", engine="manual")
    before = manager.profiles_file.read_bytes()
    response = dict(ok=True, exit_ip="192.0.2.1", latency_ms=1, timezone="UTC", locale="en-US")
    with patch("profiledock.proxy_test.proxy_test", return_value=response):
        result = invoke(manager, "proxy-test", p.id, "--proxy", "http://localhost:9000", "--write")
    assert result.exit_code == 1 and "Manual" in result.output
    with patch("profiledock.coherence.check_coherence") as probe:
        probe.return_value.detected_timezone = "UTC"
        probe.return_value.suggested_locale = "en-US"
        result = invoke(manager, "coherence", p.id, "--fix")
    assert result.exit_code == 1 and "Manual" in result.output
    assert manager.profiles_file.read_bytes() == before


def test_text_browser_rejected(manager, tmp_path, monkeypatch):
    p = manager.create("Demo", engine="manual")
    before = manager.profiles_file.read_bytes()
    path = tmp_path / "Mixed Browser.exe"
    path.write_text("plain text")
    path.chmod(0o755)
    monkeypatch.setattr(mcp, "_get_manager", lambda: manager)
    with pytest.raises(ValueError, match="invalid value for setting"):
        mcp.MCPToolDispatcher().call_tool(
            "profile_config_set", dict(profile_id=p.id, setting="browser", value=str(path))
        )
    assert invoke(manager, "config", "set", p.id, "browser", str(path)).exit_code == 1
    assert manager.profiles_file.read_bytes() == before


@pytest.mark.parametrize("engine", ["manual", "direct", "playwright"])
def test_invalid_binary_never_starts(manager, tmp_path, engine):
    from profiledock.process_manager import BrowserLaunchError, start_controller, start_direct_chrome
    from profiledock.validation import ValidationError

    p = manager.create("Synthetic", engine=engine)
    path = tmp_path / "تست Browser.exe"
    path.write_text("not an executable")
    path.chmod(0o755)
    with patch("subprocess.Popen") as spawn:
        with pytest.raises((BrowserLaunchError, ValidationError)):
            if engine == "playwright":
                start_controller(p.data_dir, 1, browser_channel=str(path))
            else:
                start_direct_chrome(p.data_dir, 1, executable_path=path, manual=engine == "manual")
        spawn.assert_not_called()


def test_doctor_never_runs_discovered_launcher(monkeypatch, tmp_path):
    from profiledock import doctor

    path = tmp_path / "chrome"
    path.write_text("#!/bin/sh\nexit 1")
    path.chmod(0o755)
    monkeypatch.setattr(doctor, "_system_browser_executable", lambda *_: path)
    with patch("subprocess.Popen") as spawn:
        assert doctor.check_system_chrome().status == "warning"
        spawn.assert_not_called()


def test_legacy_browser_repair_preserves_unrelated_settings(manager, tmp_path, executable_stub):
    p = manager.create("Legacy", engine="direct")
    path = executable_stub(tmp_path / "Browser.exe")
    manager.update_launch_config(p, browser=str(path), default_tabs=2)
    path.write_text("invalid replacement")
    manager.update_launch_config(p, default_tabs=3)
    assert manager.get_launch_config(p.id).browser == str(path)
    before = manager.profiles_file.read_bytes()
    with pytest.raises(ValueError, match="executable"):
        manager.update_launch_config(p, browser=str(path))
    assert manager.profiles_file.read_bytes() == before
    manager.update_launch_config(p, browser=None)
    assert manager.get_launch_config(p.id).default_tabs == 3
    assert manager.get_launch_config(p.id).browser is None
