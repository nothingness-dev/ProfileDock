# Storage, backup, restore, and migration

## Application-data layout

```text
<data-root>/
├── metadata/
│   ├── profiles.json
│   └── profiles.lock
├── backups/
│   └── profiles.json.bak
├── profiles/
│   └── <profile-id>/
│       └── browser-data/
├── runtime/
│   └── <profile-id>/
│       ├── running.json
│       └── controller.error
└── logs/
```

Metadata, profile browser data, runtime state, logs, and backups are separate. Runtime state is never stored inside `browser-data`.

Platform defaults:

- Windows: `%LOCALAPPDATA%\ProfileDock`
- macOS: `~/Library/Application Support/ProfileDock`
- Linux: `${XDG_DATA_HOME:-~/.local/share}/profiledock`

`--data-root` overrides `PROFILEDOCK_DATA_ROOT`, which overrides the platform default. Every command uses the same resolver.

## What persists

Chromium stores cookies, sessions, local storage, cache, history, extensions, and login state in each profile's independent `browser-data`. ProfileDock stores only management metadata outside that directory. Closing and relaunching the same profile reuses its browser data.

## Metadata

`metadata/profiles.json` uses schema version 2:

```json
{
  "schema_version": 2,
  "profiles": [
    {
      "id": "abc123",
      "name": "Personal",
      "created_at": "2026-01-01T00:00:00+00:00",
      "data_dir": "/path/to/profiles/abc123/browser-data",
      "last_launched_at": null,
      "engine": "direct",
      "launch_config": null,
      "tags": []
    }
  ]
}
```

Writes use validation, an operating-system metadata lock, backup of the previous value, private temporary files, `fsync`, and atomic replacement. IDs, names, timestamps, path boundaries, duplicate IDs, and duplicate directories are validated.

Legacy bare-array metadata is backed up and migrated sequentially. Unsupported future versions are rejected and never downgraded. See [Format compatibility](../reference/format-compatibility.md).

## Back up profiles

Close selected profiles first:

```bash
profiledock close Work
profiledock backup Work --output work-profile.tar.gz
profiledock backup --all --output all-profiles.tar.gz
```

Use `--force` only to replace an existing output archive deliberately. Use `--json` for a versioned report.

### Encrypted backups

Archives contain live session cookies, so an unencrypted archive is as sensitive as the profile itself. Pass `--passphrase` to wrap the archive in an AES-256-GCM envelope (key derived with PBKDF2-HMAC-SHA256, 600,000 iterations):

```bash
profiledock backup Work --output work.tar.gz --passphrase "your-passphrase"
```

Encrypted backups require the optional `cryptography` dependency (`pip install profiledock[encryption]`). `--passphrase` requires a value. When it is omitted, the `PROFILEDOCK_BACKUP_PASSPHRASE` environment variable is used if set; otherwise the archive is unencrypted. `restore` and `verify` detect the envelope automatically and require the passphrase only when the archive is encrypted. The 2 GiB limit includes the complete encrypted envelope. If it exceeds the limit, creation stops before replacing the destination. Compression alone provides no encryption.

Backup guarantees:

- Refuses active or starting profiles.
- Preserves IDs, names, timestamps, engines, and launch configurations.
- Includes every accepted browser-data file with size and SHA-256 checksum.
- Excludes files named `running.json`, `controller.error`, `profiles.lock` and files ending in `.tmp`. Ordinary browser files ending in `.log` can contain required data and are included. ProfileDock's own logs live outside the source tree.
- Rejects unsafe links and inaccessible required directories or files. With `--exclude-cache`, excluded cache directories are pruned before traversal. Changes confined to excluded entries do not invalidate a backup.
- Checks the requested encryption mode before writing, verifies the compressed archive and finishes any encryption before final source checks. A detected source failure aborts the entire operation and preserves an existing destination even with `--force`.

### Source consistency and recovery

CLI, terminal and MCP backups inventory all selected profiles before writing the
first member. The writer checks file identity, size and timestamps against that
inventory and checks the open handle before and after reading. After archive
verification and any encryption, it streams the required files a second time
to compare their SHA-256 digests with the manifest. This costs another read of
the included data and can catch same-size edits even with coarse timestamps.

A second inventory compares required paths, file metadata and directory
identities, including the root and empty directories. Directory timestamps
are ignored because excluded files can change them. Empty directory identity
is checked during backup but the archive still stores files only. Runtime
activity and the destination are checked again. Selected profile metadata
is compared under the metadata lock at publication. Changes to unrelated
profiles do not invalidate the selection.

