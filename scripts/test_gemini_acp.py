"""Unit and integration tests for persistent shared `agy acp --stdio` client."""
import importlib.util
import io
import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services' / 'bridge'))

import gemini_acp


class _PipeStream:
    """Thread-safe line-oriented pipe supporting blocking iteration + EOF."""
    def __init__(self):
        self._q = queue.Queue()
        self.closed = False

    def push(self, line):
        if not self.closed:
            self._q.put(line)

    def close(self):
        if not self.closed:
            self.closed = True
            self._q.put(None)

    def __iter__(self):
        return self

    def __next__(self):
        item = self._q.get()
        if item is None:
            raise StopIteration
        return item


class _FakeStdin:
    def __init__(self, on_line, on_close):
        self._on_line = on_line
        self._on_close = on_close
        self.closed = False

    def write(self, data):
        if self.closed:
            raise ValueError('I/O operation on closed file')
        for line in data.splitlines():
            if line.strip():
                self._on_line(line)
        return len(data)

    def flush(self):
        pass

    def close(self):
        if not self.closed:
            self.closed = True
            self._on_close()


class _FakeAcpProcess:
    """In-memory stateful fake `agy acp --stdio` server process."""
    _pid_seq = 50000

    def __init__(self, *, fail_init=False, unsupported=False, unknown_sessions=None, slow_session=None, reject_concurrent=False):
        _FakeAcpProcess._pid_seq += 1
        self.pid = _FakeAcpProcess._pid_seq
        self.returncode = None
        self.stdout = _PipeStream()
        self.stderr = _PipeStream()
        self.stdin = _FakeStdin(self._handle_line, self._on_stdin_close)
        self._fail_init = fail_init
        self._unsupported = unsupported
        self._unknown_sessions = set(unknown_sessions or ())
        self._slow_session = slow_session
        self._reject_concurrent = reject_concurrent
        self._seq = 0
        self._sessions = {}
        self._cancel_events = {}
        self._active_prompts = {}
        self._prompt_lock = threading.Lock()
        self.models_set = []
        self.cancelled = []
        self.closed_sessions = []
        self.prompts_received = []

        if self._unsupported:
            self.stderr.push('Error: unknown command "acp" for "agy"\n')
            self.returncode = 2
            self.stdout.close()
            self.stderr.close()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def terminate(self):
        self.crash()

    def kill(self):
        self.crash()

    def crash(self):
        self.returncode = -9
        self.stdin.closed = True
        self.stdout.close()
        self.stderr.close()

    def _on_stdin_close(self):
        if self.returncode is None:
            self.returncode = 0
        self.stdout.close()
        self.stderr.close()

    def _send(self, obj):
        self.stdout.push(json.dumps(obj, ensure_ascii=False) + '\n')

    def _handle_line(self, line):
        msg = json.loads(line)
        method = msg.get('method')
        rid = msg.get('id')
        params = msg.get('params') or {}

        if method == 'initialize':
            if self._fail_init:
                self._send({'jsonrpc': '2.0', 'id': rid, 'error': {'code': -32000, 'message': 'init failed'}})
            else:
                self._send({
                    'jsonrpc': '2.0', 'id': rid,
                    'result': {'protocolVersion': 1, 'agentCapabilities': {'loadSession': True, 'sessionCapabilities': {'resume': {}, 'close': {}}}},
                })
            return

        if method == 'session/new':
            self._seq += 1
            sid = f'00000000-0000-4000-8000-{self._seq:012d}'
            self._sessions[sid] = {'cwd': params.get('cwd'), 'model': 'gemini-4-neon-high'}
            self._send({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': sid, 'models': {'currentModelId': 'gemini-4-neon-high'}}})
            return

        if method == 'session/resume':
            sid = params.get('sessionId')
            if sid in self._unknown_sessions:
                self._send({'jsonrpc': '2.0', 'id': rid, 'error': {'code': -32004, 'message': f'conversation not found: {sid}'}})
                return
            self._sessions[sid] = {'cwd': params.get('cwd'), 'model': self._sessions.get(sid, {}).get('model', 'gemini-4-neon-high')}
            self._send({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': sid, 'models': {'currentModelId': self._sessions[sid]['model']}}})
            return

        if method == 'session/set_model':
            sid = params['sessionId']
            model = params['modelId']
            self.models_set.append((sid, model))
            if sid in self._sessions:
                self._sessions[sid]['model'] = model
            self._send({'jsonrpc': '2.0', 'id': rid, 'result': {}})
            return

        if method == 'session/close':
            sid = params.get('sessionId')
            self.closed_sessions.append(sid)
            self._sessions.pop(sid, None)
            self._send({'jsonrpc': '2.0', 'id': rid, 'result': {}})
            return

        if method == 'session/cancel':
            sid = params.get('sessionId')
            self.cancelled.append(sid)
            ev = self._cancel_events.get(sid)
            if ev is not None:
                ev.set()
            return

        if method == 'session/prompt':
            sid = params['sessionId']
            text = (params.get('prompt') or [{}])[0].get('text', '')
            self.prompts_received.append((sid, rid, text))
            with self._prompt_lock:
                existing = self._active_prompts.get(sid)
                if existing is not None:
                    if self._reject_concurrent:
                        self._send({'jsonrpc': '2.0', 'id': rid, 'error': {'code': -32000, 'message': 'session busy'}})
                        return
                    # Model Antigravity ACP 1.6.1 step-boundary steering: hand off prior rid with end_turn,
                    # let in-flight step finish, then reply to the new steered rid.
                    existing['steered_text'] = text
                    existing['steered_rid'] = rid
                    existing['steer_event'].set()
                    return
                cancel_ev = threading.Event()
                steer_ev = threading.Event()
                slot = {'rid': rid, 'cancel_event': cancel_ev, 'steer_event': steer_ev, 'steered_text': None, 'steered_rid': None}
                self._cancel_events[sid] = cancel_ev
                self._active_prompts[sid] = slot

            def worker():
                try:
                    if self._slow_session and sid == self._slow_session:
                        self._send({
                            'jsonrpc': '2.0', 'method': 'session/update',
                            'params': {'sessionId': sid, 'update': {'sessionUpdate': 'agent_message_chunk', 'messageId': 'step-1', 'content': {'type': 'text', 'text': 'partial...'}}},
                        })
                        deadline = time.monotonic() + 5
                        while time.monotonic() < deadline:
                            if cancel_ev.is_set():
                                self._send({'jsonrpc': '2.0', 'id': slot['steered_rid'] or rid, 'result': {'stopReason': 'cancelled'}})
                                return
                            if steer_ev.is_set():
                                # Prior prompt hands off immediately while step completes.
                                self._send({'jsonrpc': '2.0', 'id': rid, 'result': {'stopReason': 'end_turn'}})
                                self._send({
                                    'jsonrpc': '2.0', 'method': 'session/update',
                                    'params': {'sessionId': sid, 'update': {'sessionUpdate': 'agent_message_chunk', 'messageId': 'step-steered', 'content': {'type': 'text', 'text': 'steered: ' + slot['steered_text']}}},
                                })
                                self._send({'jsonrpc': '2.0', 'id': slot['steered_rid'], 'result': {'stopReason': 'end_turn'}})
                                return
                            time.sleep(0.01)
                    # Emit a tool_call + tool_call_update + streamed assistant chunks
                    if 'RUN_TOOL' in text:
                        self._send({
                            'jsonrpc': '2.0', 'method': 'session/update',
                            'params': {'sessionId': sid, 'update': {
                                'sessionUpdate': 'tool_call', 'toolCallId': 'call_1', 'name': 'run_command',
                                'args': {'CommandLine': 'echo hi'}, 'status': 'in_progress', 'kind': 'execute',
                            }},
                        })
                        self._send({
                            'jsonrpc': '2.0', 'method': 'session/update',
                            'params': {'sessionId': sid, 'update': {
                                'sessionUpdate': 'tool_call_update', 'toolCallId': 'call_1', 'name': 'run_command',
                                'args': {'CommandLine': 'echo hi'}, 'status': 'completed', 'kind': 'execute',
                                'rawOutput': {'output': 'hi\n', 'exit_code': 0},
                            }},
                        })
                    self._send({
                        'jsonrpc': '2.0', 'method': 'session/update',
                        'params': {'sessionId': sid, 'update': {'sessionUpdate': 'agent_message_chunk', 'messageId': 'step-2', 'content': {'type': 'text', 'text': f'reply({sid[-4:]}): '}}},
                    })
                    self._send({
                        'jsonrpc': '2.0', 'method': 'session/update',
                        'params': {'sessionId': sid, 'update': {'sessionUpdate': 'agent_message_chunk', 'messageId': 'step-2', 'content': {'type': 'text', 'text': text}}},
                    })
                    self._send({'jsonrpc': '2.0', 'id': rid, 'result': {'stopReason': 'end_turn'}})
                finally:
                    with self._prompt_lock:
                        if self._active_prompts.get(sid) is slot:
                            self._active_prompts.pop(sid, None)

            threading.Thread(target=worker, daemon=True).start()


class GeminiAcpClientTests(unittest.TestCase):
    def test_single_process_multiplexes_sessions_models_and_cancel(self):
        procs = []
        def factory(*_a, **_kw):
            p = _FakeAcpProcess()
            procs.append(p)
            return p

        client = gemini_acp.GeminiAcpClient('/bin/agy', popen_fn=factory)
        try:
            sid1 = client.open_session(cwd='/w/a', model='gemini-4-carbon-low')
            sid2 = client.open_session(cwd='/w/b', model='gemini-4-neon-high')
            sid3 = client.open_session(cwd='/w/c', model='gemini-4-carbon-low')
            self.assertEqual(len(procs), 1, 'all sessions must share ONE single agy acp process')
            self.assertEqual(procs[0].models_set, [(sid1, 'gemini-4-carbon-low'), (sid3, 'gemini-4-carbon-low')])

            # Concurrent prompts: cancel sid2 while sid1 completes normally in the SAME process
            procs[0]._slow_session = sid2
            results = {}
            updates_1 = []

            def run1():
                results['s1'] = client.run_prompt(sid1, 'RUN_TOOL hello', on_update=updates_1.append)

            def run2():
                results['s2'] = client.run_prompt(sid2, 'slow work')

            t1 = threading.Thread(target=run1)
            t2 = threading.Thread(target=run2)
            t1.start(); t2.start()
            time.sleep(0.08)
            self.assertTrue(client.cancel_session(sid2))
            t1.join(timeout=3)
            t2.join(timeout=3)

            self.assertEqual(results['s1']['result']['stopReason'], 'end_turn')
            self.assertEqual(results['s2']['result']['stopReason'], 'cancelled')
            self.assertTrue(any(u.get('sessionUpdate') == 'tool_call_update' for u in updates_1))
            self.assertEqual(len(procs), 1, 'cancelling sid2 must NOT restart or kill the shared process')
            self.assertTrue(client.is_running())
        finally:
            client.close()

    def test_crash_auto_recovers_on_next_call(self):
        procs = []
        def factory(*_a, **_kw):
            p = _FakeAcpProcess()
            procs.append(p)
            return p

        client = gemini_acp.GeminiAcpClient('/bin/agy', popen_fn=factory)
        try:
            sid1 = client.open_session(cwd='/w/a')
            self.assertEqual(len(procs), 1)
            procs[0].crash()
            time.sleep(0.05)
            self.assertFalse(client.is_running())
            # Next open_session transparently spawns a fresh ACP server and resumes sid1
            sid1_resumed = client.open_session(native_id=sid1, cwd='/w/a')
            self.assertEqual(sid1_resumed, sid1)
            self.assertEqual(len(procs), 2)
            self.assertTrue(client.is_running())
        finally:
            client.close()

    def test_reset_while_prompt_running_unblocks_without_deadlock(self):
        procs = []
        def factory(*_a, **_kw):
            p = _FakeAcpProcess()
            procs.append(p)
            return p

        client = gemini_acp.GeminiAcpClient('/bin/agy', popen_fn=factory)
        try:
            sid = client.open_session(cwd='/w/a', model='gemini-4-carbon-low')
            # Switching back to 'default' must restore default model!
            client.open_session(native_id=sid, cwd='/w/a', model='default')
            self.assertEqual(procs[0].models_set[-1], (sid, 'gemini-4-neon-high'))

            procs[0]._slow_session = sid
            exc_box = []
            def run_slow():
                try:
                    client.run_prompt(sid, 'wait')
                except Exception as exc:
                    exc_box.append(exc)
            t = threading.Thread(target=run_slow)
            t.start()
            time.sleep(0.08)
            t0 = time.monotonic()
            client.reset()
            t.join(timeout=2.0)
            self.assertFalse(t.is_alive(), 'run_prompt must NOT deadlock when reset() terminates the ACP process')
            self.assertLess(time.monotonic() - t0, 1.5)
            self.assertTrue(exc_box and isinstance(exc_box[0], gemini_acp.AcpDisconnectedError))
        finally:
            client.close()

    def test_unsupported_binary_raises_acp_unavailable_and_caches_reason(self):
        calls = []
        def factory(*_a, **_kw):
            calls.append(1)
            return _FakeAcpProcess(unsupported=True)

        client = gemini_acp.GeminiAcpClient('/bin/old-agy', popen_fn=factory)
        with self.assertRaises(gemini_acp.AcpUnavailableError):
            client.ensure_started()
        with self.assertRaises(gemini_acp.AcpUnavailableError):
            client.ensure_started()
        self.assertEqual(len(calls), 1, 'unsupported binary should not respawn repeatedly')

    def test_bridge_integration_runs_gemini_via_acp_and_handles_missing_session(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tok = root / 'token'
            tok.write_text('tok123', encoding='ascii')
            cfg = root / 'config.json'
            cfg.write_text(json.dumps({
                'project_root': str(root),
                'project_name': 'demo',
                'device_name': 'test',
                'claude': '/bin/true',
                'gemini': '/bin/agy',
                'providers': ['gemini'],
                'state_file': str(root / 'state.json'),
                'token_file': str(tok),
                'port': 0,
            }), encoding='utf-8')
            with patch.dict(os.environ, {'WORKANYWHERE_CONFIG': str(cfg)}):
                spec = importlib.util.spec_from_file_location('claude_bridge_acp_test', ROOT / 'services' / 'bridge' / 'claude_bridge.py')
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)

            fake_home = root / 'home'
            conv_dir = fake_home / '.gemini' / mod.native_sessions.GEMINI_CLI_STORE / 'conversations'
            conv_dir.mkdir(parents=True)
            (conv_dir / 'gone-session-id.db').write_bytes(b'')
            procs = []
            def factory(*_a, **_kw):
                p = _FakeAcpProcess(unknown_sessions={'gone-session-id'})
                orig_handle = p._handle_line
                def _wrapped_handle(line, _orig=orig_handle, _p=p):
                    msg = json.loads(line)
                    _orig(line)
                    if msg.get('method') == 'session/new':
                        for s in list(_p._sessions):
                            (conv_dir / f'{s}.db').write_bytes(b'')
                p._handle_line = _wrapped_handle
                p.stdin._on_line = _wrapped_handle
                procs.append(p)
                return p

            fake_acp = gemini_acp.GeminiAcpClient('/bin/agy', cwd=str(root), popen_fn=factory, log_file=root / 'acp.log')
            fake_acp._force_use = True
            mod.GEMINI_ACP = fake_acp
            with patch.object(mod.native_sessions, 'HOME', fake_home):
                try:
                    tid = '11111111-1111-4111-8111-111111111111'
                    mod.STATE['threads'][tid] = {
                        'id': tid, 'title': 'ACP test', 'provider': 'gemini',
                        'cwd': str(root), 'model': 'gemini-4-carbon-low',
                        'resumable': True, 'native_id': 'gone-session-id',
                        'messages': [], 'updated_at': time.time(),
                    }
                    job = {
                        'id': 'job1', 'thread_id': tid, 'provider': 'gemini',
                        'model': 'gemini-4-carbon-low', 'input_text': 'RUN_TOOL test-acp',
                        'status': 'running', 'created_at': time.time(),
                    }
                    mod.STATE['jobs']['job1'] = job
                    mod.execute(job)

                    self.assertEqual(job['status'], 'completed', job.get('error'))
                    item = mod.STATE['threads'][tid]
                    first_sid = item['native_id']
                    self.assertNotEqual(first_sid, 'gone-session-id', 'missing session must recover into a new session')
                    self.assertEqual(len(procs), 1)
                    roles = [m['role'] for m in item['messages']]
                    self.assertIn('command', roles)
                    self.assertIn('assistant', roles)
                    assistant_msgs = [m for m in item['messages'] if m['role'] == 'assistant']
                    self.assertIn('RUN_TOOL test-acp', assistant_msgs[-1]['text'])
                    self.assertEqual(assistant_msgs[-1]['phase'], 'final_answer')

                    # Turn 2 reuses the EXACT same single ACP process AND same native_id!
                    job2 = {
                        'id': 'job2', 'thread_id': tid, 'provider': 'gemini',
                        'model': 'gemini-4-carbon-low', 'input_text': 'second-turn',
                        'status': 'running', 'created_at': time.time(),
                    }
                    mod.STATE['jobs']['job2'] = job2
                    mod.execute(job2)
                    self.assertEqual(job2['status'], 'completed', job2.get('error'))
                    self.assertEqual(item['native_id'], first_sid, 'turn 2 must stay on the same ACP session')
                    self.assertEqual(len(procs), 1)

                    # Turn 3: cancel mid-turn via stop_thread; shared ACP daemon must stay alive!
                    procs[0]._slow_session = first_sid
                    job3 = {
                        'id': 'job3', 'thread_id': tid, 'provider': 'gemini',
                        'model': 'gemini-4-carbon-low', 'input_text': 'cancel-me',
                        'status': 'running', 'created_at': time.time(),
                    }
                    mod.STATE['jobs']['job3'] = job3
                    t = threading.Thread(target=mod.execute, args=(job3,))
                    t.start()
                    deadline = time.monotonic() + 3
                    while 'job3' not in mod.RUNNING and time.monotonic() < deadline:
                        time.sleep(0.02)
                    time.sleep(0.05)
                    mod.stop_thread(tid)
                    t.join(timeout=5)
                    self.assertEqual(job3['status'], 'cancelled')
                    self.assertTrue(fake_acp.is_running(), 'stopping one Gemini turn must NOT kill the shared ACP daemon')
                    self.assertEqual(len(procs), 1)
                finally:
                    fake_acp.close()

    def test_acp_steer_mid_turn_handoff_and_rejection(self):
        procs = []
        client = gemini_acp.GeminiAcpClient('/bin/agy', cwd='/tmp', popen_fn=lambda *_a, **_kw: procs.append(_FakeAcpProcess()) or procs[-1])
        try:
            sid = client.open_session(cwd='/tmp')
            procs[0]._slow_session = sid
            started = threading.Event()
            steered_events, accepted, rejected, chunks = [], [], [], []
            result_box = {}
            def run():
                result_box['resp'] = client.run_prompt(
                    sid, 'first slow task',
                    on_update=lambda u: chunks.append((u.get('content') or {}).get('text', '')),
                    on_started=started.set,
                    on_steered=steered_events.append,
                    on_steer_accepted=accepted.append,
                    on_steer_rejected=lambda sid_v, err: rejected.append((sid_v, err)),
                )
            t = threading.Thread(target=run)
            t.start()
            self.assertTrue(started.wait(3))
            deadline = time.monotonic() + 3
            while 'partial...' not in chunks and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(client.steer_prompt(sid, 'switch direction now', steer_id='msg-steer-1'))
            t.join(timeout=5)
            self.assertFalse(t.is_alive())
            self.assertEqual(result_box['resp']['result']['stopReason'], 'end_turn')
            self.assertEqual(steered_events, ['msg-steer-1'])
            self.assertEqual(accepted, ['msg-steer-1'])
            self.assertEqual(rejected, [])
            self.assertIn('steered: switch direction now', ''.join(chunks))
            # After turn ends, steer_prompt returns False cleanly.
            self.assertFalse(client.steer_prompt(sid, 'too late', steer_id='msg-late'))
        finally:
            client.close()

        # Older ACP server rejecting concurrent session/prompt must notify on_steer_rejected and keep turn 1 alive.
        procs2 = []
        client2 = gemini_acp.GeminiAcpClient('/bin/agy', cwd='/tmp', popen_fn=lambda *_a, **_kw: procs2.append(_FakeAcpProcess(reject_concurrent=True)) or procs2[-1])
        try:
            sid2 = client2.open_session(cwd='/tmp')
            procs2[0]._slow_session = sid2
            started2 = threading.Event()
            rejected2, chunks2 = [], []
            box2 = {}
            def run2():
                box2['resp'] = client2.run_prompt(
                    sid2, 'original task',
                    on_update=lambda u: chunks2.append((u.get('content') or {}).get('text', '')),
                    on_started=started2.set,
                    on_steer_rejected=lambda mid, err: rejected2.append((mid, err)),
                )
            t2 = threading.Thread(target=run2)
            t2.start()
            self.assertTrue(started2.wait(3))
            deadline = time.monotonic() + 3
            while 'partial...' not in chunks2 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(client2.steer_prompt(sid2, 'rejected steer', steer_id='msg-rej-1'))
            deadline = time.monotonic() + 3
            while not rejected2 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(len(rejected2), 1)
            self.assertEqual(rejected2[0][0], 'msg-rej-1')
            self.assertIn('busy', str(rejected2[0][1]))
            # Cancel original turn cleanly after verifying rejection didn't terminate it early.
            client2.cancel_session(sid2)
            t2.join(timeout=5)
            self.assertFalse(t2.is_alive())
            self.assertEqual(box2['resp']['result']['stopReason'], 'cancelled')
        finally:
            client2.close()

    def test_bridge_gemini_acp_steer_and_model_switch_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tok = root / 'token'
            tok.write_text('test-token', encoding='utf-8')
            cfg = root / 'config.json'
            cfg.write_text(json.dumps({
                'project_root': str(root),
                'project_name': 'demo',
                'device_name': 'test',
                'claude': '/bin/true',
                'gemini': '/bin/agy',
                'providers': ['gemini'],
                'state_file': str(root / 'state.json'),
                'token_file': str(tok),
                'port': 0,
            }), encoding='utf-8')
            with patch.dict(os.environ, {'WORKANYWHERE_CONFIG': str(cfg)}):
                spec = importlib.util.spec_from_file_location('claude_bridge_acp_steer_test', ROOT / 'services' / 'bridge' / 'claude_bridge.py')
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)

            fake_home = root / 'home'
            conv_dir = fake_home / '.gemini' / mod.native_sessions.GEMINI_CLI_STORE / 'conversations'
            conv_dir.mkdir(parents=True)
            procs = []
            def factory(*_a, **_kw):
                p = _FakeAcpProcess()
                procs.append(p)
                return p

            fake_acp = gemini_acp.GeminiAcpClient('/bin/agy', cwd=str(root), popen_fn=factory, log_file=root / 'acp.log')
            fake_acp._force_use = True
            mod.GEMINI_ACP = fake_acp
            models = [
                {'id': 'default', 'name': '默认', 'provider': 'gemini'},
                {'id': 'gemini-4-neon-high', 'name': 'Neon', 'provider': 'gemini'},
                {'id': 'gemini-4-helium-high', 'name': 'Helium', 'provider': 'gemini'},
            ]
            with (patch.object(mod.native_sessions, 'HOME', fake_home),
                  patch.object(mod, 'model_catalog', return_value=models)):
                try:
                    tid = '22222222-2222-4222-8222-222222222222'
                    mod.STATE['threads'][tid] = {
                        'id': tid, 'title': 'ACP steer test', 'provider': 'gemini',
                        'cwd': str(root), 'model': 'gemini-4-neon-high',
                        'resumable': False, 'messages': [], 'updated_at': time.time(),
                    }
                    # Pre-open session so we can mark it slow before running the bridge turn.
                    sid = fake_acp.open_session(cwd=str(root), model='gemini-4-neon-high')
                    (conv_dir / f'{sid}.db').write_bytes(b'')
                    mod.STATE['threads'][tid]['native_id'] = sid
                    mod.STATE['threads'][tid]['resumable'] = True
                    procs[0]._slow_session = sid

                    job = {
                        'id': 'steerjob1', 'thread_id': tid, 'provider': 'gemini',
                        'model': 'gemini-4-neon-high', 'input_text': 'first step',
                        'status': 'running', 'created_at': time.time(),
                    }
                    mod.STATE['jobs']['steerjob1'] = job
                    worker = threading.Thread(target=mod.execute, args=(job,))
                    worker.start()
                    deadline = time.monotonic() + 3
                    while not mod.RUNNING.get('steerjob1', {}).get('steer') and time.monotonic() < deadline:
                        time.sleep(0.01)
                    # Wait until prompt 1 has actually started inside fake ACP.
                    deadline = time.monotonic() + 3
                    while not procs[0]._active_prompts.get(sid) and time.monotonic() < deadline:
                        time.sleep(0.01)

                    # Changing model must queue instead of steering.
                    switched = mod.post_turn(tid, {'text': 'next with helium', 'confirmed': True, 'mode': 'steer', 'model': 'gemini-4-helium-high'})
                    self.assertEqual(switched['status'], 'waiting')
                    self.assertEqual(switched['steer'], 'queued')

                    # Same model steers directly into the running ACP turn!
                    steered = mod.post_turn(tid, {'text': 'focus on unit tests', 'confirmed': True, 'mode': 'steer', 'model': 'gemini-4-neon-high'})
                    self.assertEqual(steered['status'], 'steered')
                    worker.join(timeout=5)
                    self.assertFalse(worker.is_alive())
                    self.assertEqual(job['status'], 'completed', job.get('error'))
                    # Delivered steer must NOT be requeued by settle_steers!
                    waiting_texts = [j['input_text'] for j in mod.STATE['jobs'].values() if j['status'] == 'waiting']
                    self.assertEqual(waiting_texts, ['next with helium'])
                    assistant_texts = [m['text'] for m in mod.STATE['threads'][tid]['messages'] if m['role'] == 'assistant']
                    self.assertTrue(any('steered: focus on unit tests' in t for t in assistant_texts), assistant_texts)
                finally:
                    fake_acp.close()


if __name__ == '__main__':
    unittest.main()
