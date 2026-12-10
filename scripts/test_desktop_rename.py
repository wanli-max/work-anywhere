"""Isolated desktop rename HTTP/IPC regressions; never calls the real desktop."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services/bridge'))
import desktop_bridge as bridge
import desktop_send

THREAD = '11111111-1111-1111-1111-111111111111'
OTHER = '22222222-2222-2222-2222-222222222222'

class RenameTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        token = Path(self.tmp.name) / 'token'
        token.write_text('test-token')
        self.patch = patch.object(bridge, 'TOKEN_FILE', token)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), bridge.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def post(self, payload, thread=THREAD, token='test-token'):
        req = urllib.request.Request(f'http://127.0.0.1:{self.server.server_port}/threads/{thread}/rename',
            data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json', 'X-Voiceide-Bridge-Token': token})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def test_desktop_rename_route_delivers_exact_target_and_trimmed_title(self):
        def deliver(*args, **kwargs):
            request = json.loads(kwargs['input'])
            self.assertEqual(request, {'action': 'rename', 'thread_id': THREAD, 'title': 'new name'})
            return SimpleNamespace(stdout=json.dumps({'renamed': True, 'title': 'new name'}).encode(), returncode=0)
        with patch.object(bridge, 'visible_thread', return_value={'id': THREAD}), patch.object(bridge.subprocess, 'run', side_effect=deliver) as run:
            code, data = self.post({'title': '  new name  '})
            self.assertEqual((code, data.get('title')), (200, 'new name'))
            self.assertTrue(data['ok'])
            self.assertEqual(run.call_count, 1)

    def test_invalid_unknown_and_unauthorized_do_not_reach_desktop(self):
        with patch.object(bridge, 'visible_thread', return_value=None), patch.object(bridge.subprocess, 'run') as run:
            self.assertEqual(self.post({'title': 'name'})[0], 404)
            self.assertEqual(self.post({'title': 'name'}, token='wrong')[0], 403)
            for title in ['', '  ', None, 'x' * 201, 'two\nlines']:
                self.assertEqual(self.post({'title': title})[0], 400)
            run.assert_not_called()

    def test_desktop_failure_and_timeout_are_not_reported_as_success(self):
        with patch.object(bridge, 'visible_thread', return_value={'id': THREAD}):
            for result in [{'error': 'desktop unavailable'}, {}, {'renamed': False}]:
                with patch.object(bridge.subprocess, 'run', return_value=SimpleNamespace(stdout=json.dumps(result).encode(), returncode=0)):
                    code, data = self.post({'title': 'new name'})
                    self.assertEqual(code, 503)
                    self.assertIn('error', data)
            with patch.object(bridge.subprocess, 'run', side_effect=subprocess.TimeoutExpired('test', 20)):
                self.assertEqual(self.post({'title': 'new name'})[0], 503)

    def test_refreshed_snapshot_preserves_explicit_saved_name(self):
        project = {'id': THREAD, 'name': 'project', 'root': self.tmp.name}
        # A valid custom name must not be truncated to a preview or interpreted
        # as the historical request marker when the conversation is reopened.
        title = 'custom ## My request: ' + 'x' * 179
        with patch.object(bridge, 'project_roots', return_value=[project]), \
             patch.object(bridge, 'match_project', return_value=project), \
             patch.object(bridge, 'rpc', return_value={'data': [{'id': THREAD, 'cwd': self.tmp.name, 'name': title}]}), \
             patch.object(bridge.subprocess, 'run', return_value=SimpleNamespace(stdout=b'{"threads":[]}')), \
             patch.object(bridge, 'apply_recorded_runtime'), \
             patch.object(bridge, 'THREAD_CACHE', {}), patch.object(bridge, 'THREAD_CACHE_AT', 0), \
             patch.object(bridge, 'JOBS', {}):
            result = bridge.threads_snapshot()
            self.assertEqual(result['projects'][0]['threads'][0]['title'], title)

    def test_ipc_calls_persistent_desktop_title_tool_for_exact_thread(self):
        with patch.object(desktop_send, 'call_tool', return_value={}) as tool:
            self.assertEqual(desktop_send.rename(THREAD, 'new name'), {'renamed': True, 'title': 'new name'})
            tool.assert_called_once_with(THREAD, 'set_thread_title', {'threadId': THREAD, 'title': 'new name'})

    def test_immediate_projects_read_after_rename_does_not_return_old_snapshot(self):
        old = {'projects': [{'threads': [{'id': THREAD, 'title': 'old name'}]}]}
        fresh = {'projects': [{'threads': [{'id': THREAD, 'title': 'new name'}]}]}
        with patch.object(bridge, 'PROJECTS_SNAPSHOT', old), \
             patch.object(bridge, 'PROJECTS_SNAPSHOT_AT', bridge.time.monotonic()), \
             patch.object(bridge, 'visible_thread', return_value={'id': THREAD}), \
             patch.object(bridge.subprocess, 'run', return_value=SimpleNamespace(stdout=b'{"renamed":true}', returncode=0)), \
             patch.object(bridge, 'threads_snapshot', return_value=fresh):
            self.assertEqual(self.post({'title': 'new name'})[0], 200)
            self.assertEqual(bridge.get_projects_snapshot(), fresh)

class SnapshotGenerationTests(unittest.TestCase):
    def setUp(self):
        for name, value in [('PROJECTS_SNAPSHOT', None), ('PROJECTS_SNAPSHOT_AT', 0.0),
                            ('PROJECTS_SNAPSHOT_GENERATION', 0), ('PROJECTS_REFRESHING', False),
                            ('THREAD_CACHE', {'sentinel': {}}), ('THREAD_CACHE_AT', 0.0)]:
            p = patch.object(bridge, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_old_background_read_cannot_refill_cache_after_invalidation(self):
        started, release = threading.Event(), threading.Event()
        workers = []
        original_thread = threading.Thread
        def spawn(*args, **kwargs):
            worker = original_thread(*args, **kwargs)
            workers.append(worker)
            return worker
        def old_read():
            started.set()
            if not release.wait(2):
                raise RuntimeError('test barrier timeout')
            return {'projects': ['old']}
        with patch.object(bridge, 'threads_snapshot', side_effect=old_read), \
             patch.object(bridge.threading, 'Thread', side_effect=spawn):
            try:
                bridge.refresh_projects_async()
                self.assertTrue(started.wait(2))
                bridge.invalidate_projects_snapshot()
            finally:
                release.set()
                for worker in workers:
                    worker.join(2)
            self.assertTrue(all(not w.is_alive() for w in workers))
            self.assertIsNone(bridge.PROJECTS_SNAPSHOT)
            self.assertFalse(bridge.PROJECTS_REFRESHING)

    def test_synchronous_read_retries_when_rename_commits_during_read(self):
        calls = []
        def read():
            calls.append(True)
            if len(calls) == 1:
                bridge.invalidate_projects_snapshot()
                return {'projects': ['old']}
            return {'projects': ['new']}
        with patch.object(bridge, 'threads_snapshot', side_effect=read):
            self.assertEqual(bridge.get_projects_snapshot(), {'projects': ['new']})
            self.assertEqual(len(calls), 2)

    def test_inflight_metadata_read_cannot_restore_old_thread_cache(self):
        project = {'id': 'p', 'name': 'project', 'root': str(ROOT)}
        row = {'id': THREAD, 'cwd': str(ROOT), 'name': 'old name'}
        with patch.object(bridge, 'project_roots', return_value=[project]), \
             patch.object(bridge, 'match_project', return_value=project), \
             patch.object(bridge, 'THREAD_METADATA_READER', return_value=[row]), \
             patch.object(bridge.subprocess, 'run', return_value=SimpleNamespace(stdout=b'{"threads":[]}')), \
             patch.object(bridge, 'apply_recorded_runtime', side_effect=lambda *_: bridge.invalidate_projects_snapshot()), \
             patch.object(bridge.codex_native, 'read_goals_sqlite', return_value={}):
            bridge.threads_snapshot()
            self.assertEqual(bridge.THREAD_CACHE, {'sentinel': {}})
            self.assertEqual(bridge.THREAD_CACHE_AT, 0.0)


class CloudRoutingTests(unittest.TestCase):
    def test_cloud_routes_rename_to_selected_desktop_machine(self):
        sys.path.insert(0, str(ROOT / 'services/api'))
        from test_api_machines import MachineRoutingTests
        fixture = MachineRoutingTests()
        fixture.setUp()
        try:
            # Use the actual desktop HTTP handler behind the cloud API, with IPC
            # replaced at the last boundary so no real conversation is modified.
            fixture.b218.server.RequestHandlerClass = bridge.Handler
            with patch.object(bridge, 'TOKEN_FILE', fixture.token218), \
                 patch.object(bridge, 'visible_thread', side_effect=lambda tid: {'id': tid} if tid == THREAD else None), \
                 patch.object(bridge.subprocess, 'run', return_value=SimpleNamespace(stdout=b'{"renamed":true}', returncode=0)) as run:
                status, data = fixture.call_json('/api/codex/threads/' + THREAD + '/rename?machine=218', {'title': '  renamed  '})
                self.assertEqual((status, data), (200, {'ok': True, 'title': 'renamed'}))
                self.assertEqual(json.loads(run.call_args.kwargs['input']), {'action': 'rename', 'thread_id': THREAD, 'title': 'renamed'})
                self.assertEqual(fixture.b217.seen, [])
                self.assertEqual(fixture.call_json('/api/codex/threads/' + OTHER + '/rename?machine=218', {'title': 'do not create'})[0], 404)
                self.assertEqual(run.call_count, 1)
        finally:
            fixture.tearDown()


if __name__ == '__main__':
    unittest.main()
