"""Actual API/relay/bridge HTTP; native mode RPC is controlled, no model turns."""
import copy
import unittest
import json
import sqlite3
import urllib.request
import urllib.error
from unittest.mock import patch
import test_goal_control as fixture
import test_desktop_queue as desktop


class PlanHTTP(unittest.TestCase):
    def setUp(self):
        self.case = fixture.GoalHTTPTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.case.url = self.case.case.base + '/collaboration-mode'
        self.bridge = self.case.b
        self.value = {'known': True, 'mode': 'default', 'revision': 'a' * 64}
        self.calls = []
        def write(binary, tid, target, **expected):
            self.calls.append((tid, target, expected))
            self.value = {'known': True, 'mode': target, 'revision': 'b' * 64}
            return self.value.copy()
        for name, value in (('read_mode', lambda *args: self.value.copy()), ('set_mode', write)):
            active = patch.object(self.bridge.codex_plan, name, value)
            active.start()
            self.addCleanup(active.stop)
        self.payload = {'mode': 'plan', 'expected_mode': 'default', 'expected_revision': 'a' * 64}

    def test_relay_native_read_write_restore_and_preserve_queue(self):
        before = copy.deepcopy(self.bridge.STATE['jobs'])
        self.assertEqual(self.case.call()[1]['mode'], 'default')
        code, result = self.case.call(body=self.payload)
        self.assertEqual(code, 200)
        self.assertEqual(result['mode'], 'plan')
        self.assertEqual(self.case.call()[1]['mode'], 'plan')
        code, result = self.case.call(body={'mode': 'default', 'expected_mode': 'plan', 'expected_revision': 'b' * 64})
        self.assertEqual(code, 200)
        self.assertEqual(result['mode'], 'default')
        self.assertEqual(self.bridge.STATE['jobs'], before)
        self.assertEqual(self.case.starts, [])

    def test_auth_provider_runtime_stale_and_invalid_requests(self):
        self.assertEqual(self.case.call(body=self.payload, user=None)[0], 401)
        self.assertEqual(self.case.call(body={**self.payload, 'start': True})[0], 400)
        self.assertEqual(self.case.call(body={**self.payload, 'expected_revision': 'c' * 64})[0], 409)
        self.bridge.STATE['threads'][self.case.case.thread]['external_active'] = True
        self.assertEqual(self.case.call(body=self.payload)[0], 409)
        self.bridge.STATE['threads'][self.case.case.thread]['provider'] = 'claude'
        self.assertEqual(self.case.call(body=self.payload)[0], 403)
        self.assertEqual(self.calls, [])


class DesktopPlanHTTP(unittest.TestCase):
    def setUp(self):
        self.case = desktop.QueueTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.bridge = desktop.bridge
        self.home = self.case.root / 'profile'
        self.home.mkdir()
        self.rollout = self.home / 'rollout.jsonl'
        self.kind = 'idle'
        self.mode = 'default'
        self.calls = []
        self.persist()
        with sqlite3.connect(self.home / 'state_5.sqlite') as db:
            db.execute('CREATE TABLE threads (id TEXT, rollout_path TEXT)')
            db.execute('INSERT INTO threads VALUES (?,?)', (desktop.THREAD, str(self.rollout)))
        def write(binary, tid, target, **expected):
            self.calls.append((tid, target))
            self.mode = target
            self.persist()
            return self.bridge.codex_plan.read_mode(self.rollout, tid, self.home)
        for target, name, value in (
            (self.bridge, 'CODEX_HOME', self.home),
            (self.bridge, 'GOAL_RUNNERS', {}),
            (self.bridge, 'visible_thread', lambda tid: {'id': tid, 'status': {'type': self.kind}} if tid == desktop.THREAD else None),
            (self.bridge.GEMINI, 'has_thread', lambda tid: False),
            (self.bridge.codex_plan, 'set_mode', write),
        ):
            active = patch.object(target, name, value)
            active.start()
            self.addCleanup(active.stop)
        self.payload = {'mode': 'plan', 'expected_mode': 'default'}

    def persist(self):
        rows = [{'type': 'session_meta', 'payload': {'id': desktop.THREAD}},
                {'type': 'event_msg', 'payload': {'type': 'thread_settings_applied', 'thread_settings': {
                    'collaboration_mode': {'mode': self.mode, 'settings': {'model': 'synthetic-model'}}}}}]
        self.rollout.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')

    def call(self, body=None, token='test-token', tid=desktop.THREAD):
        request = urllib.request.Request('http://127.0.0.1:%d/threads/%s/collaboration-mode' % (self.case.server.server_port, tid),
            data=json.dumps(body).encode() if body is not None else None,
            headers={'Content-Type': 'application/json', 'X-Voiceide-Bridge-Token': token})
        try: response = urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as error: response = error
        with response: return response.status, json.load(response)

    def test_real_sqlite_profile_read_and_busy_queue_then_restore(self):
        before = copy.deepcopy(self.bridge.JOBS)
        self.assertEqual(self.call()[1]['mode'], 'default')
        self.assertEqual(self.call(self.payload)[0], 409)
        self.assertEqual(self.bridge.JOBS, before)
        self.bridge.JOBS[desktop.JOB]['status'] = 'completed'
        self.assertEqual(self.call(self.payload)[0], 200)
        self.assertEqual(self.call()[1]['mode'], 'plan')
        self.assertEqual(self.call({'mode': 'default', 'expected_mode': 'plan'})[0], 200)
        self.assertEqual(self.call()[1]['mode'], 'default')
        self.assertEqual(len(self.calls), 2)

    def test_unknown_outside_profile_and_auth_never_write(self):
        self.assertEqual(self.call(self.payload, token='bad')[0], 403)
        self.assertEqual(self.call(self.payload, tid=desktop.OTHER)[0], 404)
        (self.case.root / 'outside.jsonl').write_bytes(self.rollout.read_bytes())
        with sqlite3.connect(self.home / 'state_5.sqlite') as db:
            db.execute('UPDATE threads SET rollout_path=?', (str(self.case.root / 'outside.jsonl'),))
        self.assertFalse(self.call()[1]['known'])
        self.assertEqual(self.call(self.payload)[0], 503)
        self.assertEqual(self.calls, [])


if __name__ == '__main__':
    unittest.main()
