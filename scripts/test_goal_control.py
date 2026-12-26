"""Durable Goal mutations; synthetic native RPC, real HTTP/relay and temporary storage."""
import copy
import json
from pathlib import Path
import tempfile
import threading
import unittest
import uuid
from unittest.mock import patch
import test_attachment_http as http_fixture
import test_desktop_queue as desktop_fixture
from goal_control import GoalControl, revision


class GoalUsageTests(unittest.TestCase):
    def test_native_task_times_follow_latest_turn_and_preserve_cached_catalog(self):
        import codex_native
        import sqlite3
        import time
        from contextlib import closing
        now = int(time.time())
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / 'thread_history_1.sqlite'
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute('CREATE TABLE thread_turns(thread_id,status,started_at,completed_at,rollout_ordinal)')
                conn.executemany('INSERT INTO thread_turns VALUES (?,?,?,?,?)', [
                    ('one', 'completed', now-85, now-80, 1),
                    ('one', 'inProgress', now-50, None, 2),
                    ('two', 'interrupted', (now-30)*1000, (now-1)*1000, 1)])
            threads = [
                {'id': 'web', 'status': {'type': 'active'}},
                {'id': 'end', 'updated_at': now}, {'id': 'later', 'last_message_at': now},
                {'id': 'other', 'updated_at': now}, {'id': 'same', 'updated_at': now, 'provider': 'claude'}]
            catalog = {'projects': [{'provider': 'codex', 'threads': threads}]}
            result = codex_native.with_task_times(catalog, {'web': 'one', 'end': 'two', 'later': 'two', 'same': 'two'}, temp)
            self.assertTrue(all('task' not in row for row in threads))
            data = result['projects'][0]['threads']
            self.assertEqual(data[0]['task'], {'started_at': now-50})
            self.assertEqual(data[1]['task'], {'started_at': now-30, 'ended_at': now-1, 'outcome': 'cancelled'})
            self.assertTrue(all('task' not in row for row in data[2:]))

    def test_missing_native_usage_is_unknown_not_zero(self):
        import codex_native
        for fields in ({}, {'tokens_used': None}, {'tokensUsed': None}):
            goal = codex_native.normalize_goal({'objective': 'synthetic usage goal', **fields})
            self.assertIsNone(goal['tokens_used'])

    def test_real_zero_and_each_goal_count_are_preserved(self):
        import codex_native
        for field in ('tokens_used', 'tokensUsed'):
            for count in (0, 42, 1234, 8270000):
                self.assertEqual(codex_native.normalize_goal({field: count})['tokens_used'], count)
        self.assertEqual(codex_native.normalize_goal({'tokensUsed': 0, 'tokens_used': 99})['tokens_used'], 0)

    def test_sqlite_unknown_and_known_usage_stay_on_their_own_goal(self):
        import sqlite3
        from contextlib import closing
        import codex_native
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp) / 'goal stats # one'; home.mkdir()
            with closing(sqlite3.connect(home / 'goals_1.sqlite')) as db, db:
                db.execute('CREATE TABLE thread_goals (thread_id TEXT, objective TEXT, status TEXT, token_budget INTEGER, tokens_used INTEGER, time_used_seconds INTEGER, created_at_ms INTEGER, updated_at_ms INTEGER)')
                db.executemany('INSERT INTO thread_goals VALUES (?,?,?,?,?,?,?,?)', [
                    ('unknown', 'goal without usage', 'paused', None, None, 0, 0, 0),
                    ('known', 'goal with usage', 'active', None, 8270000, 3, 0, 0)])
            goals = codex_native.read_goals_sqlite(Path(home))
            self.assertIsNone(goals['unknown']['tokens_used'])
            self.assertEqual(goals['known']['tokens_used'], 8270000)


class GoalControlTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.tid = str(uuid.uuid4())
        self.goal = {'objective': 'synthetic goal', 'status': 'paused', 'token_budget': None}
        self.runtime = {'state': 'idle', 'pending': False}
        self.writes = []; self.starts = []; self.clears = []
        self.controller = self.make()

    def make(self):
        def write(fields):
            self.writes.append(fields); self.goal.update(fields)
            return {'goal': copy.deepcopy(self.goal)}
        def clear():
            self.clears.append(True); self.goal = None
            return {'cleared': True}
        return GoalControl(self.directory, self.tid, lambda: {'goal': copy.deepcopy(self.goal)},
                           lambda: dict(self.runtime), write, clear,
                           lambda *args: self.starts.append(args) or True)

    def request(self, **fields):
        return {'operation_id': uuid.uuid4().hex, 'expected_revision': revision(self.goal), **fields}

    def test_goal_state_does_not_imply_idle_and_release_requires_manual_new_intent(self):
        for index, status in enumerate(('paused', 'blocked')):
            self.goal['status'] = status
            self.runtime['state'] = 'running'
            body = self.request(status='active', start=True)
            code, data = self.controller.mutate(body)
            self.assertEqual(code, 409); self.assertEqual(data['goal']['status'], status)
            self.runtime['state'] = 'idle'
            self.assertEqual(self.controller.mutate(body)[0], 409)
            self.assertEqual(len(self.starts), index)
            self.assertEqual(self.controller.mutate(self.request(status='active', start=True))[0], 200)
        self.assertEqual(len(self.starts), 2)

    def test_native_idle_writer_conflict_does_not_clear_or_start(self):
        self.controller.clear = lambda: (_ for _ in ()).throw(RuntimeError('thread-store conflict: active writer'))
        code, data = self.controller.mutate(self.request(), clear=True)
        self.assertEqual(code, 409); self.assertTrue(data['runtime']['writer_busy'])
        self.assertNotIn('原生窗口', data['error'])
        self.assertIn('来源未确认', data['error'])
        self.assertIn('原生客户端', data['error'])
        self.assertEqual(self.goal['status'], 'paused'); self.assertFalse(self.starts)

    def test_duplicate_lost_response_persists_across_controller_instances(self):
        body = self.request(status='active', start=True)
        code, _ = self.controller.mutate(body)
        self.assertEqual(code, 200)
        code, data = self.make().mutate(body)
        self.assertTrue(data['replayed']); self.assertFalse(data['started'])
        self.assertEqual((len(self.writes), len(self.starts)), (1, 1))
        body['status'] = 'paused'
        self.assertEqual(self.controller.mutate(body)[0], 409)

    def test_partial_write_and_start_timeout_never_replayed(self):
        def uncertain(fields):
            self.writes.append(fields); self.goal.update(fields)
            raise TimeoutError('lost response')
        self.controller.write = uncertain
        body = self.request(status='active', start=True)
        code, data = self.controller.mutate(body)
        self.assertEqual(code, 200); self.assertTrue(data['reconciled'])
        self.assertFalse(self.starts)
        self.controller.mutate(body); self.assertEqual(len(self.writes), 1)
        def lost_start(*args):
            self.starts.append(args); raise TimeoutError('lost start response')
        self.controller.starter = lost_start
        next_body = self.request(status='active', start=True)
        code, data = self.controller.mutate(next_body)
        self.assertTrue(data['start_unknown'])
        self.make().mutate(next_body); self.assertEqual(len(self.starts), 1)

    def test_stale_revision_cache_pending_unknown_and_changed_after_write(self):
        stale = self.request(status='active', start=True); self.goal['objective'] = 'changed elsewhere'
        self.assertEqual(self.controller.mutate(stale)[0], 409)
        self.controller.reader = lambda: {'goal': self.goal, 'warning': 'RPC failed'}
        self.assertEqual(self.controller.mutate(self.request(status='active', start=True))[0], 503)
        self.controller = self.make(); self.runtime['pending'] = True
        self.assertEqual(self.controller.mutate(self.request(status='active', start=True))[0], 200)
        self.assertFalse(self.starts)
        self.runtime.update(state='unknown', pending=False)
        self.assertTrue(self.controller.mutate(self.request(status='active', start=True))[1]['needs_start_confirmation'])
        self.runtime['state'] = 'idle'
        def changed(fields):
            self.goal['status'] = 'blocked'; return {'goal': self.goal}
        self.controller.write = changed
        self.assertEqual(self.controller.mutate(self.request(objective='new', start=True))[0], 409)
        self.assertFalse(self.starts)

    def test_concurrent_controller_and_storage_failure_have_no_extra_effect(self):
        entered = threading.Event(); release = threading.Event()
        original = self.controller.write
        def wait(fields):
            entered.set(); release.wait(3); return original(fields)
        self.controller.write = wait
        thread = threading.Thread(target=lambda: self.controller.mutate(self.request(status='active')))
        thread.start(); self.addCleanup(thread.join); self.addCleanup(release.set)
        self.assertTrue(entered.wait(2))
        self.assertEqual(self.make().mutate(self.request(status='blocked'))[0], 409)
        release.set(); thread.join(3); self.assertEqual(len(self.writes), 1)
        with patch('goal_control.atomic_json', side_effect=OSError('disk full')):
            with self.assertRaises(OSError): self.controller.mutate(self.request(status='paused'))
        self.assertEqual(len(self.writes), 1)

    def test_missing_receipt_and_invalid_options_cannot_start(self):
        self.controller.reader = lambda: {}
        self.assertFalse(self.controller.snapshot()['goal_known'])
        self.assertEqual(self.controller.mutate(self.request(status='active', start=True))[0], 503)
        self.assertFalse(self.writes); self.assertFalse(self.starts)
        for fields in ({'start': 'true'}, {'token_budget': True}, {'operation_id': ''}, {'objective': '\ud800'}):
            with self.assertRaises((ValueError, UnicodeError)):
                self.controller.mutate(self.request(status='active', **fields))


