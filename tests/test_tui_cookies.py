import json
from threading import Event
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from profiledock.cli import app
from profiledock.data_root import resolve_data_root
from profiledock.profile_manager import ProfileManager
from profiledock.tui import backend
from profiledock.tui.actions import ACTIONS_BY_ID, build_argv
from profiledock.tui.cookies import CookieDeletion, CookieScope
from profiledock.tui.preview import command_preview

SPEC = ACTIONS_BY_ID["cookies"]
JAR = [
    {"name": "same", "path": "/", "domain": domain, "value": "synthetic-private", "expires": expiry}
    for domain, expiry in [(".sub.one.test", -1), ("two.test", 9), ("someone.test", -1)]
]


@pytest.fixture
def profiles(tmp_path):
    paths = resolve_data_root(tmp_path / "Cookie Root's & review")
    manager = ProfileManager(paths)
    return paths, manager.create("Work's [team]"), manager.create("Second")


@pytest.fixture
def controller(monkeypatch):
    sender = Mock(return_value={"cookies": JAR})
    monkeypatch.setattr(backend, "send_controller_command", sender)
    monkeypatch.setattr("profiledock.cli.send_controller_command", sender)
    return sender


def approved(paths, profile, **filters):
    values = {"profile": profile.id, **filters}
    values["_approval"] = CookieDeletion.for_profile(paths.root, profile, CookieScope.parse(values))
    return values


@pytest.mark.parametrize(
    "domain,expected",
    [
        ("", [0, 1, 2]),
        (" .ONE.test ", [0]),
        (" one.test, two.test ,one.test ", [0, 1]),
        ("localhost,127.0.0.1,[::1],xn--bcher-kva.example", []),
    ],
)
def test_export_matches_real_cli(profiles, controller, tmp_path, domain, expected):
    paths, profile, _ = profiles
    output = tmp_path / "Work's $var ` & file.json"
    values = {"profile": profile.id, "domain": domain, "output": str(output), "redact_values": True}
    args = build_argv(SPEC, values)
    assert args.count("--domain") == (len(domain.split(",")) if domain else 0)
    assert args[:2] == ["cookies", profile.id]
    preview = command_preview(SPEC, values, paths.root)
    assert preview.index("--data-root") < preview.index(" cookies ")
    assert preview.count("--domain") == args.count("--domain")
    assert "synthetic-private" not in preview
    assert backend.run_action(paths, "cookies", values).ok
    cookies = json.loads(output.read_text(encoding="utf-8"))
    assert cookies == [dict(JAR[i], value="") for i in expected]
    output.unlink()
    result = CliRunner().invoke(app, ["--data-root", str(paths.root), *args])
    assert result.exit_code == 0
    assert json.loads(output.read_text(encoding="utf-8")) == cookies
    assert controller.call_count == 2
    for call in controller.call_args_list:
        assert call.args == (profile.data_dir,)
        assert call.kwargs["runtime_dir"] == paths.runtime_dir / profile.id


@pytest.mark.parametrize(
    "extra",
    [
        *[
            {"clear": True, "domain": d}
            for d in (
                "",
                " ",
                ",,,",
                ".",
                "a,",
                ",b",
                "a, ,b",
                "one..test",
                "https://example.com",
                "bad name",
                "--clear",
                "sid=synthetic-private",
            )
        ],
        {"clear_all": True, "domain": " "},
        {"clear_all": True, "domain": "a"},
        {"clear_all": True, "clear": True},
        {"clear_all": True, "load": "x"},
        {"clear_all": True, "output": "x"},
        {"clear_all": True, "session_only": True},
        {"clear_all": True, "format": "netscape"},
        {"clear_all": True, "redact_values": True},
        {"load": "x", "domain": "one.test"},
        {"domain": ","},
    ],
)
def test_invalid_scope_never_runs_or_previews(profiles, controller, extra):
    paths, profile, _ = profiles
    values = dict(extra, profile=profile.id)
    result = backend.run_action(paths, "cookies", values)
    assert not result.ok
    preview = command_preview(SPEC, values, paths.root)
    assert "--data-root" not in preview
    assert "synthetic-private" not in preview + result.body.plain
    controller.assert_not_called()