These checks cannot provide a filesystem snapshot. Changes between checks
or after the final check can escape detection, especially on network storage
with cached metadata or weak file identities. Stop the browser and other
writers, pause sync and check permissions before retrying a failed backup.
Run `profiledock verify` on the resulting archive. Use a filesystem snapshot
when a single point in time across all files is required.

Unforced publication uses a rename that refuses replacement on Windows and
exclusive hard-link creation on POSIX. A filesystem that cannot support the
exclusive operation returns an error instead of falling back to replacement.
With `--force`, replacement happens only after the final checks. The writer
flushes and syncs the file before publication. Atomic visibility does not
guarantee that a directory change will survive power loss.

### Backup privacy and interruptions

Choose a trusted, private destination. The writer exclusively creates a sibling
file and checks its identity before publication. On POSIX it requests mode
`0600` for the file and `0700` for new directories, subject to stricter policy.
Replacement publishes the new file with its own permissions. Existing
directories are left alone. On Windows check the destination's inherited
ACLs before writing. File mode bits cannot guarantee owner-only access there.

- Plain backups stream directly into the sibling file. Both partial and
  complete archives can contain cookies and other session data.
- For encrypted backups the compressed plaintext stays in memory. Only
  encrypted bytes are written to the sibling file. The complete envelope
  must fit within 2 GiB and encryption can require several times the
  compressed size in memory. Use `--exclude-cache` or split large selections.
  Use the CLI for encryption. Terminal forms and MCP backup tools do not
  automatically use the CLI passphrase environment variable.

An interruption or failed cleanup can leave an empty, partial or complete
`.backup_tmp_*` file. After publication it can be a second name for the
finished archive. If cleanup fails after publication, check the reported
destination with `profiledock verify` before retrying. Stop writers and
confirm ownership independently before removing any leftover. Never delete
by name alone. Preserve the last known good backup.

Keep backups on storage protected from the same failure or account compromise as the primary data root.

## Preview changes

Use `--dry-run` before deletion, backup, restore, or migration:

```bash
profiledock delete Work --dry-run
profiledock backup --all --output profiles.tar.gz --dry-run --json
profiledock restore profiles.tar.gz --force --dry-run --json
profiledock migrate --from-project /path/to/legacy/project --remove-source --dry-run --json
```

Each preview reports planned actions, profile IDs, source/destination paths,
and blockers. It never prompts, including with `--remove-source`; `--yes` is
unnecessary for previews. A ready plan exits 0; a blocked plan exits 1. With
`--json`, both are emitted on stdout in the normal versioned envelope, with
`data.dry_run`, `ready`, `actions`, `blockers`, and `notes`.

Previews do not prepare a missing data root, create lock files or logs, rewrite
metadata or runtime records, clean stale state, extract archives, copy data, or
start/stop browsers. Legacy records are interpreted in memory. Active or
ambiguous runtime state blocks operations that would mutate that profile.
Plans contain no cookie contents, launch credentials, or passphrases.

Restore previews verify archive paths, sizes, and all file checksums, decrypting
encrypted archives in memory when needed. Migration previews compare existing
data before reporting a skip and include the exact source directories and
metadata selected by `--remove-source`. Backup previews inventory file counts
and uncompressed sizes, honoring `--exclude-cache`, rather than building an
archive; an unreadable profile directory is reported as a blocker, but previews do not establish per-file readability or compressed/encrypted size.

A preview does not acquire locks or reserve IDs, paths, or runtime state.
`ready: true` describes the inspected preconditions, not a guarantee that a
later operation will succeed. Execution checks current state again and can
refuse changes after a successful preview. Legacy upgrades and normal logging
remain part of execution. Delete supports `--json` only with `--dry-run`.

### Archive limits and compatibility

