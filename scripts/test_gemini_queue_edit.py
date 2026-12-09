"""Gemini's independent persisted queue via real desktop HTTP; no actual CLI/model."""
import io
import json
import sys
from pathlib import Path
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch
import test_desktop_queue as fixture
import gemini_provider as gemini

JOB = 'e' * 32


class GeminiQueueEditTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture.QueueTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = self.fixture.root
        home_patch = patch.object(fixture.bridge, 'HOME', self.root)
        home_patch.start(); self.addCleanup(home_patch.stop)
        for name, value in [('STATE_FILE', self.root / 'gemini.json'), ('HOME', self.root)]:
            active = patch.object(gemini, name, value)
            active.start(); self.addCleanup(active.stop)
        self.provider = gemini.GeminiProvider()
        self.provider.state['threads'][fixture.THREAD] = {
            'id': fixture.THREAD, 'title': 'synthetic Gemini', 'provider': 'gemini', 'cwd': str(self.root), 'messages': [], 'resumable': False}
        self.provider.state['jobs'] = {JOB: {'id': JOB, 'thread_id': fixture.THREAD, 'status': 'waiting',
            'input_text': 'old Gemini draft', 'model': 'default', 'created_at': 10},
            'f' * 32: {'id': 'f' * 32, 'thread_id': fixture.THREAD, 'status': 'waiting',
            'input_text': 'second untouched', 'model': 'default', 'created_at': 20}}
        with self.provider.lock:
            self.provider._save()
        active = patch.object(fixture.bridge, 'GEMINI', self.provider)
        active.start(); self.addCleanup(active.stop)

    def request(self, body=None, job=JOB, token='test-token', action='edit'):
        request = urllib.request.Request('http://127.0.0.1:%d/jobs/%s/%s' % (self.fixture.server.server_port, job, action),
            data=json.dumps(body).encode() if body is not None else None,
            headers={'Content-Type': 'application/json', 'X-Voiceide-Bridge-Token': token})
        try:
            response = urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return response.status, json.load(response)

    def payload(self, text='new Gemini draft', version=0):
        return {'thread_id': fixture.THREAD, 'text': text, 'version': version}

    def test_structured_attachment_admission_history_and_bytes(self):
        import test_attachment_store as assets
        payload = {'confirmed': True, 'text': '  原文 Gemini  ', 'mode': 'queue', 'images': [assets.image()]}
        request = urllib.request.Request('http://127.0.0.1:%d/threads/%s/turns' % (self.fixture.server.server_port, fixture.THREAD),
            data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json', 'X-Voiceide-Bridge-Token': 'test-token'})
        with patch.object(self.provider, 'models', return_value=[{'id': 'default'}]):
            with urllib.request.urlopen(request, timeout=5) as response: acknowledgment = json.load(response)
        loaded = gemini.GeminiProvider()
        job = loaded.state['jobs'][acknowledgment['job_id']]
        self.assertEqual(loaded.user_text(job), payload['text'])
        self.assertEqual(len(job['attachments']), 1)
        self.assertEqual(job['attachments'][0]['delivery'], 'file_tool')
        page = loaded.history(fixture.THREAD, None, 20)
        row = next(row for row in page['messages'] if row['id'] == job['id'] + ':user')
        self.assertEqual(row['text'], payload['text']); self.assertEqual(row['attachments'], job['attachments'])
        resource = urllib.request.Request('http://127.0.0.1:%d/threads/%s/attachments/%s' % (
            self.fixture.server.server_port, fixture.THREAD, job['attachments'][0]['id']),
            headers={'X-Voiceide-Bridge-Token': 'test-token'})
        with urllib.request.urlopen(resource, timeout=5) as response: self.assertEqual(response.read(), assets.PNG)
        job['status'] = 'failed'
        self.assertEqual(loaded.get_job(job['id'])['input_text'], payload['text'])
        self.assertEqual(loaded.get_job(job['id'])['attachments'], job['attachments'])

        job['status'] = 'waiting'
        loaded.edit_waiting_job(job['id'], {'thread_id': fixture.THREAD, 'text': '编辑后原文', 'version': 0})
        job = loaded.state['jobs'][job['id']]; job['status'] = 'running'
        captured = []
        class Process:
            stdout = io.StringIO(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'done'}}) + '\n')
            stderr = io.StringIO('')
            def wait(self, timeout=None): return 0
            def poll(self): return 0
        def start(command, **kwargs):
            captured.append(command); return Process()
        with patch.object(gemini, 'agy_binary', return_value=Path('synthetic-agy')), patch.object(gemini.subprocess, 'CREATE_NO_WINDOW', 0, create=True), patch.object(gemini.subprocess, 'Popen', side_effect=start):
            loaded._execute(job)
        self.assertEqual(job['status'], 'completed', job.get('error'))
        self.assertTrue(captured[0][2].startswith('编辑后原文'))
        self.assertIn('[Work Anywhere 图片附件]', captured[0][2])
        row = loaded.state['threads'][fixture.THREAD]['messages'][0]
        self.assertEqual(row['text'], '编辑后原文'); self.assertEqual(row['attachments'], job['attachments'])

    def test_attachment_only_title_and_failed_persistence_rollback(self):
        import test_attachment_store as assets
        store = fixture.bridge.asset_store()
        bundle = store.prepare_tool_input('', [assets.image()])
        with patch.object(self.provider, 'models', return_value=[{'id': 'default'}]):
            accepted = self.provider.submit(None, str(self.root), '', None, 'queue', bundle=bundle, store=store)
            self.assertEqual(self.provider.state['threads'][accepted['thread_id']]['title'], '附件消息')
            before = json.dumps(self.provider.state, sort_keys=True)
            with patch.object(self.provider, '_save', side_effect=OSError('synthetic disk failure')):
                with self.assertRaises(OSError):
                    self.provider.submit(None, str(self.root), '', None, 'queue', bundle=bundle, store=store)
            self.assertEqual(json.dumps(self.provider.state, sort_keys=True), before)
            self.assertEqual(json.dumps(gemini.GeminiProvider().state, sort_keys=True), before)

    def test_edit_reload_claim_and_synthetic_cli_receive_new_text(self):
        self.assertEqual(self.request()[1]['text'], 'old Gemini draft')
        self.assertEqual(self.request(self.payload())[0], 200)
        loaded = gemini.GeminiProvider()
        self.assertEqual(loaded.state['jobs'][JOB]['draft_text'], 'new Gemini draft')
        self.assertEqual(loaded.state['jobs']['f' * 32]['input_text'], 'second untouched')
        self.assertEqual(loaded.history(fixture.THREAD, None, 20)['queued_instructions'][0]['preview'], 'new Gemini draft')
        with loaded.lock:
            claimed = loaded._claim_job()
        self.assertEqual(claimed['id'], JOB)
        self.assertEqual(claimed['created_at'], 10)
        captured = []
        class Process:
            stdout = io.StringIO(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'done'}}) + '\n')
            stderr = io.StringIO('')
            def wait(self, timeout=None): return 0
            def poll(self): return 0
        def start(command, **kwargs):
            captured.append(command)
            return Process()
        with patch.object(gemini, 'agy_binary', return_value=Path('synthetic-agy')), \
             patch.object(gemini.subprocess, 'CREATE_NO_WINDOW', 0, create=True), \
             patch.object(gemini.subprocess, 'Popen', side_effect=start):
            loaded._execute(claimed)
        self.assertEqual(claimed['status'], 'completed', claimed.get('error'))
        self.assertEqual(captured[0][2], 'new Gemini draft')
        self.assertEqual(loaded.state['threads'][fixture.THREAD]['messages'][0]['text'], 'new Gemini draft')

    def test_conflicts_cancel_and_missing_jobs_never_recreate(self):
        self.assertEqual(self.request(self.payload())[0], 200)
        self.assertEqual(self.request(self.payload('stale'))[0], 409)
        self.assertEqual(self.request(self.payload(version=1) | {'thread_id': fixture.OTHER})[0], 409)
        self.assertEqual(self.request({}, action='cancel')[0], 200)
        self.assertEqual(self.request(self.payload(version=1))[0], 409)
        self.assertEqual(self.request(job='0' * 32)[0], 404)
        self.assertEqual(self.request(token='wrong')[0], 403)
        self.assertEqual(self.provider.state['jobs'][JOB]['status'], 'cancelled')

    def test_save_failure_and_claim_conflict_keep_durable_state(self):
        original = gemini.STATE_FILE.read_bytes()
        with patch.object(gemini.queue_edit.os, 'replace', side_effect=OSError('synthetic disk failure')):
            self.assertEqual(self.request(self.payload())[0], 503)
        self.assertEqual(gemini.STATE_FILE.read_bytes(), original)
        self.assertEqual(self.request()[1]['text'], 'old Gemini draft')
        with self.provider.lock:
            self.provider._claim_job()
        self.assertEqual(self.request(self.payload())[0], 409)

    def test_legacy_attachment_prompt_is_not_exposed_as_editable_body(self):
        self.provider.state['jobs'][JOB]['input_text'] = 'words\n[用户上传的图片]\n/private/image.png'
        code, data = self.request()
        self.assertEqual(code, 409)
        self.assertNotIn('/private', json.dumps(data))
        self.assertEqual(self.request(self.payload())[0], 409)


