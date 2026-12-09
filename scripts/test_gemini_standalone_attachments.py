"""Standalone Gemini HTTP/storage, isolated HOME and synthetic executor only."""
import base64
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.request
import urllib.error
from http.server import ThreadingHTTPServer
from unittest.mock import patch
import test_attachment_http as fixture

TID = '11111111-1111-4111-a111-111111111111'


class StandaloneAttachments(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(); self.addCleanup(directory.cleanup)
        self.root = Path(directory.name); self.token = self.root / 'token'; self.token.write_text('synthetic-token')
        with patch('pathlib.Path.home', return_value=self.root), patch.dict(os.environ, VOICEIDE_BRIDGE_TOKEN_FILE=str(self.token)):
            spec = importlib.util.spec_from_file_location('standalone_assets', fixture.ROOT / 'services/bridge/gemini_standalone_bridge.py')
            self.module = importlib.util.module_from_spec(spec); spec.loader.exec_module(self.module)
        self.bridge = self.module.BRIDGE
        self.bridge.state['threads'][TID] = {'id': TID, 'native_id': TID, 'provider': 'gemini', 'title': 'hello',
            'cwd': str(self.root), 'messages': [], 'resumable': False}
        active = patch.object(self.bridge, 'models', return_value=[{'id': 'default', 'provider': 'gemini'}]); active.start(); self.addCleanup(active.stop)
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), self.module.Handler)
        worker = threading.Thread(target=self.server.serve_forever, daemon=True); worker.start()
        self.addCleanup(worker.join); self.addCleanup(self.server.server_close); self.addCleanup(self.server.shutdown)

    def call(self, path, body=None, token='synthetic-token'):
        request = urllib.request.Request('http://127.0.0.1:%d%s' % (self.server.server_port, path),
            data=json.dumps(body).encode() if body is not None else None,
            headers={'Content-Type': 'application/json', 'X-Voiceide-Bridge-Token': token})
        try: response = urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as error: response = error
        with response:
            raw = response.read()
            return response.status, json.loads(raw) if response.headers.get_content_type() == 'application/json' else raw, dict(response.headers)

    def payload(self, text='  原文 Gemini  '):
        return {'confirmed': True, 'text': text, 'mode': 'queue', 'images': [{'id': 'a'*32, 'name': '截图.png',
            'data': 'data:image/png;base64,' + base64.b64encode(fixture.checkerboard_png()).decode()}]}

    def test_http_persistence_scope_history_and_failed_recovery(self):
        code, accepted, _ = self.call('/threads/' + TID + '/turns', self.payload())
        self.assertEqual(code, 202, accepted)
        loaded = self.module.GeminiBridge(); job = loaded.state['jobs'][accepted['job_id']]
        self.assertEqual(loaded.user_text(job), self.payload()['text'])
        self.assertEqual(job['attachments'][0]['delivery'], 'file_tool')
        code, page, _ = self.call('/threads/' + TID)
        row = next(row for row in page['messages'] if row['id'] == job['id'] + ':user')
        self.assertEqual(row['text'], self.payload()['text']); self.assertEqual(row['attachments'], job['attachments'])
        resource = '/threads/' + TID + '/attachments/' + job['attachments'][0]['id']
        code, raw, headers = self.call(resource)
        self.assertEqual(code, 200); self.assertEqual(raw, fixture.checkerboard_png()); self.assertEqual(headers['Content-Type'], 'image/png')
        self.assertEqual(self.call(resource, token='wrong')[0], 403)
        self.assertEqual(self.call(resource.replace(TID, '22222222-2222-4222-a222-222222222222'))[0], 404)
        self.bridge.state['jobs'][job['id']]['status'] = 'failed'
        recovered = self.call('/jobs/' + job['id'])[1]
        self.assertEqual(recovered['input_text'], self.payload()['text']); self.assertEqual(recovered['attachments'], job['attachments'])
        self.assertNotIn('image_paths', recovered)

    def test_synthetic_cli_public_body_and_file_bytes(self):
        payload = self.payload()
        document = b'%PDF-synthetic standalone bytes'
        payload['files'] = [{'id': 'b'*32, 'name': '报告.pdf', 'data': 'data:application/pdf;base64,' + base64.b64encode(document).decode()}]
        accepted = self.call('/threads/' + TID + '/turns', payload)[1]
        job = self.bridge.state['jobs'][accepted['job_id']]
        captured = []
        class Process:
            stdout = io.StringIO(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'done'}}) + '\n')
            stderr = io.StringIO('')
            def wait(self, timeout=None): return 0
            def poll(self): return 0
        def start(command, **kwargs): captured.append(command); return Process()
        with patch.object(self.module.subprocess, 'CREATE_NO_WINDOW', 0, create=True), patch.object(self.module.subprocess, 'Popen', side_effect=start):
            self.bridge._execute(job)
        self.assertEqual(job['status'], 'completed', job.get('error'))
        self.assertIn('[Work Anywhere 图片附件]', captured[0][2])
        row = self.call('/threads/' + TID)[1]['messages'][0]
        self.assertEqual(row['text'], payload['text']); self.assertEqual(len(row['attachments']), 2)
        code, raw, headers = self.call('/threads/' + TID + '/attachments/' + 'b'*32)
        self.assertEqual(code, 200); self.assertEqual(raw, document)
        self.assertTrue(headers['Content-Disposition'].startswith('attachment'))

    def test_attachment_only_and_storage_failure_rollback(self):
        accepted = self.call('/quick-chat', self.payload(''))[1]
        self.assertEqual(self.bridge.state['threads'][accepted['thread_id']]['title'], '附件消息')
        previous = json.dumps(self.bridge.state, sort_keys=True)
        with patch.object(self.bridge, '_save', side_effect=OSError('synthetic disk failure')):
            self.assertEqual(self.call('/quick-chat', self.payload(''))[0], 503)
        self.assertEqual(json.dumps(self.bridge.state, sort_keys=True), previous)


def browser_fixture():
    import sys
    case = StandaloneAttachments(); api = fixture.AttachmentHTTPTests()
    try:
        case.setUp(); api.setUp()
        api.bridge.shutdown(); api.bridge.server_close()
        api.relays.items['device']['local_port'] = case.server.server_port
        api.relays.items['device']['token'] = 'synthetic-token'
        print(json.dumps({'port': api.api.server_port, 'thread': TID,
            'session': api.api_module.Handler.session_store.create('alice', False),
            'png': base64.b64encode(fixture.checkerboard_png()).decode()}), flush=True)
        for line in sys.stdin:
            command = json.loads(line)
            if command['op'] == 'stop': break
            if command['op'] == 'complete':
                with case.bridge.lock:
                    job = case.bridge.state['jobs'][command['job']]
                    assert job['status'] == 'waiting'
                    case.bridge.state['threads'][job['thread_id']]['messages'].append({
                        'id': job['id'] + ':user', 'role': 'user', 'text': case.bridge.user_text(job),
                        'attachments': job.get('attachments', [])})
                    job['status'] = 'completed'; case.bridge._save()
    finally: api.doCleanups(); case.doCleanups()


if __name__ == '__main__':
    import sys
    if '--browser-fixture' in sys.argv: browser_fixture()
    else: unittest.main()
