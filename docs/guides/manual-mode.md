# Manual browsing and migration

Use Manual for ordinary interactive browsing. The system browser manages storage,
permissions, extensions, sign-in and updates according to its own policies.
ProfileDock does not start a controller, expose a debugging endpoint or inspect
pages in this mode. Keep the profile directory and any backups private.

## Choose a mode

| Capability | Manual | Direct | Playwright |
| --- | --- | --- | --- |
| Persistent profile, lifecycle, metrics | Yes | Yes | Yes |
| Browser | Installed Chrome or Chromium | Installed Chrome or Chromium | Playwright Chromium or configured supported executable |
| Page control | Disabled | Local CDP when available | Authenticated local controller |
| Controlled navigation, snapshots and live cookies | Disabled | Requires control and Playwright | Requires control |
| Headless launch | No | No | Yes |
| Proxy override | Native settings only | Without credentials | Supported proxies |
| Locale | Browser settings | Chromium language arguments | Context locale |
| Timezone | System | System, warns about saved override | Context timezone |
| Startup URLs and window size | Browser decides final layout | Browser decides final layout | Context settings |

The CLI default stays Direct. The new MCP creation tool defaults to Manual.
Always select an engine explicitly in scripts. Neither an available endpoint
nor a successful launch establishes that a website will accept a session.

## First use

```bash
profiledock browsers
profiledock create Personal --engine manual
profiledock config set Personal default-tabs 1
profiledock launch Personal --dry-run --json
profiledock launch Personal
profiledock status Personal --json
profiledock capabilities Personal --json
profiledock close Personal
```

For authorized automation, use separate profiles where practical.

```bash
profiledock create Work --engine direct
profiledock launch Work --tabs 2
profiledock capabilities Work
profiledock close Work
profiledock create Testing --engine playwright
profiledock launch Testing --tabs 1 --headless
profiledock close Testing
```

In the terminal launch form, select the profile and engine. Manual disables
headless mode, custom flags and identity overrides. For a one-time Manual
launch, use `Ctrl+O` and enter `-` for each saved identity setting. The
preset stays intact. For a permanent change, [edit the preset](configuration.md#edit-presets-in-the-tui).
Direct uses system time and keeps a saved timezone for future Playwright use.

## Upgrade and rollback

1. Close the browser normally and back up the stopped profile with a version that can read it. Keep a copy of the metadata.
2. Install the new package. Existing data directories remain in place. Existing profile engine choices keep their precedence.
3. Preview a single launch with `profiledock launch Work --engine manual --tabs 1 --dry-run`. A launch override leaves the stored selection unchanged.
4. To change the preset, run `profiledock config set Work engine manual`. A saved launch preset overrides `set-engine`. Verify with `capabilities` after closing and reopening.
5. Before downgrading, close every session and change **both** Manual profile and preset values to a supported earlier engine using the new version. Alternatively restore the pre-upgrade backup into a separate data root. A downgrade may expose pages to automation on a later launch.

Omitted identity options inherit the preset. An explicit empty CLI argument
such as `--locale ""` clears the value for that launch. Use
`profiledock config set Work locale ""` or MCP `profile_config_set` with an
empty value to clear a stored override. This applies to locale, timezone,
user-agent and proxy. Clearing a proxy can change where traffic is sent.
Check the plan and network policy first.

## MCP management

Use the existing [stdio or HTTP configuration](connect-agents.md).
Send each example as the parameters of a separate `tools/call` request.
Replace the placeholder with the returned ID.

```json
{"name":"profile_create","arguments":{"name":"Personal","engine":"manual"}}
```

```json
{"name":"profile_launch_preview","arguments":{"profile_id":"PROFILE_ID","tabs":1}}
```

```json
{"name":"profile_launch","arguments":{"profile_id":"PROFILE_ID","tabs":1}}
```

```json
{"name":"profile_capabilities","arguments":{"profile_id":"PROFILE_ID"}}
```

Use `profile_metrics` and `profile_close` with the same ID. Back up a stopped
profile with `profile_backup`. Treat the local archive as sensitive, unencrypted
data. `profile_restore` accepts its archive ID only and skips existing profiles.
For passphrase protection use the CLI backup command. A trusted MCP client can
change settings and manage local data. Review permissions before connecting it.

## Troubleshooting

- If Manual refuses to launch, review the saved browser and identity fields. Check paths with spaces, execution permissions and browser installation. Windows, Linux and macOS have different discovery paths. An installation path alone does not establish that the executable works.
- If a Direct browser is running but control is unavailable, check the installed Playwright dependency, then close and reopen the same profile normally. Avoid concurrent launches against one directory.
- Use the browser's normal Exit command after sign-in. Process termination can interrupt pending cookie or database writes. Browser policies can discard session-only data.
- For a site restriction, stop automation and follow the site's own verification or support process. Navigation checks recognize HTTP 403, 429 and 451 and explicit challenge headers. A challenge rendered inside an ordinary success page may require human recognition.
- `doctor` inspects saved plans and local availability. `coherence` can contact external providers through a configured proxy when explicitly requested. It compares preset fields against observed egress. It cannot determine website trust.

See [engine architecture](../architecture/engines.md) and [security boundaries](../reference/threat-model.md).

## Validate before launching

The effective engine follows the one-shot flag, launch preset, profile engine,
environment default, then Direct. Saving a Manual configuration with proxy,
user-agent, locale or timezone overrides fails before the metadata write.
A higher-priority Playwright preset can keep a Manual profile default dormant.
To repair older profiles, clear only the conflicting fields, one at a time.
For example, use `profiledock config set Personal locale ""` or send an empty
value to MCP `profile_config_set`. A one-shot empty override leaves storage intact.

CLI dry runs, MCP previews and Doctor use one tab if no count is supplied or
saved. Actual interactive CLI launches still prompt. Non-interactive launches
still require a count. A saved URL list longer than the chosen count is rejected.
Playwright automation that starts a stopped profile can open saved startup
URLs and uses the configured browser, window size and identity settings.

In previews, `browser_found` reports a binary candidate, not a successful launch.
False indicates a missing dependency or unsuitable candidate. Null means the
check was inconclusive, for example a shell launcher or separate headless shell.
No preview executes a configured browser file.

Completed `launch --all` and `launch --tag` batches retain exit code 0 even if
every launch failed. Check `data.failed` and `data.outcomes` in the version 1
JSON response. A future strict exit policy should be opt-in first, with a
deprecation period before any change to the default.