def test_import_and_session_export_parity(profiles, controller, tmp_path):
    paths, profile, _ = profiles
    source = tmp_path / "synthetic input.json"
    source.write_text(json.dumps(JAR), encoding="utf-8")
    values = {"profile": profile.id, "load": str(source)}
    for request in (
        values,
        {
            "profile": profile.id,
            "domain": "one.test,two.test",
            "session_only": True,
            "format": "netscape",
            "redact_values": True,
            "output": str(tmp_path / "export.txt"),
        },
    ):
        args = build_argv(SPEC, request)
        assert "synthetic-private" not in command_preview(SPEC, request, paths.root)
        assert backend.run_action(paths, "cookies", request).ok
        if "output" in request:
            output = tmp_path / "export.txt"
            original = output.read_bytes()
            assert b"sub.one.test" in original and b"two.test" not in original
            assert b"synthetic-private" not in original
            output.unlink()
        result = CliRunner().invoke(app, ["--data-root", str(paths.root), *args])
        assert result.exit_code == 0
        assert controller.call_args_list[-1] == controller.call_args_list[-2]
        if "output" in request:
            assert output.read_bytes() == original
    controller.side_effect = RuntimeError("synthetic-private")
    failure = backend.run_action(paths, "cookies", values)
    assert not failure.ok and "synthetic-private" not in failure.body.plain


def test_unapproved_or_stale_deletion_is_rejected(profiles, controller, tmp_path):
    paths, profile, second = profiles
    values = approved(paths, profile, clear=True, domain="one.test")
    for changed in (
        {"_approval": None},
        {"domain": "two.test"},
        {"profile": second.id},
        {"clear": False, "clear_all": True, "domain": ""},
    ):
        assert not backend.run_action(paths, "cookies", {**values, **changed}).ok
    other = resolve_data_root(tmp_path / "other")
    ProfileManager(other).create(profile.name)
    assert not backend.run_action(other, "cookies", values).ok
    manager = ProfileManager(paths)
    manager.delete(profile.id)
    manager.create(profile.id)
    assert manager.resolve(profile.id).id != profile.id
    for request in (values, {"profile": profile.id}):
        assert backend.run_action(paths, "cookies", request).category == "not_found"
    controller.assert_not_called()


@pytest.mark.parametrize(
    "case", ["partitioned", "incomplete", "unavailable", "unsupported", "removed", "failed", "empty"]
)
def test_clear_fails_closed_without_retries_or_leaks(profiles, controller, case, caplog):
    paths, profile, _ = profiles
    values = approved(paths, profile, clear=True, domain="one.test")

    def send(data_dir, cmd, **kwargs):
        if cmd == "delete_cookies":
            assert not kwargs["auto_start_headless"]
            raise RuntimeError("synthetic-private")
        if case in {"unavailable", "unsupported"}:
            raise backend.BrowserLaunchError(f"{case} synthetic-private")
        if case == "removed":
            ProfileManager(paths).delete(profile.id)
        if case == "empty":
            return {"cookies": JAR[1:]}
        cookie = JAR[0].copy()
        if case == "partitioned":
            cookie["partitionKey"] = "key"
        if case == "incomplete":
            del cookie["path"]
        return {"cookies": [cookie]}

    controller.side_effect = send
    result = backend.run_action(paths, "cookies", values)
    assert result.ok == (case == "empty")
    assert controller.call_count == (2 if case == "failed" else 1)
    assert "synthetic-private" not in result.body.plain + caplog.text


@pytest.fixture
def tui(profiles, monkeypatch):
    pytest.importorskip("textual")
    from profiledock.tui.app import ProfileDockApp

    monkeypatch.setattr(ProfileDockApp, "_resolve_paths", staticmethod(lambda: profiles[0]))
    monkeypatch.setattr(backend, "detect_browsers", list)
    return ProfileDockApp()


async def until(pilot, condition):
    for _ in range(100):
        if condition():
            return
        await pilot.pause(0.06)
    assert condition()


async def open_form(tui, pilot, profile):
    await until(pilot, lambda: tui._rows)
    await tui.begin_action(SPEC, preselect=profile.id)
    await pilot.pause()
    return tui.query_one("#form-pane")


async def tab_to(pilot, widget):
    for _ in range(18):
        if widget.has_focus:
            return
        await pilot.press("tab")
    assert widget.has_focus