class DesktopGoalTests(unittest.TestCase):
    def setUp(self):
        self.case = desktop_fixture.QueueTests(); self.case.setUp(); self.addCleanup(self.case.doCleanups)
        self.b = desktop_fixture.bridge
        self.goal = {'objective': 'desktop synthetic goal', 'status': 'paused', 'token_budget': None}
        self.kind = 'idle'; self.calls = []
        def write(binary, tid, **fields):
            self.calls.append(fields); self.goal.update(fields); return {'goal': self.goal.copy()}
        self._orig_visible_thread = self.b.visible_thread
        for name, value in (
            ('visible_thread', lambda tid: {'id': tid, 'cwd': str(self.case.root), 'status': {'type': self.kind}}),
            ('GOAL_RUNNERS', {}), ('stop_thread', None)):
            if hasattr(self.b, name):
                active = patch.object(self.b, name, value); active.start(); self.addCleanup(active.stop)
        for name, value in (('get_goal', lambda *a: {'goal': self.goal.copy()}), ('set_goal', write)):
            active = patch.object(self.b.codex_native, name, value); active.start(); self.addCleanup(active.stop)
        active = patch.object(self.b.GEMINI, 'has_thread', return_value=False); active.start(); self.addCleanup(active.stop)

    def post(self, body, clear=False):
        import urllib.request, urllib.error
        request = urllib.request.Request('http://127.0.0.1:%d/threads/%s/goal%s' % (
            self.case.server.server_port, desktop_fixture.THREAD, '/clear' if clear else ''),
            data=json.dumps(body).encode(), headers={'Content-Type': 'application/json', 'X-Voiceide-Bridge-Token': 'test-token'})
        try: response = urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as error: response = error
        with response: return response.status, json.load(response)

    def test_active_window_and_pending_runner_never_stopped_or_duplicated(self):
        queued = (self.b.QUEUE_DIR / (desktop_fixture.JOB + '.json')).read_bytes()
        runner = {'stop': threading.Event(), 'proc': None}
        self.b.GOAL_RUNNERS[desktop_fixture.THREAD] = runner
        with patch.object(self.b.threading, 'Thread') as spawn:
            self.assertFalse(self.b.start_goal_runner(desktop_fixture.THREAD, str(self.case.root), 'do not start'))
            spawn.assert_not_called()
        with patch.object(self.b, 'stop_goal_runner') as stop:
            self.assertEqual(self.post({'status': 'paused'})[0], 409)
            self.assertEqual(self.post({}, clear=True)[0], 409)
            stop.assert_not_called()
        self.assertFalse(runner['stop'].is_set()); self.assertFalse(self.calls)
        self.assertEqual((self.b.QUEUE_DIR / (desktop_fixture.JOB + '.json')).read_bytes(), queued)
        self.b.GOAL_RUNNERS.clear(); self.kind = 'active'
        self.assertEqual(self.post({'status': 'active', 'start': True})[0], 409)

    def test_idle_native_conflict_keeps_queue_and_manual_retry_after_release(self):
        queued = copy.deepcopy(self.b.JOBS)
        with patch.object(self.b.codex_native, 'set_goal', side_effect=RuntimeError('active writer')):
            self.assertEqual(self.post({'status': 'blocked'})[0], 409)
        self.assertEqual(self.post({'status': 'blocked'})[0], 200)
        self.assertEqual(self.goal['status'], 'blocked'); self.assertEqual(self.b.JOBS, queued)

    def test_owned_running_metadata_uses_same_session_without_start_or_stop(self):
        from unittest.mock import Mock
        requests = []
        def call(method, params):
            requests.append((method, params))
            self.assertEqual(params['threadId'], desktop_fixture.THREAD)
            if method == 'thread/goal/set':
                self.goal.update({k: v for k, v in params.items() if k in ('status', 'objective')})
            elif method == 'thread/goal/clear':
                self.goal = None
                return {'cleared': True}
            return {'goal': copy.deepcopy(self.goal)}
        session = Mock(connected=True, call=call)
        runner = {'stop': threading.Event(), 'proc': Mock(), 'session': session,
                  'ready': True, 'turn_id': 'synthetic-running-turn'}
        runner['proc'].poll.return_value = None
        self.b.GOAL_RUNNERS[desktop_fixture.THREAD] = runner
        queued = copy.deepcopy(self.b.JOBS)
        with (patch.object(self.b.codex_native, 'get_goal', side_effect=AssertionError('competing reader')),
             patch.object(self.b.codex_native, 'set_goal', side_effect=AssertionError('competing writer')),
             patch.object(self.b, 'stop_goal_runner') as stop):
            self.assertEqual(self.post({'status': 'paused'})[0], 200)
            self.assertEqual(self.post({'status': 'active', 'start': True})[0], 200)
            self.assertEqual(self.post({}, clear=True)[0], 200)
            stop.assert_not_called()
        self.assertEqual(runner['turn_id'], 'synthetic-running-turn')
        self.assertEqual(self.b.JOBS, queued)
        self.assertFalse(runner['stop'].is_set())
        self.assertNotIn('turn/start', [m for m, p in requests])

    def test_disconnected_owner_cannot_fall_back_to_competing_instance(self):
        from unittest.mock import Mock
        proc = Mock(); proc.poll.return_value = None
        self.b.GOAL_RUNNERS[desktop_fixture.THREAD] = {
            'stop': threading.Event(), 'proc': proc, 'ready': True,
            'session': Mock(connected=False), 'turn_id': None}
        with patch.object(self.b.codex_native, 'set_goal', side_effect=AssertionError('competing writer')):
            self.assertNotEqual(self.post({'status': 'active'})[0], 200)
        self.assertFalse(self.calls)

    def test_runner_retains_owner_after_pause_clear_and_completed_turn(self):
        import subprocess
        import sys
        import time
        script = '''import json,sys
goal={'objective':'synthetic runner goal','status':'active','tokensUsed':7};starts=0
def emit(value):print(json.dumps(value),flush=True)
for line in sys.stdin:
 r=json.loads(line);m=r.get('method');p=r.get('params',{});result={}
 if m=='thread/goal/set':
  if goal is None:goal={}
  goal.update({k:v for k,v in p.items() if k in ('status','objective')})
  result={'goal':goal};emit({'method':'thread/goal/updated','params':{'threadId':p['threadId'],'goal':goal}})
 elif m=='thread/goal/get':result={'goal':goal}
 elif m=='thread/goal/clear':goal=None;result={'cleared':True}
 elif m=='turn/start':starts+=1;result={'turn':{'id':'turn-'+str(starts)}}
 elif m=='test/complete':emit({'method':'turn/completed','params':{'threadId':p['threadId'],'turn':{'id':'turn-'+str(starts),'status':'completed'}}})
 elif m=='test/request':emit({'id':p['id'],'method':'item/commandExecution/requestApproval','params':{'threadId':p['threadId']}})
 elif m=='test/resolved':emit({'method':'serverRequest/resolved','params':{'threadId':p['threadId'],'requestId':p['id']}})
 elif m=='test/stats':result={'starts':starts}
 if 'id' in r:emit({'id':r['id'],'result':result})
'''
        proc = subprocess.Popen([sys.executable, '-u', '-c', script], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, encoding='utf-8')
        def cleanup():
            runner = self.b.GOAL_RUNNERS.get(desktop_fixture.THREAD)
            if runner: runner['stop'].set()
            if proc.poll() is None: proc.terminate()  # Test-owned synthetic process only.
            proc.wait(timeout=5); proc.stdin.close()
            if runner and runner.get('session'): runner['session']._reader.join(timeout=3)
            proc.stdout.close()
        self.addCleanup(cleanup)
        def wait_for(predicate):
            until = time.monotonic() + 4
            while not predicate() and time.monotonic() < until: time.sleep(.01)
            self.assertTrue(predicate())
        with (patch.object(self.b.codex_native, 'resolve_binary', return_value=sys.executable),
              patch.object(self.b.subprocess, 'Popen', return_value=proc) as launch):
            self.assertTrue(self.b.start_goal_runner(desktop_fixture.THREAD, str(self.case.root), 'synthetic turn'))
            wait_for(lambda: self.b.GOAL_RUNNERS[desktop_fixture.THREAD].get('ready'))
            runner = self.b.GOAL_RUNNERS[desktop_fixture.THREAD]
            session = runner['session']
            self.assertEqual(self.post({'status': 'paused'})[0], 200)
            self.assertEqual(self.post({}, clear=True)[0], 200)
            self.assertIsNone(proc.poll())
            self.assertEqual(runner['turn_id'], 'turn-1')
            session.call('test/complete', {'threadId': desktop_fixture.THREAD})
            wait_for(lambda: runner.get('turn_id') is None)
            self.assertIsNone(proc.poll())
            self.assertEqual(self.post({'objective': 'explicit restore', 'status': 'paused'})[0], 200)
            self.assertEqual(session.call('test/stats', {})['starts'], 1)
            # Resolved approvals must stop blocking controls and free the inbox.
            for request_id in range(35):
                session.call('test/request', {'threadId': desktop_fixture.THREAD, 'id': request_id})
                wait_for(lambda: bool(runner.get('requests')))
                session.call('test/resolved', {'threadId': desktop_fixture.THREAD, 'id': request_id})
                wait_for(lambda: not runner.get('requests'))
            session.call('test/request', {'threadId': desktop_fixture.THREAD, 'id': 99})
            wait_for(lambda: len(runner.get('requests', [])) == 1)
            session.call('test/resolved', {'threadId': desktop_fixture.OTHER, 'id': 99})
            session.call('test/resolved', {'threadId': desktop_fixture.THREAD, 'id': '99'})
            # A subsequent own-thread marker proves earlier events were processed.
            session.call('test/request', {'threadId': desktop_fixture.THREAD, 'id': 'marker'})
            wait_for(lambda: len(runner.get('requests', [])) == 2)
            self.assertEqual([r['id'] for r in runner['requests']], [99, 'marker'])
            session.call('test/resolved', {'threadId': desktop_fixture.THREAD, 'id': 99})
            session.call('test/resolved', {'threadId': desktop_fixture.THREAD, 'id': 'marker'})
            wait_for(lambda: not runner.get('requests'))
            self.assertTrue(session.connected)
            self.assertTrue(runner['ready'])
            self.assertEqual(session.call('test/stats', {})['starts'], 1)
            launch.assert_called_once()

    def test_unowned_runtime_invalidates_stale_thread_cache(self):
        import time
        tid = desktop_fixture.THREAD
        stale_entry = {'id': tid, 'cwd': str(self.case.root), 'status': {'type': 'active'}}
        fresh_entry = {'id': tid, 'cwd': str(self.case.root), 'status': {'type': 'idle'}}
        snapshots = []
        def fake_snapshot(include_cwd=False):
            snapshots.append(include_cwd)
            with self.b.THREAD_CACHE_LOCK:
                self.b.THREAD_CACHE[tid] = dict(fresh_entry)
                self.b.THREAD_CACHE_AT = time.monotonic()
            return {'projects': [{'threads': [dict(fresh_entry)]}]}
        with (patch.object(self.b, 'visible_thread', self._orig_visible_thread),
              patch.object(self.b, 'threads_snapshot', side_effect=fake_snapshot)):
            with self.b.THREAD_CACHE_LOCK:
                self.b.THREAD_CACHE[tid] = dict(stale_entry)
                self.b.THREAD_CACHE_AT = time.monotonic() - (self.b.GOAL_CACHE_MAX_AGE + 1.0)
            ctrl = self.b.goal_controller(tid)
            rt = ctrl.runtime()
            self.assertEqual(rt['state'], 'idle')
            self.assertEqual(len(snapshots), 1)
            # Immediate back-to-back check within GOAL_CACHE_MAX_AGE reuses fresh snapshot.
            rt2 = ctrl.runtime()
            self.assertEqual(rt2['state'], 'idle')
            self.assertEqual(len(snapshots), 1)


