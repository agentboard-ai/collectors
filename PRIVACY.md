# Privacy

This document describes exactly what AgentBoard collectors read, what they upload, and what stays on your machine. It is written against the collector source code in this repository — every claim here can be verified by reading the scripts in [`collectors/`](./collectors/).

## Principles

1. **Local-first.** All log parsing happens on your machine. Raw logs are never transmitted.
2. **Metadata only.** Only aggregate statistics (counts, durations, token numbers) are uploaded.
3. **Auditable.** Collectors are standalone Python scripts with no pip dependencies. Compressed Codex logs need Python's optional `compression.zstd` module or an installed `zstd` executable; ordinary logs do not. What you read is what runs.
4. **Dry-run before trust.** Every collector supports `--summary`, which prints the exact aggregate locally without uploading.

## What Collectors Read (Locally)

Collectors scan session logs written by AI coding tools:

| Source | Locations |
| --- | --- |
| Claude Code | `~/.claude/projects`, `$CLAUDE_CONFIG_DIR/projects` (JSONL transcripts) |
| Claude Cowork | `~/Library/Application Support/Claude/local-agent-mode-sessions` |
| Codex | `~/.codex/sessions`, `~/.codex/archived_sessions`, `$CODEX_HOME`, `%APPDATA%/codex`, `%LOCALAPPDATA%/codex` |
| Gemini | `~/.gemini/tmp`, `$GEMINI_CLI_HOME/tmp` |
| Kimi Code | `~/.kimi-code/sessions/*/session_*/agents/*/wire.jsonl`, `$KIMI_CODE_DIR`, `$KIMI_CODE_HOME` |
| OpenCode | `~/.local/share/opencode`, `$OPENCODE_HOME`, `$OPENCODE_DB` |
| OpenClaw | `~/.openclaw`, `$OPENCLAW_HOME`, `$OPENCLAW_DIR` |

Reading these files locally is necessary to compute statistics. The contents of these files — your prompts, the assistant's replies, your code — are parsed in memory and discarded. They are not stored by the collector and not transmitted.

Codex scans both `.jsonl` and `.jsonl.zst` in active and archived session roots. Decompression runs locally and never overwrites the source. A decoded-content SHA-256 digest is kept only in local sync state to recognize a previously acknowledged session after compression or archival. This content digest is never uploaded. Missing decoders and corrupt files produce an incomplete-scan warning and remain retryable.

The Kimi collector discovers sessions with the `wire.jsonl` glob above and does not read `~/.kimi-code/credentials`, `server.token`, or `session_index.jsonl`. It reads only top-level `usage.record` entries with `usageScope=turn`, structural user-turn envelopes, and structural tool-call names/ids; prompt text, tool arguments, code, descriptions, and traces are ignored.

## What Is Uploaded

One JSON payload per session/day, containing only:

**Identity & device**
- `session_id` — the tool's own session id, namespaced (`claude:`, `codex:`, `gemini:`, `cowork:`, …)
- `source`, `date`, `collector_version`
- `device_name` — your hostname, sanitized to alphanumerics/dot/dash/underscore (max 80 chars). Override it with `$AGENTBOARD_DEVICE_NAME` if you don't want your hostname pattern visible.
- `platform` — `macos` / `win32` / `linux`

**Time**
- `coding_time_mins`, `ai_time_mins` (derived estimates, clamped to sane maximums)
- `first_event_at`, `last_event_at`, `engaged_windows` (timestamps only)

**Tokens**
- `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_creation_tokens`, `thoughts_tokens`, `tool_tokens`, `provider_total_tokens`, `tokens_used`

**Codex measurement metadata**
- `measurement_version`, `measurement_revision`, `measurement_status`, `accounting_method` — algorithm identifiers and attribution-quality labels.
- `effective_provider_total_tokens`, `effective_input_tokens`, `effective_output_tokens`, `effective_cache_read_tokens`, `effective_ai_time_mins` — counts and derived minutes attributed by the counter policy; unresolved values may be `null`. These are not a measurement of hardware compute or developer productivity.
- `unattributed_tokens`, `unattributed_input_tokens`, `unattributed_output_tokens`, `unattributed_cache_read_tokens`, `token_event_count`, `counter_epoch_count` — numeric diagnostics for ambiguous counters and counter resets.
- `measurement_digest` — SHA-256 of numeric measurement fields and fixed accounting labels only. Unlike the local content digest, this aggregate-only digest is uploaded for revision validation. It contains no log text, paths, session IDs, or timestamps.

