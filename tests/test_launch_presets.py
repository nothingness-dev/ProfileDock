import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from threading import Event
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from profiledock import cli, profile_manager, storage
from profiledock.commands import config as cli_config
from profiledock.commands import mcp
from profiledock.data_root import resolve_data_root
from profiledock.profile_manager import ProfileManager
from profiledock.tui import backend, presets


@pytest.fixture
def preset_env(tmp_path, monkeypatch):
    paths = resolve_data_root(tmp_path / "data root")
    manager = ProfileManager(paths)
    profile = manager.create("Work", engine="direct")
    monkeypatch.setattr(mcp, "_get_manager", lambda: manager)
    monkeypatch.setattr(cli, "runtime_path", lambda profile: paths.runtime_dir / profile.id)
    return paths, manager, profile


def cli_run(paths, *args):
    result = CliRunner().invoke(cli.app, ["--data-root", str(paths.root), "--non-interactive", *args])
    assert result.exit_code == 0, result.output
    return result.output


def loaded(paths, profile_id):
    result = presets.load_preset(paths, profile_id)
    assert result.preset is not None, result.message
    return result.preset


def test_cli_and_tui_round_trip_preserves_private_settings_and_saves_once(
    executable_stub, preset_env, tmp_path, monkeypatch
):
    paths, manager, profile = preset_env
    cli_run(paths, "config", "set", "Work", "default-tabs", "3")
    cli_run(paths, "config", "set", "Work", "engine", "playwright")
    cli_run(paths, "config", "add-url", "Work", "https://example.test/a,b?next=x,y")
    secret = "sample-proxy-password"
    manager.update_launch_config(
        profile.id,
        proxy=f"http://user:{secret}@127.0.0.1:8080",
        user_agent="Preset Test",
        locale="en-GB",
        timezone="Europe/London",
    )
    baseline = loaded(paths, profile.id)
    assert baseline.engine == "playwright"
    assert baseline.draft == presets.PresetDraft(tabs="3", urls="https://example.test/a,b?next=x,y")
    assert secret not in repr(baseline)
    executable = tmp_path / "Browser's $test` build.exe"
    executable_stub(executable)
    urls = ["https://example.test/a,b?next=x,y", "about:blank", "https://example.test/?q=two%20words"]
    draft = presets.PresetDraft("4", str(executable), "1440", "900", "\r\n".join(urls))
    runtime = paths.runtime_dir / profile.id
    runtime.mkdir(exist_ok=True)
    runtime_file = runtime / "running.json"
    runtime_file.write_bytes(b'{"status":"running"}')
    writes = Mock(wraps=storage._atomic_write)
    monkeypatch.setattr(storage, "_atomic_write", writes)

    result = presets.save_preset(paths, baseline, draft)
    assert result.preset is not None, result.message
    assert loaded(paths, profile.id) == result.preset
    assert sum(call.args[0] == paths.profiles_file for call in writes.call_args_list) == 1
    cfg = manager.get_launch_config(profile.id)
    assert cfg.proxy == f"http://user:{secret}@127.0.0.1:8080"
    response = cli_run(paths, "config", "show", "Work", "--json")
    config = json.loads(response)["data"]
    assert secret not in response + repr(result)
    assert config["engine"] == "playwright" and config["user_agent"] == "Preset Test"
    assert config["locale"] == "en-GB" and config["timezone"] == "Europe/London"
    assert config["browser"] == str(executable.resolve())
    assert (config["default_tabs"], config["window_width"], config["window_height"]) == (4, 1440, 900)
    assert config["start_urls"] == urls
    assert runtime_file.read_bytes() == b'{"status":"running"}'

    writes.reset_mock()
    same = presets.save_preset(paths, result.preset, result.preset.draft)
    assert same.preset == result.preset
    writes.assert_not_called()
    cleared = presets.save_preset(paths, result.preset, presets.PresetDraft())
    assert cleared.preset is not None, cleared.message
    cfg = manager.get_launch_config(profile.id)
    assert cfg.default_tabs is cfg.browser is cfg.window_width is cfg.window_height is None
    assert cfg.start_urls == [] and cfg.proxy.endswith("@127.0.0.1:8080")


