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
A readiness probe checks the endpoint only, so a particular action can still fail.

## Compatibility

Profile metadata and presets remain schema v2. The CLI contract remains v1.
Older builds may reject the additional engine value. See the
[upgrade and rollback instructions](../guides/manual-mode.md).
