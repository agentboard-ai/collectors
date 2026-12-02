import contextlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
COLLECTOR = ROOT / "collectors" / "collect_codex.py"
FIXTURES = ROOT / "tests" / "fixtures" / "codex-compressed"


class CodexCompressedTest(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("codex_under_test", COLLECTOR)
        self.c = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.c)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.sessions = self.root / "sessions"
        self.sessions.mkdir()
        self.c.AGENTBOARD_DIR = str(self.root / "agentboard")
        self.c.log_sync = mock.Mock()
        self.c.log_sync_error = mock.Mock()
        self.c.mark_last_success = mock.Mock()
        self.c.emit_json = mock.Mock()

    def copy(self, name, target=None):
        target = target or self.sessions / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(FIXTURES / name, target)
        return target

    def require_decoder(self):
        if not (self.c.zstd_module() or shutil.which("zstd")):
            self.skipTest("requires optional compression.zstd or zstd executable")

    def summary(self):
        self.c.summary_mode(str(self.sessions))
        return self.c.emit_json.call_args.args[0]

    def configure_sync(self):
        self.c.load_config = lambda: {"token": "test", "api": "https://example.invalid"}
        self.c.resolve_session_dir = lambda *args: str(self.sessions)
        self.c.acquire_sync_lock = lambda: None
        self.state = {}
        self.c.load_sync_state = lambda: ("unused", dict(self.state), False)

        def save_state(_path, state):
            self.state.clear()
            self.state.update(state)

        self.c.save_sync_state = save_state
        self.c.post_session = mock.Mock(return_value={"shadow_status": "accepted"})

    def test_prefers_plain_sibling_without_decoder(self):
        self.copy("rollout.jsonl")
        self.copy("rollout.jsonl.zst")
        with mock.patch.object(self.c, "zstd_module", return_value=None), mock.patch.object(self.c.shutil, "which", return_value=None):
            result = self.summary()
        self.assertEqual(result["summary"]["total_tokens"], 150)
        self.assertEqual(len(result["sessions"]), 1)
        self.assertTrue(result["scan"]["complete"])

    def test_missing_decoder_reports_incomplete_summary_diagnostics_and_sync(self):
        self.copy("rollout.jsonl.zst")
        self.configure_sync()
        with mock.patch.object(self.c, "zstd_module", return_value=None), mock.patch.object(self.c.shutil, "which", return_value=None), contextlib.redirect_stderr(io.StringIO()) as warnings:
            summary = self.summary()
            diagnostic = self.c.build_diagnose_payload(str(self.sessions), ["2026-11-20"])
            synced = self.c.sync_mode(str(self.sessions))
        for result in (summary, diagnostic):
            self.assertFalse(result["scan"]["complete"])
            self.assertEqual(result["scan"]["compressed_files_failed"], 1)
        self.assertFalse(synced["scan_complete"])
        self.assertEqual(self.state, {})
        self.c.post_session.assert_not_called()
        self.c.mark_last_success.assert_not_called()
        self.assertIn("incomplete Codex scan", warnings.getvalue())

    def test_native_decoder_preferred(self):
        self.copy("rollout.jsonl.zst")
        decoder = mock.Mock()
        decoder.ZstdError = OSError
        decoder.open.return_value = io.StringIO((FIXTURES / "rollout.jsonl").read_text())
        with mock.patch.object(self.c, "zstd_module", return_value=decoder), mock.patch.object(self.c.shutil, "which", side_effect=AssertionError("external decoder used")):
            result = self.summary()
        self.assertEqual(result["summary"]["total_tokens"], 150)

    def test_conflicting_copies_are_partial_not_summed(self):
        original = self.copy("rollout.jsonl")
        (self.sessions / "z-conflict.jsonl").write_text(original.read_text().replace('"input_tokens":100', '"input_tokens":110'))
        with contextlib.redirect_stderr(io.StringIO()):
            result = self.summary()
        self.assertEqual(result["summary"]["total_tokens"], 150)
        self.assertEqual(len(result["sessions"]), 1)
        self.assertFalse(result["scan"]["complete"])

    def test_real_compressed_metrics_and_identity_match_plain(self):
        self.require_decoder()
        plain = self.copy("rollout.jsonl")
        zipped = self.copy("rollout.jsonl.zst")
        self.assertEqual(self.c.parse_session(str(plain)), self.c.parse_session(str(zipped)))

    def test_archived_copy_counted_once(self):
        self.require_decoder()
        self.copy("rollout.jsonl")
        self.copy("rollout.jsonl.zst", self.root / "archived_sessions" / "renamed.jsonl.zst")
        result = self.summary()
        diagnostic = self.c.build_diagnose_payload(str(self.sessions), ["2026-11-20"])
        self.assertEqual(result["summary"]["total_tokens"], 150)
        self.assertEqual(result["scan"]["duplicate_files"], 1)
        self.assertEqual(diagnostic["dates"][0]["provider_total_tokens"], 150)

    def test_acknowledged_file_not_uploaded_after_compression_and_archival(self):
        self.require_decoder()
        plain = self.copy("rollout.jsonl")
        self.configure_sync()
        self.c.sync_mode(str(self.sessions))
        self.copy("rollout.jsonl.zst", self.root / "archived_sessions" / "renamed.jsonl.zst")
        plain.unlink()
        second = self.c.sync_mode(str(self.sessions))
        third = self.c.sync_mode(str(self.sessions))
        self.assertEqual(self.c.post_session.call_count, 1)
        self.assertEqual(second["duplicate_files"], 1)
        self.assertEqual(third["skipped"], 1)
        self.assertEqual(len(self.state), 1)

    def test_corrupt_stream_never_uploaded_and_retries_after_repair(self):
        self.require_decoder()
        path = self.copy("rollout.jsonl.zst")
        path.write_bytes(path.read_bytes() + b"corrupt trailing frame")
        self.configure_sync()
        with contextlib.redirect_stderr(io.StringIO()):
            failed = self.c.sync_mode(str(self.sessions))
        self.assertEqual(failed["compressed_files_failed"], 1)
        self.assertEqual(self.state, {})
        self.c.post_session.assert_not_called()
        self.copy("rollout.jsonl.zst")
        self.assertEqual(self.c.sync_mode(str(self.sessions))["status"], "success")
        self.c.post_session.assert_called_once()

    def test_debounced_file_is_retryable(self):
        self.require_decoder()
        self.copy("rollout.jsonl.zst")
        self.configure_sync()
        self.c.post_session.return_value = {"skipped": "session_upload_debounce"}
        self.c.sync_mode(str(self.sessions))
        self.assertEqual(self.state, {})

    def test_summary_cli_is_json_and_uses_only_synthetic_logs(self):
        self.require_decoder()
        self.copy("rollout.jsonl.zst")
        result = subprocess.run([sys.executable, str(COLLECTOR), "--summary", str(self.sessions)], check=True, capture_output=True, text=True)
        payload = json.loads(result.stdout)
        self.assertTrue(payload["scan"]["complete"])
        self.assertEqual(payload["summary"]["total_tokens"], 150)


if __name__ == "__main__":
    unittest.main()
