# Browser frames

Frame operations require the optional Playwright extra, version 1.64 or newer,
and an already-running Direct or Playwright session. They never start a
stopped profile, create a context or tab, or substitute another target.
Launch explicitly with `profile_launch` before discovery. Tab indices are
zero-based; the default is 0.

## Discovery

Call `profile_frames` with `profile_id`, optional `tab_index`, and optional
`timeout_ms` (integer 1–25,000, default 20,000):

```json
{"profile_id":"work","tab_index":0,"timeout_ms":5000}
```

The result has `status: "ok"`, `frames`, `truncated`, and `limits`.
Each frame contains `frame_id`, `parent_id` (null for the main frame),
`is_main`, `name`, `url`, and `depth` (main frame 0). Parents precede children.
Names and URLs describe frames; neither is unique. Duplicate names and URLs
receive different identifiers. Select nested frames using `parent_id` and
metadata, then retain the complete opaque identifier.

Discovery returns at most 200 frames through depth 16. Names are capped at
256 characters and URLs at 2,048. `truncated: true` signals omitted frames,
depth, or clipped metadata. Identifiers are 66 ASCII characters, with the
format `f` + 32 hexadecimal characters + `.` + 32 hexadecimal characters;
treat their contents as opaque. A frame outside the returned bounds cannot
be targeted. HTTP(S) discovery URLs omit credentials, query strings and
fragments. Other schemes show only the scheme, except `about:blank`.
Identification metadata can still contain site-provided sensitive text.

## Reading, snapshots, navigation, and interaction

Only these tools accept `frame_id`:

| Tool | Frame behavior |
| --- | --- |
| `profile_read_state` | Reads that document's content and links; optional URL navigation and waits apply to it. |
| `profile_get_snapshot` | Captures that document's accessibility tree and registers scoped refs. Optional `timeout_ms` requires `frame_id`. |
| `profile_navigate` | Navigates that frame, leaving its parent and siblings in place. |
| `profile_interact` | Resolves a scoped ref in that frame and attempts one click, fill, press, or select. |

For example, discover the nested payment frame, then use the exact ID returned
by discovery in subsequent calls (`FRAME_ID` below is a placeholder):

```json
{"profile_id":"work","frame_id":"FRAME_ID","wait_for_selector":"form"}
```

```json
{"profile_id":"work","frame_id":"FRAME_ID"}
```

The first example is `profile_read_state`; the second is
`profile_get_snapshot`. Copy a complete ref such as
`@f0123456789abcdef0123456789abcdefe3` from the returned snapshot into
`profile_interact`:

```json
{"profile_id":"work","frame_id":"FRAME_ID","action":"click","ref":"@f0123456789abcdef0123456789abcdefe3","wait_for_selector":"#receipt","timeout_ms":10000}
```

The same calls work when the selected frame is cross-origin, including a
same-origin child inside an out-of-process cross-origin frame. No same-origin
DOM traversal or page-level fallback is used. An explicit main-frame ID also
uses scoped refs. Without `frame_id`, main-document tools and `@eN` refs retain
their existing contracts. Evaluation, cookies, screenshots, and PDF remain at
their existing scope and reject `frame_id`.

The selected frame supplies the content, URL, title, and wait target. Reads
exclude documents inside child iframes. Snapshots retain the existing maximum
of 200 named entries through depth 12, and frame snapshot names are capped at
2,048 characters. Only live DOM elements receive refs. Text without an
associated element remains readable in the snapshot. Frame success results add
`frame_id` to the existing fields.
Reads cap content at 1,000,000 characters and links at 200; URL, title, and link
strings are capped at 2,048 characters. Reads, navigation, and snapshots report
`truncated` when output is clipped, including snapshot depth or node limits.
Reads also stop after 4 million HTML code units and can shorten content further
to fit the 16 MiB encoded controller response limit.
Discovery metadata is redacted as above; authorized read and navigation
results retain the existing URL/content behavior.

The existing navigation and completion rules apply within the frame:
`wait_until` is `domcontentloaded` or `load`; `expected_url` is an exact URL
match; `wait_for_selector` requires one visible match in the selected document.
Frame resolution, navigation or action, dialog handling, and outcome waits
share one finite `timeout_ms` budget, rather than restarting it at each stage.
Connection and IPC setup retain their existing transport timeouts.
When navigation changes renderer processes, ProfileDock checks whether the
original navigation committed in the same frame.

## Lifetime and failures

IDs survive separate calls and Direct CDP reconnects while the frame remains
attached. A frame keeps its ID across its own document navigation, but its old
snapshot refs become invalid. Removing and reinserting the same iframe
element gives it a new identity. Main-document navigation, including relevant
same-document changes, invalidates all frame IDs in that tab. Rewriting the
main document also invalidates its IDs. Parent document replacement invalidates
its removed descendant frames. Closing the tab or
restarting the browser also invalidates its targets. Discover again after
these changes; an old ID never starts or selects a replacement session.

Scoped refs belong to one tab, frame, document, and snapshot. A fresh snapshot
replaces that document's previous registry. Navigation, history/fragment
changes, removal, or session replacement invalidate the affected refs. A
reference from another frame cannot act even when its numeric suffix matches.
Request a new snapshot after any such change. Missing, detached, stale, or
unavailable targets fail without substituting a main document or sibling.

Interactions retain `phase` and `action_attempted`: a classified failure
before dispatch is `pre_action`/false; action and wait failures report true;
a transport failure after sending is uncertain (null). There is no automatic
retry. A failed outcome wait does not prove the action failed. Check current
state before deciding what to do next. New frame errors do not echo raw URLs,
selectors, credentials, or page contents.

## Dialogs and compatibility

Per-interaction `dialog_action`, `dialog_prompt_text`, and `dialog_max_count`
work inside frames with the existing defaults and limits. The listener is
attached to the owning Page for the active request window; it cannot always
attribute dialog origin to the selected frame. Other frames in that tab can
raise dialogs during the same window. Cleanup removes the policy after
success or failure. Recovery can close the owning tab and reports
`dialog_report.page_closed`, invalidating every target in it. It never creates
a replacement tab, including during later tab inspection. Closing the last
tab can end the session. When an overflow or failure leaves a dialog open in
a tab with attached iframes, recovery leaves that dialog for manual dismissal
and reports `pending: true`, `page_closed: false`. Chromium can crash the whole
browser when an iframe's open modal is forcibly closed, so this path preserves
the other tabs. Dismiss the dialog manually and inspect the page; do not repeat
the action automatically. See [dialog policies](commands.md#per-interaction-dialog-policy).

Frame calls use new authenticated controller commands. An older controller
rejects them before acting; close and relaunch the profile after upgrading.
Refresh MCP discovery to expose `profile_frames` and the added arguments.
Process verification, request limits, safety annotations, supported protocol
versions, and CLI JSON version 1 retain their existing behavior.
