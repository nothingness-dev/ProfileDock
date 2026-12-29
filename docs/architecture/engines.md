# Engines and launch lifecycle

A profile owns its browser-data directory independently of the selected engine.
The engine determines how a session starts and which operations it can accept.

```mermaid
flowchart TD
    A[CLI and batch] --> D[Launch plan]
    B[TUI and tag launch] --> D
    C[MCP dispatcher] --> D
    D --> V{Validate engine and settings}
    V -->|Preview| P[Redacted capabilities]
    V -->|Manual| M[Native process]
    V -->|Direct| X[Native process with local CDP]
    V -->|Playwright| W[Persistent controller]
    M --> S[Private runtime state]
    X --> S
    W --> S
    S --> R[Status and metrics]
```

## Responsibilities

- `engine.py` resolves the next engine and reads one-shot runtime overrides.
- `launch_service.py` validates inputs, prepares engine-specific options and dispatches launches. The caller handles prompts, log output and metadata timestamps.
- `process/direct.py` maintains the native process lock, PID and creation time for both system browser modes. Only Direct requests DevTools. Manual never waits for a port.
- `process/controller.py` hosts Playwright. `process/ipc.py` separates management operations from page calls.
- `capabilities.py` separates supported features from local control readiness. `commands/mcp_management.py` exposes local management without a page attachment.

## State and recovery

The native launcher claims a private starting record before spawning. A live
verified process can still lack a usable control channel. Manual records cannot
contain a CDP port. Closing checks creation time before signalling and again
before escalation. Uncertain identity blocks destructive operations. Review
`profiledock doctor` before using any repair command.

An unresolved frame dialog can block renderer calls. While blocked, management
can list tabs without querying page titles or reattaching Playwright. Further
actions are refused until the session is reopened. Direct records a session-bound
marker in the runtime directory. Playwright tracks the blocked context in memory.
Use `profiledock capabilities ID --json` or MCP `profile_capabilities` to inspect
a session. Compare `configured_engine` with the live `engine`. The `supported`
map describes the engine, while page actions in `capabilities` require a ready
session. Headless execution and PDF export require a ready headless session.

- Manual checks the child for early exit over a short interval. It never opens a
  debugging connection. A surviving process does not guarantee a rendered page.
- Direct checks the local CDP version response against the browser endpoint in
  DevToolsActivePort without attaching. A stale dialog marker from another
  session is ignored. Unreadable markers fail closed.
- Playwright reports startup progress and blocked contexts via an authenticated
  probe. Older controllers without this response report unavailable until
  relaunched. The lifecycle probe remains compatible with existing clients.

A blocked session reports `automation_available=false` and a recovery hint.
Resolve the dialog manually, save work and reopen the session. A readiness
check never clears the guard. Readiness is a snapshot, not a guarantee.

## Navigation and recovery

Playwright runs startup navigation after publishing the controller. Check
capabilities again after `starting`. The optional `startup_failures` list
contains only a zero-based URL index and category. An occupied tab is skipped.
An explicit restriction stops automation on that startup page. Close that tab
after manual review. Other tabs remain usable. Manual and Direct hand startup
URLs to the native browser and cannot report their HTTP responses.

An explicit denial while opening a tab can leave the tab open for review.
Refresh the tab list before continuing. Treat `tabs_generation` as an opaque
revision for equality checks. Direct derives it from ordered target IDs.
A zero Direct revision is unverified. Use session-bound tab references for
selected operations. Never replay a failed action automatically.

## Controller transport and recovery

Install or refresh the Playwright extra with `pip install -e ".[playwright]"`
in a checkout. It includes `cryptography` for ephemeral controller certificates.
Manual has no controller and Direct keeps its separate CDP bridge.

Private runtime records retain the v2 envelope. New Playwright sessions
also record controller creation time, a certificate fingerprint and digests
of the resolved runtime and browser-data paths. Keep the runtime directory
private. A controller from an older build can still own a live browser even
if automation is unavailable. Before upgrading or downgrading, save work,
quit those browsers normally and restart ProfileDock clients and MCP servers.
For an unverified session, inspect status and Doctor. Never delete a live
record or start another browser against the same directory to regain access.

Each loopback command uses a new pinned TLS connection. An eight-byte
network-order monotonic deadline precedes the existing request frame.
This assumes a shared host clock. The deadline covers IPC startup, probing,
connection, queueing and response waits. The controller rejects expired
requests, caps the remaining budget at one hour and checks the current
runtime record again before dispatch. The queue holds at most 32 pending
commands plus shutdown signals. Playwright actions remain serialized.
A full queue can cause a connection failure, including a failed probe.
Wait for the backlog to drain before checking status again. For an explicit
close acknowledged by the authenticated controller, the existing bounded
cleanup grace period can extend beyond the response deadline to finish
stopping an identity-verified browser. An unconfirmed close alone never
authorizes forced termination.

The deadline limits admission and client waiting. A browser action already
under way, startup navigation or cleanup can continue after that deadline.
A disconnect observed before dispatch drops the queued action. A disconnect
racing dispatch cannot prove cancellation. CLI, terminal and MCP users
should inspect tabs, files or cookies before repeating any uncertain action.
The terminal keeps existing dismissal guards. HTTP disconnect detection
is best effort and cannot distinguish every transport failure from a
half-close. The synchronous stdio server reads the next notification only
after finishing its current call. It cannot interrupt running work.

## Compatibility

Profile metadata and presets remain schema v2. The CLI contract remains v1.
Older builds may reject the additional engine value. See the
[upgrade and rollback instructions](../guides/manual-mode.md).
