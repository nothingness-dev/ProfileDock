# Getting started

Install ProfileDock first if you have not: see [Installation](installation.md). The commands below assume the project virtual environment is active (`.venv\Scripts\Activate.ps1` on Windows, `source .venv/bin/activate` on macOS and Linux).

## Create two isolated profiles

```bash
profiledock create "Personal" --engine direct
profiledock create "Work" --engine playwright
profiledock list
```

Each command creates metadata plus an independent `browser-data` directory. Cookies, sessions, local storage, cache, history, and login state never share a Chromium user-data directory between profiles.

## Launch a profile

Interactive launch asks for a tab count when no value or preset exists:

```bash
profiledock launch Personal
```

For explicit or automated launch:

```bash
profiledock launch Personal --tabs 3
profiledock launch Work --tabs 4 --engine playwright
```

Use `--url` repeatedly to assign starting pages. Remaining tabs open `about:blank`:

```bash
profiledock launch Work --tabs 3 --url https://example.com --url https://github.com
```

Browse and sign in manually. ProfileDock does not automate authentication or store passwords itself.

## Close and relaunch

```bash
profiledock close Personal
profiledock close Work
profiledock launch Personal --tabs 3
profiledock launch Work --tabs 4
```

The browser session persists in each profile's `browser-data`. Closing ProfileDock or changing the current working directory does not change the selected application-data location.

## Verify isolation manually

1. Create Profile A and Profile B.
2. Launch A and sign in to one account.
3. Launch B and sign in to a different account.
4. Close both profiles.
5. Relaunch both.

Each profile should retain only its own account. Never copy files between active browser-data directories.

## Inspect profiles

```bash
profiledock list
profiledock show Personal
profiledock status
profiledock status Work
```

Every profile selector accepts an exact ID, a unique ID prefix, or an exact name. Matching is case-sensitive.

## Configure repeatable launches

```bash
profiledock config set Work default-tabs 4
profiledock config set Work engine playwright
profiledock config set Work browser chromium
profiledock config set Work window-size 1440x900
profiledock config add-url Work https://example.com
profiledock config show Work
```

Explicit launch options override stored presets for one launch. See [Configuration and engines](configuration.md) for precedence and validation.

## Automate through a profile's session

With the Playwright extra installed, a profile's persistent authenticated session doubles as an automation surface. `read` prints a page as Markdown, `shot` captures a PNG, `pdf` exports a PDF, `eval` runs JavaScript, and `cookies` exports or imports cookie jars:

```bash
profiledock read Work https://example.com
profiledock shot Work --full-page
profiledock pdf Work
profiledock eval Work "document.title"
profiledock cookies Work --output work-cookies.json
```

A stopped Playwright profile can start headlessly with its saved identity presets and stays active until explicitly closed. Identity presets — proxy, user agent, locale, timezone — are stored per profile:

```bash
profiledock config set Work proxy socks5://127.0.0.1:9050
profiledock config set Work user-agent "Mozilla/5.0 (Custom)"
profiledock config set Work locale en-GB
profiledock config set Work timezone Europe/Berlin
```

Credential-bearing proxies are always redacted in output and logs; see the [command reference](../reference/commands.md) for every automation option, filter, and format.

## Monitor resource usage

```bash
profiledock top
profiledock top Work --watch
```

`top` reports each profile's process-tree CPU, memory (RSS), process count, open tabs, and disk footprint, like `docker stats`. Install the optional `metrics` extra (`psutil`) for accelerated sampling; sampling falls back to platform-native queries without it.

## Back up before important changes

```bash
profiledock close Work
profiledock backup Work --output work-profile.tar.gz
```

Profiles must be stopped for a consistent backup. See [Data management](data-management.md) before restoring, migrating, or deleting data.

## Optional: interactive mode

Running `profiledock` with no command opens the interactive control center. Install the interactive extra for Textual 6.0 or later.

```bash
pip install "profiledock[interactive]"
```

The interface has two panes plus global bars:

- **Command Deck (left)** — every command grouped by section (Profile Lifecycle, Configuration, Backup & Data) with keybind, glyph, and description columns. Press `/` to fuzzy-filter in place.
- **Inspector (right)** — a live profile rail with running/PID badges, details for the highlighted profile (tags, engine, data directory, disk usage, launch preset), and a preview of the highlighted command.
- **Header** — title and live telemetry (running count, storage, engine). **Footer** — breadcrumb plus contextual key chips.