class CLIOwnerGoalTests(unittest.TestCase):
    def _start_codex_worker(self, f, goal_box, *, emit_notification_first=True):
        import queue
        b = f.bridge
        tid, job = f._codex_job()
        job['goal_mode'] = True
        sent = []
        output = queue.Queue()
        def on_send(msg):
            sent.append(msg)
            mid = msg.get('id')
            method = msg.get('method')
            params = msg.get('params') or {}
            if method == 'initialize':
                output.put({'id': mid, 'result': {}})
            elif method in ('thread/resume', 'thread/start'):
                output.put({'id': mid, 'result': {'thread': {'id': 'codex-t'}}})
            elif method == 'turn/start':
                output.put({'id': mid, 'result': {'turn': {'id': 'turn-1'}}})
            elif method == 'turn/interrupt':
                output.put({'id': mid, 'result': {}})
            elif method == 'thread/goal/get':
                output.put({'id': mid, 'result': {'goal': copy.deepcopy(goal_box['goal'])}})
            elif method == 'thread/goal/set':
                if goal_box['goal'] is None:
                    goal_box['goal'] = {'threadId': 'codex-t', 'objective': '', 'status': 'active', 'tokenBudget': None}
                for src, dst in (('objective', 'objective'), ('status', 'status'), ('tokenBudget', 'tokenBudget')):
                    if src in params:
                        goal_box['goal'][dst] = params[src]
                if emit_notification_first:
                    output.put({'method': 'thread/goal/updated', 'params': {'threadId': 'codex-t', 'goal': copy.deepcopy(goal_box['goal'])}})
                output.put({'id': mid, 'result': {'goal': copy.deepcopy(goal_box['goal'])}})
            elif method == 'thread/goal/clear':
                goal_box['goal'] = None
                if emit_notification_first:
                    output.put({'method': 'thread/goal/cleared', 'params': {'threadId': 'codex-t'}})
                output.put({'id': mid, 'result': {'cleared': True}})
        class SyntheticStdin:
            def __init__(self): self.closed = False
            def write(self, data):
                if self.closed: raise OSError('closed')
                for line in data.splitlines():
                    if line.strip(): on_send(json.loads(line))
            def flush(self): pass
            def close(self):
                self.closed = True
                output.put(None)
        class SyntheticStdout:
            def __iter__(self):
                while True:
                    item = output.get()
                    if item is None: break
                    yield json.dumps(item) + '\n'
        class SyntheticProc:
            def __init__(self):
                self.stdin = SyntheticStdin(); self.stdout = SyntheticStdout(); self.stderr = None
                self.pid = 424242; self._code = None
            def poll(self): return self._code
            def wait(self, timeout=None):
                self._code = 0; return 0
            def terminate(self):
                self._code = 0; output.put(None)
            def kill(self):
                self._code = -9; output.put(None)
        proc = SyntheticProc()
        return b, tid, job, proc, output, sent

    def test_running_codex_goal_mutations_use_owned_rpc_without_competing_writer(self):
        import test_claude_bridge as cli_fixture
        f = cli_fixture.BridgeTests(); f.setUp(); self.addCleanup(f.doCleanups)
        goal_box = {'goal': {'threadId': 'codex-t', 'objective': 'cli running goal', 'status': 'active', 'tokenBudget': None}}
        b, tid, job, proc, output, sent = self._start_codex_worker(f, goal_box)
        with (patch.object(b.native_sessions, 'codex_binary', return_value='synthetic-codex'),
              patch.object(b.native_sessions, 'codex_thread_open', return_value=False),
              patch.object(b.subprocess, 'Popen', return_value=proc),
              patch.object(b.codex_native, 'get_goal', side_effect=AssertionError('competing reader')),
              patch.object(b.codex_native, 'set_goal', side_effect=AssertionError('competing writer')),
              patch.object(b.codex_native, 'clear_goal', side_effect=AssertionError('competing clearer'))):
            worker = f._run_in_thread(job)
            try:
                f._wait_for(lambda: b.RUNNING.get(job['id'], {}).get('goal_ready') and b.RUNNING.get(job['id'], {}).get('turn_id') == 'turn-1')
                ctrl = b.goal_controller(tid)
                snap = ctrl.snapshot()
                self.assertEqual(snap['runtime']['state'], 'running')
                self.assertTrue(snap['runtime']['controllable'])
                self.assertEqual(snap['runtime']['control_source'], 'bridge_owner')
                code, paused = ctrl.mutate({'operation_id': uuid.uuid4().hex, 'expected_revision': snap['revision'], 'status': 'paused'})
                self.assertEqual(code, 200, paused)
                self.assertEqual(paused['goal']['status'], 'paused')
                self.assertTrue(worker.is_alive())
                self.assertEqual(b.RUNNING[job['id']]['turn_id'], 'turn-1')
                code, resumed = ctrl.mutate({'operation_id': uuid.uuid4().hex, 'expected_revision': paused['revision'],
                                             'objective': 'edited mid-turn', 'status': 'active', 'start': True})
                self.assertEqual(code, 200, resumed)
                self.assertFalse(resumed['started'])
                self.assertEqual(resumed['goal']['objective'], 'edited mid-turn')
                code, cleared = ctrl.mutate({'operation_id': uuid.uuid4().hex, 'expected_revision': resumed['revision']}, clear=True)
                self.assertEqual(code, 200, cleared)
                self.assertIsNone(cleared['goal'])
                # Finishing turn-1 now exits cleanly because the goal was cleared.
                output.put({'method': 'turn/completed', 'params': {'threadId': 'codex-t', 'turn': {'id': 'turn-1', 'status': 'completed'}}})
                worker.join(5); self.assertFalse(worker.is_alive())
                self.assertEqual(job['status'], 'completed')
                self.assertEqual(len([m for m in sent if m.get('method') == 'turn/start']), 1)
            finally:
                output.put(None); worker.join(5)

    def test_unready_owned_codex_refuses_competing_fallback(self):
        import test_claude_bridge as cli_fixture
        from unittest.mock import Mock
        f = cli_fixture.BridgeTests(); f.setUp(); self.addCleanup(f.doCleanups)
        b = f.bridge
        tid, job = f._codex_job()
        job['status'] = 'running'
        proc = Mock(); proc.poll.return_value = None
        b.RUNNING[job['id']] = {'process': proc, 'goal_ready': False, 'goal_rpc': None}
        self.addCleanup(b.RUNNING.pop, job['id'], None)
        with (patch.object(b.native_sessions, 'codex_thread_open', return_value=False),
              patch.object(b.codex_native, 'get_goal', side_effect=AssertionError('competing reader')),
              patch.object(b.codex_native, 'set_goal', side_effect=AssertionError('competing writer'))):
            ctrl = b.goal_controller(tid)
            snap = ctrl.snapshot()
            self.assertFalse(snap['verified'])
            self.assertFalse(snap['runtime']['controllable'])
            self.assertEqual(snap['runtime']['control_source'], 'bridge_owner')
            code, data = ctrl.mutate({'operation_id': uuid.uuid4().hex, 'status': 'paused'})
            self.assertEqual(code, 409)
            self.assertEqual(data['code'], 'goal_writer_busy')

    def test_interrupted_goal_turn_without_continuation_exits_after_grace_and_preserves_queue(self):
        import test_claude_bridge as cli_fixture
        f = cli_fixture.BridgeTests(); f.setUp(); self.addCleanup(f.doCleanups)
        goal_box = {'goal': {'threadId': 'codex-t', 'objective': 'interrupted active goal', 'status': 'active', 'tokenBudget': None}}
        b, tid, job, proc, output, sent = self._start_codex_worker(f, goal_box)
        with (patch.object(b, 'GOAL_INTERRUPTED_CONTINUATION_GRACE', 0.25),
              patch.object(b.native_sessions, 'codex_binary', return_value='synthetic-codex'),
              patch.object(b.native_sessions, 'codex_thread_open', return_value=False),
              patch.object(b.subprocess, 'Popen', return_value=proc)):
            worker = f._run_in_thread(job)
            try:
                f._wait_for(lambda: b.RUNNING.get(job['id'], {}).get('turn_id') == 'turn-1')
                queued = f.submit(tid, text='queued after interrupt', mode='queue')
                b.interrupt_current_turn(tid, {'job_id': job['id'], 'turn_id': 'turn-1'})
                output.put({'method': 'turn/completed', 'params': {'threadId': 'codex-t', 'turn': {'id': 'turn-1', 'status': 'interrupted'}}})
                # No turn/started ever arrives; bridge must release the idle app-server after grace.
                worker.join(3)
                self.assertFalse(worker.is_alive(), 'interrupted goal runner must not hang forever awaiting continuation')
                self.assertEqual(job['status'], 'cancelled')
                self.assertEqual(b.STATE['jobs'][queued['job_id']]['status'], 'waiting')
                self.assertEqual(b.goal_controller(tid).runtime()['state'], 'idle')
            finally:
                output.put(None); worker.join(5)

    def test_pausing_goal_during_awaiting_continuation_succeeds_and_exits_cleanly(self):
        import test_claude_bridge as cli_fixture
        f = cli_fixture.BridgeTests(); f.setUp(); self.addCleanup(f.doCleanups)
        goal_box = {'goal': {'threadId': 'codex-t', 'objective': 'pause while awaiting', 'status': 'active', 'tokenBudget': None}}
        b, tid, job, proc, output, sent = self._start_codex_worker(f, goal_box, emit_notification_first=True)
        with (patch.object(b, 'GOAL_INTERRUPTED_CONTINUATION_GRACE', 15.0),
              patch.object(b, 'GOAL_OWNER_EXIT_GRACE', 0.1),
              patch.object(b.native_sessions, 'codex_binary', return_value='synthetic-codex'),
              patch.object(b.native_sessions, 'codex_thread_open', return_value=False),
              patch.object(b.subprocess, 'Popen', return_value=proc)):
            worker = f._run_in_thread(job)
            try:
                f._wait_for(lambda: b.RUNNING.get(job['id'], {}).get('turn_id') == 'turn-1')
                b.interrupt_current_turn(tid, {'job_id': job['id'], 'turn_id': 'turn-1'})
                output.put({'method': 'turn/completed', 'params': {'threadId': 'codex-t', 'turn': {'id': 'turn-1', 'status': 'interrupted'}}})
                f._wait_for(lambda: b.RUNNING.get(job['id'], {}).get('turn_id') is None)
                f._wait_for(lambda: any(row.get('id') == 8 for row in sent))
                ctrl = b.goal_controller(tid)
                code, paused = ctrl.mutate({'operation_id': uuid.uuid4().hex, 'status': 'paused'})
                self.assertEqual(code, 200, paused)
                self.assertTrue(paused['verified'])
                self.assertEqual(paused['goal_source'], 'native')
                self.assertEqual(paused['goal']['status'], 'paused')
                worker.join(3)
                self.assertFalse(worker.is_alive(), 'pausing goal while awaiting continuation must release worker promptly')
                self.assertEqual(job['status'], 'cancelled')
            finally:
                output.put(None); worker.join(5)

    def test_stop_thread_wakes_awaiting_continuation_immediately(self):
        import test_claude_bridge as cli_fixture
        f = cli_fixture.BridgeTests(); f.setUp(); self.addCleanup(f.doCleanups)
        goal_box = {'goal': {'threadId': 'codex-t', 'objective': 'stop while awaiting', 'status': 'active', 'tokenBudget': None}}
        b, tid, job, proc, output, sent = self._start_codex_worker(f, goal_box)
        with (patch.object(b, 'GOAL_INTERRUPTED_CONTINUATION_GRACE', 15.0),
              patch.object(b.native_sessions, 'codex_binary', return_value='synthetic-codex'),
              patch.object(b.native_sessions, 'codex_thread_open', return_value=False),
              patch.object(b.subprocess, 'Popen', return_value=proc)):
            worker = f._run_in_thread(job)
            try:
                f._wait_for(lambda: b.RUNNING.get(job['id'], {}).get('turn_id') == 'turn-1')
                b.interrupt_current_turn(tid, {'job_id': job['id'], 'turn_id': 'turn-1'})
                output.put({'method': 'turn/completed', 'params': {'threadId': 'codex-t', 'turn': {'id': 'turn-1', 'status': 'interrupted'}}})
                f._wait_for(lambda: any(row.get('id') == 8 for row in sent))
                b.stop_thread(tid)
                worker.join(2)
                self.assertFalse(worker.is_alive(), 'stop_thread must wake awaiting_continuation without waiting 12-15s')
                self.assertEqual(job['status'], 'cancelled')
            finally:
                output.put(None); worker.join(5)


