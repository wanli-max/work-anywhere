"""Standalone Gemini current-turn control over real HTTP and synthetic child processes."""
import json
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

import test_gemini_standalone_attachments as fixture
from test_current_turn_interrupt import end_child


class StandaloneInterruptTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixture.StandaloneAttachments()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.bridge = self.fx.bridge
        self.accepted = self.fx.call('/threads/' + fixture.TID + '/turns', self.fx.payload())[1]
        self.queued = self.fx.call('/threads/' + fixture.TID + '/turns', self.fx.payload('等待中的附件'))[1]
        with self.bridge.lock:
            self.job = self.bridge._claim_job()
        self.path = '/threads/' + fixture.TID + '/interrupt'
        self.payload = {'job_id': self.job['id'], 'turn_id': self.job['id']}

    def test_http_interrupt_finishes_worker_preserves_output_queue_assets_and_replay(self):
        real_popen = subprocess.Popen
        children = []
        def start(*args, **kwargs):
            child = real_popen([sys.executable, '-u', '-c',
                'import json,time; print(json.dumps({"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"partial"}}),flush=True); time.sleep(60)'], **kwargs)
            children.append(child)
            return child
        with patch.object(self.fx.module.subprocess, 'CREATE_NO_WINDOW', 0, create=True), \
             patch.object(self.fx.module.subprocess, 'Popen', side_effect=start):
            worker = threading.Thread(target=self.bridge._execute, args=(self.job,))
            worker.start()
            try:
                deadline = time.monotonic() + 5
                while (not self.bridge.processes.get(fixture.TID) or not any(m.get('text') == 'partial' for m in self.bridge.state['threads'][fixture.TID]['messages'])) and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertEqual(self.fx.call(self.path, self.payload, token='wrong')[0], 403)
                self.assertEqual(self.fx.call(self.path, self.payload | {'turn_id': 'stale'})[0], 409)
                self.assertEqual(self.fx.call(self.path, self.payload)[0], 200)
                worker.join(5)
                self.assertFalse(worker.is_alive())
                self.assertEqual(self.job['status'], 'cancelled')
                self.assertTrue(any(m.get('text') == 'partial' and not m.get('streaming') for m in self.bridge.state['threads'][fixture.TID]['messages']))
                self.assertEqual(self.job['interrupt_request']['status'], 'completed')
                self.assertEqual(self.fx.call(self.path, self.payload)[1]['status'], 'already_finished')
                self.assertEqual(self.bridge.state['threads'][fixture.TID]['messages'][-1]['phase'], 'turn_interrupted')
                waiting = self.bridge.state['jobs'][self.queued['job_id']]
                self.assertEqual(waiting['status'], 'waiting')
                self.assertEqual(waiting['attachments'], self.queued['attachments'])
                resource = '/threads/' + fixture.TID + '/attachments/' + waiting['attachments'][0]['id']
                self.assertEqual(self.fx.call(resource)[0], 200)
                self.assertEqual(self.fx.module.GeminiBridge().state['jobs'][waiting['id']]['status'], 'waiting')
            finally:
                for child in children:
                    end_child(child)
                worker.join(5)

    def test_persistence_failure_does_not_signal_and_catalog_exposes_exact_target(self):
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        self.addCleanup(end_child, child)
        self.bridge.processes[fixture.TID] = child
        projects = self.fx.call('/projects')[1]['projects']
        row = next(t for p in projects for t in p['threads'] if t['id'] == fixture.TID)
        self.assertEqual(row['interrupt_control'], self.payload)
        self.assertTrue(row['can_stop_current'])
        with patch.object(self.bridge, '_save', side_effect=OSError('synthetic disk full')):
            self.assertEqual(self.fx.call(self.path, self.payload)[0], 503)
        self.assertIsNone(child.poll())
        self.assertFalse(self.job.get('cancel_requested'))
        self.assertNotIn('interrupt_request', self.job)
        with patch.object(child, 'terminate', side_effect=OSError('synthetic signal failure')):
            self.assertEqual(self.fx.call(self.path, self.payload)[0], 503)
        self.assertIsNone(child.poll())
        self.assertFalse(self.job.get('cancel_requested'))
        durable = self.fx.module.GeminiBridge().state['jobs'][self.job['id']]
        self.assertNotIn('interrupt_request', durable)
        self.assertEqual(self.fx.call(self.path, self.payload)[0], 200)
        child.wait(5)
        self.assertEqual(self.bridge.state['jobs'][self.queued['job_id']]['status'], 'waiting')

    def test_unknown_and_terminal_jobs_never_signal_next_process(self):
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        self.addCleanup(end_child, child)
        self.bridge.processes[fixture.TID] = child
        self.assertEqual(self.fx.call(self.path, {})[0], 400)
        self.assertEqual(self.fx.call(self.path, self.payload | {'job_id': 'f' * 32})[0], 404)
        self.job['status'] = 'cancelled'
        self.assertEqual(self.fx.call(self.path, self.payload)[1]['status'], 'already_finished')
        self.assertIsNone(child.poll())
        self.bridge.state['threads'][fixture.TID]['external_active'] = True
        self.bridge.processes.pop(fixture.TID)
        self.assertFalse(self.bridge.interrupt_status(fixture.TID)['can_stop_current'])


