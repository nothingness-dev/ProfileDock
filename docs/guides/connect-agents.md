# Connecting AI agents to ProfileDock

ProfileDock exposes its browser sessions to any MCP-compatible client — Claude
Code, Claude Desktop, Cursor, Windsurf, Cline, or a custom agent. The client
and the LLM provider behind it do not matter: everything speaks the standard
Model Context Protocol.

## Verify your setup first

```bash
profiledock mcp doctor
```

Six checks run against the real server: protocol negotiation, tool/resource/
prompt discovery, a stdio roundtrip, and an HTTP transport ping. All should
say `ok` before you configure a client.

## stdio transport (recommended for local clients)

Point the client at the `profiledock` executable with `mcp serve`:

| Client | Where to configure |
|---|---|
| Claude Code | `claude mcp add profiledock -- profiledock --data-root <root> mcp serve` |
| Claude Desktop | `claude_desktop_config.json` → `mcpServers` |
| Cursor / Windsurf / Cline | MCP servers settings panel |

```json
{
  "mcpServers": {
    "profiledock": {
      "command": "C:\\path\\to\\profiledock.exe",
      "args": ["--data-root", "C:\\absolute\\data\\root", "mcp", "serve"]
    }
  }
}
```

- Use the absolute data root — the agent sees exactly the profiles under it.
- `--verbose` before `mcp` for server-side logging while debugging.
- The client launches and terminates the server per session; no daemon.

## HTTP transport (remote or sandboxed agents)

```bash
profiledock mcp serve --http --port 8765
```

- A bearer token is required on every request. Supply `--token <token>` or
  omit it to have one generated and printed to stderr once.
- The server binds `127.0.0.1` by default. For a remote agent use
  `--host 0.0.0.0 --allow-remote` and put TLS in front of it. Browser
  origins (e.g. browser-based MCP clients) are refused by default; admit
  specific ones with `--allow-origin <origin>` (repeatable), which requires
  `--allow-remote` — for example `--allow-origin http://localhost:6274`
  for the MCP Inspector. Agents and CLIs send no Origin header and are
  unaffected.
- Client config: point the MCP client at `http://127.0.0.1:8765/mcp` and set
  the header `Authorization: Bearer <token>`.
- Rotate the token by restarting the server with a new `--token`.

## What the agent gets

The server exposes 26 tools. The six [management tools](manual-mode.md)
are `profile_create`, `profile_capabilities`, `profile_launch_preview`,
`profile_metrics`, `profile_backup` and `profile_restore`. Manual permits
lifecycle and configuration management. Page calls return `AUTOMATION_DISABLED`.

The other tools include `profile_list`, `profile_launch`, `profile_frames`, `profile_read_state`, `profile_navigate`,
`profile_get_snapshot` (compact `@eN` accessibility refs the agent clicks
through), `profile_interact`, `profile_eval`, `profile_close`, cookie surgery
(`profile_cookies_get` — values redacted unless explicitly unredacted —
`profile_cookies_set`, `profile_cookies_delete`), tab management
(`profile_tabs`, `profile_open_tab`, `profile_close_tab`), capture
(`profile_screenshot` as an image block, `profile_pdf` as a resource block),
`profile_coherence`, and preset read/write (`profile_config_get`,
`profile_config_set`).

Without `frame_id`, `profile_navigate`, `profile_read_state`, `profile_get_snapshot`, and `profile_eval`
start a stopped Playwright profile headlessly with its complete saved launch
preset and leave it running for follow-up agent calls. `profile_interact`
requires a running session and current snapshot refs; it never auto-starts.
A Direct engine profile must be launched
explicitly before these tools can use it.

Use `profile_navigate` with `profile_id` and `url` to load an existing tab, or
pass `url` to `profile_read_state` to navigate and read in one call. Both accept
`tab_index`, `wait_until` (`domcontentloaded` or `load`), `wait_for_selector`
(one visible element), and `timeout_ms` (1–25,000; default 20,000).
For example, `{"profile_id":"work","url":"https://example.com","wait_for_selector":"h1"}`
navigates and waits for the heading. Request a new snapshot after navigation;
old refs are invalidated even for URL fragment changes. See the
[navigation and wait contract](../reference/commands.md#mcp-navigation-and-waits)
for timeout and upgrade behavior.

For iframe content, call `profile_frames` on a running profile, then pass a
returned `frame_id` to `profile_read_state`, `profile_get_snapshot`,
`profile_navigate`, or `profile_interact`. This supports nested and cross-origin
frames. Explicit frame requests never start or replace a session. Use the
complete scoped reference from that frame's latest snapshot. See
[frame discovery and selection](../reference/browser-frames.md) for examples,
identity lifetime, limits, and upgrade requirements (Playwright 1.64 or newer).

Plus three onboarding prompt templates (`login-and-persist`,
`verify-coherence`, `fleet-sweep`) and per-profile resources (status,
cookie summary, coherence report).

## Safety notes

- Connecting a client grants it full authority over the data root: reading
  logged-in pages, running page JavaScript, and closing sessions. Connect
  only clients you trust — see the threat model's MCP agent interface section.
- Cookie values from `profile_cookies_get` with `redact_values: false` are
  credential material; the unredacted payload arrives in a text block only.
- Tool annotations describe possible effects across all supported execution
  paths. Every current tool can trigger metadata migration during profile
  resolution, so all advertise non-read-only and potentially destructive behavior.
  Browser and status tools can also start browsers, change pages, or reap orphans.
  See the [tool annotation audit](../reference/mcp-compatibility.md#tool-side-effects-and-annotations).
  Client approval behavior depends on the client; ProfileDock does not enforce
  confirmation through these hints. Restart the MCP server and refresh client
  tool discovery after upgrading to receive updated annotations.
- Disconnecting leaves browser sessions running; close them with
  `profile_close` or `profiledock close <profile>`.
