import argparse
import os
import subprocess
import sys
from pathlib import Path


def run(command: list[str], cwd: Path, environment: dict[str, str]) -> None:
    subprocess.run(command, cwd=cwd, env=environment, check=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dev", action="store_true")
    parser.add_argument("--with-playwright", action="store_true")
    parser.add_argument("--test", action="store_true")
    args = parser.parse_args()

    root = Path(__file__).resolve().parent.parent
    virtual_environment = root / ".venv"
    temporary_directory = root / ".tmp"
    temporary_directory.mkdir(exist_ok=True)
    environment = os.environ.copy()
    environment["TEMP"] = str(temporary_directory.resolve())
    environment["TMP"] = str(temporary_directory.resolve())
    if not virtual_environment.exists():
        run([sys.executable, "-m", "venv", str(virtual_environment)], root, environment)

    if sys.platform == "win32":
        python = virtual_environment / "Scripts" / "python.exe"
    else:
        python = virtual_environment / "bin" / "python"

    run([str(python), "-m", "pip", "install", "--upgrade", "pip"], root, environment)
    install = [str(python), "-m", "pip", "install"]
    if args.dev:
        install.extend(["-c", "requirements-dev.lock", "-e", ".[dev]"])
    elif args.test:
        install.extend(["-e", ".[test]"])
    elif args.with_playwright:
        install.extend(["-e", ".[playwright]"])
    else:
        install.extend(["-r", "requirements.txt"])
    run(install, root, environment)
    if args.with_playwright:
        run([str(python), "-m", "playwright", "install", "chromium"], root, environment)
    if args.test:
        run([str(python), "-m", "pytest", "-p", "no:cacheprovider"], root, environment)


if __name__ == "__main__":
    main()
