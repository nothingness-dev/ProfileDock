# Operations and troubleshooting

## Routine status checks

```bash
profiledock list
profiledock status
profiledock show Work
profiledock doctor
```

Use `--json` on supported commands for automation. Human output may improve without notice; JSON follows the versioned contract.

Use positive finite seconds for launch and close timeouts and for
status watch and top refresh intervals. Values such as `nan` and `inf`
are rejected before dispatch.

## Runtime status

After closing a browser window, check whether another window or a background
process is still using the profile. Quit the browser normally and wait for
the next terminal refresh or run `profiledock status Work`.

| State | Interpretation |
| --- | --- |
| Running | The managed session appears active. Check capabilities separately for browser control. |
| Starting | Launch or controller initialization is in progress. Wait before launching again. |
| Closing | Shutdown is in progress. Allow the processes to finish. |
| Stopped | No active session is recorded, or the end of the recorded session was verified. This does not prove a graceful exit or that every write finished. |
| Stale | A record remains without enough evidence for the current operation to confirm a live session or a completed exit. Inspect it with Doctor. |
| Crashed | A lifecycle operation detected an unexpected loss of a process. Check logs before restarting. |
| Error | An error was recorded or runtime information could not be validated. Check Doctor and permissions. |

The TUI, CLI list/show/status and capability reports can show **Stopped**
while Doctor still sees a stale `running.json`. Refresh preserves that file,
dialog markers and controller diagnostics. It checks the current record,
profile location and process evidence again before reporting an external
exit. A reused PID, an older record or missing identity evidence may need
manual review. Windows permissions and platform differences in process
creation times can limit verification. Do not remove runtime files by hand.

If the session changes during a close, refresh status before deciding
whether to close the new session. A close request targets the original
session. If Manual or Direct cannot save the closing record, check the
runtime directory permissions and available disk space. The browser
may still be running. Avoid deleting runtime records to force a retry.

Manual and Direct track the browser process. Manual status never starts
automation or opens a debugging connection. For Playwright, a leftover
record requires evidence that both controller and browser exited. A failed
connection or a blocked dialog alone cannot establish exit. MCP status
reports use the same exit evidence. The explicit MCP `profile_list` tool
retains its documented cleanup behavior for a verified orphan browser
after controller loss. Use Doctor for inspection before requesting repairs.

## Doctor

`profiledock doctor` checks Python compatibility, data-root writability, directory permissions, metadata and backup validity, profile paths, browser availability, runtime permissions and state, orphan directories, package-version consistency, free disk space on the data root, metadata-lock availability, and proxy/timezone coherence of profile presets.

```bash
profiledock doctor
profiledock doctor --json
profiledock doctor --repair
profiledock doctor --strict
```

With `--strict`, doctor exits non-zero when any check reports a warning (by default only failures affect the exit code); in `--json` output, strictness is reported separately in `strict_healthy` while `healthy` keeps its failure-only meaning.

Explicit directory repairs:

```bash
profiledock doctor --repair --reattach-orphans
profiledock doctor --repair --recreate-missing
profiledock doctor --repair --reattach-orphans --yes
```

Doctor removes only verifiably stale runtime state automatically. Malformed or ambiguous state is retained for review. Destructive repairs require stopped profiles and confirmation where appropriate.

## Logs

```bash
profiledock logs
profiledock logs Work
profiledock logs Work --last 20
profiledock logs --json
```

Logs are stored below the configured data root, not in profile browser data. Entries contain timestamps, levels, events, correlation IDs, optional profile IDs and engines, and bounded details.

## Updating ProfileDock

Activate the virtual environment, update the repository by your normal version-control workflow, and reinstall dependencies and the editable package:

```bash
pip install -r requirements.txt
profiledock --version
profiledock doctor
```

Development environments should also install `requirements-dev.lock`. When Playwright requirements change, reinstall its extra and browser:

```bash
pip install -e ".[playwright]"
playwright install chromium
```

ProfileDock migrates supported persistent formats automatically with backup and rollback guarantees. Back up important profiles before upgrading across releases.

## Troubleshooting

### `profiledock` is not recognized

Activate `.venv`, reinstall with `pip install -e .`, or invoke the executable directly from `.venv/bin` or `.venv\Scripts`. From an environment where the package is importable, `python -m profiledock` behaves identically to the console script.

### Browser executable not found

Install Chrome or Chromium for Direct mode. For Playwright mode, install the optional dependency and Chromium:

```bash
pip install -e ".[playwright]"
playwright install chromium
```

