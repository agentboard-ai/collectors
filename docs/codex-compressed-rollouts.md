# Codex compressed rollouts

The Codex collector reads `.jsonl` and `.jsonl.zst` from configured session roots,
including `archived_sessions`. It prefers a plain sibling when both formats
exist. Compression does not change the session ID: the ID still comes from
session metadata, with the existing filename fallback for older logs.

## Decoder availability

The collector first probes Python's optional `compression.zstd` module (available
in Python 3.14+ builds that include it), then an installed `zstd` executable.
The external decoder receives an argument array, writes decompressed bytes to
stdout, and never changes the original log. No dependency is installed silently.

When neither decoder exists, ordinary logs still work. Summary and diagnostics
include `scan.complete=false`, an error count, and `compressed_files_failed`;
stderr also explains that the scan is incomplete. Sync does not mark failed files
as acknowledged, so installing a decoder or fixing a damaged file allows retry.
A nonzero decoder exit, including one after a valid partial stream, rejects the
whole file. Summary remains valid JSON on stdout.

Reading is streamed, but the existing parser still keeps parsed event records in
memory. This change does not claim bounded memory for arbitrarily large files.

## Duplicate copies and sync state

Decoded-content digests are local only. Identical copies with the same explicit
session ID contribute once to summaries and diagnostics, including across active
and archived roots. Conflicting copies are reported as an incomplete scan; the
collector does not add both snapshots. Logs without an explicit ID retain their
path identity rather than assuming two similar logs are the same conversation.

New file-state records contain signature, logical identity, and decoded-content
digest. A previously acknowledged rollout can be compressed or archived without
another upload. Old string-only file states remain readable; their first format
change can resend a snapshot under the same session ID, using the existing
idempotent server/payload handling. This transport upgrade preserves the
installer-distributed Codex measurement revision and parser-state version
rather than forcing a global reparse of that version. Users of this repository's
older April collector have an older state version and will reparse once on
upgrade to the current policy. Failed or debounced uploads remain retryable.

No inventory deletion or `full_rescan=true` is introduced. Newly discovered old
sessions may increase historical totals. Corrections that require lowering
existing values or changing legacy display anchors need the separate repair
protocol; compressed-file support alone does not perform that migration.

## Validation and distribution

Run `python3 -m unittest discover -s tests -p 'test_*.py'` and
`python3 collectors/collect_codex.py --summary tests/fixtures/codex-compressed`.
Integration cases use a real synthetic Zstandard fixture and run when either
decoder is available. CI installs `zstd` on Python 3.9/3.11/3.12 and also tests
Python 3.14's optional native decoder. Missing-decoder behavior is tested by
disabling both probes. No real user logs or upload credentials are needed.

This release also brings this repository's older Codex collector into parity
with the current installer source, including counter-attribution metadata and
acknowledged-upload deduplication. Added payload fields are documented in
[data-fields.md](./data-fields.md) and [PRIVACY.md](../PRIVACY.md).
Windows downloads `collect_codex.py`; macOS/Linux installation embeds it in
`setup.sh`. The installer copy and this public script must be released together;
verify their release hashes before declaring issue #3 resolved. No database
migration is required, and this change does not resolve issues #4, #8, or #9.
