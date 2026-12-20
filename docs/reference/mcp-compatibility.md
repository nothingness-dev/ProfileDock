# MCP client compatibility matrix

Verified behavior of `profiledock mcp serve` against MCP clients and protocol
versions. Evidence comes from the automated conformance suite
(`tests/test_mcp_conformance.py`, `tests/test_mcp_http.py`,
`tests/test_mcp_protocol.py`) plus manual smoke runs; update this page when a
new client or protocol version is verified.

## Protocol versions

| Client proposes | Server responds | Notes |
|---|---|---|
| `2024-11-05` | `2024-11-05` | Echoed; baseline feature set. |
| `2025-03-26` | `2025-03-26` | Echoed; structured tool results honored. |
| `2025-06-18` | `2025-06-18` | Echoed; latest supported. |
| Missing / non-string / unknown future | `2025-06-18` | Server's latest supported version per MCP negotiation rules; the client decides whether to proceed. |

## Feature support

| Capability | stdio | Streamable HTTP (`--http`) |
|---|---|---|
| `initialize` negotiation | yes | yes |
| `ping` | yes | yes |
| `tools/list` (26 tools, schemas, annotations) | yes | yes |
| `tools/call` with `structuredContent` | yes | yes |
| Capture tools (image/resource content blocks) | yes | yes |
| Notifications (no response, HTTP 202) | yes | yes |
| `resources/list` / `resources/templates/list` / `resources/read` | yes | yes |
| `prompts/list` / `prompts/get` | yes | yes |
| Bearer-token auth | n/a (local process) | required on every request |
| SSE server streaming | not applicable | no (request/response only; GET returns 405) |
| Batch requests (JSON-RPC arrays) | no — rejected `-32600` | no — rejected `-32600` |
| Content-Length framing | no (newline-delimited) | yes |
| Request size | 10 MiB UTF-8 JSON, excluding LF/CRLF delimiter | 10 MiB body |

## Tool side effects and annotations

