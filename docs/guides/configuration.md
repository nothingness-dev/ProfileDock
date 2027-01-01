# Configuration and browser engines

## Engine choices

### Manual engine

Use `profiledock create Personal --engine manual` for interactive browsing with
a dedicated data directory. Review [Manual mode and migration](manual-mode.md)
for supported options and how to clear incompatible saved overrides.

### Direct engine

`direct` is the default. It launches an installed Google Chrome or Chromium executable directly. Launch requires no Playwright package. Page commands require Playwright and a working local debugging endpoint. Direct uses the system timezone.

```bash
profiledock create Work --engine direct
profiledock launch Work --tabs 3 --engine direct
```

Direct mode tracks the browser PID and creation time to avoid terminating an unrelated process after PID reuse. Browser startup preferences can affect the exact visible tab count.

### Playwright engine

`playwright` uses `launch_persistent_context()` with the profile's independent user-data directory. It supports an exact page count and graceful controller-based close.

```bash
pip install -e ".[playwright]"
playwright install chromium
profiledock launch Work --tabs 3 --engine playwright
```

The Playwright engine launches Chromium only. When the bundled browser is missing, launch fails with instructions to run `playwright install chromium`; switch the profile to the direct engine to start an installed Google Chrome or Chromium instead.

## Engine precedence

Launch engine resolution is:

1. `profiledock launch <profile> --engine ...`.
2. The profile's launch-config engine.
3. The profile metadata engine.
4. `PROFILEDOCK_DEFAULT_ENGINE`.
5. `direct`.

Valid engines are `manual`, `direct` and `playwright`. JSON profile output exposes the effective resolved engine.

## Profile engine commands

Set the profile-level default while creating:

```bash
profiledock create Work --engine playwright
```

Change it later:

```bash
profiledock set-engine Work direct
```

Set a launch-preset override:

```bash
profiledock config set Work engine playwright
```

## Launch configuration

### Edit presets in the TUI

Open **Presets** with `v` and select a profile. Edit its default tab count,
browser alias or executable path, window dimensions, and startup URLs. Clear
both dimensions together. Enter one URL per line in launch order. If a URL
contains credentials, a sensitive query or a fragment, the editor hides the
entire list. Leave that hidden list blank to keep it, enter `-` to clear it,
or provide a complete replacement. An empty visible list clears the URLs.

The lower fields edit the preset engine (`manual`, `direct` or `playwright`),
proxy, User-Agent, locale and timezone. Their labels indicate saved settings.
Leave any of those fields blank to keep the value. Type `-` to remove only
that setting. A blank proxy input never reveals or replaces saved credentials.
Enter real replacement credentials only in the masked input.

Clearing the preset engine restores the profile or environment default.
Check **Launch engine** before saving. A Playwright preset can override a
Manual profile default. If removing it would activate Manual, clear conflicting
identity settings in the same save. On an older profile already in Manual,
you can clear conflicts one at a time. Rejected edits leave the preset intact.

**Save** applies the fields together for future launches, including when the
profile is running. If the preset or engine changed while you were editing,
review the saved values with **Reload** before trying again. Reloading or
switching profiles asks you to confirm discarding any draft. **Cancel** or
`Esc` discards it immediately.

Use the Launch form to override saved defaults for a single session. If the
startup URL list exceeds the tab count, increase the tab count or shorten
the list.

### Edit presets from the CLI

Show the preset:

```bash
profiledock config show Work
profiledock config show Work --json
```

Set supported values:

```bash
profiledock config set Work default-tabs 4
profiledock config set Work engine playwright
profiledock config set Work browser chromium
profiledock config set Work window-size 1440x900
profiledock config set Work proxy http://user:pass@proxy.example.com:8080
profiledock config set Work user-agent "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
profiledock config set Work locale en-GB
profiledock config set Work timezone Europe/Berlin
```

`default-tabs` must be at least 1. `window-size` must contain width and height of at least 100. `browser` may be a supported browser name or an executable path accepted by the selected engine. `proxy` accepts `http://`, `https://`, or `socks5://` URLs; `user:pass@host:port` credentials are supported for http/https proxies only — Chromium cannot authenticate SOCKS5, so credentialed socks5 URLs are rejected at validation (`none` clears it). `user-agent` is a non-empty string up to 512 characters. `locale` is a tag such as `en` or `en-GB`. `timezone` is an IANA name such as `Europe/Berlin`.

