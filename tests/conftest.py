import io
import json
import tarfile

import pytest

from profiledock.profile_manager import ProfileManager


@pytest.fixture(autouse=True)
def isolated_data_root(tmp_path, monkeypatch):
    monkeypatch.setenv("PROFILEDOCK_DATA_ROOT", str(tmp_path / "app-data"))


@pytest.fixture
def manager(tmp_path):
    return ProfileManager(tmp_path)


@pytest.fixture
def malicious_metadata_document(tmp_path):
    return {
        "schema_version": 1,
        "profiles": [
            {
                "id": "safe-id",
                "name": "Escaped",
                "created_at": "2026-01-01T00:00:00+00:00",
                "data_dir": str(tmp_path / "outside" / "browser-data"),
            }
        ],
    }


@pytest.fixture
def malicious_archive(tmp_path):
    archive = tmp_path / "malicious-backslash.tar.gz"
    manifest = {
        "format_version": 1,
        "profiledock_version": "test",
        "created_at": "2026-01-01T00:00:00+00:00",
        "total_profiles": 1,
        "total_files": 1,
        "total_bytes": 1,
        "profiles": [
            {
                "id": "safe-id",
                "name": "Escaped",
                "created_at": "2026-01-01T00:00:00+00:00",
                "last_launched_at": None,
                "engine": None,
                "launch_config": None,
                "file_count": 1,
                "total_bytes": 1,
                "files": {"..\\escape.txt": {"size": 1, "sha256": "0" * 64}},
            }
        ],
    }
    with tarfile.open(archive, "w:gz") as tar:
        payload = json.dumps(manifest).encode("utf-8")
        member = tarfile.TarInfo("backup_manifest.json")
        member.size = len(payload)
        tar.addfile(member, io.BytesIO(payload))
    return archive


@pytest.fixture
def executable_stub():
    """Platform-native header for candidate checks in mocked process tests."""
    import sys

    def write(path):
        with open(sys.executable, "rb") as binary:
            path.write_bytes(binary.read(4))
        path.chmod(0o755)
        return path

    return write


def pytest_addoption(parser):
    parser.addoption("--require-browser", action="store_true", help="Fail on missing browser prerequisites")


def _missing_browser(config, reason):
    if config.getoption("--require-browser"):
        pytest.fail(reason, pytrace=False)
    pytest.skip(reason)


@pytest.fixture(scope="session")
def chromium_executable(pytestconfig):
    from importlib.util import find_spec
    from pathlib import Path

    if find_spec("playwright") is None:
        _missing_browser(pytestconfig, "Install ProfileDock's test extra for Playwright")
    from playwright.sync_api import Error, sync_playwright

    with sync_playwright() as pw:
        executable = Path(pw.chromium.executable_path)
        try:
            browser = pw.chromium.launch(headless=True)
        except Error as exc:
            # Only the independent prerequisite probe may classify an absent binary.
            if "Executable doesn't exist at" not in str(exc):
                raise
            _missing_browser(
                pytestconfig, "Missing headless Chromium. Run python -m playwright install chromium"
            )
        browser.close()
    return executable


@pytest.fixture(autouse=True)
def browser_prerequisites(request):
    if request.node.get_closest_marker("browser") is None:
        return
    if request.node.get_closest_marker("system_browser"):
        import os
        from pathlib import Path

        binary = os.environ.get("PROFILEDOCK_TEST_MANUAL_BROWSER")
        if not binary:
            _missing_browser(
                request.config, "Set PROFILEDOCK_TEST_MANUAL_BROWSER to a test browser executable"
            )
        if not Path(binary).is_file() or not os.access(binary, os.X_OK):
            pytest.fail("Invalid PROFILEDOCK_TEST_MANUAL_BROWSER", pytrace=False)
        return
    executable = request.getfixturevalue("chromium_executable")
    params = getattr(getattr(request.node, "callspec", None), "params", {})
    if params.get("navigation_env") == "direct" and not executable.is_file():
        _missing_browser(request.config, "Missing full Chromium. Run python -m playwright install chromium")
