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
| `tools/list` (18 tools, schemas, annotations) | yes | yes |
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