def browser_fixture():
    import base64
    import test_attachment_http
    case = test_attachment_http.AttachmentHTTPTests()
    local = fixture.StandaloneAttachments()
    children, workers, current = [], [], {}
    real_popen = subprocess.Popen
    try:
        case.setUp()
        local.setUp()
        bridge = local.bridge
        case.relays.items['device'].update(local_port=local.server.server_port,
                                          token=local.token.read_text())
        bridge.state['threads'][fixture.TID]['messages'] = [
            {'id': 'existing-output', 'role': 'assistant', 'text': '已有输出：停止后仍应保留。'}]
        def start_process(*args, **kwargs):
            child = real_popen([sys.executable, '-u', '-c', 'import time; time.sleep(60)'], **kwargs)
            children.append(child)
            return child
        with patch.object(local.module.subprocess, 'CREATE_NO_WINDOW', 0, create=True), \
             patch.object(local.module.subprocess, 'Popen', side_effect=start_process):
            def start():
                accepted = local.call('/threads/' + fixture.TID + '/turns',
                    {'text': 'synthetic process turn', 'mode': 'queue', 'confirmed': True})[1]
                job = bridge.state['jobs'][accepted['job_id']]
                with bridge.lock:
                    job['status'] = 'running'
                    bridge._save()
                worker = threading.Thread(target=bridge._execute, args=(job,))
                workers.append(worker)
                worker.start()
                deadline = time.monotonic() + 5
                while not bridge.processes.get(fixture.TID) and time.monotonic() < deadline:
                    time.sleep(.01)
                current.update(job=job, process=bridge.processes[fixture.TID], worker=worker)
                return {'job_id': job['id'], 'turn_id': job['id']}
            start()
            print(json.dumps({'port': case.api.server_port, 'thread': fixture.TID,
                'session': case.api_module.Handler.session_store.create('alice', False),
                'png': base64.b64encode(test_attachment_http.checkerboard_png()).decode()}), flush=True)
            for line in sys.stdin:
                command = json.loads(line)
                if command['op'] == 'stop':
                    break
                if command['op'] == 'start':
                    result = start()
                elif command['op'] == 'peek':
                    result = {'running': current['process'].poll() is None, 'job_id': current['job']['id'],
                        'waiting': [job['id'] for job in bridge.state['jobs'].values() if job['status'] == 'waiting']}
                elif command['op'] == 'finish':
                    if current['process'].poll() is None:
                        current['process'].terminate()
                    current['worker'].join(5)
                    result = {'finished': True}
                print(json.dumps(result), flush=True)
    finally:
        for child in children:
            end_child(child)
        for worker in workers:
            worker.join(5)
        local.doCleanups()
        case.doCleanups()


if __name__ == '__main__':
    if '--browser-fixture' in sys.argv:
        browser_fixture()
    else:
        unittest.main()
