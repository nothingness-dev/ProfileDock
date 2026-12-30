import pytest
from typer.testing import CliRunner

from profiledock import cli
from profiledock.launch_service import LaunchPlanError, build_launch_plan
from profiledock.process.launch import validate_launch_request
from profiledock.validation import MAX_START_URLS, ValidationError, validate_url


@pytest.mark.parametrize(
    "authority",
    [
        "localhost:bad",
        "localhost:99999",
        ":80",
        "localhost:",
        "localhost:-1",
        "[::1]junk",
        "::1",
        "[::",
        "a b",
        "a\\b",
        "bad%zz",
        "a..b",
        "host\nname",
    ],
)
def test_invalid_authority(manager, authority):
    p = manager.create("Demo")
    before = manager.profiles_file.read_bytes()
    url = f"https://user:secret@{authority}/?secret"
    with pytest.raises(ValidationError) as err:
        manager.add_start_url(p.id, url)
    assert "secret" not in str(err.value)
    assert manager.profiles_file.read_bytes() == before


@pytest.mark.parametrize(
    "url",
    [
        "http://[::1]:65535/",
        "https://مثال.ایران/سلام?q=a,b#test",
        "http://127.0.0.1:0",
        "about:blank",
        "https://user:p%40ss@localhost:80/",
    ],
)
def test_valid_urls(url):
    validate_url(url)


@pytest.mark.parametrize("engine", ["manual", "direct", "playwright"])
def test_launch_overrides(manager, engine):
    p = manager.create("Demo", engine=engine)
    p = manager.update_launch_config(p, start_urls=["about:blank"])
    before = manager.profiles_file.read_bytes()
    assert build_launch_plan(p, tabs=1).urls == ("about:blank",)
    assert build_launch_plan(p, tabs=1, urls=[]).urls == ()
    assert build_launch_plan(p, tabs=1, urls=["http://localhost"]).urls == ("http://localhost",)
    assert manager.profiles_file.read_bytes() == before


def test_url_limits(manager):
    p = manager.create("Demo")
    urls = ["about:blank"] * MAX_START_URLS
    assert len(build_launch_plan(p, tabs=64, urls=urls).urls) == 64
    for invalid in [urls + urls[:1], ["http://localhost:bad"], [None], "", ["\nabout:blank"]]:
        with pytest.raises(LaunchPlanError):
            build_launch_plan(p, tabs=65, urls=invalid)
        with pytest.raises(ValidationError):
            validate_launch_request(str(p.data_dir), 65, None, None, invalid)


def test_bad_port_cli(manager):
    p = manager.create("Demo")
    result = CliRunner().invoke(
        cli.app,
        [
            "--data-root",
            str(manager.root),
            "launch",
            p.id,
            "--dry-run",
            "--url",
            "http://localhost:bad/?secret",
        ],
    )
    assert result.exit_code == 1 and "secret" not in result.output


@pytest.mark.parametrize("count", [0, 1, 63, 64, 65, 200])
def test_url_boundaries(manager, count):
    from profiledock.tui.launch import form_plan

    p = manager.create("Demo")
    urls = ["about:blank"] * count
    values = {"urls": ",".join(urls), "tabs": "200"}
    before = manager.profiles_file.read_bytes()
    if count > MAX_START_URLS:
        with pytest.raises(LaunchPlanError):
            form_plan(p, values)
        with pytest.raises(ValidationError):
            manager.update_launch_config(p, start_urls=urls)
        assert manager.profiles_file.read_bytes() == before
    else:
        assert len(form_plan(p, values)[0].urls) == count
        assert manager.update_launch_config(p, start_urls=urls).launch_config.start_urls == urls


def test_legacy_repair(manager):
    p = manager.create("Demo")
    manager.add_start_url(p.id, "http://localhost:123/")
    path = manager.profiles_file
    before = path.read_bytes().replace(b"localhost:123", b"localhost:bad")
    path.write_bytes(before)
    p = manager.resolve(p.id)
    with pytest.raises(LaunchPlanError):
        build_launch_plan(p, tabs=1)
    assert path.read_bytes() == before
    assert manager.remove_start_url(p.id, "http://localhost:bad/").launch_config.start_urls == []


def test_mcp_authority():
    from profiledock.mcp_server import validate_tool_arguments

    with pytest.raises(ValidationError, match="host or port"):
        validate_tool_arguments("profile_navigate", {"profile_id": "demo", "url": "https://localhost:bad/"})