Proxy credentials are redacted to `user:***@host` in every display surface. When a profile sets a proxy, both engines block non-proxied WebRTC UDP paths. Keep its `timezone` coherent with the proxy's exit location — `profiledock doctor` warns about proxied profiles with a missing or invalid timezone, the most common geo-mismatch leak.

Browser aliases take precedence over names in the working directory. Use an explicit path for a file with the same name. New executable paths must point to a runnable file with a supported format. A matching header identifies a candidate only. A Unix launcher script can remain unverified. Preview and Doctor do not execute the selected file. Replacing or removing a saved executable does not edit the preset or stop an active session. Choose another browser in Launch Preset or clear the field.

Launch by Tag skips profiles with unavailable browsers and keeps other eligible profiles. An unknown launcher shows a warning. Each launch rechecks availability, so review a fresh preview if the selection changes. Manual and Direct use system browsers. Playwright needs its Python dependencies and the selected browser. An explicit executable does not require the bundled Chromium binary.

If a saved browser disappears, you can still edit other preset fields. Leave Browser unchanged to keep the path, replace it or clear it for automatic selection. Remove malformed legacy URLs one at a time with `config remove-url`. The remaining list must be valid before launch. In the terminal editor, blank hidden fields keep their saved values. Enter `-` to clear a hidden list or individual identity setting. Manual conflicts can be cleared incrementally.

Manage start URLs:

```bash
profiledock config add-url Work https://example.com
profiledock config remove-url Work https://example.com
```

Reset the complete launch configuration:

```bash
profiledock config reset Work
```

## Per-launch overrides

```bash
profiledock launch Work \
  --tabs 3 \
  --engine playwright \
  --browser chromium \
  --url https://example.com
```

Options are `--tabs`/`-t`, `--engine`/`-e`, `--browser`/`-b`, and repeatable `--url`/`-u`. The number of URLs cannot exceed the tab count.

A launch accepts up to 64 startup URLs, including temporary overrides. This does not cap the tab count. Omit `--url` to inherit the preset. Repeated options replace the list for one launch. In the terminal launch form, open Advanced with `Ctrl+O` and enter one URL per line. Press `Enter` for another line and `Tab` to leave the editor. Blank input inherits the preset. When pasting an old comma-separated list, replace only the separators with newlines. Commas within a line belong to the URL. Order and duplicates are preserved. The shared planner accepts an explicit empty list to suppress inherited URLs without saving changes. MCP launch uses the preset and exposes no URL override.

HTTP and HTTPS require a host and, when specified, a numeric port from 0 to 65535. Bracket IPv6 addresses. Validation is offline. Older presets with malformed ports can still be inspected and repaired with `config remove-url`.

## Data-root configuration

The data-root precedence is:

1. Global `--data-root <path>`.
2. `PROFILEDOCK_DATA_ROOT`.
3. Platform default.

Defaults:

- Windows: `%LOCALAPPDATA%\ProfileDock`
- macOS: `~/Library/Application Support/ProfileDock`
- Linux: `${XDG_DATA_HOME:-~/.local/share}/profiledock`

Examples:

```bash
profiledock --data-root /secure/profiledock-data list
```

```powershell
$env:PROFILEDOCK_DATA_ROOT = "D:\Private\ProfileDock"
profiledock list
```

Relative override paths resolve from the current working directory. ProfileDock rejects filesystem roots, the home directory, links, junctions, and unsafe existing roots.

## Non-interactive mode

Use the global option or environment variable:

```bash
profiledock --non-interactive launch Work --tabs 3
```

```bash
PROFILEDOCK_NON_INTERACTIVE=1 profiledock launch Work --tabs 3
```

Truthy environment values are `1`, `true`, `yes`, and `on`. Missing tab counts and confirmations fail instead of prompting. Automation should provide `--yes` for destructive operations and `--json` for machine output.

### Concurrent preset edits during a lookup

`proxy-test --write` and `coherence --fix` check the saved proxy, timezone
and locale again under the metadata lock before applying suggestions.
If any of these values changed during the lookup, review the current
preset and repeat the lookup if appropriate. Other preset changes, such
as the default tab count, are preserved.
