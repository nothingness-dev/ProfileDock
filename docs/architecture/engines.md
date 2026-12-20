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

## Compatibility

Profile metadata and presets remain schema v2. The CLI contract remains v1.
Older builds may reject the additional engine value. See the
[upgrade and rollback instructions](../guides/manual-mode.md).
