"""Actual isolated HTTP/process interruption plus synthetic Codex RPC; no real model/session."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import threading
import unittest
from unittest.mock import patch
import test_attachment_http as http_fixture
import test_claude_bridge as cli_fixture
import test_gemini_queue_edit as gemini_fixture
from test_attachment_store import PNG


def end_child(process):
    if process.poll() is None: process.kill()
    process.wait(timeout=5)
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream: stream.close()


class CurrentTurnTests(unittest.TestCase):
    def test_codex_native_rejection_is_reported_and_retry_has_distinct_rpc_id(self):
        f = cli_fixture.BridgeTests(); f.setUp(); self.addCleanup(f.doCleanups)
        b = f.bridge
        tid, job = f._codex_job()
        process, output, sent = f._live_codex(lambda *args: None)
        original_write = process.write
        replies = []
        def write(data):
            original_write(data)
            for line in data.splitlines():
                request = json.loads(line)
                if request.get('method') == 'turn/interrupt':
                    replies.append(request['id'])
                    output.put({'id': request['id'], **({'error': {'code': -32000, 'message': 'synthetic busy'}} if len(replies) == 1 else {'result': {}})})
        process.write = write
        with patch.object(b.native_sessions, 'codex_binary', return_value='synthetic-codex'), patch.object(b.subprocess, 'Popen', return_value=process):
            worker = f._run_in_thread(job)
            try:
                f._wait_for(lambda: b.RUNNING.get(job['id'], {}).get('turn_id') == 'turn-1')
                payload = {'job_id': job['id'], 'turn_id': 'turn-1'}
                with self.assertRaises(b.current_turn.TurnError): b.interrupt_current_turn(tid, payload)
                self.assertEqual(job['interrupt_request']['status'], 'failed')
                self.assertFalse(job.get('cancel_requested'))
                self.assertEqual(b.interrupt_current_turn(tid, payload)['status'], 'interrupt_requested')
                self.assertEqual(len(set(replies)), 2)
                self.assertTrue(job['interrupt_request']['native_ack'])
                output.put({'method': 'turn/completed', 'params': {'threadId': 'codex-t', 'turn': {'id': 'turn-1', 'status': 'interrupted'}}})
                output.put({'id': 8, 'result': {'goal': None}})
                worker.join(5); self.assertFalse(worker.is_alive())
            finally:
                output.put(None); worker.join(5)

    def test_unavailable_desktop_control_never_claims_queue_or_pauses_goal(self):
        import desktop_bridge as desktop
        import test_desktop_queue as queue_fixture
        f = queue_fixture.QueueTests(); f.setUp(); self.addCleanup(f.doCleanups)
        before = (desktop.QUEUE_DIR / (queue_fixture.JOB + '.json')).read_bytes()
        with patch.object(desktop.GEMINI, 'has_thread', return_value=False), patch.object(desktop, 'visible_thread', return_value={'cwd': str(f.root)}), \
             patch.object(desktop, 'stop_goal_runner') as stop_goal, patch.object(desktop, 'claim_queued_job') as claim:
            with self.assertRaisesRegex(desktop.current_turn.TurnError, '桌面原生窗口'):
                desktop.interrupt_current_turn(queue_fixture.THREAD, {'job_id': queue_fixture.JOB, 'turn_id': 'native-turn'})
            self.assertFalse(stop_goal.called)
            self.assertFalse(claim.called)
        self.assertEqual((desktop.QUEUE_DIR / (queue_fixture.JOB + '.json')).read_bytes(), before)

    def test_disk_failure_and_bad_input_do_not_signal_or_change_target(self):
        case = http_fixture.AttachmentHTTPTests(); case.setUp(); self.addCleanup(case.doCleanups)
        b = case.b
        with b.LOCK:
            job = b.claim_job(); job['current_turn_id'] = job['id']
        process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
        self.addCleanup(end_child, process)
        b.RUNNING[job['id']] = {'process': process, 'interrupt': None, 'turn_id': job['id']}
        path = case.base + '/interrupt?machine=host/device'
        payload = {'job_id': job['id'], 'turn_id': job['id']}
        for bad in ({}, payload | {'turn_id': '\ud800'}, payload | {'job_id': 'invalid'}):
            self.assertEqual(case.call(path, bad)[0], 400)
        before = b.STATE_FILE.read_bytes()
        original_replace = Path.replace
        def failing_replace(source, destination):
            if Path(destination) == b.STATE_FILE: raise OSError('synthetic persistence failure')
            return original_replace(source, destination)
        with patch.object(Path, 'replace', failing_replace):
            self.assertEqual(case.call(path, payload)[0], 503)
        self.assertEqual(b.STATE_FILE.read_bytes(), before)
        self.assertIsNone(process.poll())
        self.assertFalse(job.get('cancel_requested'))
        with patch.object(b, 'interrupt_job', side_effect=OSError('synthetic signal failure')):
            self.assertEqual(case.call(path, payload)[0], 503)
        self.assertFalse(job.get('cancel_requested'))
        self.assertIsNone(process.poll())
        self.assertEqual(case.call(path, payload)[0], 200)
        process.wait(timeout=5)

    def test_gemini_worker_records_interrupted_end_without_losing_next_job(self):
        f = gemini_fixture.GeminiQueueEditTests(); f.setUp(); self.addCleanup(f.doCleanups)
        provider = f.provider
        job = provider.state['jobs'][gemini_fixture.JOB]
        job['status'] = 'running'
        # The test replaces only the model process with a silent Python child; the provider's real worker runs.
        original_popen = subprocess.Popen
        children = []
        def start(*args, **kwargs):
            process = original_popen([sys.executable, '-c', 'import time; time.sleep(60)'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            children.append(process)
            return process
        with patch.object(gemini_fixture.gemini, 'agy_binary', return_value=Path('synthetic-agy')), \
             patch.object(subprocess, 'CREATE_NO_WINDOW', 0, create=True), patch.object(subprocess, 'Popen', side_effect=start):
            worker = threading.Thread(target=provider._execute, args=(job,)); worker.start()
            try:
                deadline = time.time() + 5
                while not provider.processes.get(gemini_fixture.fixture.THREAD) and time.time() < deadline: time.sleep(.01)
                provider.interrupt_current_turn(gemini_fixture.fixture.THREAD, {'job_id': job['id'], 'turn_id': job['id']})
                worker.join(5); self.assertFalse(worker.is_alive())
                self.assertEqual(job['status'], 'cancelled')
                self.assertEqual(job['interrupt_request']['status'], 'completed')
                self.assertEqual(provider.get_job(job['id'])['interrupt_request']['status'], 'completed')
                self.assertEqual(provider.state['threads'][gemini_fixture.fixture.THREAD]['messages'][-1]['phase'], 'turn_interrupted')
                self.assertEqual(provider.state['jobs']['f' * 32]['status'], 'waiting')
            finally:
                for process in children:
                    if process.poll() is None: process.kill()
                    process.wait(timeout=5)
                worker.join(5)
                for process in children: end_child(process)

    def test_api_interrupts_real_child_and_preserves_waiting_asset_job(self):
        case = http_fixture.AttachmentHTTPTests(); case.setUp(); self.addCleanup(case.doCleanups)
        queued = case.submit_image()
        b = case.b
        with b.LOCK:
            job = b.claim_job()
            job['current_turn_id'] = job['id']
        process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
        self.addCleanup(end_child, process)
        b.RUNNING[job['id']] = {'process': process, 'interrupt': None, 'turn_id': job['id']}
        payload = {'job_id': job['id'], 'turn_id': job['id']}
        path = case.base + '/interrupt?machine=host/device'
        self.assertEqual(case.call(path, payload, user=None)[0], 401)
        share = case.api_module.Handler.team_store.upsert_share('alice', 'host', 'bob', ['claude'])
        self.assertEqual(case.call(case.base + '/interrupt?machine=' + share['machine_id'], payload, user='bob')[0], 403)
        self.assertEqual(case.call(case.base + '/interrupt?machine=missing-device', payload)[0], 404)
        self.assertEqual(case.call(path, payload | {'turn_id': 'stale-turn'})[0], 409)
        self.assertIsNone(process.poll())
        code, raw, _ = case.call(path, payload)
        self.assertEqual(code, 200, raw)
        self.assertTrue(json.loads(raw)['queue_preserved'])
        process.wait(timeout=5)
        self.assertIsNotNone(process.poll())
        waiting = b.STATE['jobs'][queued['job_id']]
        self.assertEqual(waiting['status'], 'waiting')
        self.assertEqual(Path(waiting['image_paths'][0]).read_bytes(), PNG)
        self.assertEqual(case.call(path, payload)[0], 200)
        self.assertEqual(b.STATE['jobs'][queued['job_id']]['status'], 'waiting')

    def test_codex_rpc_targets_turn_and_duplicate_requests_do_not_clear_queue(self):
        f = cli_fixture.BridgeTests(); f.setUp(); self.addCleanup(f.doCleanups)
        b = f.bridge
        tid, job = f._codex_job()
        process, output, sent = f._live_codex(lambda *args: None)
        with patch.object(b.native_sessions, 'codex_binary', return_value='synthetic-codex'), \
             patch.object(b.subprocess, 'Popen', return_value=process):
            worker = f._run_in_thread(job)
            try:
                f._wait_for(lambda: b.RUNNING.get(job['id'], {}).get('turn_id') == 'turn-1')
                queued = f.submit(tid, text='preserved queue', mode='queue')
                payload = {'job_id': job['id'], 'turn_id': 'turn-1'}
                control = b.interrupt_status(tid)['interrupt_control']
                self.assertEqual(control, payload)
                with patch.object(b.threading, 'Timer') as timer:
                    result = b.interrupt_current_turn(tid, payload)
                    b.interrupt_current_turn(tid, payload)
                    self.assertFalse(timer.called, 'never schedule a kill against the persistent Codex server')
                self.assertTrue(result['queue_preserved'])
                calls = [item for item in sent if item.get('method') == 'turn/interrupt']
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0]['params'], {'threadId': 'codex-t', 'turnId': 'turn-1'})
                output.put({'method': 'turn/completed', 'params': {'threadId': 'codex-t', 'turn': {'id': 'turn-1', 'status': 'interrupted'}}})
                output.put({'id': 8, 'result': {'goal': None}})
                worker.join(5); self.assertFalse(worker.is_alive())
                self.assertEqual(job['status'], 'cancelled')
                self.assertEqual(job['interrupt_request']['status'], 'completed')
                self.assertEqual(b.STATE['jobs'][queued['job_id']]['status'], 'waiting')
                self.assertEqual(b.interrupt_current_turn(tid, payload)['status'], 'already_finished')
            finally:
                output.put(None); worker.join(5)

    def test_codex_goal_continues_new_turn_and_stale_target_never_interrupts_it(self):
        f = cli_fixture.BridgeTests(); f.setUp(); self.addCleanup(f.doCleanups)
        b = f.bridge
        tid, job = f._codex_job(); job['goal_mode'] = True
        process, output, sent = f._live_codex(lambda *args: None)
        with patch.object(b.native_sessions, 'codex_binary', return_value='synthetic-codex'), patch.object(b.subprocess, 'Popen', return_value=process):
            worker = f._run_in_thread(job)
            try:
                f._wait_for(lambda: b.RUNNING.get(job['id'], {}).get('turn_id') == 'turn-1')
                first = {'job_id': job['id'], 'turn_id': 'turn-1'}
                callback = b.RUNNING[job['id']]['interrupt']
                b.interrupt_current_turn(tid, first)
                output.put({'method': 'turn/completed', 'params': {'threadId': 'codex-t', 'turn': {'id': 'turn-1', 'status': 'interrupted'}}})
                f._wait_for(lambda: any(row.get('id') == 8 for row in sent))
                output.put({'id': 8, 'result': {'goal': {'objective': 'synthetic', 'status': 'active'}}})
                output.put({'method': 'turn/started', 'params': {'threadId': 'codex-t', 'turn': {'id': 'turn-2'}}})
                f._wait_for(lambda: b.RUNNING.get(job['id'], {}).get('turn_id') == 'turn-2')
                self.assertTrue(worker.is_alive())
                self.assertFalse(job.get('cancel_requested'))
                with self.assertRaisesRegex(b.current_turn.TurnError, '轮次已变化'):
                    b.interrupt_current_turn(tid, first)
                callback()
                self.assertEqual([row for row in sent if row.get('method') == 'turn/interrupt'][-1]['params']['turnId'], 'turn-1', 'captured callback must not be rebound to turn two')
                output.put({'method': 'turn/completed', 'params': {'threadId': 'codex-t', 'turn': {'id': 'turn-2', 'status': 'completed'}}})
                output.put({'id': 8, 'result': {'goal': {'objective': 'synthetic', 'status': 'complete'}}})
                worker.join(5); self.assertFalse(worker.is_alive())
                self.assertEqual(job['status'], 'completed')
            finally:
                output.put(None); worker.join(5)

    def test_desktop_gemini_interrupts_only_real_owned_child_and_rejects_stale_job(self):
        f = gemini_fixture.GeminiQueueEditTests(); f.setUp(); self.addCleanup(f.doCleanups)
        provider = f.provider
        job = provider.state['jobs'][gemini_fixture.JOB]
        job['status'] = 'running'
        process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        self.addCleanup(end_child, process)
        provider.processes[gemini_fixture.fixture.THREAD] = process
        payload = {'job_id': job['id'], 'turn_id': job['id']}
        import urllib.request, urllib.error
        def request(body):
            req = urllib.request.Request('http://127.0.0.1:%d/threads/%s/interrupt' % (f.fixture.server.server_port, gemini_fixture.fixture.THREAD),
                data=json.dumps(body).encode(), headers={'Content-Type': 'application/json', 'X-Voiceide-Bridge-Token': 'test-token'})
            try: response = urllib.request.urlopen(req, timeout=5)
            except urllib.error.HTTPError as exc: response = exc
            with response: return response.status, json.load(response)
        self.assertEqual(request(payload | {'turn_id': 'stale'})[0], 409)
        self.assertIsNone(process.poll())
        self.assertEqual(request(payload)[0], 200)
        process.wait(timeout=5)
        self.assertEqual(provider.state['jobs']['f' * 32]['status'], 'waiting')
        job['status'] = 'cancelled'
        next_job = provider.state['jobs']['f' * 32]; next_job['status'] = 'running'
        other = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        self.addCleanup(end_child, other)
        provider.processes[gemini_fixture.fixture.THREAD] = other
        self.assertEqual(request(payload)[1]['status'], 'already_finished')
        self.assertIsNone(other.poll())


def browser_fixture():
    """Real HTTP/relay/bridge signals a dedicated Python child; no model or production worker."""
    case = http_fixture.AttachmentHTTPTests()
    children, watchers = [], []
    current = {}
    try:
        case.setUp()
        b = case.b
        for job in b.STATE['jobs'].values(): job['status'] = 'completed'
        b.STATE['threads'][case.thread]['messages'] = [{'id': 'partial-output', 'role': 'assistant', 'text': '已有输出：停止后仍应保留。'}]
        original_snapshot = b.snapshot
        if os.environ.get('CURRENT_LAYOUT') == 'desktop':
            active = patch.object(b, 'snapshot', side_effect=lambda: {**original_snapshot(), 'provider': 'multi', 'desktop_ui': True})
            active.start(); case.addCleanup(active.stop)
        def start():
            accepted = case.fixture.submit(tid=case.thread, text='synthetic process turn', mode='queue')
            process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
            children.append(process)
            job = b.STATE['jobs'][accepted['job_id']]
            with b.LOCK:
                job.update(status='running', started_at=time.time(), current_turn_id=job['id'])
                b.RUNNING[job['id']] = {'process': process, 'interrupt': None, 'turn_id': job['id']}
                b.save({'projects': True, 'history': True, 'jobs': True}, thread_ids={case.thread})
            current.update(job=job, process=process)
            def reap():
                process.wait()
                with b.LOCK:
                    b.RUNNING.pop(job['id'], None)
                    job['status'] = 'cancelled' if job.get('cancel_requested') else 'completed'
                    if job.get('interrupt_request'): job['interrupt_request']['status'] = 'completed'
                    b.STATE['threads'][case.thread]['messages'].append({'id': job['id'] + ':end', 'role': 'system', 'text': '合成进程本轮已结束', 'phase': 'turn_interrupted'})
                    b.save({'projects': True, 'history': True, 'jobs': True}, thread_ids={case.thread})
            watcher = threading.Thread(target=reap); watcher.start(); watchers.append(watcher)
            return {'job_id': job['id'], 'turn_id': job['id']}
        start()
        from test_attachment_http import checkerboard_png
        import base64
        print(json.dumps({'port': case.api.server_address[1], 'thread': case.thread,
                          'session': case.api_module.Handler.session_store.create('alice', False),
                          'png': base64.b64encode(checkerboard_png()).decode(),
                          'boundary': 'real API/relay/bridge/process signal; Python child and transcript synthetic; no model'}), flush=True)
        for line in sys.stdin:
            command = json.loads(line)
            if command['op'] == 'start': print(json.dumps(start()), flush=True)
            elif command['op'] == 'peek':
                print(json.dumps({'running': current['process'].poll() is None, 'job_id': current['job']['id'],
                                  'waiting': [job['id'] for job in b.STATE['jobs'].values() if job['status'] == 'waiting']}), flush=True)
            elif command['op'] == 'finish':
                process = current['process']
                if process.poll() is None: process.terminate()
                process.wait(timeout=5)
                for watcher in watchers: watcher.join(5)
                print(json.dumps({'finished': True}), flush=True)
            elif command['op'] == 'stop': break
    finally:
        for process in children:
            if process.poll() is None: process.kill()
            process.wait(timeout=5)
        for watcher in watchers: watcher.join(5)
        case.doCleanups()


if __name__ == '__main__':
    if '--browser-fixture' in sys.argv: browser_fixture()
    else: unittest.main()
