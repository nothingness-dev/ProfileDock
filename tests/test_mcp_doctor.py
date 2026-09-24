"""Tests for `profiledock mcp doctor`: MCP server onboarding checks."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from profiledock.cli import EXIT_SUCCESS, app

runner = CliRunner()


def _isolated_root(tmp_path: Path, monkeypatch) -> None:
    from profiledock.cli_support import _paths, _paths_prepared

    monkeypatch.setenv("PROFILEDOCK_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("PROFILEDOCK_NON_INTERACTIVE", "1")
    _paths.set(None)
    _paths_prepared.set(False)


def test_doctor_reports_protocol_checks(tmp_path: Path, monkeypatch) -> None:
    _isolated_root(tmp_path, monkeypatch)
    result = runner.invoke(app, ["mcp", "doctor", "--json"])
    assert result.exit_code == EXIT_SUCCESS, result.output
    envelope = json.loads(result.output)
    assert envelope["command"] == "doctor"
    checks = {c["id"]: c for c in envelope["data"]["checks"]}
    assert checks["protocol_negotiation"]["status"] == "ok"
    assert checks["tools_listed"]["status"] == "ok"
    assert checks["tools_listed"]["count"] >= 18
    assert checks["resources_listed"]["status"] == "ok"
    assert checks["prompts_listed"]["status"] == "ok"
    assert envelope["data"]["ok"] is True


def test_doctor_stdio_roundtrip_check(tmp_path: Path, monkeypatch) -> None:
    _isolated_root(tmp_path, monkeypatch)
    result = runner.invoke(app, ["mcp", "doctor", "--json"])
    envelope = json.loads(result.output)
    checks = {c["id"]: c for c in envelope["data"]["checks"]}
    # The stdio check feeds initialize + tools/list through serve_stdio and
    # reads the responses back — a real roundtrip, not a unit call.
    assert checks["stdio_roundtrip"]["status"] == "ok"


def test_doctor_human_output_mentions_setup(tmp_path: Path, monkeypatch) -> None:
    _isolated_root(tmp_path, monkeypatch)
    result = runner.invoke(app, ["mcp", "doctor"])
    assert result.exit_code == EXIT_SUCCESS
    assert "mcp serve" in result.output
    assert "doctor" in result.output.lower() or "all checks passed" in result.output.lower()


def test_json_doctor_failure_exits_nonzero(tmp_path, monkeypatch):
    from profiledock.commands import mcp

    _isolated_root(tmp_path, monkeypatch)
    monkeypatch.setattr(
        mcp, "_doctor_checks", lambda: [{"id": "http_transport", "status": "failed", "detail": "unavailable"}]
    )
    result = runner.invoke(app, ["mcp", "doctor", "--json"])
    assert result.exit_code == 1
    assert json.loads(result.output)["data"]["ok"] is False