Commands with parameters open interactive forms instead of text prompts: a fuzzy profile picker with status badges (clicking or pressing `Enter` on a row commits the selection), radio pickers for engines and detected browser candidates, and a checkbox configurator for Chromium launch flags. The launch form keeps things simple — pick a profile, optionally set a tab count, done. Engine, browser, flags, and start URLs are tucked behind `Ctrl+O` (Advanced). Pressing `Enter` on a profile in the rail opens its launch form. Destructive actions (`delete`, `restore`) require an explicit confirmation modal with Confirm and Cancel buttons; deleting a profile demands re-typing its name. Running commands show elapsed time in the output pane.

The form and result show a copyable command with the active data root. On
Windows, paste it into PowerShell. Use the TUI's working directory for relative
file paths. Direct launches with custom Chromium flags show a TUI-only notice.
Entering proxy credentials in the launch form hides the command preview.

Use **Preview** in Launch to check the effective engine, window, tabs,
startup URL count and identity settings before committing to a launch.
**Continue** checks the plan again. A candidate has a recognized executable
format. A launcher script or a separate Playwright headless shell can remain
unverified. Neither result guarantees startup. Run Doctor for installation issues.

A single launch inherits the saved tab count or uses one, like CLI dry runs
and MCP previews. Blank startup URLs inherit the preset. The CLI can instead
prompt for tabs on execution. Advanced settings apply once. Enter `-` to
ignore an individual saved identity setting for this run. Only Playwright
offers headless launch. Only Direct accepts the listed Chromium flags.

