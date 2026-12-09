"""Desktop queue cancellation: real HTTP, disk state, dispatch races; no live sessions."""
import json
from pathlib import Path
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
THREAD = '11111111-1111-1111-1111-111111111111'
OTHER = '22222222-2222-2222-2222-222222222222'
JOB = 'a' * 32

class QueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.token = self.root / 'token'
        self.token.write_text('test-token')
        for name, value in [('TOKEN_FILE', self.token), ('QUEUE_DIR', self.root / 'pending'), ('JOBS', {}), ('QUEUE_WORKERS', set())]:
            item = patch.object(bridge, name, value)
            item.start()
            self.addCleanup(item.stop)
        bridge.QUEUE_DIR.mkdir()
        self.seed(JOB)
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), bridge.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def seed(self, job_id, thread=THREAD, status='waiting'):
        job = {'id': job_id, 'thread_id': thread, 'status': status, 'input_text': 'queued message',
               'cwd': str(self.root), 'started_at': 1, 'events': []}
        bridge.JOBS[job_id] = job
        (bridge.QUEUE_DIR / (job_id + '.json')).write_text(json.dumps(job))

    def post(self, job=JOB, token='test-token'):
        request = urllib.request.Request(f'http://127.0.0.1:{self.server.server_port}/jobs/{job}/cancel',
            data=b'{}', headers={'Content-Type': 'application/json', 'X-Voiceide-Bridge-Token': token})
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            return error.code, json.load(error)

    def test_cancel_route_removes_only_selected_pending_file(self):
        self.seed('b' * 32)
        self.seed('c' * 32, OTHER)
        code, data = self.post()
        self.assertEqual((code, data.get('status')), (200, 'cancelled'))
        self.assertEqual(data['thread_id'], THREAD)
        self.assertFalse((bridge.QUEUE_DIR / (JOB + '.json')).exists())
        self.assertEqual(bridge.JOBS['b' * 32]['status'], 'waiting')
        self.assertTrue((bridge.QUEUE_DIR / ('c' * 32 + '.json')).exists())
        self.assertEqual(self.post(), (code, data), 'repeated cancellation is idempotent')

    def test_cancelled_job_does_not_return_after_restore(self):
        self.assertEqual(self.post()[0], 200)
        bridge.JOBS.clear()
        bridge.restore_queue()
        self.assertNotIn(JOB, bridge.JOBS)

    def test_started_unknown_and_unauthorized_requests(self):
        bridge.JOBS[JOB]['status'] = 'running'
        self.assertEqual(self.post()[0], 409)
        self.assertEqual(bridge.JOBS[JOB]['status'], 'running')
        self.assertEqual(self.post('d' * 32)[0], 404)
        self.assertEqual(self.post(token='bad')[0], 403)

    def test_disk_failure_does_not_claim_success(self):
        with patch.object(Path, 'unlink', side_effect=PermissionError('disk blocked')):
            self.assertEqual(self.post()[0], 503)
        self.assertEqual(bridge.JOBS[JOB]['status'], 'waiting')
        self.assertTrue((bridge.QUEUE_DIR / (JOB + '.json')).exists())

    def test_claim_and_cancel_have_single_winner(self):
        sending = bridge.claim_waiting_job(JOB)
        self.assertIsNotNone(sending)
        self.assertEqual(self.post()[0], 409)
        self.assertTrue(sending.exists())
        bridge.JOBS[JOB]['status'] = 'waiting'
        sending.replace(bridge.QUEUE_DIR / (JOB + '.json'))
        self.assertEqual(self.post()[0], 200)
        self.assertIsNone(bridge.claim_waiting_job(JOB))

    def test_cancel_during_status_check_never_dispatches(self):
        fake_db = SimpleNamespace(execute=lambda *args: SimpleNamespace(fetchone=lambda: ('turn', 'completed', 123)), close=lambda: None)
        def check(*args, **kwargs):
            self.assertEqual(self.post()[0], 200)
            return SimpleNamespace(stdout=json.dumps({'threads': [{'id': THREAD, 'status': 'idle'}]}).encode())
        with patch.object(bridge.sqlite3, 'connect', return_value=fake_db), \
             patch.object(bridge.subprocess, 'run', side_effect=check), \
             patch.object(bridge, 'run_turn') as send:
            bridge.queue_worker(THREAD)
        send.assert_not_called()
        self.assertFalse(bridge.QUEUE_WORKERS)

    def test_refreshed_history_exposes_only_waiting_jobs_for_target_thread(self):
        self.seed('b' * 32, OTHER)
        with patch.object(bridge, 'visible_thread', return_value={'id': THREAD}), \
             patch.object(bridge, 'history', return_value={'messages': [], 'next_cursor': None}):
            def get():
                request = urllib.request.Request(f'http://127.0.0.1:{self.server.server_port}/threads/{THREAD}?queue=separate',
                    headers={'X-Voiceide-Bridge-Token': 'test-token'})
                with urllib.request.urlopen(request) as response:
                    return json.load(response)['queued_instructions']
            self.assertEqual([job['id'] for job in get()], [JOB])
            self.assertEqual(self.post()[0], 200)
            self.assertEqual(get(), [])

    def test_cloud_cancel_reaches_selected_real_desktop_bridge(self):
        sys.path.insert(0, str(ROOT / 'services/api'))
        from test_api_machines import MachineRoutingTests
        fixture = MachineRoutingTests()
        fixture.setUp()
        try:
            fixture.use({'jontyhuang': {'machines': [
                {'id': '217', 'label': 'test', 'bridge_port': self.server.server_port, 'bridge_token_file': str(self.token)},
                fixture.machine('218')]}})
            code, data = fixture.call_json('/api/codex/jobs/' + JOB + '/cancel?machine=217', {})
            self.assertEqual((code, data.get('status')), (200, 'cancelled'))
            self.assertEqual(fixture.b218.seen, [])
        finally:
            fixture.tearDown()

if __name__ == '__main__':
    unittest.main()
