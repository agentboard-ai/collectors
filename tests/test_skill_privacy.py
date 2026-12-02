"""Synthetic privacy regressions; no real user logs, configs, or uploads."""
import builtins
import contextlib
import importlib.util
import io
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

COLLECTORS = Path(os.environ.get('AGENTBOARD_TEST_COLLECTORS_DIR', Path(__file__).resolve().parents[1] / 'collectors'))
PRIVATE = 'private-skill-never-upload'
RETIRED = {'skill_breakdown', 'installed_skills', 'installed_skill_snapshots'}


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, COLLECTORS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SkillPrivacyTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.sessions = self.root / 'sessions'
        self.sessions.mkdir()
        self.project = self.root / 'project'
        self.project.mkdir()
        self.c = load('collect', 'collect.py')
        with mock.patch.dict(sys.modules, {'collect': self.c}):
            self.cowork = load('cowork_under_test', 'collect_claude_cowork.py')
        for module in (self.c, self.cowork):
            module.AGENTBOARD_DIR = str(self.root / 'state')
            module.log_sync = mock.Mock()
            module.log_sync_error = mock.Mock()
            module.mark_last_success = mock.Mock()
            module.emit_json = mock.Mock()
        self.c.HOST_ID = 'test'
        self.c.acquire_sync_lock = lambda: None
        self.c.load_sync_state = lambda: ('unused', {}, False)
        self.c.save_sync_state = mock.Mock()
        self.cowork.STATE_PATH = str(self.root / 'cowork-state.json')
        self.config = {'api': 'https://example.invalid/api/checkin', 'token': 'synthetic-token'}
        self.c.load_config = lambda: self.config
        self.real_post_checkin = self.c.post_checkin
        self.c.post_checkin = mock.Mock(side_effect=lambda api, payload: {'checkin': {}, 'reasoning_version': payload.get('reasoning_version')})
        for base in (self.root / '.claude', self.root / '.codex', self.project / '.claude', self.project / '.codex'):
            path = base / 'skills' / PRIVATE / 'SKILL.md'
            path.parent.mkdir(parents=True)
            path.write_text('---\nname: ' + PRIVATE + '\ndescription: ' + PRIVATE + '\n---\n' + PRIVATE)
        self.transcript = self.sessions / 'synthetic.jsonl'
        events = [
            {'type': 'system', 'timestamp': '2026-12-01T11:59:59Z'},
            {'type': 'user', 'timestamp': '2026-12-01T12:00:00Z', 'message': {'content': '<command-name>/' + PRIVATE + '</command-name>'}},
            {'type': 'assistant', 'timestamp': '2026-12-01T12:00:02Z', 'message': {
                'id': 'synthetic-response', 'usage': {'input_tokens': 100, 'output_tokens': 50, 'cache_read_input_tokens': 80},
                'content': [
                    {'type': 'tool_use', 'id': 'skill-call', 'name': 'Skill', 'input': {'skill': PRIVATE}},
                    {'type': 'tool_use', 'id': 'read-call', 'name': 'Read', 'input': {'file_path': '/synthetic/file'}},
                ],
            }},
        ]
        self.transcript.write_text(''.join(json.dumps(event) + '\n' for event in events))
        self.entry = {'session_id': 'synthetic', 'transcript': str(self.transcript), 'project_dir': str(self.project), 'selected_folders': [str(self.project)]}

    @contextlib.contextmanager
    def no_skill_reads(self):
        reads = []
        original_open, original_scandir = builtins.open, os.scandir
        def guarded_open(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and ('skills' in Path(path).parts or Path(path).name == 'SKILL.md'):
                reads.append(str(path))
                raise AssertionError('skill metadata read')
            return original_open(path, *args, **kwargs)
        def guarded_scandir(path):
            if isinstance(path, (str, os.PathLike)) and 'skills' in Path(path).parts:
                reads.append(str(path))
                raise AssertionError('skill directory scan')
            return original_scandir(path)
        with mock.patch('builtins.open', guarded_open), mock.patch('os.scandir', guarded_scandir), mock.patch.dict(os.environ, {'HOME': str(self.root)}):
            yield
        self.assertEqual(reads, [])

    def assert_private_absent(self, payload):
        self.assertNotIn(PRIVATE, json.dumps(payload))
        if isinstance(payload, dict):
            self.assertFalse(RETIRED.intersection(payload))

    def assert_stats(self, stats):
        self.assertEqual(stats['provider_total_tokens'], 230)
        self.assertEqual(stats['input_tokens'], 100)
        self.assertEqual(stats['output_tokens'], 50)
        self.assertEqual(stats['messages'], 2)
        self.assertEqual(stats['tool_calls'], 2)
        self.assertGreater(stats['coding_time_mins'], 0)
        self.assertIn({'tool': 'Skill', 'count': 1, 'percentage': 50}, stats['tool_breakdown'])
        self.assert_private_absent(stats)

    def test_claude_summary_retains_counts_without_skill_details(self):
        with self.no_skill_reads():
            self.c.summary_mode(str(self.sessions))
        summary = self.c.emit_json.call_args.args[0]
        self.assert_private_absent(summary)
        self.assert_stats(summary['sessions'][0])

    def test_claude_hook_does_not_scan_skills_or_upload_names(self):
        with self.no_skill_reads(), mock.patch.object(sys, 'argv', ['collect.py', 'synthetic', str(self.transcript), str(self.project)]):
            self.c.main()
        self.c.post_checkin.assert_called_once()
        self.assert_stats(self.c.post_checkin.call_args.args[1])

    def test_claude_daemon_sync_omits_skill_metadata(self):
        with self.no_skill_reads():
            result = self.c.sync_mode(str(self.sessions))
        self.assertEqual(result['errors'], 0)
        payloads = [call.args[1] for call in self.c.post_checkin.call_args_list]
        self.assertTrue(payloads)
        for payload in payloads:
            self.assert_private_absent(payload)
        self.assert_stats(next(p for p in payloads if 'provider_total_tokens' in p))

    def test_cowork_sync_omits_skill_metadata(self):
        self.cowork.resolve_cowork_dir = lambda value: str(self.sessions)
        self.cowork.discover_sessions = lambda value: [self.entry]
        with self.no_skill_reads():
            result = self.cowork.sync_mode(str(self.sessions))
        self.assertEqual(result['errors'], 0)
        self.c.post_checkin.assert_called_once()
        self.assert_stats(self.c.post_checkin.call_args.args[1])

    def test_both_payload_builders_ignore_obsolete_stats(self):
        stats = self.c.parse_transcript(str(self.transcript), str(self.project))['2026-12-01']
        stats.update(skill_breakdown=[{'skill_name': PRIVATE}], installed_skills=[{'description': PRIVATE}], installed_skill_snapshots=[PRIVATE])
        for module in (self.c, self.cowork):
            self.c.post_checkin.reset_mock()
            module.post_session(self.config, 'synthetic', '2026-12-01', stats)
            self.assert_stats(self.c.post_checkin.call_args.args[1])

    def test_real_http_upload_retry_and_cache_preserve_counts_without_private_fields(self):
        payloads = []
        class Capture(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_POST(self):
                payloads.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                self.send_response(503 if len(payloads) == 1 else 200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps({'checkin': {}, 'reasoning_version': payloads[-1].get('reasoning_version')}).encode())
        server = ThreadingHTTPServer(('127.0.0.1', 0), Capture)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            config = dict(self.config, api='http://127.0.0.1:%d/api/checkin' % server.server_port)
            stats = self.c.parse_transcript(str(self.transcript), str(self.project))['2026-12-01']
            with mock.patch.object(self.c, 'post_checkin', self.real_post_checkin):
                with self.assertRaises(RuntimeError):
                    self.c.post_session(config, 'wire-fixture', '2026-12-01', stats)
                self.c.post_session(config, 'wire-fixture', '2026-12-01', stats)
                cached = self.c.post_session(config, 'wire-fixture', '2026-12-01', stats)
                self.assertEqual(cached['skipped'], 'unchanged_payload')
                self.cowork.post_session(config, 'wire-cowork', '2026-12-01', stats)
            self.assertEqual(len(payloads), 3)  # Failed attempt, retry, Cowork; no cached re-upload.
            for payload in payloads:
                self.assert_stats(payload)
        finally:
            server.shutdown()
            thread.join(timeout=2)
            server.server_close()

    def test_cowork_upgrade_preserves_old_acknowledged_file_state(self):
        Path(self.cowork.STATE_PATH).write_text(json.dumps({'_collector_version': '1.3.4-cowork.2', 'files': {'synthetic': '1:2'}}))
        self.assertEqual(self.cowork.load_sync_state(), ({'synthetic': '1:2'}, False))
        self.cowork.save_sync_state({'synthetic': '1:2'})
        self.assertEqual(self.cowork.load_sync_state(), ({'synthetic': '1:2'}, False))


if __name__ == '__main__':
    unittest.main()
