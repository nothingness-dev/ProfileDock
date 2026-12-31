# Installation

## Requirements

- Python 3.10 or newer.
- Windows, macOS, or Linux.
- Google Chrome or Chromium for the default Direct engine.
- Playwright Chromium only when using the Playwright engine or browser integration tests.

The base runtime uses Typer and Rich, plus tzdata on Windows. Browser automation is optional.

## Automated isolated setup

From the repository root, run:

```bash
python scripts/setup_project.py
```

### What the virtual environment is and why it matters

The setup script creates a virtual environment in `.venv`: a self-contained folder with its own Python interpreter link, its own pip, and its own `site-packages` directory. Every package ProfileDock needs is installed inside `.venv/Lib/site-packages` (or `.venv/lib` on macOS and Linux) and nowhere else.

This gives you two guarantees:

- **No conflicts with your computer.** Your system Python's packages are never read or modified. Other projects and their virtual environments are untouched, and installing ProfileDock cannot break anything else on the machine.
- **Dependency resolution.** The setup script requests the selected extra in one pip transaction. Development installs use reference constraints. Python, platform markers and available wheels can affect resolution.

The only thing a virtual environment shares with your system is the Python interpreter itself: the environment is created from whatever Python version you ran the setup script with, and it uses that interpreter's standard library. If you later uninstall or upgrade that Python installation, recreate the environment by deleting `.venv` and running the setup script again.

### Setup options

The setup script creates `.venv`, upgrades pip, and installs the minimal editable runtime from `requirements.txt`. It does not download a browser or run tests unless requested.

Useful setup options:

```bash
python scripts/setup_project.py --dev
python scripts/setup_project.py --with-playwright
python scripts/setup_project.py --dev --with-playwright
python scripts/setup_project.py --dev --with-playwright --test
```

`--dev` installs the editable development extra with reference constraints from `requirements-dev.lock`. The constraints are maintained against Python 3.12. They do not freeze every transitive, build or platform dependency. `--with-playwright` also installs Chromium. `--test` runs pytest with test dependencies. Missing optional browsers are reported separately. See [development](development.md) for required live tests.

For the minimal CLI use `python -m pip install -e .`. Select `.[interactive]` for Textual, `.[playwright]` for browser automation and controller dependencies, `.[encryption]` for encrypted backups or `.[metrics]` for optional psutil sampling. Manual profile management does not require Playwright. A real Manual launch needs a supported browser.

## Manual setup on Windows PowerShell

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

For development on Python 3.12 (omit the constraints on other supported versions):

```powershell
python -m pip install -c requirements-dev.lock -e ".[dev]"
```

For the Playwright engine:

```powershell
pip install -e ".[playwright]"
playwright install chromium
```

If PowerShell blocks activation, either adjust the current-process execution policy or invoke `.venv\Scripts\python.exe` and `.venv\Scripts\profiledock.exe` directly.

## Manual setup on macOS and Linux

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
```

For development on Python 3.12 (omit the constraints on other supported versions):

```bash
python -m pip install -c requirements-dev.lock -e ".[dev]"
```

For the Playwright engine:

```bash
pip install -e ".[playwright]"
playwright install chromium
```

## Verify the installation

```bash
profiledock --version
profiledock doctor
profiledock --help
```

If `profiledock` is not found, confirm the virtual environment is active or run it by its full path inside `.venv`.

## Virtual-environment lifecycle

Activate before use:

```powershell
.\.venv\Scripts\Activate.ps1
```

```bash
source .venv/bin/activate
```

Leave the environment with:

```bash
deactivate
```

See [Operations and troubleshooting](operations.md) for updating or removing the installation.