class GoalHTTPTests(unittest.TestCase):
    def setUp(self):
        self.case = http_fixture.AttachmentHTTPTests(); self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.b = self.case.b
        self.b.STATE['threads'][self.case.thread]['provider'] = 'codex'
        for job in self.b.STATE['jobs'].values(): job['status'] = 'completed'
        self.goal = {'objective': 'isolated HTTP goal', 'status': 'paused', 'token_budget': None}
        self.writes = []; self.starts = []
        def write(binary, native_id, **fields):
            self.writes.append(fields); self.goal.update(fields)
            self.b.STATE['threads'][self.case.thread]['goal'] = copy.deepcopy(self.goal)
            return {'goal': copy.deepcopy(self.goal)}
        for target, value in (
            ('codex_binary', lambda: 'synthetic-codex'), ('codex_thread_open', lambda tid: False)):
            p = patch.object(self.b.native_sessions, target, value); p.start(); self.addCleanup(p.stop)
        for target, value in (
            ('get_goal', lambda *args: {'goal': copy.deepcopy(self.goal), **({'warning': 'synthetic native read failure'} if getattr(self, 'cache_warning', False) else {})}), ('set_goal', write),
            ('clear_goal', self.clear)):
            p = patch.object(self.b.codex_native, target, value); p.start(); self.addCleanup(p.stop)
        p = patch.object(self.b, 'post_turn', side_effect=lambda *args: self.starts.append(args)); p.start(); self.addCleanup(p.stop)
        self.url = self.case.base + '/goal'

    def clear(self, *args):
        self.goal = None
        self.b.STATE['threads'][self.case.thread]['goal'] = None
        return {'cleared': True}

    def call(self, suffix='', body=None, **kwargs):
        code, raw, _ = self.case.call(self.url + suffix + ('&' if '?' in suffix else '?') + 'machine=host/device', body, **kwargs)
        return code, json.loads(raw)

    def test_api_relay_clear_forwards_operation_and_revision_and_preserves_queue(self):
        before = copy.deepcopy(self.b.STATE['jobs'])
        code, state = self.call(); self.assertEqual(code, 200)
        op = uuid.uuid4().hex
        code, data = self.call('/clear', {'operation_id': op, 'expected_revision': '0' * 64})
        self.assertEqual(code, 409); self.assertIsNotNone(self.goal)
        code, data = self.call('/clear', {'operation_id': uuid.uuid4().hex, 'expected_revision': state['revision']})
        self.assertEqual(code, 200); self.assertIsNone(self.goal)
        self.assertEqual(before, self.b.STATE['jobs'])
        code, data = self.call('?operation_id=' + op)
        self.assertEqual(data['operation']['code'], 409)
        self.assertEqual(self.call('?operation_id=bad')[0], 400)

    def test_actual_http_writer_busy_auth_and_idempotent_start(self):
        self.b.STATE['threads'][self.case.thread]['external_active'] = True
        body = {'operation_id': uuid.uuid4().hex, 'status': 'active', 'start': True}
        self.assertEqual(self.call(body=body)[0], 409)
        self.assertFalse(self.writes); self.assertFalse(self.starts)
        self.b.STATE['threads'][self.case.thread]['external_active'] = False
        body['operation_id'] = uuid.uuid4().hex
        self.assertEqual(self.call(body=body)[0], 200)
        self.assertEqual(self.call(body=body)[0], 200)
        self.assertEqual((len(self.writes), len(self.starts)), (1, 1))
        self.assertEqual(self.call(body={'objective': '\ud800'})[0], 400)
        self.assertEqual(self.call('/clear', {'operation_id': '\ud800'})[0], 400)
        self.assertEqual(self.call(body=body, user=None)[0], 401)
        self.assertEqual(self.call(body=body, user='bob')[0], 503)  # no configured machine for this identity