Both transports advertise the same static hints through `tools/list`. The
[MCP annotation definitions](https://modelcontextprotocol.io/specification/2025-06-18/schema#toolannotations)
distinguish read-only operations from operations that may change their
environment; `destructiveHint: false` promises only additive updates when the
tool is not read-only. ProfileDock classifies the complete supported behavior,
including automatic metadata migration, auto-start, optional navigation, and
runtime cleanup. All 20 current tools use `readOnlyHint: false` and
`destructiveHint: true`.

| Tools | `readOnlyHint` | `destructiveHint` | Reason |
| --- | --- | --- | --- |
| `profile_capabilities`, `profile_launch_preview`, `profile_metrics` | `false` | `true` | Read local state. Profile lookup may migrate metadata. |
| `profile_create`, `profile_backup`, `profile_restore` | `false` | `true` | Create profiles or write local archives and restored data. |
| `profile_config_get` | `false` | `true` | Reads the redacted preset, but profile resolution can migrate legacy metadata and replace its backup. |
| `profile_coherence` | `false` | `true` | Reports coherence without applying configuration fixes, but profile resolution can migrate legacy metadata and replace its backup. |
| `profile_list` | `false` | `true` | Status checks can remove stale runtime records and terminate verified orphan browsers. |
| `profile_tabs` | `false` | `true` | Profile resolution can migrate metadata, and status checks can clean runtime state. Direct tab inspection does not create contexts or pages. |
| `profile_frames` | `false` | `true` | Profile resolution can migrate metadata and status checks can clean runtime state. Discovery registers document and frame identity markers, without creating contexts or tabs. |
| `profile_launch`, `profile_close` | `false` | `true` | Start/stop sessions, update runtime state, and potentially load saved start URLs. |
| `profile_read_state`, `profile_navigate`, `profile_get_snapshot` | `false` | `true` | Can auto-start sessions with saved start URLs; reads can navigate, navigation invalidates refs, and snapshots replace the page's reference registry. |
| `profile_eval`, `profile_interact` | `false` | `true` | Arbitrary page JavaScript or user actions can change local or remote authenticated state. |
| `profile_cookies_get` | `false` | `true` | Can auto-start a session before exporting cookies, even with value redaction enabled. |
| `profile_cookies_set`, `profile_cookies_delete` | `false` | `true` | Can overwrite or remove authentication cookies and auto-start sessions. |
| `profile_open_tab`, `profile_close_tab` | `false` | `true` | Can load external pages, close unsaved work, or clean runtime state. |
| `profile_screenshot`, `profile_pdf` | `false` | `true` | Can auto-start sessions and navigate the selected tab when a URL is supplied. |
| `profile_config_set` | `false` | `true` | Replaces saved preset values. |

Every tool resolves profiles through shared storage that can back up and rewrite
older metadata. Browser and status tools have the additional effects listed above.
Hints cover every supported engine, argument combination, runtime state, and
metadata version. A read-like operation against current metadata or an
already-running Playwright session therefore retains its conservative hints.
New tools default to non-read-only and
potentially destructive until audited. Hints do not enforce approval or restrict
execution inside ProfileDock; the connected client retains its granted authority.
Restart the MCP server and refresh the client's tool discovery after upgrading
to receive updated annotations.

## Hardened behaviors (verified by the conformance suite)

- Malformed JSON → `-32700`; the stdio loop continues; HTTP answers 400.
- Invalid envelopes (wrong `jsonrpc`, missing/invalid `id`, bad `method`
  type, non-object params, unknown tool/prompt/URI) → `-32600`/`-32601`/`-32602`.
- Duplicate `Authorization` headers → 401 regardless of their order.
- `Transfer-Encoding: chunked` → `411 Length Required` (only framed bodies).
- A stdio document larger than 10 MiB → `-32600`; the oversized line is drained
  and the next request is handled. Byte counts include multibyte Unicode.
- Body larger than 10 MiB → `413` with a JSON-RPC `-32600` error; stalled bodies close via the 30 s
  handler socket timeout; the server keeps serving afterward.
- Deeply nested arguments and NUL/unicode payloads are rejected or echoed
  safely; result ids round-trip exactly (int or string, 2^53 included).
- 20 concurrent HTTP requests all answered with correct id pairing.

## Interaction completion compatibility

`profile_interact` accepts optional `expected_url`, `wait_for_selector`, and
`timeout_ms` completion options. Calls without these options keep the legacy
`interact` IPC command and response. Completion calls use `interact_wait`;
an older controller rejects this command without acting. Close and relaunch
the profile to load the new controller, and restart the MCP server to refresh
tool discovery. Direct sessions use the same completion implementation through
the CDP bridge and never create a replacement tab or context for this command.

Completion failures use the existing MCP `isError` envelope with additive
`structuredContent` fields `phase` and `action_attempted`. Text-only clients
receive the same failure explanation. URL, selector, and input values are not
echoed in new failure messages. An action or outcome-wait failure may already
have changed authenticated state. A transport failure after sending began is
explicitly uncertain (`action_attempted: null`). No action is automatically
retried. See [interaction completion](commands.md#mcp-interaction-completion)
for matching rules and phase meanings. These MCP additions do not change the
CLI JSON version-1 contract.

## Dialog policy compatibility

`profile_interact` supports optional per-request `dialog_action`,
`dialog_prompt_text`, and `dialog_max_count` arguments. These requests use
`interact_dialog`, so an older controller rejects them before executing any
action. There is no fallback to a command that ignores the policy. Close and
relaunch the profile and refresh MCP discovery to load the updated contract.
Calls with neither dialog nor wait options retain legacy `interact`; wait-only
calls retain `interact_wait`. The same implementation handles both engines.

Dialog reports are additive `dialog_report` objects in success and classified
error results. Failures before policy installation can omit the report.
Transport failures may leave the report unavailable and the action outcome
uncertain. Reports contain bounded type/decision/status records,
an error code, and explicit `pending` and `page_closed` recovery flags. No dialog
message or prompt value is included. Overflow or an undismissable dialog can
require closing the affected tab, which may end a last-tab browser session.
Direct requests share a per-profile CDP lock to prevent competing ProfileDock
calls from handling the same dialog. Lock timeouts report a pre-action failure.
See [dialog policies](commands.md#per-interaction-dialog-policy) for limits,
beforeunload exclusions, listener lifetime, and recovery behavior. No changes
are made to CLI JSON version 1 or MCP tool safety annotations.

## Frame compatibility

`profile_frames` discovers a bounded hierarchy in an existing session.
`frame_id` is optional on `profile_read_state`, `profile_get_snapshot`,
`profile_navigate`, and `profile_interact`; other tools reject it.
These calls use distinct `frames`, `frame_read`, `frame_snapshot`,
`frame_navigate`, and `frame_interact` controller commands. Older controllers
reject them without falling back to a main-document operation. Relaunch the
profile and refresh MCP tool discovery after upgrading. Calls without
`frame_id` retain their existing commands and behavior.

The optional Playwright dependency now requires 1.64 or newer. Earlier releases
omit nested frames of existing out-of-process iframes on Direct CDP reconnects;
some shapes can even replace Playwright's main-frame mapping. The
[upstream fix](https://github.com/microsoft/playwright/pull/43000) is required
for safe frame selection. Both engines share frame handling using public
Playwright and CDP APIs, with no additional runtime package.

Frame interactions preserve classified failures, uncertainty, dialog reports,
and the at-most-once dispatch policy. See [the frame contract](browser-frames.md)
for identity, snapshot lifetime, limits, and dialog scope. CLI JSON version 1
and the supported MCP protocol versions are unchanged.

## Verified clients

| Client | Transport | Status |
|---|---|---|
| Claude Code (`claude mcp add`) | stdio | verified 2026-09-18 — initialize/tools roundtrip, snapshot + interact loop, manual session |
| Generic MCP clients (protocol-level conformance suite) | stdio + HTTP | verified — 71 conformance cases green (`pytest tests/test_mcp_conformance.py tests/test_mcp_http.py tests/test_mcp_protocol.py`) |

Other clients (Claude Desktop, Cursor, Windsurf, Cline) use the same
protocol surface; the matrix above covers what they exercise. Report and
add verification results as they are run.

## Implementation decision: hand-rolled server, no MCP SDK

The server is deliberately implemented against the raw JSON-RPC surface
(stdlib only, zero runtime dependencies beyond ProfileDock itself). By M5
the server had grown negotiation, structured content, resources, prompts,
annotations, and two transports — the areas where an SDK would have helped —
and adopting one now would add a dependency without changing behavior. The
conformance suite is the contract: if a future MCP spec change is
significant enough to warrant the SDK, port against the suite, not from
memory.

## Manual capabilities and errors

Both transports expose the same tools. See the [mode matrix](../guides/manual-mode.md).
Use `profile_capabilities` before page commands. A Manual launch supports process
management even though page control is always disabled. Repeating `profile_launch`
on a running Manual profile returns the existing status without attaching to pages.

A rejected Manual operation returns `isError: true`, a text fallback and
`structuredContent.error` with code `AUTOMATION_DISABLED`, engine `manual`
and `retryable: false`. Explicit navigation denials return `ACCESS_RESTRICTED`
with `retryable: false`. Stop the workflow for official user verification.

### Repeated launches and interrupted requests

When `profile_launch` returns `attached`, the existing session is preserved.
If supplied, `headless` and `tabs` are listed in `ignored_options`. The server
does not resize or restart a running session. Manual attachment is management
only. See [runtime diagnostics](../architecture/engines.md#state-and-recovery)
for session readiness and startup failure reporting.

The HTTP transport discards a request if the client disconnects before sending
the declared body length. A disconnect after dispatch can leave the outcome
unknown. Check the session before taking further action.