**Activity counts**
- `messages`, `assistant_messages`, `tool_calls`
- `tool_breakdown` — top tool **names** (e.g. "Edit", "Bash") with counts and percentages
- `lines_added`, `lines_removed`, `lines_changed` — counts derived from edit-tool calls
- `projects` — **count** of distinct projects touched
- `files_touched` — **count** of distinct files touched

Skill telemetry has been retired in the 2026-12-02 Claude/Cowork collector release. These collectors no longer scan skill directories or read skill manifests, extract invoked skill names, or upload skill usage/inventory fields. A generic `Skill` tool-call count can remain in `tool_breakdown`; it does not include which skill ran. Older installed collectors may still send the retired fields until upgraded; the companion server update discards them. Removing collection does not itself delete previously stored server records.

See [docs/data-fields.md](./docs/data-fields.md) for the complete field-by-field reference.

## What Is Never Uploaded

- Prompts, assistant responses, conversation content of any kind
- Source code, diffs, file contents
- File names, file paths, project names, project paths (only **counts** are sent)
- Terminal output
- Environment variable values
- Usernames, emails, raw machine identifiers, IP-derived identity
- Skill names, descriptions, repository references, and installation inventories
- Git credentials or remote URLs

## Authentication

- A device token is created when you link a device and stored in `~/.agentboard/config.json` (file on your machine, readable by you).
- The server stores only a **hash** of the token. Tokens can be revoked from your AgentBoard account at any time; revoked tokens are rejected on the next sync.
- No other credentials are read or stored. Collectors never read your API keys for Claude/OpenAI/Google or Kimi's `credentials` / `server.token` files.

## Local State

Collectors keep their own state under `~/.agentboard/`:

- `config.json` — API endpoint, device token, device name
- `*-sync-state.*.json` — which sessions were already synced (local paths, ids, signatures, and Codex decoded-content hashes; no raw content)
- `upload-cache.*.json` — hashes and acknowledgement status used to skip unchanged uploads; no raw content or credential values
- `logs/*.log` — sync logs, rotated at 10 MB
- `inventory-cache-claude.json` — legacy skill metadata from older releases; the retired collector path no longer reads or writes it. Users can remove this obsolete file locally without losing token or session sync state.

Delete `~/.agentboard/` at any time to remove all local state ([UNINSTALL.md](./UNINSTALL.md)).

## Server-Side Validation & Retention

The AgentBoard API validates payload shape and clamps every numeric field to safe maximums before storing. Data is stored per account; deleting your AgentBoard account deletes your usage data. For account-level questions, contact official@agentboard.cc.

## Verifying These Claims

```bash
# 1. See exactly what would be uploaded for your machine — nothing is sent:
python3 collectors/collect.py --summary

# 2. Read the payload construction in source:
#    collect.py        — build_payload / post_checkin
#    collect_codex.py  — same structure for Codex
#    collect_kimi.py   — Kimi wire.jsonl parsing and payload construction
#    hook.sh           — the only thing Claude Code triggers

# 3. Watch the network: collectors POST to a single endpoint (the `api` value
#    in ~/.agentboard/config.json) with Content-Type: application/json.
```

If you find any discrepancy between this document and the code, please report it — see [SECURITY.md](./SECURITY.md). We treat privacy documentation drift as a bug of the highest severity.

### Reasoning-token coverage

Codex uploads a numeric reasoning-token subtotal from structured usage counters, plus fixed coverage/version labels, a token-event count and the matching output subtotal. Claude Code/Cowork upload null with an explicit `not_reported` label because the supported transcript usage records have no separate structured count. No reasoning text, prompts or extra tool arguments are uploaded for this measurement. See the [field reference](./docs/data-fields.md#explicit-reasoning-coverage-codex-claude-code-and-cowork).
