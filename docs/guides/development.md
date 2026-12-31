# Development and testing

## Development environment

```bash
python scripts/setup_project.py --dev --with-playwright --test
```

Or install manually:

```bash
python -m pip install -c requirements-dev.lock -e ".[dev]"
python -m pip check
python -m playwright install chromium
```

The Python 3.12 reference constraints pin selected packages. The project extras in
`pyproject.toml` determine which dependencies are installed. Resolve other supported
interpreters in fresh environments with `python -m pip install -e ".[test]"` for tests
or `.[dev]` for tooling. Check changes to constraints against actual package metadata,
markers and clean installs. Avoid copying a full environment freeze into this file.

## Local validation

Run from the checkout with the virtual environment active. See the
[installation guide](installation.md) for Python 3.10+ setup on Windows,
macOS and Linux. No scratch directories need to be prepared.

```bash
python -m ruff check
python -m ruff format --check
python -m mypy
python -m pytest -m "not browser" -q -rs
python -m coverage run -m pytest -m "not browser" -q
python -m coverage report -m
python -m coverage xml
python -m build
```

The coverage run measures statements and branches in the application imported by
the pytest process. Use a single pytest process for this command. Separate CLI and
controller subprocesses are outside the measurement. Coverage is informational.
Review missing branches before proposing a threshold. Keep local reports private.
Build produces an sdist and a wheel built from that sdist. Install the wheel with
`python -m pip install <wheel-path>` in an empty environment outside the checkout.
Verify `python -m pip check`, both version commands, help and MCP discovery there.

## Browser prerequisites

Install Chromium for the current Playwright version. On Linux CI use
`python -m playwright install --with-deps chromium`. Set
`PROFILEDOCK_TEST_MANUAL_BROWSER` to an absolute path to a dedicated Chrome or
Chromium executable for Manual and Direct persistence tests. Provide a display
for headed tests (for example via `xvfb-run -a` on Linux).

```bash
python -m pytest -m browser -q -rs
python -m pytest -m browser --require-browser -q -rs --durations=10
```

A missing browser prerequisite skips the affected local cases by default.
Required mode fails setup instead. An explicitly invalid executable, broken
installation, crash, timeout or application exception needs investigation.
The test extra is still required for the full suite, even without browser binaries.
Use isolated test profiles and loopback pages. Never point fixtures at real data.
Each pytest invocation creates a private workspace under the checkout’s
`.tmp/` directory before fixtures run. This keeps the cache and temporary
profiles separate across concurrent and nested runs, including on Windows.
Normal teardown removes that workspace. Legacy directories are left alone.
If startup fails, verify that `.tmp` is a writable directory, not a file,
symlink or junction. Check sync locks before retrying. Never delete a shared
scratch directory to recover a single run.

Explicit `--basetemp` and `-o cache_dir=...` overrides take precedence.
Use distinct disposable paths for each run. Pytest can erase the contents
of an explicit base path. Concurrent coverage and JUnit runs also need distinct
report destinations. Keep browser runs sequential.
Reproduce timing failures separately by node ID with the original timeout.

## GitHub Actions

CI runs on main pushes, pull requests to main and manual dispatch. The Ubuntu
Python 3.12 quality job runs static checks, wheel smoke tests and branch coverage.
The source archive must include the test fixtures, setup files and docs.
The isolated wheel check verifies both CLI versions against installed metadata,
MCP discovery and the JSON listing of a synthetic Manual profile.
Compatibility jobs test Python 3.10 and 3.14 on Linux plus Python 3.12 on Windows
and macOS. These targets require verification on the corresponding runners.
Ubuntu runs live tests sequentially under Xvfb. Headed Manual and Direct
tests use the runner’s installed Chrome at `/opt/google/chrome/chrome` with
its native sandbox. Playwright and headless Direct fixtures use the Chromium
revision installed by Playwright. Check both installations when diagnosing
early browser exits. A missing executable fails the job.
The live job rejects skipped tests and empty reports. No job publishes packages
or uploads profiles, test logs or coverage data.

## Important coverage

The suite covers profile lifecycle, resolver precedence, data-root platforms and precedence, metadata locking and migrations, engine selection, launch configuration, runtime protocol validation, duplicate launch detection, process identity, controller authentication, logging, doctor and repair behavior, backup and restore security, migration rollback, symlink and junction boundaries, historical format fixtures, and golden CLI contracts.

## Golden CLI fixtures

`tests/fixtures/cli/contract-v1.json` freezes commands, arguments, options, aliases, exit codes, streams, JSON commands, engine precedence, profile resolution, data-root precedence, confirmations, non-interactive behavior, and error categories.

Golden JSON outputs ensure human rendering changes cannot modify machine output accidentally. Update a golden fixture only when intentionally versioning the relevant contract and documentation.

## Linting and type checking

Ruff (lint and format) and mypy (strict mode) are configured in `pyproject.toml`. Both run against `src/profiledock`, `tests`, and `scripts`:

```bash
ruff check src tests scripts
ruff format --check src tests scripts
mypy
```

`mypy` runs in strict mode with no errors; keep it that way for new code. Ruff ignores document the codebase's deliberate patterns: best-effort try/except-pass cleanup paths, blind excepts at browser/controller teardown boundaries, and typer's call-in-default idiom. Per-file ignores cover long diagnostic strings in doctor, migration, restore, and tests.

## Project layout

```text
profiledock/
├── docs/
├── scripts/
├── src/profiledock/
├── tests/
├── pyproject.toml
├── requirements.txt
└── requirements-dev.lock
```

The package keeps models, storage, profile operations, browser/process control, backup, restore, migration, diagnostics, logging, validation, CLI behavior, and version constants in focused modules without adding unnecessary framework layers.

Use `profile_reader.load_profiles_read_only(DataPaths)` when an operation must
inspect profiles without preparing directories, acquiring locks, writing logs,
or upgrading metadata on disk. It validates managed paths and interprets legacy
metadata in memory. Missing metadata returns an empty list; corrupt metadata is
reported without recovery writes. This is a point-in-time read, not a lock or a
reservation for later changes. Normal `ProfileManager` reads retain their
existing migration behavior.

Shared engine precedence lives in `engine.resolve_engine_strict`; services
should import it there. `cli_support.resolve_engine_strict` remains available
for existing callers, while CLI error rendering stays in `cli_support`.

## Verification before release

```bash
python -m compileall -q src tests
ruff check src tests scripts && ruff format --check src tests scripts
mypy
python -m pytest -q
git diff --check
profiledock --version
```

Inspect the worktree and commit history. Documentation links, JSON fixtures, package version, release commit, and annotated tag must agree.

## Versioning

ProfileDock uses semantic versioning and tags releases as `vMAJOR.MINOR.PATCH`. New backward-compatible functionality uses a minor release; fixes use a patch release; incompatible stable-contract changes require a major release and the documented deprecation process.

The planned 1.0 CLI surface is frozen in the [CLI contract](../reference/cli-contract.md). Persistent-format compatibility is documented separately in [Format compatibility](../reference/format-compatibility.md).
