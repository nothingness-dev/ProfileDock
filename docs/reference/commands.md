# Command reference

## Invocation and global options

```text
profiledock [GLOBAL OPTIONS] COMMAND [ARGUMENTS] [OPTIONS]
```

Running `profiledock` with no command opens a full-screen interactive shell (see the getting-started guide) when stdout is a terminal, the `interactive` extra is installed (`pip install "profiledock[interactive]"`), and `--non-interactive`/`PROFILEDOCK_NON_INTERACTIVE` are not set. Otherwise it prints the usage summary with exit code 2. Press `q` to leave the shell; `Esc` steps back from forms and result views.

Global options must appear before the command:

| Option | Meaning |
|---|---|
| `--data-root PATH` | Override the application-data root for this command. |
| `--verbose`, `-v` | Enable verbose and trace logging behavior. |
| `--log-level LEVEL` | Set the log threshold: `DEBUG`, `INFO`, `WARNING`, or `ERROR`. Invalid values fail with a usage error. |
| `--non-interactive` | Prohibit prompts and fail when required input is missing. |
| `--version`, `-V` | Print the installed ProfileDock version and exit. |
| `--help` | Show help. |

Profile arguments shown as `<profile>` resolve by exact case-sensitive ID, unique case-sensitive ID prefix, then exact case-sensitive name.

## `create`

```text
profiledock create NAME [--engine manual|direct|playwright]
```

Creates profile metadata and `profiles/<id>/browser-data`. `--engine`/`-e` sets the profile engine; omitting it leaves the metadata value nullable and uses normal engine precedence.

```bash
profiledock create "Personal"
profiledock create "Work" --engine playwright
```

## `list`

```text
profiledock list [--json]
```

Lists every profile with ID, name, effective engine, and runtime status. Empty human output says no profiles were found. JSON `data` is always an array.

## `show`

```text
profiledock show PROFILE [--json]
```

Shows identity, effective engine, status, timestamps, data directory, and launch configuration when present. When the profile is running it also reports live CPU %, resident memory (RSS), and process count; stopped profiles report the disk footprint breakdown (browser data, cache, cookies, logs). With `--json`, a `metrics` object is always included in `data` (`live` is `null` when not running) and is described in the [JSON output reference](json-output.md).

## `rename`

```text
profiledock rename PROFILE NEW_NAME
```

Renames metadata without changing the profile ID, browser-data directory, or browser session.

## `set-engine`

```text
profiledock set-engine PROFILE manual|direct|playwright
```

Updates the profile-level engine. A launch-config engine can still override it.

## `tags`

```text
profiledock tags PROFILE [TAG ...] [--clear]
```

Sets a profile's fleet tags, replacing the current list. Tags are normalized
(no spaces, deduplicated, order preserved). Supply one or more tags, or use
`--clear` to remove all tags. `--clear` cannot be combined with tags.

Examples:

```bash
profiledock tags Work fleet core
profiledock tags Work --clear
```

## `proxy-test`

```text
profiledock proxy-test [PROFILE] [--proxy URL] [--timeout SECONDS] [--write]
```

Tests proxy egress: resolves the exit IP through the proxy itself, reports
latency, and shows the IANA timezone the IP belongs to. It supports HTTP(S)
proxies; SOCKS5 testing is not available through this command. With a PROFILE,
the stored preset proxy is used unless `--proxy` overrides it. `--write` saves
the suggested timezone (and locale when the geo service provides one) into the
profile's launch config, keeping the browser clock aligned with the exit IP.
The lookup calls `ipapi.co` through the proxy, so that service receives the
proxy exit IP and request metadata.

Examples:

```bash
profiledock proxy-test Work
profiledock proxy-test --proxy http://user:pass@proxy.example.com:8080
profiledock proxy-test Work --write
```

## `config show`

```text
profiledock config show PROFILE [--json]
```

Shows the profile's launch preset. JSON uses launch-configuration schema version 2; a stored proxy is redacted to `user:***@host` when it contains credentials.

## `config set`

```text
profiledock config set PROFILE SETTING VALUE
```

Supported settings:

| Setting | Value |
|---|---|
| `default-tabs` | Positive integer. |
| `engine` | `manual`, `direct` or `playwright`. |
| `browser` | Supported browser name or executable path. |
| `window-size` | `WIDTHxHEIGHT`, each at least 100. |
| `proxy` | `http://`, `https://`, or `socks5://` URL; `user:pass@host:port` credentials are supported for http/https only (`none` clears it). |
| `user-agent` | Non-empty user-agent string (max 512 characters). |
| `locale` | Locale tag such as `en` or `en-GB`. |
| `timezone` | IANA timezone name such as `Europe/Berlin`, validated against the installed timezone database. Unknown names are rejected when presets are saved or loaded. |

Examples:

```bash
profiledock config set Work default-tabs 4
profiledock config set Work engine playwright
profiledock config set Work browser chromium
profiledock config set Work window-size 1440x900
profiledock config set Work proxy socks5://127.0.0.1:9050
profiledock config set Work locale en-GB
profiledock config set Work timezone Europe/Berlin
profiledock config set Work proxy none
```

## `config add-url`

```text
profiledock config add-url PROFILE URL
```

Validates and appends a start URL if it is not already stored.

## `config remove-url`

```text
profiledock config remove-url PROFILE URL
```

Removes a stored start URL. The URL must match the stored normalized value.

## `config reset`

```text
profiledock config reset PROFILE
```

Clears the complete launch preset and restores inherited/default launch behavior.

## `mcp`

```text
profiledock mcp serve [--http] [--host HOST] [--port PORT] [--token TOKEN] [--allow-remote] [--allow-origin ORIGIN]...
```