ProfileDock checks the rules for the selected [archive format](../reference/format-compatibility.md#backup-archives) when reopening a new backup,
verifying an archive, previewing a restore and restoring it. Limits are inclusive.

| Resource | Maximum |
| --- | ---: |
| Logical tar entries, including directories and the manifest | 100,000 |
| UTF-8 bytes of the serialized manifest | 16 MiB |
| Each member | 5 GiB |
| Sum of all uncompressed member sizes, including the manifest | 20 GiB |
| Complete encrypted envelope | 2 GiB |

For example, two files of 100 and 200 bytes plus a 900-byte manifest use
three entries and 1,200 bytes of the restore budget. The report still shows
two files and 300 data bytes. Compression does not reduce the restore budget.
The standard writer reserves one member for the manifest, leaving at most
99,999 files across all profiles. The manifest size may impose a lower limit.

Backup previews check source paths, entry counts, file sizes and a minimum
manifest size using fixed-width checksum placeholders and a timestamp without
fractional seconds. The writer checks the actual encoded bytes before adding
the manifest. Split oversized selections or use `--exclude-cache` when appropriate.
Duplicate JSON keys, repeated members, noncanonical paths such as `a/./b`,
and a file used as a parent directory are rejected. Recreate ambiguous
archives from a trusted source. Keep the original until recovery is verified.

Verification checks content digests independently of destination availability.
Restore also requires a compatible destination filesystem, sufficient space,
permissions and a safe profile state. Logical limits do not bound every
allocation by the tar parser, including extended headers, or guarantee
portability of names that differ only by case or Unicode normalization.

## Restore archives

```bash
profiledock restore work-profile.tar.gz
profiledock restore work-profile.tar.gz --json
```

Restore validates the complete archive before committing. It rejects absolute paths, `..` traversal, backslashes used for cross-platform escape, Windows reserved device names, links, unsafe types, duplicate members, oversized archives, bad manifests, unknown future versions, unsafe profile IDs, inconsistent totals, and checksum mismatches. Encrypted archives are detected by their header and decrypted before validation.

Conflicting IDs and names are refused. `--force` permits supported replacement but never permits active-profile overwrite or filesystem-boundary escape. A destination profile directory without metadata also requires `--force`; its existing data is treated as a replacement, not a new restore. Name conflicts with another ID remain blocked even with `--force`. Temporary extraction and quarantined replacement make restore rollback-safe.

### Restoring profile tags

When any selected profile has tags, the backup uses format v2. It records
the ordered tags of every selected profile, including empty lists. Tags
count toward the manifest size limit and are readable in a plain archive.
Treat the archive as sensitive even if you excluded cached files.

- Restoring v2 to a fresh root keeps the spelling, case and order of tags.
  Even a difference in order prevents an identical skip. Review
  `restore --dry-run` before using `--force`. Replacement applies the exact
  archived list, so an explicit empty array clears local tags.
- A v1 backup has no tag information. This includes new backups made
  entirely from untagged profiles. A fresh restore starts with no tags.
  An identical skip or a forced restore of the same ID and creation time
  keeps existing tags. If a reused ID makes preserving local tags ambiguous,
  restore into a separate root and review the profiles first.
- A tag omitted by an old writer cannot be recovered from that archive alone.
  Check a trusted metadata backup before discarding the original data root.

These rules also apply to terminal and MCP operations. Terminal users should
preview again after editing tags. MCP restore cannot request forced replacement.

## Verify an archive

```bash
profiledock verify work-profile.tar.gz
profiledock verify work-profile.tar.gz --json
```

`verify` checks a backup archive without restoring it: manifest schema, totals, member paths and sizes, then every file's SHA-256 against the manifest. Verification does not extract profile files or update profile metadata. The CLI records the outcome in its logs. A matching checksum alone does not establish who created an archive. A non-zero exit lists the members whose content no longer matches the archive manifest. Encrypted archives are verified after in-memory decryption and require the passphrase.

## Migrate project-local data

Before migration:

1. Close all legacy profiles and background browser processes.
2. Copy the legacy project directory or at least `profiles.json` and `profiles/` to separate backup storage.
3. Confirm the destination data root with `profiledock doctor`.

Run:

```bash
profiledock migrate --from-project /path/to/legacy/project
profiledock migrate --from-project /path/to/legacy/project --json
```

Migration detects project-local `profiles.json` and `profiles/`, validates source metadata and exact profile paths, refuses source profiles that appear active, detects destination ID and name conflicts, copies to temporary profile directories, verifies the copy, and commits metadata only after data is ready. Incomplete destination changes roll back. Rerunning after success reports matching profiles as already migrated.

Migration preserves tag order and spelling across both supported source
layouts. A difference in tags blocks migration even when all files match.
Review both copies before resolving a conflict. With `--remove-source`,
ProfileDock checks both metadata sets again before removal. If that check
fails after copying, the destination may already contain the copied profiles.
Keep the source and verify both roots before retrying.

The source remains unchanged by default. To remove source profile data after successful migration:

```bash
profiledock migrate --from-project /path/to/legacy/project --remove-source --yes
```

Executing `--remove-source` requires explicit confirmation. With `--json`, `--yes` is mandatory so no prompt can corrupt machine output. `--dry-run` previews source removal without confirmation or deletion.

## Delete a profile

```bash
profiledock close Work
profiledock delete Work
profiledock delete Work --yes
```

Deletion validates the ID before constructing paths, requires an exact managed directory, resolves the target under the configured root, rejects root deletion and link escapes, refuses active state, quarantines data, updates metadata, and rolls back pre-commit changes on failure.

Runtime directories and cleanup trees are checked before removal starts. An
unsafe runtime entry is refused before deleting browser data or its metadata
entry.

Deletion is permanent unless an independent backup exists.

## Profile identity

Create and rename compare trimmed names using Unicode case folding followed by NFC normalization.
For example, `Work` conflicts with ` work `, and composed and decomposed spellings of `Café`
conflict. The comparison key does not replace the displayed spelling. New names cannot contain
control characters. Profile IDs use 1–64 ASCII letters, digits, underscores or hyphens, beginning
with a letter or digit. IDs that differ only by case and Windows device IDs such as `CON` and
`COM1` are unsafe even on a case-sensitive filesystem.

Normal selectors still try the exact ID first, then an ID prefix, then the exact display name.
Matching is case-sensitive. Ambiguous prefixes stop selection. The TUI binds its selection
to the original profile and data root. A historical display-name conflict can be repaired one
profile at a time. Review IDs before renaming, especially when a name resembles an ID.

```bash
profiledock list
profiledock rename 4a90b126 "Work archive"
profiledock doctor
```

CLI, Textual and MCP creation share the same locked write checks. For a combined backup,
resolve conflicting names first or back up each profile separately by full ID. Restore and
migration can also reject collisions at the destination. Overwrite cannot transfer another
profile's name to an unrelated ID. Duplicate IDs or shared directories require independent
recovery review. Avoid editing IDs or moving browser directories to resolve a name conflict.

## Recovery

Metadata and its backup are UTF-8 JSON without a BOM. Empty or truncated files, invalid
encoding and repeated object keys are errors. The 64 MiB limit for each metadata document
leaves room for many profiles with presets. Runtime JSON is limited to 16 MiB per file,
matching the existing archive manifest ceiling. These are byte limits before decoding.
Reads check regular files, bytes consumed and file identity. Oversized files are rejected
without truncation. Preserve an oversized document for offline review and use a compatible
newer reader for a future schema. Repair does not downgrade a future schema.

Run diagnostics before manual edits:

```bash
profiledock doctor
profiledock doctor --repair
```

Doctor can recover a valid metadata backup, migrate legacy metadata, and remove verifiably stale runtime state. Unreadable runtime state requires manual verification of browser ownership. When recovery rewrites a corrupt `profiles.json` from its backup, the unreadable primary is first preserved beside it under a diagnostic name (`.profiles.json.corrupt-<hex>`) so nothing recoverable or diagnostic is lost. If primary and backup metadata are both corrupted, or runtime state is ambiguous, ProfileDock preserves evidence and requires manual review.

Directories named `profiles/.quarantine_<id>_<suffix>` and `profiles/.deleting-<id>-<suffix>` contain original data staged during restore or deletion. An interruption can leave the only remaining browser session there. Doctor preserves these entries and reports `recoverable_profile_data`, even when a replacement profile directory exists or metadata is missing or corrupt. It does not automatically choose a copy to restore or decide that the original is disposable. Doctor also preserves unverified restore and migration staging directories
(`.temp_restore_*`, `.m-*`, `.temp_migrating_*`). A recognizable name alone cannot establish
who created a directory. Check both roots after a migration, including hidden `.removing-`
entries for source data or metadata. Inspect runtime directories as well as profile data.

### Incomplete cleanup

A restore can commit and still leave a private copy behind. The CLI and TUI show the
cleanup warning. In CLI JSON inspect each restored profile's `message`. The MCP restore
tool only returns counts and does not support overwrite. Check Doctor and the selected
root separately for residue. Deletion or migration can report an error *after* metadata
has committed. If the message says the destination was committed or the profile was
deleted, verify the resulting inventory before taking any further action. Repeating the
original command can destroy the remaining copy. Treat leftover files as sensitive,
including browser cookies, saved credentials and launch options. Ordinary file removal
does not guarantee physical erasure.

On POSIX, normal Direct and Manual shutdown first asks the identified browser process to
exit so it can flush session data. Forced termination, a crash or a Windows platform-specific
shutdown can behave differently. Confirm the session stopped before making a backup.

Before manual recovery:

1. Close every affected browser profile and stop other ProfileDock operations.
2. Make an independent copy of each preserved entry. Check its profile ID, browser-data contents, and the metadata before choosing which copy to recover; keep separate copies rather than merging them.
3. Recover the chosen data to its matching managed profile location, then run `profiledock doctor` again. Remove preserved entries manually only after recovery has been verified or an independent backup has been checked.

`doctor --repair --recreate-missing` refuses to create an empty browser-data directory for a profile with matching preserved data. Review that data first. Preserved entries produce a warning; `doctor --strict` exits non-zero until the warning is resolved.