Open **Presets** with `v` to edit the engine, identity settings, tab count,
browser, window size and startup URLs for future launches. [Edit launch presets](configuration.md#edit-presets-in-the-tui).

Press `F3` to filter the profile rail by name, ID, or tag. Press `Enter` in
the filter to focus the matching profiles and `Esc` to clear the filter. Profile
pickers also search tags. **All profiles** in the Backup form still includes
every profile in the active data root.

Open **Edit Tags** with `h`. Choose a profile and enter one tag per line. Commas
and apostrophes are part of the tag. **Save** replaces the tag list. Saving an
empty list asks you to confirm clearing all tags. **Reload** reads the current
tags, and **Cancel** or `Esc` discards your draft. If another session changes
the tags while you edit, your draft stays in the editor. Copy any changes you
want to keep, then reload before saving again. The TUI shows a notice for this
guarded save. The CLI uses `profiledock tags PROFILE TAG...` to replace tags and
`profiledock tags PROFILE --clear` to clear them.

The TUI keeps each selection tied to its data root and full profile ID.
If the profile disappears or its creation time or managed path changes,
reopen the form and select it again. A rename keeps the same identity, but
deletion requires the current name. Review any changed preview before
continuing. A restore that preserves the ID, creation time and path may
be indistinguishable from the original profile.

The CLI also accepts names and unique ID prefixes. Copyable commands use
the full ID, but the CLI resolves it when you run the command. Check the
target again after changing profiles or restoring a backup. Guarded actions
such as profile deletion show a TUI-only notice.

Open **Launch by Tag** with `y`. Type to filter saved tags, then press `Enter`
to focus the list. Use the arrow keys to highlight a tag and press `Enter` to
select it. A **Tabs** value applies to the whole batch. Leave it empty to use
each profile's saved tab count. Profiles missing a tab count appear in the
preview with instructions to set one.

Choose **Preview** to see every matching profile, its launch settings, and
which profiles can start. **Back** preserves the form. **Launch Batch**
rechecks the group and requests a fresh review if membership, launch settings,
or launch eligibility changed. Once a batch begins, an approved profile that changes
before its turn is skipped. The result shows which profiles started, were
skipped, failed or were cancelled. A missing browser, invalid executable or missing required
dependency blocks only the affected target. An unverified launcher can still
be attempted. Each target is checked again before launch. Press `Esc` during a batch to stop
remaining launches. Wait for the current result. Started sessions stay open.

The inspector distinguishes the profile default, next launch and active session.
Automation is `disabled` by design in Manual. A stopped profile can show
`not_initialized`. Wait during startup or shutdown. Only `ready` indicates
verified control. For `unavailable` or stale state, check Doctor. For `blocked`,
inspect Tabs if needed, resolve the dialog yourself and close and reopen the
session. ProfileDock leaves the dialog untouched.

Playwright can finish loading startup pages after the process starts. Check
the inspector or Show for failed tab indexes and categories. Manual and Direct
do not report these page results. After `ACCESS_RESTRICTED`, stop automation
and follow the site's official recovery process. A retained tab can still be
present. Refresh the list before choosing another target.

Open **Cookies** with `f`. Leave both deletion options off to list cookies
without confirmation. Choose **Redact values** to hide cookie values. Enter
an output path to export or an import path to load a file. For listing or
export, `one.test, two.test` matches both domains and their subdomains.
The PowerShell preview uses the active data root, full profile ID and
`--domain one.test --domain two.test`. Leave the filter empty for all domains.
URLs, whitespace-only filters and empty items such as `one.test,` are invalid.

To delete cookies, remove import and export options and choose one mode.
**Delete matches** requires domains. Review the profile and domains before
confirming. **Delete all** requires an empty domain field and typing
`DELETE ALL`. Press `Esc` to cancel. Review again if the target or filters
change. Both modes show a TUI-only notice because CLI `cookies --clear`
does not perform these confirmation checks.

Choose **Preview** in the Delete, Backup, or Restore form to review targets,
planned changes, and blockers before running the operation. **Back** returns to
the form with your selections intact. Continuing from the preview rechecks the
operation after any required confirmation. If the plan changes, review the
new result before continuing. The TUI writes unencrypted backups. Use the CLI
to create or restore passphrase-protected archives.

In Read (`m`), Screenshot (`K`), or Close Tab (`z`), select a profile and use
`Tab` to reach its browser tabs. The picker shows each tab's index, title, and
URL. Use `↑`/`↓` and `Enter` to select a tab. **Refresh Tabs** reads the running
session and clears the previous selection. Launch a stopped profile to list its
tabs. If a tab moves, closes, or belongs
to an earlier session, the form refreshes the list and asks you to choose
again. Close Tab shows the profile and tab in the confirmation.

Read and Screenshot offer **Default tab (0)** for the CLI's first-tab
behavior, including headless startup for stopped Playwright profiles. Selecting a specific tab
uses the TUI's session and target checks, so the command preview shows a
TUI-only notice. If a running controller predates tab selection support,
close and relaunch the profile. Direct tab actions use the Playwright extra.
An explicit choice is bound to the session and browser target. A matching title,
URL or numeric index alone cannot restore a stale choice. Tab revisions are
opaque. The terminal does not rely on an unverified Direct revision.

Keys: `j`/`k` or `↑`/`↓` navigate, `Enter` runs, `Tab`/`Shift+Tab` switch panes and form fields, `Esc` steps back, `/` filters commands, `t` toggles the dark and light themes, and single letters run commands instantly (`l` list, `s` status, `i` show, `d` doctor, `g` logs, `c` create, `o` launch, `w` close, `r` rename, `e` set-engine, `a` tabs, `p` open-tab, `z` close-tab, `m` read, `K` shot, `f` cookies, `b` backup, `u` restore, `x` delete, `q` quit). `Enter` runs the highlighted command or submits the focused form.

In the command deck and profile rail, a single click highlights an item and a double click activates it once. Enter activates the highlighted item, including immediately after a single click. Profile pickers and radio lists select with one click. Use `Tab` to move through fields and buttons in the scrollable form.

Without the extra (or in scripts/pipes), bare `profiledock` prints the usage summary as before. `--non-interactive` disables the shell entirely.

### Background work and cancellation

- Press `Esc` to dismiss a list, diagnostic result or tab read. For
  Launch, Backup, Restore, Delete and Launch by Tag, use **Back** or `Esc` to leave
  a preview without running the operation. Cancel a confirmation to return
  to the form or preview.
- Once you submit a command, `Esc` can withdraw it while it is still queued.
  After a change starts, wait for its result before leaving or quitting.
  This includes file exports, screenshots, navigation, browser launches,
  closing tabs and cookie changes. A tag or preset save also has to finish
  before leaving its editor.
- Dismissing a read hides the result. A browser request already sent can
  finish and may have started a headless session. Quitting the TUI leaves
  browser sessions open. If the TUI cannot verify the outcome of an action,
  check the original profile, files or browser before trying again.
- Profile refresh keeps the last successful list on a read error and retries
  automatically. After you quit the browser outside ProfileDock, the next
  refresh shows **Stopped** once the recorded processes are confirmed gone.
  Closing a window may leave a background browser running. If **Stale**
  persists, see [runtime recovery](operations.md#runtime-status). If you
  open Backup or Logs before profiles load, choose **All profiles** explicitly
  or reopen the form after loading to choose one profile.
