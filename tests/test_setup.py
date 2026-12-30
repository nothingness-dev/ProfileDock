import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent


def test_runtime_requirements_install_only_base_project():
    lines = [
        line.strip()
        for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert lines == ["-e ."]


def test_dev_lock_comments_explain_layering_and_psutil_omission():
    content = (ROOT / "requirements-dev.lock").read_text(encoding="utf-8")
    header = content.splitlines()[0]
    assert "requirements.txt" in content
    assert "psutil" in content
    assert "Base" in header


def test_setup_script_exposes_documented_non_interactive_options():
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "setup_project.py"), "--help"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        **(
            {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
            if sys.platform == "win32"
            else {}
        ),
    )
    assert result.returncode == 0
    assert "--dev" in result.stdout
    assert "--with-playwright" in result.stdout
    assert "--test" in result.stdout


def test_setup_documentation_matches_script_flags():
    documentation = (ROOT / "docs" / "guides" / "installation.md").read_text(encoding="utf-8")
    for option in ("--dev", "--with-playwright", "--test"):
        assert option in documentation


def test_documented_python_requirement_matches_package_metadata():
    package_metadata = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    installation = (ROOT / "docs" / "guides" / "installation.md").read_text(encoding="utf-8")
    assert 'requires-python = ">=3.10"' in package_metadata
    assert "Python 3.10 or newer is required." in readme
    assert "Python 3.10 or newer." in installation


def test_setup_resolves_requested_extras_in_one_install(tmp_path, monkeypatch):
    import runpy
    from unittest.mock import Mock

    script = ROOT / "scripts" / "setup_project.py"
    main = runpy.run_path(str(script))["main"]
    run = Mock()
    monkeypatch.setitem(main.__globals__, "run", run)
    monkeypatch.setitem(main.__globals__, "__file__", str(tmp_path / "scripts" / script.name))
    for options, expected in [
        ([], ["-r", "requirements.txt"]),
        (["--with-playwright"], ["-e", ".[playwright]"]),
        (["--test", "--with-playwright"], ["-e", ".[test]"]),
        (["--dev", "--test"], ["-c", "requirements-dev.lock", "-e", ".[dev]"]),
    ]:
        run.reset_mock()
        monkeypatch.setattr(sys, "argv", [str(script), *options])
        main()
        commands = [c.args[0][1:] for c in run.call_args_list]
        installs = [c[3:] for c in commands if c[:3] == ["-m", "pip", "install"] and "--upgrade" not in c]
        assert installs == [expected]
        assert (["-m", "playwright", "install", "chromium"] in commands) == ("--with-playwright" in options)
        assert any(c[:2] == ["-m", "pytest"] for c in commands) == ("--test" in options)