Use `profiledock doctor` to see detected browser availability.

### Playwright browser download fails with HTTP 403

The network or package mirror may block Playwright downloads. Use Direct mode with an installed browser, configure an allowed Playwright download source according to your environment, or install from a network that permits the official browser package.

### Profile is already running

If a controller exits while its recorded browser remains alive, cleanup verifies the browser's process identity before attempting termination. If termination cannot be confirmed, the runtime record is retained and status reports an error. Close the remaining browser before retrying; do not delete its state file while it is active.

```bash
profiledock status Work
profiledock close Work
```

If the browser was terminated externally, run `profiledock doctor`. Do not delete ambiguous `running.json` manually until you confirm no related process or controller is active.

### Browser process identity cannot be verified

A Direct launch must record its browser's process creation time. If that fails, ProfileDock stops the child it just spawned and reports a launch error. If cleanup cannot complete, the runtime record is retained so another launch or destructive operation cannot bypass it.

For an existing session, an unavailable creation time or invalid recorded identity prevents browser signals and Direct automation. Status reports an error and preserves the runtime file. Windows access-denied and failed exit-status queries also preserve the activity guard. Delete, backup, restore overwrite, migration, and doctor cleanup treat the session conservatively. A Playwright controller that has exited also keeps its runtime record when its remaining browser cannot be stopped or verified.

Identify the affected browser using its profile user-data directory and close it through the browser or operating-system tools. Verify that no process or controller still uses that profile before manually reviewing its `runtime/<id>/running.json` and `controller.error`. Doctor will not invent a missing timestamp or automatically remove ambiguous identity records.

### Profile data directory is missing

Run `profiledock doctor`. If it reports preserved restore or deletion data, follow the [recovery guidance](data-management.md#recovery) before recreating anything. If the directory was deleted and no preserved data or backup exists, `doctor --repair --recreate-missing` can create an empty directory, but it cannot recover the previous browser session.

### Metadata is corrupted

Run `profiledock doctor --repair`. ProfileDock can recover a valid metadata backup. It will not overwrite evidence when both primary and backup are invalid.

### Metadata permission denied (files created elevated)

If `doctor` reports "this account cannot read it" with an `icacls` hint, the metadata files were created from an administrator terminal and their Windows ACLs exclude your normal account. Fix once from an ADMINISTRATOR PowerShell:

```powershell
icacls "$env:LOCALAPPDATA\ProfileDock" /reset /T /C
```

Then keep using ProfileDock from non-elevated terminals.

### A lock file exists

`metadata/profiles.lock` is a coordination file, not proof of an active lock. ProfileDock uses an operating-system lock on the file and can reuse it safely.

### Controller launch failure

Inspect `profiledock status`, `profiledock doctor`, and `profiledock logs Work`. Verify the browser installation and runtime-directory permissions. Controller error messages are bounded and secrets are redacted.

### Backup reports locked browser files

Close the profile and ensure background browser processes have exited. Chrome background mode or another application may retain SQLite database locks.

## Removing ProfileDock

Removal has separate code, environment, browser, and profile-data parts. Back up before deleting anything important.

### 1. Close profiles

```bash
profiledock status
profiledock close --all
```

`close --all` closes every profile in turn; already-stopped profiles are counted rather than treated as errors.

### 2. Back up data if needed

```bash
profiledock backup --all --output profiledock-final-backup.tar.gz
```

Verify the archive (`profiledock verify profiledock-final-backup.tar.gz`) and move it off-machine before deleting the data root.

### 3. Remove the virtual environment

Deactivate it, then remove only the repository's `.venv` directory using your file manager or an explicit platform command. This removes installed Python packages but not application data.

### 4. Remove Playwright browsers if desired

Playwright browser binaries are shared through its cache and may be used by other projects. Use Playwright's documented uninstall command only if you intend to remove those shared browser packages.

### 5. Remove application data

Delete the resolved data root only after verifying its exact path:

- Windows: `%LOCALAPPDATA%\ProfileDock`
- macOS: `~/Library/Application Support/ProfileDock`
- Linux: `${XDG_DATA_HOME:-~/.local/share}/profiledock`
- Custom: the directory selected by `PROFILEDOCK_DATA_ROOT` or `--data-root`

Deleting the data root permanently removes profiles, cookies, sessions, history, cache, metadata, runtime records, logs, and local metadata backups. ProfileDock intentionally does not provide a command that deletes the entire data root.

### 6. Remove source code

After the virtual environment and any required data are handled, remove the repository directory through your file manager or version-control workspace tooling.
