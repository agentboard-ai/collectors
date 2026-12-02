import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("codex_reasoning", ROOT / "collectors" / "collect_codex.py")
collector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collector)
MISSING = object()


def usage(i, o, r=MISSING):
    result = {"input_tokens": i, "output_tokens": o, "cached_input_tokens": i // 2}
    if r is not MISSING:
        result["reasoning_output_tokens"] = r
    return result


def token(total, last=None, ts="2026-04-21T10:00:01Z", ordinal=None):
    value = {"timestamp": ts, "type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": total}}}
    if last is not None:
        value["payload"]["info"]["last_token_usage"] = last
    if ordinal is not None:
        value["ordinal"] = ordinal
    return value


def meta(**extra):
    return {"timestamp": "2026-04-21T10:00:00Z", "type": "session_meta", "payload": {"id": "fixture", **extra}}


class ReasoningTests(unittest.TestCase):
    def parse(self, entries, metadata=None):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fixture.jsonl"
            path.write_text("\n".join(json.dumps(e) for e in [metadata or meta(), *entries]) + "\n")
            return collector.parse_session(str(path))[1]

    def only(self, entries, metadata=None):
        return next(iter(self.parse(entries, metadata).values()))

    def test_subset_and_cache_do_not_change_totals(self):
        row = self.only([token(usage(100, 50, 20), usage(100, 50, 20))])
        self.assertEqual((row["reasoning_tokens"], row["reasoning_status"]), (20, "reported"))
        self.assertEqual((row["provider_total_tokens"], row["tokens_used"], row["output_tokens"]), (150, 150, 50))

    def test_cumulative_deltas_and_duplicates(self):
        row = self.only([token(usage(100, 50, 20), usage(100, 50, 20)),
                         token(usage(200, 100, 35), usage(100, 50, 15)),
                         token(usage(200, 100, 35), usage(100, 50, 15))])
        self.assertEqual(row["reasoning_tokens"], 35)
        self.assertEqual(row["reasoning_event_count"], 3)

    def test_counter_reset_uses_last_call(self):
        row = self.only([token(usage(100, 50, 20), usage(100, 50, 20)), token(usage(50, 30, 7), usage(50, 30, 7))])
        self.assertEqual(row["reasoning_tokens"], 27)
        self.assertEqual(row["reasoning_output_tokens"], 80)
        self.assertEqual(row["provider_total_tokens"], 150)  # Existing raw accounting is unchanged.

    def test_missing_is_not_measured_zero(self):
        missing = self.only([token(usage(100, 50), usage(100, 50))])
        zero = self.only([token(usage(100, 50, 0), usage(100, 50, 0))])
        self.assertIsNone(missing["reasoning_tokens"])
        self.assertEqual(missing["reasoning_status"], "not_reported")
        self.assertEqual((zero["reasoning_tokens"], zero["reasoning_status"]), (0, "reported"))

    def test_partial_coverage_is_a_known_subset(self):
        row = self.only([token(usage(100, 50), usage(100, 50)), token(usage(200, 100, 28), usage(100, 50, 8))])
        self.assertEqual((row["reasoning_tokens"], row["reasoning_status"]), (8, "partial"))

    def test_unknown_baseline_is_not_attributed(self):
        row = self.only([token(usage(100, 50, 20))])
        self.assertIsNone(row["reasoning_tokens"])
        self.assertEqual(row["reasoning_status"], "partial")

    def test_cross_midnight_uses_delta_on_new_day(self):
        rows = self.parse([token(usage(100, 50, 20), usage(100, 50, 20)),
                           token(usage(200, 100, 35), usage(100, 50, 15), "2026-04-22T10:00:01Z")])
        self.assertEqual([r["reasoning_tokens"] for r in rows.values()], [20, 15])

    def test_inherited_prefix_is_excluded(self):
        row = self.only([token(usage(100, 50, 20), usage(100, 50, 20), ordinal=1),
                         token(usage(150, 80, 30), usage(50, 30, 10), ordinal=2)],
                        meta(subagent_history_start_ordinal=2))
        self.assertEqual(row["reasoning_tokens"], 10)
        self.assertEqual(row["reasoning_status"], "partial")

    def test_unresolved_fork_never_claims_complete_reasoning(self):
        row = self.only([token(usage(100, 50, 20), usage(100, 50, 20))], meta(forked_from_id="parent"))
        self.assertIsNone(row["reasoning_tokens"])
        self.assertEqual(row["reasoning_status"], "partial")

    def test_replay_gap_sets_reasoning_baseline(self):
        entries = [meta(id="parent")]
        entries += [token(usage(100, 50, 20), usage(100, 50, 20)) for _ in range(101)]
        entries += [token(usage(150, 80, 30), usage(50, 30, 10), "2026-04-21T10:01:00Z")]
        row = self.only(entries)
        self.assertEqual(row["reasoning_tokens"], 10)

    def test_malformed_counts_are_unknown(self):
        for bad in [-1, True, "20", 20.5, 51]:
            with self.subTest(bad=bad):
                row = self.only([token(usage(100, 50, bad), usage(100, 50, bad))])
                self.assertIsNone(row["reasoning_tokens"])

    def test_summary_and_payload_preserve_coverage_without_text(self):
        row = self.only([token(usage(100, 50, 20), usage(100, 50, 20))])
        row.update(session_id="codex:fixture", date="2026-04-21")
        payloads = []
        previous = collector.post_cached_session
        collector.post_cached_session = lambda config, payload, send: payloads.append(payload)
        try:
            collector.post_session({"token": "fixture", "api": "https://example.invalid"}, row)
        finally:
            collector.post_cached_session = previous
        self.assertEqual(payloads[0]["reasoning_tokens"], 20)
        self.assertEqual(payloads[0]["reasoning_version"], "codex-reasoning.1")
        self.assertNotIn("reasoning_text", payloads[0])


    def test_old_server_never_acknowledges_reasoning(self):
        for response in ({"checkin": {}}, {"ok": True}, {"checkin": {}, "reasoning_version": "old"}):
            with self.assertRaises(RuntimeError):
                collector.require_reasoning_ack({"reasoning_version": collector.CODEX_REASONING_VERSION}, response)
        collector.require_reasoning_ack({"reasoning_version": collector.CODEX_REASONING_VERSION},
                                        {"checkin": {}, "reasoning_version": collector.CODEX_REASONING_VERSION})

if __name__ == "__main__":
    unittest.main()
