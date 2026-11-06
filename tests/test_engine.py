import pytest

from profiledock.engine import resolve_engine_strict
from profiledock.models import LaunchConfig, Profile


def test_cli_import_remains_compatible():
    from profiledock.cli_support import resolve_engine_strict as cli_resolver

    assert cli_resolver is resolve_engine_strict


@pytest.mark.parametrize(
    ("cli", "preset", "stored", "environment", "expected"),
    [
        (" PLAYWRIGHT ", "direct", "direct", "invalid", "playwright"),
        (None, "playwright", "direct", "invalid", "playwright"),
        (None, None, "playwright", "invalid", "playwright"),
        (None, None, None, " PLAYWRIGHT ", "playwright"),
        (None, None, None, "", "direct"),
    ],
)
def test_engine_precedence(monkeypatch, cli, preset, stored, environment, expected):
    monkeypatch.setenv("PROFILEDOCK_DEFAULT_ENGINE", environment)
    profile = Profile("p1", "Work", "", "", engine=stored, launch_config=LaunchConfig(engine=preset))
    assert resolve_engine_strict(cli, profile) == expected


@pytest.mark.parametrize(
    ("cli", "stored", "environment", "message"),
    [
        ("invalid", None, "", "engine must"),
        (None, "invalid", "", "stored profile engine"),
        (None, None, "invalid", "PROFILEDOCK_DEFAULT_ENGINE"),
    ],
)
def test_engine_errors(monkeypatch, cli, stored, environment, message):
    monkeypatch.setenv("PROFILEDOCK_DEFAULT_ENGINE", environment)
    profile = Profile("p1", "Work", "", "", engine=stored)
    with pytest.raises(ValueError, match=message):
        resolve_engine_strict(cli, profile)