Serves ProfileDock's persistent browser sessions to AI agents over stdio (the
default) or Streamable HTTP (`--http`) using the MCP protocol. Supported
protocol versions are `2024-11-05`, `2025-03-26`, and `2025-06-18`:
`initialize` echoes a client-proposed supported version and downgrades unknown
or future versions to `2025-06-18` per the MCP negotiation rules. Configure a
stdio client's executable as
`profiledock` and its arguments as `["--data-root", "/absolute/data/root", "mcp", "serve"]`.
The stdio transport uses newline-delimited JSON-RPC 2.0; Content-Length
framing is not supported. It handles `initialize`, `ping`, `tools/list`, and
`tools/call`. Notifications (including `notifications/cancelled`) produce no
response. Tool results carry both a `structuredContent` object and MCP text
content blocks (capture tools additionally embed a native image or resource
block); execution failures set `isError: true` and omit `structuredContent`.
Every tool declares MCP annotations (`readOnlyHint`, `destructiveHint`) for
client approval UX. All current tools advertise `readOnlyHint: false` and
`destructiveHint: true`: even report-only tools can migrate legacy metadata and
replace its backup during profile resolution. Browser and status tools also cover
auto-start, navigation, runtime cleanup, and page or session mutation; see the
[tool annotation audit](mcp-compatibility.md#tool-side-effects-and-annotations).
Annotations are advisory and do not enforce approval or restrict execution. Invalid
parameters return `-32602`, malformed JSON returns `-32700`, and the loop
continues. Requests are limited to 10 MiB of UTF-8 JSON, including the envelope
and arguments. The stdio LF or CRLF delimiter is excluded from that budget.
Oversized lines return `-32600`; the complete line is discarded and the server
continues with the next request. No MCP SDK dependency is required.

### HTTP transport

With `--http`, the same JSON-RPC surface is served at `/mcp` using the
request/response subset of the MCP Streamable HTTP transport (no SSE stream;
GET answers 405). POSTed JSON-RPC yields `200` with a JSON-RPC response,
`202` for notifications (empty body), `400` with a JSON-RPC error envelope
for parse/parameter errors, and `401`/`406`/`413`/`415` for transport-level
rejections. Bodies share the 10 MiB UTF-8 request limit. An oversized body returns
HTTP `413` with a JSON-RPC `-32600` error; the server keeps serving later requests.

Controller command packets use the same 10 MiB JSON budget, including their
authentication and command envelope. ProfileDock validates the encoded packet
before starting a browser or connecting to Direct automation. Unicode is encoded
as UTF-8 rather than expanded into ASCII escapes. Limits apply to the complete
encoded request, so raw cookie values alone do not determine the request size.
Controllers already running from an older release keep their older limits;
close and relaunch those profiles after upgrading to use larger requests.

- A bearer token is required on every request (`Authorization: Bearer <token>`).
  Supply it with `--token`; when omitted, a cryptographically random token is
  generated and printed once at startup. It is mandatory even on loopback.
- The server binds `127.0.0.1` by default. Any non-loopback `--host` requires
  `--allow-remote`, and browser `Origin` headers are then refused unless an
  origin allowlist is configured; local agents that send no `Origin` header
  are unaffected.
- stdio behavior is unchanged, and both transports share one dispatcher.
- HTTP requests retain the server's selected `--data-root`. The transport is
  plain HTTP: for remote use, protect the connection with a trusted TLS proxy
  or encrypted tunnel. Configure the allowlist with `--allow-origin <origin>`
  (repeatable, exact-match, requires `--allow-remote`); on loopback, requests
  carrying an Origin header are refused regardless.

`profile_cookies_get` redacts cookie values by default. Supplying
`redact_values: false` returns values only in a text content block and excludes
them from `structuredContent`; clients must treat that block as credential material.

See [MCP management](../guides/manual-mode.md) for the six new management tools. Existing tools include `profile_list`, `profile_launch`, `profile_read_state`, `profile_navigate`,
`profile_get_snapshot` (deterministic `@eN` accessibility refs, pre-order
numbering, 12-deep / 200-node caps), `profile_interact` (click/fill/press/
select against a snapshot ref), `profile_eval` (deadline-wrapped like the CLI),
`profile_close`, plus the session-management surface: `profile_cookies_get`
(values redacted unless `redact_values` is false), `profile_cookies_set`,
`profile_cookies_delete`, `profile_tabs`, `profile_open_tab`,
`profile_close_tab`, `profile_screenshot` (returns a base64 PNG image content
block), `profile_pdf` (returns a base64 PDF resource block; requires headless),
`profile_coherence` (read-only egress/identity score), and
`profile_config_get` / `profile_config_set` (preset read; writes limited to
`default-tabs`, `proxy`, `user-agent`, `locale`, `timezone`; proxy redacted in
results). `profile_close_tab` requires a non-negative `index`; capture tools use
`tab_index`. Capture results include text metadata followed by a native MCP image
or embedded-resource block. Temporary capture files are removed after reading.
Snapshot refs belong to the most recent snapshot in the selected
tab's main document and retain the actual DOM element, including duplicate names.
Navigation or removing the element invalidates its reference. Request a new
snapshot after navigation or major page changes. Unnamed nodes have no refs.

`profile_launch` accepts a profile selector, optional positive `tabs`, and boolean
`headless`. It uses the configured engine and launch preset; tabs default to the
preset or 1. Headless launch requires Playwright. A running session is attached
without opening extra tabs or changing its settings. `tab_index` defaults to zero.

MCP automation uses the following session policy:

| Tools | Stopped Playwright profile | Running profile |
| --- | --- | --- |
| `profile_navigate`, `profile_read_state`, `profile_get_snapshot`, `profile_eval`, `profile_cookies_get`, `profile_cookies_set`, `profile_cookies_delete`, `profile_open_tab`, `profile_screenshot`, `profile_pdf` | Start headlessly with the saved launch preset | Use the current session |
| `profile_tabs`, `profile_frames`, `profile_close_tab`, `profile_interact` | Require an explicit launch | Use the current session |
| `profile_list` | Reports status; may clean stale runtime state and reap verified orphan browsers | Reports status |
| `profile_config_get`, `profile_config_set`, `profile_coherence` | Do not launch a browser | Do not change the running browser session |

Automatic startup honors engine resolution and all saved browser, tab count,
start URLs, window, proxy, user-agent, locale, and timezone settings. Tabs default
to the preset or 1, as with `profile_launch`; an invalid preset fails before
startup. A stopped Direct profile must be launched explicitly with
`profile_launch`; automation never silently substitutes Playwright. Already-running
Direct and Playwright sessions retain their engine and headed/headless mode.
For PDF output, close a headed session and explicitly relaunch it headlessly.

Explicit `frame_id` on reads, snapshots, navigation, and interactions always
requires an existing session, overriding the automatic-start behavior above.

Starting, closing, and ambiguous/error runtime states are not automatically
restarted. Resolve those states before retrying. A failed startup reports a tool
error without executing the requested operation. If startup succeeds but the
operation fails, the session stays running. `profile_interact` requires a current
snapshot ref, so it never creates a replacement session for an old ref.

For a stopped Playwright profile, call `profile_navigate` with a URL (or configure
start URLs), then `profile_read_state` or `profile_get_snapshot`. Request fresh
snapshot refs before interacting. Auto-started sessions remain active until
explicitly closed; `profile_close` closes an existing session without starting one.

#### MCP navigation and waits

`profile_navigate` loads a required `url` in an existing tab and returns
`status`, the final `url` (after redirects), and `title`. `profile_read_state`
accepts the same optional navigation and wait arguments and returns its usual
Markdown `content` and `links` as well. Both require `profile_id` and accept:

| Argument | Contract |
| --- | --- |
| `tab_index` | Existing zero-based tab, default 0; invalid indices fail without creating a tab. |
| `url` | Non-empty HTTP(S) or `about:` URL; required for `profile_navigate`, optional for reads. |
| `wait_until` | `domcontentloaded` or `load`. Navigation defaults to `domcontentloaded`; without `url`, an explicit value waits on the current document's readiness. |
| `wait_for_selector` | Playwright selector matching exactly one visible element; checked after navigation/readiness. Invalid or ambiguous selectors fail. |
| `timeout_ms` | Integer 1–25,000, default 20,000. One shared budget for ref invalidation, navigation, and readiness/selector waits. Zero never disables the timeout. |

```json
{"profile_id":"work","url":"https://example.com","tab_index":0,"wait_for_selector":"h1","timeout_ms":5000}
```

For a dynamic page already open, omit `url` and use `profile_read_state` with
`wait_for_selector`. A plain read with no wait arguments retains its immediate
read behavior. Load-state waits inspect the current document; they do not wait
for a future navigation. Selector visibility does not promise that all page
data or background requests have finished. Use a selector that represents the
content you need.

Navigation invalidates refs before loading, including same-document fragment
changes. Request `profile_get_snapshot` again before interacting. Waiting
without navigation preserves refs. A timeout or navigation failure returns a
tool error and leaves the existing session running; the page may have changed
already, so inspect it before retrying. No rollback or automatic session
replacement occurs. Startup, controller queueing, and content extraction are
outside the navigation/wait budget.

Restart the MCP server and refresh client tool discovery after upgrading.
Close and relaunch older Playwright sessions to load the new controller code.
Navigation and reads with wait options reject unsupported older controllers
with a relaunch hint, rather than ignoring the requested waits. The Direct
bridge loads the current code for each call. These MCP arguments do not add
new CLI flags or change the CLI JSON contract.

The connected client has authority to read and interact with logged-in pages,
evaluate page JavaScript, and close profiles under the selected data root.
Use a trusted client. Page JavaScript is not a separate security sandbox.
Disconnecting the MCP client leaves browser sessions running; use
`profile_close` or the CLI to close them.

#### MCP frame selection

`profile_frames` lists the selected tab's frame hierarchy. Optional `frame_id`
on `profile_read_state`, `profile_get_snapshot`, `profile_navigate`, and
`profile_interact` scopes the operation to an existing frame. See
[browser frames](browser-frames.md) for schemas, examples, identity lifetime,
limits, and controller compatibility.

#### MCP interaction completion

`profile_interact` still accepts `profile_id`, `action` (`click`, `fill`, `press`,
or `select`), `ref`, optional `value`, and optional `tab_index`. It requires an
existing running session and a fresh snapshot reference. `press` defaults to
`Enter` when `value` is omitted.

Optional completion arguments are:

| Argument | Contract |
| --- | --- |
| `expected_url` | Exact absolute HTTP(S) URL, compared with the browser's URL string. No glob, regex, or automatic normalization; include the trailing slash, encoding, query, and fragment as the browser reports them. |
| `wait_for_selector` | One element that must become visible. Syntax is checked before the action; selectors already matching multiple elements are rejected before acting. A selector that becomes ambiguous afterward fails the outcome wait. |
| `timeout_ms` | Integer 1–25,000, default 20,000 for completion requests. One shared browser-operation budget for selector preflight, resolving the ref, the action, and outcome waits. Zero is invalid. |

Supplying any of these options enables completion handling. With no options,
the existing interaction response and 10-second action timeout are retained.
When both expectations are supplied, the URL is checked first, then selector
visibility, within the remaining budget. These are state conditions: an already
matching URL or visible element can satisfy them immediately. They do not prove
that a server transaction completed or require a new navigation event. Fast
redirects, fragment changes, and History API navigation are supported. Browser
URL changes invalidate old snapshot refs; request a fresh snapshot before the
next action. A failed wait never creates or switches tabs, closes the browser,
rolls back the action, or automatically retries it.

```json
{"profile_id":"work","action":"click","ref":"@e3","expected_url":"https://example.com/done","wait_for_selector":"#confirmation","timeout_ms":5000}
```

Successful completion returns `status`, `action`, `ref`, `phase: "completed"`,
and `action_attempted: true`. Execution errors retain MCP `isError: true` and
include `status`, `message`, `phase`, and `action_attempted` in `structuredContent`:

| Phase | `action_attempted` | Meaning |
| --- | --- | --- |
| `pre_action` | `false` | The action was not dispatched, for example because the ref is stale, selector is invalid, tab/session is unavailable, or controller lacks support. |
| `action` | `true` | The browser action method was invoked but failed or timed out. Its effects are uncertain. |
| `wait` | `true` | The action method returned, but an expected outcome failed or timed out. The action may already have taken effect. |
| `transport` | `null` | Communication failed after sending began, or the controller returned an unclassified response. Whether the action occurred is unknown. |

Invalid MCP arguments fail with `-32602` before profile resolution and do not
dispatch an action. A completion request uses a distinct controller command;
older controllers reject it before acting and require closing and relaunching
the profile. Refresh MCP discovery after upgrading. Diagnostics omit supplied
URLs, selectors, and input values. Connection setup and cleanup are outside the
browser-operation budget; a caller transport timeout is not proof of cancellation.
Inspect current page or server state before deciding what to do after an
uncertain result. Never automatically repeat a submission.

#### Per-interaction dialog policy

`profile_interact` accepts these additional optional arguments:

| Argument | Contract |
| --- | --- |
| `dialog_action` | `accept` or `dismiss`. Applies to every alert, confirm, or prompt in the selected tab while this interaction is running. There is no message or text matching. |
| `dialog_prompt_text` | Optional string, at most 4096 characters, allowed only with `accept`. Used for prompts only; an empty string clears the input. If omitted, the prompt's existing default text is preserved. |
| `dialog_max_count` | Integer 1–10, default 3. Maximum dialogs handled under the requested policy. An additional dialog fails the interaction and triggers recovery. |

`dialog_prompt_text` and `dialog_max_count` require `dialog_action`. The policy is
installed before executing the action, including synchronous dialogs. It remains
active during requested URL and selector waits, within the same timeout budget,
then its listener is removed. It does not wait for a dialog that has not appeared
by completion. Later dialogs use normal browser/Playwright behavior. With no
policy, the existing commands and behavior are retained. Normal Playwright
behavior dismisses alerts, confirms, and prompts automatically when no listener
is present; external automation clients can install their own handlers.
The policy covers all dialogs in that tab during its active window, including
background scripts. ProfileDock serializes Direct CDP requests per running
profile because each connection attaches to all its tabs. An interaction that
times out acquiring this lock reports `pre_action` and `action_attempted: false`.
External DevTools clients can still interfere with the browser's dialog handling.

```json
{"profile_id":"work","action":"click","ref":"@e3","dialog_action":"accept","dialog_prompt_text":"Example","dialog_max_count":2,"wait_for_selector":"#done","timeout_ms":10000}
```

Dialog requests use a distinct `interact_dialog` controller command. Controllers
from older releases reject the request before acting; close and relaunch the
profile and refresh MCP discovery after upgrading. Existing wait-only requests
continue using `interact_wait`.

Once the policy is installed, successful and classified failed requests include
`dialog_report`. Failures before installation and uncertain transport failures
may omit the report:

```json
{"handled":[{"type":"prompt","action":"accept","status":"handled"}],"error":null,"pending":false,"page_closed":false}
```

The report contains at most `dialog_max_count` entries and never includes dialog
messages, default values, or prompt input. `handled` records dialog type,
requested or fallback action, and `handled`/`failed` status. No dialogs is a valid
empty report. Error codes are `limit_exceeded`, `unsupported_type`,
`handling_failed`, `deadline_exceeded`, and `cleanup_failed`. Existing failure
phases and `action_attempted` meanings apply; a dialog error can occur after
the action has already changed state. Unknown transport outcomes may have no
report. No browser action is replayed.

`beforeunload` is excluded from acceptance policies. Within the remaining
budget, the first such confirmation is dismissed to cancel navigation and
reports `unsupported_type` if there was no earlier error. This cancellation
also applies after the report's count limit. Recovery leaves the affected tab
open to preserve its unsaved state if this confirmation was observed. Print
dialogs and operating-system dialogs are outside this feature.

If the count is exceeded, handling leaves a modal open, or listener removal
fails, recovery can close the affected tab without running its before-unload
handler. A confirmed closure reports `page_closed: true`. A failed close
without evidence of an open modal does not set `pending`. If a dialog may remain
open in a tab with iframes, recovery leaves the tab open because forcing it
closed can crash Chromium. See [frame recovery](browser-frames.md#dialogs-and-compatibility).
An overflow modal can remain open until the action reaches its timeout.
Closing the last tab may end the browser session. Relaunch explicitly if necessary.
Listing Direct-engine tabs after recovery does not create a replacement tab.
An explicit `profile_open_tab` creates one page when the Direct session has none.
Snapshot refs from a closed tab are invalid, and remaining tab indices may shift.
A `pending: true` report asks the caller to dismiss a potentially open dialog
manually. A `cleanup_failed` report with the tab still open asks the caller to
relaunch the profile because listener removal could not be confirmed.

### Resources and prompts

The server advertises `resources` and `prompts` capabilities. Resource
templates (read with `resources/read`) all return JSON:

- `profiledock://profiles/{profile_id}/status` — identity, effective engine, runtime status.
- `profiledock://profiles/{profile_id}/cookies-summary` — cookie names and scope, values always redacted; a stopped profile reports an explicit empty state because cookie names are only observable through a live session.
- `profiledock://profiles/{profile_id}/coherence-report` — the coherence score with per-deduction reasons (no network access for socks5 proxies; see the `coherence` command).

Prompt templates (retrieved with `prompts/get`) provide onboarding
workflows: `login-and-persist` (launch, operator login, verify cookies
landed), `verify-coherence` (audit and explain deductions), and
`fleet-sweep` (summarize the state of every profile). Both `resources/list`
and `prompts/list` expose the catalogs; unknown URIs, kinds, or prompt names
return `-32602`.

### `mcp doctor`

```text
profiledock mcp doctor [--json]
```

Verifies the MCP setup without launching a browser: protocol negotiation,
tool/resource/prompt discovery, a real stdio roundtrip (bytes through the
server framing), and an HTTP-transport ping on an ephemeral loopback port.
JSON output includes client `setup` snippets for both transports; human
output prints each check and the same setup lines. Exits non-zero when any
check fails.

## `status`

```text
profiledock status [PROFILE] [--watch] [--interval SECONDS] [--json] [--metrics]
```

Options:

| Option | Meaning |
|---|---|
| `--watch`, `-w` | Continuously poll and display live status. |
| `--interval SECONDS`, `-i SECONDS` | Polling interval in seconds when using `--watch` (default: 1.0). |
| `--json` | Emit versioned JSON output. |
| `--metrics`, `-m` | Include per-profile resource metrics: process-tree CPU %, resident memory (RSS), process count, active tabs, and disk footprint. |

Without a selector, reports every profile. With a selector, reports one. Status values include `stopped`, `starting`, `running`, `closing`, `crashed`, `stale`, and `error` where applicable. JSON `data` remains an array in both forms and exposes the effective engine. With `--metrics`, each item gains a `metrics` object shaped like the `show` metrics payload (JSON output reference) and human output appends `CPU%`, `RSS`, `PROCS`, `TABS`, and `DISK` columns. Default output (without `--metrics`) is unchanged.

## `launch`

```text
profiledock launch [PROFILE] [OPTIONS] [--tag TAG | --all] [--json]
```

Options:

| Option | Meaning |
|---|---|
| `--tabs N`, `-t N` | Number of tabs or pages, at least 1. |
| `--tag TAG` | Launch every profile carrying this tag, one after another. |
| `--all`, `-a` | Launch every profile, one after another. |
| `--json` | Emit JSON for batch launches or a single launch preview. |
| `--engine VALUE`, `-e VALUE` | One-launch `manual`, `direct` or `playwright` override. |
| `--browser VALUE`, `-b VALUE` | Browser name or executable path. |
| `--url URL`, `-u URL` | Start URL; repeat for multiple pages. |
| `--headless` | Run a Playwright browser in the background without a visible window. |
| `--wait-timeout SECONDS` | Seconds to wait for the browser and controller to become fully ready (default: 30). |
| `--proxy URL` | Proxy for this launch: `http://`, `https://`, or `socks5://`, optionally `user:pass@host:port`. Overrides the stored preset. Requires the Playwright engine when credentials are present. |
| `--user-agent STRING` | Custom user agent; overrides the stored preset. |
| `--locale TAG` | Browser locale such as `en-GB`; overrides the stored preset. |
| `--timezone ZONE` | IANA timezone such as `Europe/Berlin`; overrides the stored preset. |

Proxy strings with embedded credentials are accepted by the Playwright engine and are always redacted to `user:***@host` in `show`, `config show`, and logs. The Direct engine supports only credentialess proxies via `--proxy-server`.

Playwright launches open a visible Chromium window by default; pass `--headless` for a background Playwright launch. The Direct engine does not accept `--headless`. A Direct launch must record a valid browser process creation time before reporting success; it stops its owned child if that identity cannot be recorded. Runtime artifacts are removed after successful startup rollback, while a cleanup failure retains the runtime guard for manual review. When no tab count or preset exists, interactive mode prompts. Non-interactive mode requires `--tabs`. Start URLs cannot outnumber tabs. Duplicate launch is refused while the profile is starting or already running. Launch writes runtime state outside `browser-data` and records the launch timestamp after success.

Batch mode (`--tag TAG` or `--all`) launches each matching profile in metadata order with the same per-launch overrides (`--tabs`, `--engine`, `--url`, identity presets apply to every profile). A per-profile failure is reported and never aborts the rest of the batch; the command prints one line per profile plus a `N started, M failed` summary, or a per-profile outcome array with `--json`. Specify exactly one profile selector: a profile, `--tag`, or `--all`. For a single profile, use `--dry-run --json` for a redacted launch preview. Tag with `profiledock tags PROFILE TAG...`.

Manual only tracks the browser process. Direct endpoint readiness is separate. Playwright checks its controller and browser process. In all modes, start URLs may still be loading. Slow start URLs do not delay readiness probes. Automation commands that start a stopped profile reuse its saved proxy, user-agent, locale, and timezone in both the CLI and interactive interface.

Automation commands (read, eval, screenshot, pdf, cookies, tabs) are available on Direct and Playwright. Manual rejects page calls. A direct-engine launch publishes an ephemeral loopback DevTools endpoint and records it in the runtime state; the automation commands connect over it on demand. A direct launch where Chromium does not publish the endpoint (older browser variants that refuse the flag) remains a valid running session, but its automation commands fail with a relaunch hint. Direct-engine profiles are never silently auto-started for automation; launch them explicitly first.

## `close`

```text
profiledock close PROFILE [--timeout SECONDS]
profiledock close --all [--timeout SECONDS]
```

Requests graceful Playwright context shutdown or safely terminates the verified Direct browser process. `--timeout SECONDS` bounds how long the command waits for the browser and controller to terminate and for persistent data to flush (default: 15). The command returns only after the state file is removed and the recorded browser process has exited; a stuck browser is terminated only when its recorded process identity matches. Crashed runtime state is recovered automatically, and a browser process is never signalled unless its identity matches the recorded process. Missing, stale, malformed, or unverifiable state is handled conservatively.

Saved-PID termination requires an exact creation-time match and rechecks identity before forceful escalation. Unverified Direct records and unverifiable Playwright orphan browsers retain their runtime state and block destructive profile changes. See [process identity troubleshooting](../guides/operations.md#browser-process-identity-cannot-be-verified) before manually removing ambiguous state.

With `--all`/`-a`, every profile is closed in turn and already-stopped profiles are counted rather than treated as errors. Specify either one profile or `--all`, not both.

## `delete`

```text
profiledock delete PROFILE [--yes] [--dry-run [--json]]
```

Deletes metadata and the profile's managed browser-data directory. Running profiles must be closed. Without `--yes`/`-y`, ProfileDock confirms interactively. Declining aborts with exit code 1 and leaves data unchanged. Non-interactive mode requires `--yes`.

`--dry-run` previews paths, metadata removal, and runtime blockers without
confirmation or changes. `--json` is supported only with `--dry-run` for delete.
See the [preview contract](../guides/data-management.md#preview-changes).

## `coherence`

```text
profiledock coherence PROFILE [--timeout SECONDS] [--fix] [--json]
```

Audits a profile's egress/identity coherence: resolves the configured proxy exit IP through geolocation providers (ipapi.co, ipinfo.io, api.myip.com, with automatic fallback) and cross-checks the detected timezone and country against the profile's preset. Without a proxy the result is NOT_APPLICABLE. Check `verification_status` and `verified_score` in JSON. Legacy fields describe preset deductions only.

Deductions and penalties: `egress_unreachable` -50 (all providers failed), `timezone_mismatch` -30 (egress timezone differs from the preset), `timezone_unset` -15 (proxy configured without a timezone), `locale_mismatch` -15 (preset locale region contradicts the egress country), `socks5_unverified` -10 (socks5 proxies are accepted at launch but cannot be probed live by this checker, so the exit IP is unverified). A provider that cannot report a timezone triggers no penalty — only the preset is judged. `is_coherent` is false when any of the first four deductions apply; `socks5_unverified` alone is advisory. Exits non-zero when the profile is incoherent.

With `--fix`, aligns the preset with the verified egress: writes changed timezone and provider-suggested locale values when available. Then re-scores the same egress observation without another network request. An unchanged preset reports `fix_applied: false`. Language-only locales have no region to compare. `--timeout SECONDS` must be finite and positive and bounds each provider attempt (default 15). This command contacts third-party geolocation services through the configured proxy; scoring is a preset comparison, not proof of anonymity or browser fingerprint consistency.

## `doctor`

```text
profiledock doctor [OPTIONS]
```

Options:

| Option | Meaning |
|---|---|
| `--repair` | Perform supported safe repairs. |
| `--reattach-orphans` | With `--repair`, reattach safe orphan profile directories. |
| `--recreate-missing` | With `--repair`, recreate missing empty browser-data directories. |
| `--yes`, `-y` | Skip repair confirmation where supported. |
| `--json` | Emit a versioned diagnostic report. |
| `--strict` | Exit non-zero when any check reports a warning, not only failures. |

Checks Python, storage, metadata, browser availability, runtime state, directories, orphan data, version consistency, free disk space on the data root, metadata-lock availability, and proxy/timezone coherence of profile presets. Repairs include stale-state cleanup (including unreadable running-state files), temporary-operation cleanup, valid metadata recovery (the unreadable primary is preserved under a diagnostic name before recovery), legacy metadata migration, and explicitly requested directory repairs. Active or ambiguous profile state blocks unsafe mutation; a requested repair that cannot complete is reported as a failed repair instead of being silently skipped. Requesting `--recreate-missing` or `--reattach-orphans` with `--json` without `--yes` fails on stderr instead of prompting; supply `--yes` for automated runs.

Restore quarantines (`profiles/.quarantine_*`) and staged deletions (`profiles/.deleting-*`) are preserved for manual recovery review. Doctor reports them with the `recoverable_profile_data` warning and never removes them automatically, including with `--repair --yes`. `--recreate-missing` refuses to create an empty directory for a profile with matching preserved data. See [Recovery](../guides/data-management.md#recovery) before moving or removing these entries.

## `migrate`

```text
profiledock migrate --from-project PATH [OPTIONS]
```

Options:

| Option | Meaning |
|---|---|
| `--from-project PATH` | Required legacy project-local source. |
| `--remove-source` | Remove migrated source data after successful migration. |
| `--yes`, `-y` | Confirm source removal. |
| `--json` | Emit a versioned migration report. |
| `--dry-run` | Preview copying, conflicts, skips, and optional source removal without changes or confirmation. |

Detects legacy `profiles.json` and `profiles/`, validates metadata and paths, refuses active profiles, checks ID and name conflicts, copies into temporary destinations, verifies content, updates destination metadata after copying, and rolls back incomplete destination changes. IDs and timestamps are preserved. Source data stays unchanged unless both `--remove-source` and confirmation are supplied. Repeated migration is idempotent.

Execution JSON success reports use stdout. Execution JSON failure reports use stderr and leave stdout empty. Executing `--remove-source --json` requires `--yes` and never prompts. Dry-run plans use stdout whether ready (exit 0) or blocked (exit 1); they never require `--yes`. See the [preview contract](../guides/data-management.md#preview-changes).

## `backup`

```text
profiledock backup PROFILE --output ARCHIVE [--force] [--exclude-cache] [--passphrase PASSPHRASE] [--json] [--dry-run]
profiledock backup --all --output ARCHIVE [--force] [--exclude-cache] [--passphrase PASSPHRASE] [--json] [--dry-run]
```

Options are `--all`/`-a`, required `--output`/`-o`, `--force`/`-f`, `--exclude-cache`/`-C`, optional `--passphrase`, and `--json`. Specify either one profile or `--all`, not both. Every selected profile must be stopped. Pass `--exclude-cache`/`-C` to skip transient Chromium caches and optimize archive size.

The command creates a versioned `.tar.gz` archive with metadata, engine and launch configuration, file sizes, and SHA-256 checksums. Runtime files, logs, links, junctions, and temporary files are excluded or rejected. Output is staged and verified before atomic replacement. Existing output requires `--force`.

Without `--force`, publication refuses an output created by another writer
during archiving, including a file created after the final validation check.
The destination filesystem must support exclusive publication; unsupported
operations fail without replacing the destination. A cleanup failure after
publication reports that the archive exists and identifies its staging file.

`--dry-run` inventories profiles and estimated file sizes, checks runtime and
output conflicts, and reports whether the output would be replaced. It does
not create the archive or its parent directory. Even with `--force`, output
cannot replace the metadata backup or target managed profile, metadata,
runtime, or log directories. See the [preview contract](../guides/data-management.md#preview-changes).

With `--passphrase`, the archive is wrapped in an AES-256-GCM envelope (PBKDF2-HMAC-SHA256, 600,000 iterations) and requires the `cryptography` extra (`pip install profiledock[encryption]`). When `--passphrase` is omitted, the `PROFILEDOCK_BACKUP_PASSPHRASE` environment variable is honored if set. Unencrypted archives remain the default.

## `restore`

```text
profiledock restore ARCHIVE [--force] [--passphrase PASSPHRASE] [--json] [--dry-run]
```

Validates archive type, paths, member count, expanded size, manifest schema, IDs, metadata, totals, sizes, and checksums before committing. Encrypted archives are detected automatically by their header and decrypted with `--passphrase` (or `PROFILEDOCK_BACKUP_PASSPHRASE`). Conflicting IDs or names are refused unless the supported conflict can be replaced with `--force`; active profiles are never overwritten. Extraction and metadata update are transactional.

`--dry-run` verifies the complete archive without extraction and reports
restore, replacement, or skip actions and blockers. Replacing a directory
without metadata requires `--force`; conflicting names with another ID and
active/ambiguous profiles remain blocked. See the
[preview contract](../guides/data-management.md#preview-changes).

## `verify`

```text
profiledock verify ARCHIVE [--passphrase PASSPHRASE] [--json]
```

Validates a backup archive without restoring it: manifest schema, totals, member paths and sizes, then every file's SHA-256 against the manifest. Encrypted archives require `--passphrase` (or `PROFILEDOCK_BACKUP_PASSPHRASE`) and are verified after decryption in memory. Nothing is written to any data root. Exits non-zero and lists failing members when a checksum fails; otherwise prints `All checksums verified.`

## `logs`

```text
profiledock logs [PROFILE] [--last N] [--json]
```

Reads structured local logs, optionally filtered by resolved profile ID. `--last`/`-n` limits the newest entries and must be a positive integer. Sensitive controller tokens and known secrets are redacted before logging.

## `tabs`

```text
profiledock tabs PROFILE [--json]
```

List open browser tabs, page titles, and active URLs for a running Playwright session. This command does not auto-start a stopped profile.

## `open-tab`

```text
profiledock open-tab PROFILE [URL] [--json]
```

Opens a new tab dynamically in a Playwright browser session without restarting it. If the profile is stopped, ProfileDock starts a headless Playwright controller that remains active until `profiledock close PROFILE` is run.

## `close-tab`

```text
profiledock close-tab PROFILE INDEX [--json]
```

Closes a specific tab index in an active Playwright browser session. Closing the final tab ends the headless controller; use `open-tab` to create a replacement session.

## `read`

```text
profiledock read PROFILE [URL] [--tab N] [--json]
```

Reads page content as formatted Markdown in the terminal using the profile's persistent authenticated session. A stopped profile is started headlessly and remains active until explicitly closed.

## `shot`

```text
profiledock shot PROFILE [URL] [--output FILE] [--tab N] [--full-page] [--json]
```

Captures a PNG screenshot of a page through the profile's persistent browser session. A stopped profile is started headlessly and remains active. `--output` chooses the destination file (default `./<profile>-<timestamp>.png`); `--full-page` captures the entire scrollable page instead of the current viewport. The output path must be a `.png` file in an existing directory and cannot be inside `browser-data`; nothing is captured until navigation succeeds, so a failed navigation writes no file.

## `pdf`

```text
profiledock pdf PROFILE [URL] [--output FILE] [--tab N] [--json]
```

Exports the page as a PDF through the profile's persistent browser session. A stopped profile is started headlessly and remains active. PDF rendering requires a headless Chromium session: if the profile is running headed, the command fails with a clear message advising a close-and-retry. `--output` chooses the destination file (default `./<profile>-<timestamp>.pdf`) and cannot be inside `browser-data`.

## `eval`

```text
profiledock eval PROFILE SCRIPT [--tab N] [--json]
```

Evaluates a JavaScript expression in the active page context and prints the serialized result. This intentionally runs arbitrary browser-side JavaScript with the selected profile's page privileges; use only expressions you trust. Evaluation is terminated after 10 seconds. A stopped profile is started headlessly and remains active until explicitly closed.

## `cookies`

```text
profiledock cookies PROFILE [--output FILE] [--url URL] [--domain DOMAIN] [--session-only] [--redact-values] [--format json|netscape] [--load FILE] [--clear] [--json]
```

Exports live session cookies directly from browser RAM, bypassing SQLite filesystem locks, or imports a saved cookie jar with `--load`. Cookie output is sensitive authentication material. File output uses a private atomic write (0600) and refuses links or non-file targets. A stopped profile is started headlessly and remains active until explicitly closed.

Filters (export): `--url` forwards full URL filters (scheme required) to the browser; bare domains are rejected client-side — use `--domain` for domain-scoped filtering. `--domain` (repeatable) keeps cookies whose domain equals the filter or is a subdomain of it. `--session-only` drops persistent cookies (those with an expiry timestamp), keeping current-session credentials only. Filters compose. An explicit empty `--url` list exports nothing rather than everything. Human output includes a per-domain count summary.

Formats (export): `--format json` (default) writes a Playwright-shaped JSON array; `--format netscape` writes a classic `cookies.txt` file compatible with curl, yt-dlp, and other ecosystem tools.

Redaction (export): `--redact-values` replaces every cookie value with an empty string for a metadata-only preview. Redacted files retain valid cookie syntax but cannot restore the original credentials; importing them can replace existing values with empty strings.

Import (`--load FILE`): accepts a JSON array produced by `--output` or a Netscape `cookies.txt` file (auto-detected). Netscape expiry `0` maps to a session cookie; host-only scope and the `#HttpOnly_` prefix are preserved. File parsing finishes before cookies are sent to the browser. Browser-side failures are reported, but import does not provide transactional rollback of the live cookie jar. Save an export before replacing important cookies. `--load` is mutually exclusive with `--output` and export filters.

Delete (`--clear`): removes matching live cookies via CDP `Network.deleteCookies`
without restarting Chromium. Chromium may persist these changes to disk.
With no filters, deletes the current jar. `--url` selects cookies applicable to
that URL using Chromium's matching rules; `--domain` matches an exact domain or
subdomain. Combined filters intersect. No matches is a successful no-op.
Cookie names, exact stored domains, and paths are preserved when selecting
deletion targets. Partitioned-cookie deletion is refused before any deletion.
`--clear` conflicts with `--load`, `--output`, `--session-only`,
`--redact-values`, and non-JSON `--format` values.
Human output reports the deletion count and remaining jar size; `--json`
emits `{"deleted": N, "total_cookies": M}` in the normal CLI envelope.
When both input and output are terminals, a matching `--clear` asks for
confirmation unless JSON or non-interactive mode is selected. Declining
leaves the cookies intact. Reading the selection may already have started a
stopped Playwright profile. A changed profile or session requires a fresh
review. Textual confirms the selected domains or requires typing DELETE ALL.

For scripts, `--clear` remains the explicit destructive request. Piping input
alone never initiates deletion. Omit unused MCP filters. Supplying an empty
`entries` or `urls` array to `profile_cookies_delete` is rejected before
browser dispatch. For URL-only deletion pass just `urls`. Requiring a new
confirmation flag for unattended clears would break existing scripts such as
`profiledock cookies Work --clear --json` and is deferred.

Export a backup first: deletion is not transactional and a browser error can
leave a partially deleted jar.

## `top`

```text
profiledock top [PROFILE] [--watch] [--interval SECONDS] [--json]
```

Live resource monitor (like `docker stats`): reports each profile's process-tree CPU %, resident memory (RSS), process count, active tabs, and total disk footprint. Running profiles report live telemetry measured over a short sampling window; stopped profiles report their disk footprint with `-` for live columns.

Options:

| Option | Meaning |
|---|---|
| `--watch`, `-w` | Continuously refresh until Ctrl+C. Defaults to on when stdout is a TTY and off when piped (also disabled by `--non-interactive`). |
| `--interval SECONDS`, `-i SECONDS` | Refresh interval in seconds (default: 1.0). |
| `--json` | Emit versioned JSON telemetry. In `--watch --json` mode a compact JSON snapshot is printed per refresh for streaming ingestion. |

```bash
profiledock top
profiledock top Personal --json
profiledock top --watch --interval 2
```

JSON `data` is an object with `interval_seconds`, `watch`, and a `profiles` array; each row carries `profile_id`, `name`, `engine`, `status`, `cpu_percent`, `memory_rss_bytes`, `process_count`, `tab_count`, and `disk_total_bytes`. A non-running profile reports `null` for the live metrics.

## Exit codes, streams, and errors

| Code | Meaning |
|---|---|
| `0` | Success. |
| `1` | Operational, validation, confirmation, storage, security, profile, or browser error. |
| `2` | CLI syntax or usage error. |

Human and JSON success output use stdout. Operational errors use stderr. Errors begin `Error [category]:`, and actionable failures add a `Next steps:` line on stderr suggesting the recovery command (for example, running `profiledock list` after an unknown profile). Stable categories and JSON guarantees are defined in the [CLI contract](cli-contract.md), with every payload described in the [JSON output reference](json-output.md).

## Terminal adaptation

Interactive terminals receive color and Unicode status symbols (`✓`/`!`/`✗`) on doctor checks and results; consoles or pipes that cannot render them automatically fall back to plain ASCII markers (`[ok]`/`!`/`x`). Color is disabled by `NO_COLOR`, `TERM=dumb`, non-TTY output, or `PROFILEDOCK_COLOR=never`; it can be forced in scripts with `PROFILEDOCK_COLOR=always`. Machine JSON output never contains ANSI escapes or symbols.

## `capabilities`

Run `profiledock capabilities PROFILE [--json]` to compare the live engine and
the next launch preset. The supported map lists engine features. The
capabilities map gates page features on local endpoint readiness. A probe
does not open a tab or guarantee that a particular page operation will work.

## `browsers`

Run `profiledock browsers [--json]` to list installed system browser paths.
A missing path is null. Discovery does not execute the files.
