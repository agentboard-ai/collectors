# Token Accounting

AgentBoard's hardest correctness problem is that every AI coding tool reports tokens differently. This document defines the canonical semantics used by all collectors and the dashboard.

## The Two Numbers That Matter

- **`provider_total_tokens`** — the canonical total. Defined as *what the provider itself would report as total usage*. This is the number used for dashboard totals and the leaderboard, and it should match the tool's official usage display.
- **`non_cache_total`** — `provider_total_tokens − cache_read_tokens − cache_creation_tokens`. Used for cache-free comparisons across tools. Computed server-side; collectors upload the components.

Plus the breakdown fields: `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_creation_tokens`, `thoughts_tokens`, `tool_tokens`, and the legacy `tokens_used` (= input + output, kept for backward compatibility).

## Per-Source Policy

### Claude Code / Claude Cowork

Claude transcripts report cache usage as separate fields (`cache_read_input_tokens`, `cache_creation_input_tokens`) **not** included in `input_tokens`.

```
provider_total = input + output + cache_read + cache_creation
```

This matches how Anthropic accounts for usage: cache reads and writes are real consumed tokens, billed at their own rates.

### Codex

Codex session logs report `input_tokens` **already including** cached input tokens. `cached_input_tokens` is an informational sub-field of input, not an addition to it.

```
provider_total = input + output        # cache is already inside input
```

`cache_read_tokens` is still uploaded for breakdown display, but adding it to the total would double-count. The collector also performs **replay-prefix detection**: Codex can re-emit a session's token counters when a session is resumed, so the collector tracks per-session baselines and computes deltas to avoid counting the same tokens twice.

For verification, the Codex collector ships diagnostics:

```bash
python3 collectors/collect_codex.py --diagnose-date 2026-06-01
python3 collectors/collect_codex.py --diagnose-range 2026-06-01 2026-06-07
```

These print `provider_total_tokens`, `non_cache_total`, the policy era applied, and the legacy (pre-fix) figures for comparison.

### Gemini

Gemini session records carry `usageMetadata` with `totalTokenCount`, `promptTokenCount`, `candidatesTokenCount`, `cachedContentTokenCount`, `thoughtsTokenCount`, and `toolUsePromptTokenCount`.

```
provider_total = totalTokenCount       # provider's own figure, used as-is
                 (fallback: input + output when totalTokenCount is absent)
```

Gemini does not report cache creation; `cache_creation_tokens` is always 0 for this source.

### Kimi Code

Kimi `usage.record` entries with `usageScope=turn` report non-cache input, output, cache reads, and cache creation as separate fields: `inputOther`, `output`, `inputCacheRead`, and `inputCacheCreation`.

```
provider_total = inputOther + output + inputCacheRead + inputCacheCreation
```

The collector ignores nested replay copies of usage and any unknown `usageScope`, so aggregated or future scope types cannot silently double-count turn usage. Kimi does not expose reasoning/tool token subtotals in the accepted records; those fields are uploaded as 0.

### OpenCode / OpenClaw

Both report cache as separate usage fields (`cacheRead` / `cacheWrite`) outside of input, and may carry a provider-reported total (`totalTokens`):

```
provider_total = totalTokens            # provider's own figure, when present
                 (fallback: input + output + cache_read + cache_creation)
```

Same Claude-style convention: cache is additive, never folded into input.

## Why Keep Both Total and Breakdown?

1. **Trust** — users compare AgentBoard numbers against their tool's own dashboard. `provider_total` is defined to match it.
2. **Fairness** — cache-heavy workflows (large repos, long sessions) inflate raw totals. `non_cache_total` lets rankings and comparisons strip cache effects without losing the provider-faithful number.
3. **Explainability** — when a number looks wrong, the breakdown (input/output/cache/thoughts) localizes which source semantics are responsible.

## Time Derivation (Related Metrics)

- `coding_time_mins` — engaged time computed from event timestamps with a 10-minute idle gap rule and a 2-minute session tail, clamped to 480 min/session and 960 min/day.
- `ai_time_mins` — a rough estimate derived from output tokens (≈300 tokens/min reading-speed heuristic).

Both are estimates by construction and documented as such.

## Reasoning coverage (Codex / Claude)

The `codex-reasoning.1` collector records structured `reasoning_output_tokens` as a subset of output. It applies the same attributable scope as the V2 token deltas, including resets, day boundaries, inherited prefixes and replay exclusion. **Do not add this value to output, provider total or non-cache total.** Claude Code/Cowork retain their different cache accounting formula above; the supported transcript usage records do not provide a separate structured reasoning count.

New session payloads include `reasoning_tokens` (number or null), `reasoning_status`, `reasoning_version`, `reasoning_event_count` and `reasoning_output_tokens` (attributed output scope, or null for Claude).

- `reported`: all attributable events in this scan supplied usable reasoning counts. Numeric zero means measured zero.
- `partial`: only a known subset is available, or attribution is unresolved. The value may be null when none can be attributed safely.
- `not_reported`: the source records did not supply a usable separate count. New Claude uploads use this status, with a null value and `claude-reasoning.1`.
- `unknown_legacy`: server/UI status for records uploaded before explicit coverage existed. Legacy `thoughts_tokens=0` does not prove zero reasoning.

Daily/source totals sum known counts and retain coverage. An existing display anchor may cover more history than the attributed reasoning count; the UI does not show a reasoning percentage against that larger total. Other collectors keep their existing `thoughts_tokens` behavior until they adopt an explicit coverage policy.

Deploy the schema and acknowledgement-compatible server before these collectors. Codex reparses retained logs once for the new reasoning policy; Claude/Cowork preserve their file state. Logs no longer on disk remain unknown. Old servers are not accepted as successful reasoning uploads, and ordinary rescans cannot lower historical usage. Reviewed downward corrections require a new, complete repair preview including reasoning coverage. No reasoning text is read for estimation or uploaded.