def test_startup_urls_keep_explicit_order_and_duplicates_for_partial_presets(preset_env):
    paths, manager, profile = preset_env
    urls = ["about:blank", "https://example.test/a,b?next=x,y", "about:blank"]
    result = presets.save_preset(
        paths,
        loaded(paths, profile.id),
        presets.PresetDraft(browser="CHROMIUM", urls="\n".join(urls)),
    )
    assert result.preset is not None, result.message
    assert "more tabs" in result.preset.launch_note
    manager.add_start_url(profile.id, " about:blank ")
    assert manager.get_launch_config(profile.id).start_urls == urls
    assert result.preset.draft.browser == "chromium" and result.preset.draft.tabs == ""


@pytest.mark.parametrize(
    "values, message",
    [
        ({"tabs": "0"}, "Default tabs"),
        ({"tabs": "many"}, "Default tabs"),
        ({"width": "1400"}, "both window dimensions"),
        ({"width": "80", "height": "900"}, "Window width"),
        ({"browser": "chromium-browser"}, "supported by playwright"),
        ({"urls": "https://example.test\nhttp:/?password=synthetic-secret"}, "line 2"),
        ({"urls": "\n".join(["about:blank"] * 65)}, "at most 64"),
    ],
)
def test_invalid_fields_are_rejected_without_entering_the_writer(preset_env, monkeypatch, values, message):
    paths, manager, profile = preset_env
    manager.update_launch_config(profile.id, engine="playwright")
    baseline = loaded(paths, profile.id)
    metadata = paths.profiles_file.read_bytes()
    writer = Mock()
    monkeypatch.setattr(profile_manager, "update_launch_config_atomic", writer)
    result = presets.save_preset(paths, baseline, replace(baseline.draft, **values))
    assert result.category == "invalid_input"
    assert message in result.message and "synthetic-secret" not in repr(result)
    writer.assert_not_called()
    assert paths.profiles_file.read_bytes() == metadata


def test_loads_an_unavailable_saved_executable_and_allows_clearing_it(executable_stub, preset_env, tmp_path):
    paths, manager, profile = preset_env
    executable = tmp_path / "Missing browser.exe"
    executable_stub(executable)
    manager.update_launch_config(profile.id, browser=str(executable))
    executable.unlink()
    baseline = loaded(paths, profile.id)
    assert baseline.draft.browser == str(executable)
    assert "Check the saved browser" in baseline.launch_note
    same = presets.save_preset(paths, baseline, baseline.draft)
    assert same.preset == baseline
    result = presets.save_preset(paths, baseline, replace(baseline.draft, tabs="4"))
    assert result.preset is not None
    baseline = result.preset
    assert baseline.draft.browser == str(executable) and baseline.draft.tabs == "4"
    result = presets.save_preset(
        paths, baseline, replace(baseline.draft, browser=str(tmp_path / "other.exe"))
    )
    assert result.category == "invalid_input" and "existing executable" in result.message
    assert str(executable) not in result.message
    cleared = presets.save_preset(paths, baseline, presets.PresetDraft(tabs="4"))
    assert cleared.preset is not None
    assert manager.get_launch_config(profile.id).browser is None


@pytest.mark.parametrize("writer", ["cli", "mcp", "engine", "reset", "deleted"])
def test_stale_presets_conflict_and_deleted_profiles_are_never_recreated(preset_env, writer):
    paths, manager, profile = preset_env
    manager.update_launch_config(profile.id, default_tabs=2)
    baseline = loaded(paths, profile.id)
    if writer == "cli":
        cli_run(paths, "config", "add-url", "Work", "about:blank")
    elif writer == "mcp":
        mcp.MCPToolDispatcher().call_tool(
            "profile_config_set",
            {"profile_id": profile.id, "setting": "proxy", "value": "http://u:synthetic@host:80"},
        )
    elif writer == "engine":
        manager.set_engine(profile.id, "playwright")
    elif writer == "reset":
        cli_run(paths, "config", "reset", "Work")
    else:
        manager.delete(profile.id)
    previous = paths.profiles_file.read_bytes()
    result = presets.save_preset(paths, baseline, replace(baseline.draft, tabs="5"))
    assert result.category == ("not_found" if writer == "deleted" else "conflict")
    assert "synthetic" not in repr(result)
    assert paths.profiles_file.read_bytes() == previous