def browser_fixture():
    import sys
    case = GoalHTTPTests()
    try:
        case.setUp()
        b = case.b
        for active in (
            patch.object(b.native_sessions, 'HOME', case.case.root),
            patch.object(b.native_sessions, 'discover', return_value=[]),
            patch.object(b, 'managed_project_paths', return_value=[]),
            patch.object(b, 'model_catalog', return_value=[{'id': 'default', 'provider': 'codex'}]),
            patch.object(b.codex_native, 'probe_capabilities', return_value={'codex': {'features': {'goals': {'supported': True}}}})):
            active.start(); case.addCleanup(active.stop)
        b.MULTI = True
        b.STATE['threads'][case.case.thread]['goal'] = copy.deepcopy(case.goal)
        print(json.dumps({'port': case.case.api.server_port, 'thread': case.case.thread,
            'session': case.case.api_module.Handler.session_store.create('alice', False)}), flush=True)
        for line in sys.stdin:
            command = json.loads(line)
            if command['op'] == 'stop': break
            if command['op'] == 'state':
                if case.goal is None and not command.get('clear'):
                    case.goal = {'objective': 'synthetic goal', 'status': 'paused', 'token_budget': None}
                for field in ('status', 'objective', 'tokens_used', 'token_budget', 'created_at'):
                    if field in command and case.goal is not None: case.goal[field] = command[field]
                case.cache_warning = command.get('cache_warning', False)
                b.STATE['threads'][case.case.thread]['external_active'] = command.get('running', False)
                if command.get('clear'): case.goal = None
                b.STATE['threads'][case.case.thread]['goal'] = copy.deepcopy(case.goal)
            print(json.dumps({'goal': case.goal, 'writes': len(case.writes), 'starts': len(case.starts)}), flush=True)
    finally: case.doCleanups()


if __name__ == '__main__':
    import sys
    if '--browser-fixture' in sys.argv: browser_fixture()
    else: unittest.main()
