import json
import os
import subprocess
import sys

import pytest

from profiledock import process_manager as pm
from profiledock.capabilities import runtime_report
from profiledock.data_root import resolve_data_root
from profiledock.profile_manager import ProfileManager
from profiledock.tui import backend


@pytest.fixture
def session(tmp_path):
    manager = ProfileManager(resolve_data_root(tmp_path / "data"))
    p = manager.create("Example", engine="manual")
    runtime = manager.runtime_path(p.id)
    runtime.mkdir(exist_ok=True, parents=True)
    path = runtime / "running.json"
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE
    ) as child:
        stamp = pm._get_process_create_time(child.pid)
        assert stamp
        record = dict(
            protocol_version=2,
            profile_id=p.id,
            engine="manual",
            pid=child.pid,
            launcher_pid=os.getpid(),
            tabs=1,
            channel="chrome",
            status="running",
            started_at=p.created_at,
            process_create_time=stamp,
        )
        path.write_text(json.dumps(record))
        yield manager, p, path, child, record


@pytest.mark.parametrize("engine", ["manual", "direct", "playwright"])
def test_external_exit_refresh(session, engine, monkeypatch):
    manager, p, path, child, state = session
    state["engine"] = engine
    if engine == "playwright":
        with subprocess.Popen([sys.executable, "-c", "pass"]) as controller:
            controller.wait(timeout=10)
        state = dict(
            protocol_version=2,
            profile_id=p.id,
            engine=engine,
            controller_pid=controller.pid,
            controller_started_at=p.created_at,
            token="x" * 32,
            port=12345,
            tabs=1,
            status="running",
            browser_pid=child.pid,
            browser_create_time=state["process_create_time"],
        )
    path.write_text(json.dumps(state))
    before = path.read_bytes(), path.stat().st_mtime_ns

    def status():
        return backend.list_profile_rows(manager.paths)[0].status

    assert status() == ("stale" if engine == "playwright" else "running")
    child.communicate(timeout=10)
    monkeypatch.setattr(
        "profiledock.process.manager._reap_recorded_browser", lambda *a, **kw: pytest.fail("reaped")
    )
    assert status() == status() == "stopped"
    assert runtime_report(p, path.parent)["state"] == "stopped"
    assert pm.get_status(p.data_dir, clean_stale=False, runtime_dir=path.parent) == "stale"
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


@pytest.mark.parametrize("case", ["reused", "future", "failure", "starting", "wrong", "legacy", "malformed"])
def test_ambiguous_exit(session, case):
    manager, p, path, child, state = session
    if case == "reused":
        state["process_create_time"] += 20
    else:
        child.communicate(timeout=10)
    if case == "future":
        state["protocol_version"] = 50
    if case == "legacy":
        state["protocol_version"] = 1
    if case == "wrong":
        state["profile_id"] = "other"
    if case == "starting":
        state["status"] = "starting"
    if case == "failure":
        (path.parent / "controller.error").write_text("private")
    path.write_text("{" if case == "malformed" else json.dumps(state))
    before = path.read_bytes()
    assert backend.list_profile_rows(manager.paths)[0].status in ("stale", "error")
    assert path.read_bytes() == before


def test_replacement_during_refresh_is_not_stopped(session, monkeypatch):
    from profiledock.process import manager as lifecycle

    manager, _, path, child, state = session
    child.communicate(timeout=10)
    read = lifecycle._read_state
    replacement = {
        **state,
        "pid": os.getpid(),
        "process_create_time": pm._get_process_create_time(os.getpid()),
    }

    def replace_after_read(file):
        observed = read(file)
        if observed == state:
            path.write_text(json.dumps(replacement))
        return observed

    monkeypatch.setattr(lifecycle, "_read_state", replace_after_read)
    assert backend.list_profile_rows(manager.paths)[0].status == "stale"
    assert read(path) == replacement