def test_conflict_checked_inside_transaction_and_unrelated_mutations_are_preserved(preset_env, monkeypatch):
    paths, manager, profile = preset_env
    baseline = loaded(paths, profile.id)
    original = storage.metadata_lock
    advance = True

    @contextmanager
    def competing_lock(path):
        nonlocal advance
        if advance:
            advance = False
            manager.update_launch_config(profile.id, default_tabs=6)
        with original(path):
            yield

    monkeypatch.setattr(storage, "metadata_lock", competing_lock)
    conflict = presets.save_preset(paths, baseline, presets.PresetDraft(tabs="3"))
    assert conflict.category == "conflict" and manager.get_launch_config(profile.id).default_tabs == 6
    current = loaded(paths, profile.id)
    manager.rename(profile.id, "Renamed during editing")
    manager.set_tags(profile.id, ["changed"])
    successful = presets.save_preset(paths, current, presets.PresetDraft(tabs="7"))
    assert successful.preset is not None
    saved = manager.resolve(profile.id)
    assert saved.name == "Renamed during editing" and saved.tags == ["changed"]
    assert saved.launch_config.default_tabs == 7


@pytest.mark.parametrize("writer", ["mcp-field", "cli-add", "cli-remove"])
def test_cli_and_mcp_writers_merge_into_the_locked_current_preset(preset_env, monkeypatch, writer):
    paths, manager, profile = preset_env
    original_url = "https://example.test/original"
    added_url = "https://example.test/editor"
    manager.add_start_url(profile.id, original_url)
    baseline = loaded(paths, profile.id)
    resolve = manager.resolve
    read, resume = Event(), Event()

    def delayed(identifier):
        old = resolve(identifier)
        read.set()
        assert resume.wait(10)
        return old

    monkeypatch.setattr(manager, "resolve", delayed)
    monkeypatch.setattr(cli_config, "_get_manager", lambda: manager)

    def write():
        if writer == "mcp-field":
            mcp.MCPToolDispatcher().call_tool(
                "profile_config_set", {"profile_id": profile.id, "setting": "locale", "value": "fr-FR"}
            )
        elif writer == "cli-add":
            cli_run(paths, "config", "add-url", "Work", "about:blank")
        else:
            cli_run(paths, "config", "remove-url", "Work", original_url)

    with ThreadPoolExecutor() as pool:
        earlier = pool.submit(write)
        try:
            assert read.wait(10)
            saved = presets.save_preset(
                paths, baseline, presets.PresetDraft(tabs="8", urls=f"{original_url}\n{added_url}")
            )
            assert saved.preset is not None, saved.message
        finally:
            resume.set()
        earlier.result(timeout=10)

    cfg = resolve(profile.id).launch_config
    assert cfg.default_tabs == 8
    if writer == "mcp-field":
        assert cfg.locale == "fr-FR"
        assert cfg.start_urls == [original_url, added_url]
    elif writer == "cli-add":
        assert cfg.start_urls == [original_url, added_url, "about:blank"]
    else:
        assert cfg.start_urls == [added_url]


def test_lock_contention_and_failed_writes_leave_the_preset_intact(preset_env, monkeypatch):
    paths, manager, profile = preset_env
    manager.update_launch_config(profile.id, default_tabs=3)
    baseline = loaded(paths, profile.id)
    metadata = paths.profiles_file.read_bytes()
    draft = replace(baseline.draft, tabs="7")
    lock = storage.metadata_lock
    with lock(paths.profiles_file), monkeypatch.context() as patch:
        patch.setattr(storage, "metadata_lock", lambda path: lock(path, timeout=0.05))
        locked = presets.save_preset(paths, baseline, draft)
    assert locked.category == "storage_error" and "locked" in locked.message
    assert paths.profiles_file.read_bytes() == metadata

    with monkeypatch.context() as patch:
        patch.setattr(storage, "_atomic_write", Mock(side_effect=OSError("internal-write-detail")))
        failed = presets.save_preset(paths, baseline, draft)
    assert failed.category == "storage_error" and "internal-write-detail" not in failed.message
    assert paths.profiles_file.read_bytes() == metadata
    assert presets.save_preset(paths, baseline, draft).preset is not None