@pytest.mark.asyncio
@pytest.mark.parametrize("theme", ["dark", "light"])
async def test_keyboard_confirmations_at_minimum_size(tui, profiles, controller, theme):
    paths, profile, _ = profiles
    tui.theme = theme
    controller.side_effect = [
        {"cookies": JAR},
        {"deleted": 1, "total_cookies": 2},
        {"cookies": JAR},
        {"deleted": 3, "total_cookies": 0},
    ]
    async with tui.run_test(size=(70, 18)) as pilot:
        form = await open_form(tui, pilot, profile)
        domain = form.query_one("#field-domain")
        clear = form.query_one("#toggle-clear")
        await tab_to(pilot, clear)
        await pilot.press("space")
        assert clear.value
        domain.value = " , "
        form.submit()
        await pilot.pause()
        assert tui._pending is None
        domain.value = "one.test," + ",".join(f"long-domain-{i}.example" for i in range(15))
        await pilot.pause()
        assert form.preview_command(form.values()).startswith("TUI only.")
        submit = form.query_one("#form-submit")
        await tab_to(pilot, submit)
        await pilot.press("enter")
        modal = tui.screen
        message = str(modal.query_one("#confirm-message").content)
        assert profile.name in message and profile.id in message and domain.value.split(",")[-1] in message
        assert "synthetic-private" not in message
        scroll = modal.query_one("#cookie-scope")
        scroll.focus()
        await pilot.press("end")
        await pilot.pause(0.4)
        assert scroll.scroll_y > 0
        await pilot.press("escape")
        controller.assert_not_called()
        form.submit()
        form.submit()
        await pilot.pause()
        tui.refresh_profiles()
        await pilot.pause()
        await pilot.press("y", "y")
        await until(pilot, lambda: tui._mode == "output" and not tui._busy)
        assert controller.call_count == 2
        assert controller.call_args.kwargs["args"] == {
            "delete_cookies": [{"name": "same", "domain": ".sub.one.test", "path": "/"}]
        }
        assert "synthetic-private" not in str(tui.query_one("#output-body").content)
        await pilot.press("escape")
        form = await open_form(tui, pilot, profile)
        toggle = form.query_one("#toggle-clear_all")
        await tab_to(pilot, toggle)
        await pilot.press("space")
        assert toggle.value
        form.submit()
        await until(pilot, lambda: tui._pending is not None)
        await pilot.pause()
        assert tui.screen.requires_typed_confirmation
        assert tui.focused.id == "confirm-input"
        assert tui.screen.query_one("#confirm-ok").region.bottom <= 18
        await pilot.press("x", "enter")
        assert controller.call_count == 2 and tui._pending
        tui.screen.query_one("#confirm-input").value = "DELETE ALL"
        await pilot.press("enter")
        await until(pilot, lambda: tui._mode == "output" and not tui._busy)
        assert controller.call_count == 4
        assert len(controller.call_args.kwargs["args"]["delete_cookies"]) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["profile", "domain", "root", "cancel"])
async def test_changed_request_cannot_execute(tui, profiles, controller, change, tmp_path):
    _, profile, second = profiles
    async with tui.run_test() as pilot:
        form = await open_form(tui, pilot, profile)
        form.query_one("#toggle-clear").value = True
        form.query_one("#field-domain").value = "one.test"
        form.submit()
        await until(pilot, lambda: tui.screen.query("#confirm-cancel"))
        assert tui._pending
        if change == "profile":
            form.query_one("#picker-profile").set_selection(second.id)
        elif change == "domain":
            form.query_one("#field-domain").value = "two.test"
        elif change == "root":
            tui._paths = resolve_data_root(tmp_path / "other")
        if change == "cancel":
            tui.screen.query_one("#confirm-cancel").press()
        else:
            await pilot.press("y")
        await pilot.pause()
        assert tui._pending is None and tui._mode == "form"
        controller.assert_not_called()


@pytest.mark.asyncio
async def test_listing_without_modal_discards_late_result(tui, profiles, controller):
    _, profile, _ = profiles
    release = Event()

    def read(*args, **kwargs):
        release.wait(5)
        return {"cookies": JAR}

    controller.side_effect = read
    async with tui.run_test() as pilot:
        form = await open_form(tui, pilot, profile)
        form.submit()
        await until(pilot, lambda: controller.called)
        assert tui._pending is None
        await pilot.press("escape")
        release.set()
        await until(pilot, lambda: not tui._busy)
        assert tui._mode == "browse" and controller.call_count == 1
        assert "synthetic-private" not in str(tui.query_one("#output-body").content)