def browser_fixture():
    from test_attachment_http import AttachmentHTTPTests
    api = AttachmentHTTPTests()
    case = GeminiQueueEditTests()
    try:
        api.setUp(); case.setUp()
        api.bridge.shutdown(); api.bridge.server_close()
        api.relays.items['device']['local_port'] = case.fixture.server.server_port
        provider = case.provider
        provider.state['jobs'] = {'1' * 32: {'id': '1' * 32, 'thread_id': fixture.THREAD, 'status': 'running',
                                           'input_text': 'synthetic blocker; no worker', 'model': 'default', 'created_at': 0}}
        with provider.lock: provider._save()
        catalog = {'provider': 'multi', 'desktop_ui': True, 'device': 'Synthetic Gemini device',
                   'providers': [{'id': 'gemini', 'ready': True, 'name': 'Gemini'}], 'projects': [
                       {'id': 'gemini-project', 'provider': 'gemini', 'name': 'Synthetic Gemini project', 'root': str(case.root),
                        'threads': [{'id': fixture.THREAD, 'title': 'hello', 'provider': 'gemini', 'model': 'default',
                                     'can_cancel_queued': True, 'can_edit_queued': True, 'updated_at': 1,
                                     'status': {'type': 'active'}, 'runtime_phase': 'running'}]}]}
        for target, name, value in [
            (fixture.bridge, 'get_projects_snapshot', lambda: catalog),
            (fixture.bridge, 'model_catalog', lambda: {'models': [{'id': 'default', 'provider': 'gemini', 'name': 'Synthetic Gemini'}]}),
            (fixture.bridge.codex_native, 'probe_capabilities', lambda *a, **k: {}),
            (provider, 'models', lambda: [{'id': 'default', 'provider': 'gemini'}])]:
            active = patch.object(target, name, value); active.start(); case.addCleanup(active.stop)
        print(json.dumps({'port': api.api.server_address[1], 'thread': fixture.THREAD,
                          'session': api.api_module.Handler.session_store.create('alice', False),
                          'png': __import__('base64').b64encode(__import__('test_attachment_http').checkerboard_png()).decode(),
                          'boundary': 'real API/relay/Gemini queue storage; synthetic catalog, no worker/model'}), flush=True)
        for line in sys.stdin:
            command = json.loads(line)
            if command.get('op') == 'stop': break
            if command.get('op') == 'complete':
                with provider.lock:
                    job = provider.state['jobs'][command['job']]
                    assert job['status'] in ('waiting', 'queued')
                    provider.state['threads'][job['thread_id']]['messages'].append({
                        'id': job['id'] + ':user', 'role': 'user', 'text': provider.user_text(job),
                        'attachments': job.get('attachments', [])})
                    job['status'] = 'completed'; provider._save()
    finally:
        case.doCleanups(); api.doCleanups()


if __name__ == '__main__':
    if '--browser-fixture' in sys.argv: browser_fixture()
    else: unittest.main()