def test_edit_cannot_reuse_a_baseline_from_a_different_data_root(preset_env, tmp_path):
    paths, _, profile = preset_env
    other = resolve_data_root(tmp_path / "other data")
    other_manager = ProfileManager(other)
    other_profile = other_manager.create("Work")
    approval = loaded(paths, profile.id)
    rejected = presets.save_preset(other, approval, presets.PresetDraft(tabs="2"))
    assert rejected.category == "conflict"
    assert other_manager.resolve(other_profile.id).launch_config is None


@pytest.mark.parametrize("engine", ["direct", "playwright"])
def test_saved_settings_reach_normal_cli_tui_and_mcp_launches(preset_env, monkeypatch, engine):
    paths, manager, profile = preset_env
    manager.update_launch_config(profile.id, engine=engine)
    result = presets.save_preset(
        paths,
        loaded(paths, profile.id),
        presets.PresetDraft("3", "chrome", "1240", "820", "https://example.test/a,b?next=x,y"),
    )
    assert result.preset is not None
    start = Mock(return_value={"pid": 42, "controller_pid": 43})
    attr = "start_direct_chrome" if engine == "direct" else "start_controller"
    monkeypatch.setattr(cli, attr, start)
    monkeypatch.setattr(backend, attr, start)
    cli_run(paths, "launch", profile.id)
    assert backend.run_action(paths, "launch", {"profile": profile.id}).ok
    mcp.MCPToolDispatcher().call_tool("profile_launch", {"profile_id": profile.id})
    assert start.call_count == 3
    for call in start.call_args_list:
        assert call.args == (profile.data_dir, 3)
        assert call.kwargs["start_urls"] == ["https://example.test/a,b?next=x,y"]
        assert (call.kwargs["window_width"], call.kwargs["window_height"]) == (1240, 820)
        assert call.kwargs["browser" if engine == "direct" else "browser_channel"] == "chrome"

    controller = Mock(return_value={"pid": 44})
    direct = Mock(return_value={"pid": 45})
    monkeypatch.setattr(backend, "start_controller", controller)
    monkeypatch.setattr(backend, "start_direct_chrome", direct)
    explicit = {
        "profile": profile.id,
        "engine": "direct",
        "browser": "chromium-browser",
        "tabs": "2",
        "urls": "about:blank,https://example.test/override",
    }
    assert backend.run_action(paths, "launch", explicit).ok
    assert direct.call_args.args == (profile.data_dir, 2)
    assert direct.call_args.kwargs["browser"] == "chromium-browser"
    assert direct.call_args.kwargs["start_urls"] == ["about:blank", "https://example.test/override"]
    controller.assert_not_called()


def test_incremental_repair_with_missing_binary(preset_env, tmp_path, executable_stub):
    paths, manager, p = preset_env
    path = executable_stub(tmp_path / "Gone.exe")
    manager.update_launch_config(p, browser=str(path), locale="en-US", timezone="UTC")
    doc = json.loads(paths.profiles_file.read_text())
    doc["profiles"][0]["engine"] = "manual"
    paths.profiles_file.write_text(json.dumps(doc))
    path.unlink()
    baseline = loaded(paths, p.id)
    result = presets.save_preset(paths, baseline, replace(baseline.draft, locale="-"))
    assert result.preset is not None
    cfg = manager.get_launch_config(p.id)
    assert cfg.locale is None and cfg.timezone == "UTC" and cfg.browser == str(path)


def test_remove_one_legacy_url_at_a_time(preset_env):
    paths, manager, p = preset_env
    manager.update_launch_config(p, start_urls=["http://localhost:111/", "http://localhost:222/"])
    paths.profiles_file.write_bytes(
        paths.profiles_file.read_bytes().replace(b":111/", b":bad/").replace(b":222/", b":err/")
    )
    manager.remove_start_url(p.id, "http://localhost:bad/")
    assert manager.get_launch_config(p.id).start_urls == ["http://localhost:err/"]
