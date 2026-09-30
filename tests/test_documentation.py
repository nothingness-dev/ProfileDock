import re
from pathlib import Path

from typer.main import get_command

from profiledock.cli import app

ROOT = Path(__file__).parent.parent


def markdown_files():
    return [ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md"))]


def test_documentation_links_resolve():
    pattern = re.compile(r"\[[^]]+\]\(([^)]+)\)")
    for document in markdown_files():
        for target in pattern.findall(document.read_text(encoding="utf-8")):
            if "://" in target or target.startswith("#"):
                continue
            path_value = target.split("#", 1)[0]
            assert (document.parent / path_value).resolve().exists(), f"broken link in {document}: {target}"


def test_command_reference_covers_complete_cli_surface():
    command = get_command(app)
    reference = (ROOT / "docs" / "reference" / "commands.md").read_text(encoding="utf-8")
    for name in command.commands:
        assert f"## `{name}`" in reference or name == "config"
    for name in command.commands["config"].commands:
        assert f"## `config {name}`" in reference


def test_config_set_documented_settings_match_implementation():
    """The cli-contract.md settings list must name every `config set` key."""
    reference = (ROOT / "docs" / "reference" / "cli-contract.md").read_text(encoding="utf-8")
    from profiledock.commands.config import CONFIGURABLE_SETTINGS

    for name in CONFIGURABLE_SETTINGS:
        assert f"`{name}`" in reference, f"config-set setting '{name}' missing from cli-contract.md"


def test_documented_json_commands_match_implementation():
    """Every command exposing --json must appear in the cli-contract.md JSON list."""
    reference = (ROOT / "docs" / "reference" / "cli-contract.md").read_text(encoding="utf-8")
    command = get_command(app)
    json_commands = sorted(
        name for name, cmd in command.commands.items() if any(p.name == "json_output" for p in cmd.params)
    )
    config_json = sorted(
        name
        for name, cmd in command.commands["config"].commands.items()
        if any(p.name == "json_output" for p in cmd.params)
    )
    section = reference.split("The JSON commands are", 1)[1].split("Consumers must reject", 1)[0]
    # `launch` is a batch --json mode documented separately in the JSON list.
    for name in json_commands:
        if name == "launch":
            assert "`launch --json`" in section, (
                "batch 'launch --json' missing from cli-contract.md JSON list"
            )
            continue
        assert f"`{name}`" in section, f"json command '{name}' missing from cli-contract.md JSON list"
    for name in config_json:
        assert f"`config {name}`" in section, f"json command 'config {name}' missing from cli-contract.md"


def test_readme_is_a_minimal_documentation_entry_point():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert len(readme.splitlines()) <= 150
    assert "docs/README.md" in readme
    assert "docs/reference/commands.md" in readme


def test_standalone_reference_documents_are_consolidated():
    assert not (ROOT / "CLI_CONTRACT.md").exists()
    assert not (ROOT / "FORMAT_COMPATIBILITY.md").exists()
    assert not (ROOT / "THREAT_MODEL.md").exists()
