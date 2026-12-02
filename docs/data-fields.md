# Uploaded Data Fields

The complete reference of every field a collector can upload. One payload is POSTed per session (or per day for daily aggregates) to the AgentBoard API endpoint configured in `~/.agentboard/config.json`. The server validates shape and clamps all numeric fields to safe maximums before storing.

If a field is not in this table, it is not uploaded.

## Identity

| Field | Type | Contents | Notes |
| --- | --- | --- | --- |
| `token` | string | device auth token | server stores hash only; revocable from your account |
| `session_id` | string | tool's session id, namespaced | `claude:` / `codex:` / `gemini:` / `kimi:` / `opencode:` / `openclaw:` / `cowork:` prefix |
| `source` | string | `claude_code`, `codex`, `gemini_cli`, `kimi_code`, `opencode`, `openclaw`, `claude_cowork` | |
| `date` | string | `YYYY-MM-DD` | |
| `device_name` | string | sanitized hostname | alphanumeric/dot/dash/underscore, ≤80 chars; override with `$AGENTBOARD_DEVICE_NAME` |
| `platform` | string | `macos` / `win32` / `linux` | |
| `collector_version` | string | script release date string | e.g. `2026-05-14` |
| `full_rescan` | bool | whether this sync reprocessed history | |

## Time

| Field | Type | Contents | Notes |
| --- | --- | --- | --- |
| `coding_time_mins` | int | engaged minutes | 10-min idle gap rule, clamped ≤480/session, ≤960/day |
| `ai_time_mins` | int | estimated AI-output reading time | derived: output_tokens ÷ 300 |
| `first_event_at` | string | ISO 8601 timestamp | |
| `last_event_at` | string | ISO 8601 timestamp | |
| `engaged_windows` | array | `{start_at, end_at}` pairs | timestamps only, no content |

## Tokens

| Field | Type | Notes |
| --- | --- | --- |
| `input_tokens` | int | raw input as the tool reports it (Codex: already includes cache) |
| `output_tokens` | int | |
| `cache_read_tokens` | int | separate field for Claude-style sources; informational for Codex |
| `cache_creation_tokens` | int | always 0 for Gemini (not reported by tool) |
| `thoughts_tokens` | int | reasoning tokens where the tool reports them |
| `tool_tokens` | int | tool-use prompt tokens where reported |
| `provider_total_tokens` | int | canonical total — see [token-accounting.md](./token-accounting.md) |
| `tokens_used` | int | legacy: input + output, no cache |

## Codex Measurement Metadata

These fields mirror the installer-distributed collector's `codex-v2-shadow.7` policy. They describe attribution of token counters; they do not estimate hardware compute. `effective_*` input still includes cached input, and cached tokens must not be added to the provider total again. A `null` effective value means unresolved, not zero. No reasoning-token fix is included in this release.

| Field | Type | Contents |
| --- | --- | --- |
| `measurement_version` | string | accounting policy identifier |
| `measurement_revision` | int | policy revision |
| `measurement_status` | string | `verified`, `partial`, `unresolved`, or `empty` |
| `measurement_digest` | string | SHA-256 of numeric measurement fields and fixed accounting labels; no raw text, paths, session IDs, or timestamps |
| `accounting_method` | string | fixed algorithm labels used to attribute counters |
| `effective_provider_total_tokens` | int or null | attributed input + output |
| `effective_input_tokens` | int or null | attributed input, including cache |
| `effective_output_tokens` | int or null | attributed output |
| `effective_cache_read_tokens` | int or null | informational subset of attributed input |
| `effective_ai_time_mins` | number or null | derived output-time estimate |
| `unattributed_tokens` | int | unattributed input + output |
| `unattributed_input_tokens` | int | input not safely attributable |
| `unattributed_output_tokens` | int | output not safely attributable |
| `unattributed_cache_read_tokens` | int | cached input not safely attributable |
| `token_event_count` | int | processed token events |
| `counter_epoch_count` | int | counter epochs, including detected resets |

The separate decoded-content digest used for compressed-file deduplication, logical file identity, file signature, and scan diagnostics stay local and are not payload fields.

## Activity Counts

| Field | Type | Contents | Privacy note |
| --- | --- | --- | --- |
| `messages` | int | user + assistant message count | count only |
| `assistant_messages` | int | | count only |
| `sessions` | int | sessions in this payload (1) | |
| `tool_calls` | int | total tool invocations | count only |
| `tool_breakdown` | array | `{tool, count, percentage}` top 4 | tool **names** only (e.g. `Edit`, `Bash`) — never arguments |
| `lines_added` | int | from edit-tool call metadata | counts, not content; Kimi uploads 0 because its safe structural events do not expose reliable line counts |
| `lines_removed` | int | | counts, not content; Kimi uploads 0 |
| `lines_changed` | int | added − removed | Kimi uploads 0 |
| `projects` | int | distinct projects touched | **count only — names/paths never sent** |
| `files_touched` | int | distinct files touched | **count only — names/paths never sent** |

## Skills (Claude Code / Cowork only)

| Field | Type | Contents | Privacy note |
| --- | --- | --- | --- |
| `skill_breakdown` | array | `{skill_key, skill_name, source, count, last_used}` | names/keys from `SKILL.md` frontmatter — metadata that skill authors publish by design |
| `installed_skills` | array | installed skill inventory (key, name, description, scope, origin repo) | `origin_repo` is the `owner/repo` slug inferred from the skill's git remote — never a full URL, never credentials, never local paths |
| `installed_skill_snapshots` | array | `{source, scope, skill_keys}` | |

> If you keep private skills whose *names* you consider sensitive, note that skill names and `SKILL.md` description lines are uploaded as part of the inventory. Skill body content is never read beyond frontmatter metadata, and never uploaded.

## Inventory Mode

A second payload type (`mode: "inventory"`) uploads the deduplicated list of namespaced `session_ids` per source, so the server can reconcile deleted/renamed local sessions. No other data accompanies it.

Kimi is intentionally upload/update only and never sends inventory payloads. Server-side inventory pruning is currently account-wide, so a device-local Kimi inventory could delete sessions that exist only on another device.

## What You Will Not Find Here

No prompt text, no response text, no code, no diffs, no file contents, no file/project names or paths, no terminal output, no environment variable values, no emails, no usernames, no raw machine identifiers. Parsing happens in memory on your machine and only the aggregates above are transmitted.
