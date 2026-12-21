"""Real stdio subprocess transport, synthetic RPC; never starts Codex/models."""
import concurrent.futures
import json
from pathlib import Path
import subprocess
import sys
import unittest

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / 'services/bridge')]
from codex_session import NativeSession, SessionError


class SessionTests(unittest.TestCase):
    def session(self, body, **limits):
        process = subprocess.Popen([sys.executable, '-u', '-c', body],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, text=True, encoding='utf-8')
        def cleanup():
            if process.poll() is None:
                process.terminate()  # Test-owned synthetic process only.
            process.wait(timeout=5)
            process.stdin.close()
            process.stdout.close()
        self.addCleanup(cleanup)
        return NativeSession(process, **limits)

    def test_interleaved_reverse_responses_and_server_request(self):
        session = self.session('''import json,sys
rows=[json.loads(sys.stdin.readline()) for _ in range(2)]
print(json.dumps({'method':'thread/goal/updated','params':{'status':'paused'}}),flush=True)
print(json.dumps({'id':rows[0]['id'],'method':'approval/request','params':{}}),flush=True)
for row in reversed(rows):print(json.dumps({'id':row['id'],'result':row['params']}),flush=True)
sys.stdin.read()
''')
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            a = pool.submit(session.call, 'read', {'thread': 'a'})
            b = pool.submit(session.call, 'read', {'thread': 'b'})
            self.assertEqual(a.result(timeout=5), {'thread': 'a'})
            self.assertEqual(b.result(timeout=5), {'thread': 'b'})
        self.assertEqual(session.events.get(timeout=1)['method'], 'thread/goal/updated')
        self.assertEqual(session.events.get(timeout=1)['method'], 'approval/request')
        self.assertEqual(len(session._pending), 0)

    def test_timeout_late_reply_cannot_acknowledge_next_call(self):
        session = self.session('''import json,sys,time
a=json.loads(sys.stdin.readline());time.sleep(.15)
print(json.dumps({'id':a['id'],'result':'late'}),flush=True)
b=json.loads(sys.stdin.readline());print(json.dumps({'id':b['id'],'result':'current'}),flush=True)
sys.stdin.read()
''')
        with self.assertRaisesRegex(SessionError, 'timed out'):
            session.call('set', {}, timeout=.04)
        self.assertEqual(session.call('get', {}, timeout=3), 'current')
        self.assertEqual(len(session._pending), 0)

    def test_disconnect_wakes_pending_without_resend(self):
        session = self.session('import sys;sys.stdin.readline()')
        with self.assertRaisesRegex(SessionError, 'closed'):
            session.call('set', {}, timeout=3)
        self.assertFalse(session.connected)
        self.assertEqual(len(session._pending), 0)

    def test_event_overflow_fails_closed_without_killing_process(self):
        session = self.session('''import sys,json
sys.stdin.readline()
for i in range(3):print(json.dumps({'method':'notice','params':{'i':i}}),flush=True)
sys.stdin.read()
''', max_events=2)
        with self.assertRaisesRegex(SessionError, 'backlog'):
            session.call('get', {}, timeout=3)
        self.assertEqual(session.events.qsize(), 2)
        self.assertIsNone(session.process.poll())

    def test_detach_does_not_terminate_owner(self):
        session = self.session('import sys;sys.stdin.read()')
        session.detach()
        self.assertIsNone(session.process.poll())
        with self.assertRaisesRegex(SessionError, 'detached'):
            session.call('set', {})

    def test_pending_limit_rejects_before_sending(self):
        session = self.session('import sys;sys.stdin.read()', max_pending=0)
        with self.assertRaisesRegex(SessionError, 'Too many'):
            session.call('set', {})
        self.assertEqual(session._next_id, 0)

    def test_malformed_reply_id_does_not_kill_reader(self):
        session = self.session('''import json,sys
row=json.loads(sys.stdin.readline())
print(json.dumps({'id':[],'result':'invalid'}),flush=True)
print(json.dumps({'id':row['id'],'result':'valid'}),flush=True)
sys.stdin.read()
''')
        self.assertEqual(session.call('get', {}, timeout=3), 'valid')

    def test_owner_async_and_control_reply_use_disjoint_ids(self):
        session = self.session('''import json,sys
rows=[json.loads(sys.stdin.readline()) for _ in range(2)]
for row in reversed(rows):print(json.dumps({'id':row['id'],'result':row['method']}),flush=True)
sys.stdin.read()
''')
        request_id = session.request('owner-initialize', {})
        self.assertEqual(session.call('control-read', {}, timeout=3), 'control-read')
        response = session.events.get(timeout=1)
        self.assertEqual(response['id'], request_id)
        self.assertEqual(response['result'], 'owner-initialize')
        self.assertEqual(len(session._pending), 0)

    def test_owner_async_timeout_is_bounded_without_killing_process(self):
        import time
        session = self.session('import sys;sys.stdin.read()')
        session.request('owner-resume', {}, timeout=.02)
        time.sleep(.04)
        self.assertFalse(session.connected)
        self.assertEqual(len(session._pending), 0)
        self.assertIsNone(session.process.poll())


if __name__ == '__main__':
    unittest.main()