def test_exit_shared_across_interfaces(session, monkeypatch):
    from typer.testing import CliRunner

    from profiledock.cli import app
    from profiledock.commands import mcp
    from profiledock.operation_plans import plan_backup

    manager, p, path, child, _ = session
    child.communicate(timeout=10)
    before = path.read_bytes()
    monkeypatch.setattr(mcp, "_get_manager", lambda: manager)
    monkeypatch.setattr("profiledock.cli.runtime_path", lambda p: path.parent)
    for command in (["status", p.id], ["list"], ["show", p.id]):
        result = CliRunner().invoke(app, ["--data-root", str(manager.paths.root), *command, "--json"])
        assert result.exit_code == 0, result.output
        assert "stopped" in result.stdout and "stale" not in result.stdout
    dispatcher = mcp.MCPToolDispatcher()
    assert dispatcher.call_tool("profile_list")["profiles"][0]["status"] == "stopped"
    assert dispatcher.read_resource(p.id, "status")["status"] == "stopped"
    assert not plan_backup(manager.paths, p.id, False, manager.paths.backups_dir / "archive").blockers
    assert path.read_bytes() == before


@pytest.mark.asyncio
async def test_terminal_refresh_after_exit(session, monkeypatch):
    from contextvars import ContextVar

    from profiledock import cli_support
    from profiledock.tui.app import ProfileDockApp

    manager, _, path, child, _ = session
    monkeypatch.setenv("PROFILEDOCK_DATA_ROOT", str(manager.paths.root))
    monkeypatch.setattr(cli_support, "_paths", ContextVar("test_paths", default=None))
    monkeypatch.setattr(cli_support, "_paths_prepared", ContextVar("test_prepared", default=False))
    app = ProfileDockApp()
    async with app.run_test(size=(100, 32)) as pilot:
        for expected in ("running", "stopped"):
            for _ in range(100):
                await pilot.pause(0.1)
                if app._rows and app._rows[0].status == expected:
                    break
            assert app._rows[0].status == expected
            if expected == "running":
                child.communicate(timeout=10)
    assert path.exists()


def test_different_root_is_not_reconciled(session, tmp_path):
    _, p, path, child, _ = session
    child.communicate(timeout=10)
    other = tmp_path / "other" / "runtime" / p.id
    other.mkdir(parents=True)
    (other / "running.json").write_bytes(path.read_bytes())
    assert pm.get_status(p.data_dir, clean_stale=False, runtime_dir=other, effective=True) == "stale"


def test_unavailable_process_evidence(session, monkeypatch):
    manager, _, _, child, _ = session
    monkeypatch.setattr(pm, "_get_process_create_time", lambda pid: None)
    assert backend.list_profile_rows(manager.paths)[0].status == "error"
    assert child.poll() is None


def test_oversized_pid_cannot_match_native_process():
    pid = (1 << 32) + os.getpid()
    assert pm._alive(pid)
    assert pm._get_process_create_time(pid) is None
    assert not pm._is_matching_process(
        pid, pm._get_process_create_time(os.getpid()), require_verification=True
    )


def test_replacement_during_orphan_recovery(session, monkeypatch):
    from profiledock.commands import mcp
    from profiledock.process import manager as lifecycle

    manager, p, path, child, state = session
    with subprocess.Popen([sys.executable, "-c", "pass"]) as controller:
        controller.wait(timeout=10)
    path.write_text(
        json.dumps(
            dict(
                protocol_version=2,
                profile_id=p.id,
                engine="playwright",
                controller_pid=controller.pid,
                controller_started_at=p.created_at,
                token="x" * 32,
                port=12345,
                tabs=1,
                status="running",
                browser_pid=child.pid,
                browser_create_time=state["process_create_time"],
            )
        )
    )

    def replace(*args, **kwargs):
        path.write_text(json.dumps(state))
        return True

    monkeypatch.setattr(lifecycle, "_reap_recorded_browser", replace)
    monkeypatch.setattr(mcp, "_get_manager", lambda: manager)
    monkeypatch.setattr("profiledock.cli.runtime_path", lambda profile: path.parent)
    dispatcher = mcp.MCPToolDispatcher()
    before = path.read_bytes()
    for resource in ("status", "cookies-summary"):
        assert dispatcher.read_resource(p.id, resource)["status"] == "stale"
        assert path.read_bytes() == before
    assert dispatcher.call_tool("profile_list")["profiles"][0]["status"] == "stale"
    assert json.loads(path.read_text()) == state
    assert child.poll() is None
