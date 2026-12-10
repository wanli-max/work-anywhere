"""Versioned edits through isolated HTTP and persisted queues; no actual send/model."""
from concurrent.futures import ThreadPoolExecutor
import json
import base64
from pathlib import Path
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch
from types import SimpleNamespace
import test_attachment_http as http_fixture
import test_desktop_queue as desktop_fixture
from test_attachment_store import image, PNG


class CLIQueueEditTests(unittest.TestCase):
    def setUp(self):
        self.case = http_fixture.AttachmentHTTPTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        code, raw, _ = self.case.call(self.case.base + '/turns?machine=host/device', {
            'text': '  exact original  ', 'confirmed': True, 'mode': 'queue', 'images': [image()],
            'files': [{'id': 'd' * 32, 'name': 'notes.txt', 'type': 'text/plain',
                       'data': 'data:text/plain;base64,' + base64.b64encode(b'synthetic file bytes').decode()}]})
        self.assertEqual(code, 202)
        self.accepted = json.loads(raw)
        self.job_id = self.accepted['job_id']
        self.url = '/api/codex/jobs/' + self.job_id + '/edit?machine=host/device'

    def call(self, body=None, **kwargs):
        code, raw, _ = self.case.call(self.url, body, **kwargs)
        return code, json.loads(raw)

    def payload(self, text='  new original  ', version=0):
        return {'thread_id': self.case.thread, 'version': version, 'text': text}

    def test_plain_job_rejects_blank_and_oversize_text_without_mutation(self):
        code, raw, _ = self.case.call(self.case.base + '/turns?machine=host/device', {
            'text': 'plain queued task', 'confirmed': True, 'mode': 'queue'})
        self.assertEqual(code, 202)
        job = json.loads(raw)
        path = '/api/codex/jobs/' + job['job_id'] + '/edit?machine=host/device'
        durable = self.case.b.STATE_FILE.read_bytes()
        for text in ('', ' \n\t ', 'x' * 32001, '中' * 11000):
            code, raw, _ = self.case.call(path, {'thread_id': self.case.thread, 'version': 0, 'text': text})
            self.assertEqual(code, 400, raw)
            self.assertEqual(self.case.b.STATE_FILE.read_bytes(), durable)
            self.assertEqual(self.case.b.user_text(self.case.b.STATE['jobs'][job['job_id']]), 'plain queued task')
        code, raw, _ = self.case.call(path, {'thread_id': self.case.thread, 'version': 0, 'text': 'valid retry'})
        self.assertEqual(code, 200, raw)
        self.assertEqual(json.loads(raw)['version'], 1)

    def test_gemini_cli_queue_edit_uses_saved_plain_text(self):
        b = self.case.b
        b.GEMINI = True
        b.CONFIG['gemini'] = 'synthetic-agy'
        with b.LOCK, patch.object(b, 'model_catalog', return_value=[{'id': 'default', 'provider': 'gemini'}]):
            accepted = b.submit(None, {'text': 'old CLI Gemini', 'confirmed': True, 'mode': 'queue'},
                                {'provider': 'gemini', 'root': str(self.case.root)})
        path = '/api/codex/jobs/' + accepted['job_id'] + '/edit?machine=host/device'
        code, raw, _ = self.case.call(path, {'thread_id': accepted['thread_id'], 'version': 0, 'text': 'edited CLI Gemini'})
        self.assertEqual(code, 200, raw)
        process, written = self.case.fixture.command_process([{'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'done'}}])
        with patch.object(b.subprocess, 'Popen', return_value=process):
            b.execute(b.STATE['jobs'][accepted['job_id']])
        self.assertEqual(b.STATE['jobs'][accepted['job_id']]['status'], 'completed')
        sent = next(row for row in written if row.get('event') == 'user')
        self.assertEqual(sent['message'], {'role': 'user', 'content': 'edited CLI Gemini'})

    def test_edit_keeps_identity_order_bytes_and_real_protocol_uses_new_body(self):
        b = self.case.b
        old = dict(b.STATE['jobs'][self.job_id])
        code, opened = self.call()
        self.assertEqual(code, 200)
        self.assertEqual(opened['text'], '  exact original  ')
        self.assertNotIn('path', json.dumps(opened))
        code, result = self.call(self.payload())
        self.assertEqual((code, result['version']), (200, 1))
        self.assertEqual(result['job_id'], self.job_id)
        self.assertEqual(result['attachments'], self.accepted['attachments'])
        durable = json.loads(b.STATE_FILE.read_text(encoding='utf-8'))['jobs'][self.job_id]
        self.assertEqual(durable['draft_text'], '  new original  ')
        for key in ('created_at', 'thread_id', 'attachments', 'image_paths'):
            self.assertEqual(durable[key], old[key])
        self.assertEqual(Path(durable['image_paths'][0]).read_bytes(), PNG)
        code, raw, _ = self.case.call(self.case.base + '?machine=host/device')
        self.assertEqual(code, 200)
        waiting = next(row for row in json.loads(raw)['messages'] if row['id'] == self.job_id + ':user')
        self.assertEqual(waiting['text'], '  new original  ', 'legacy history placeholder must use the edited queue draft')
        process, written = self.case.fixture.command_process([{'type': 'result', 'result': 'done'}])
        with patch.object(b.subprocess, 'Popen', return_value=process):
            b.execute(b.STATE['jobs'][self.job_id])
        users = [entry for entry in written if entry.get('type') == 'user']
        model_text = users[0]['message']['content'][0]['text']
        self.assertTrue(model_text.startswith('  new original  '))
        self.assertIn('[用户上传的文件]', model_text)
        import uuid
        restored = b.asset_store().enrich(self.case.thread, [{'id': str(uuid.UUID(self.job_id)), 'role': 'user', 'text': 'adapter'}])[0]
        self.assertEqual(restored['text'], '  new original  ')
        self.assertEqual(restored['attachments'], self.accepted['attachments'])
        self.assertEqual(self.call(self.payload(version=1))[0], 409)

    def test_two_windows_cancel_and_target_conflicts_do_not_overwrite(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda text: self.call(self.payload(text)), ['first edit', 'second edit']))
        self.assertEqual(sorted(code for code, _ in results), [200, 409])
        self.assertEqual(self.call(self.payload(version=1) | {'thread_id': 'other'})[0], 409)
        self.case.call('/api/codex/jobs/' + self.job_id + '/cancel?machine=host/device', {})
        self.assertEqual(self.call(self.payload(version=1))[0], 409)
        self.assertEqual(self.case.b.STATE['jobs'][self.job_id]['status'], 'cancelled')

    def test_disk_failure_and_validation_preserve_original(self):
        b = self.case.b
        original = b.STATE_FILE.read_bytes()
        with patch.object(b.queue_edit.os, 'replace', side_effect=OSError('synthetic disk failure')):
            self.assertEqual(self.call(self.payload())[0], 503)
        self.assertEqual(b.STATE_FILE.read_bytes(), original)
        self.assertEqual(b.user_text(b.STATE['jobs'][self.job_id]), '  exact original  ')
        for body in (self.payload('x' * 32001), self.payload('\ud800'), self.payload(version=True), {'text': 'missing context'}):
            self.assertIn(self.call(body)[0], (400, 409))
        self.assertEqual(self.call(self.payload(''))[0], 200, 'pure image body may be empty')
        self.assertEqual(self.call(user=None)[0], 401)
        self.assertEqual(self.call(self.payload(), user='bob')[0], 503)

    def test_shared_job_edit_uses_existing_thread_ownership_and_revocation(self):
        store = self.case.api_module.Handler.team_store
        share = store.upsert_share('alice', 'host', 'bob', ['claude'])
        path = '/api/codex/jobs/' + self.job_id + '/edit?machine=' + share['machine_id']
        self.assertEqual(self.case.call(path, user='bob')[0], 403)
        self.assertEqual(self.case.call(path, self.payload(), user='bob')[0], 403)
        store.record_thread(self.case.thread, share, 'claude')
        self.assertEqual(self.case.call(path, self.payload(), user='bob')[0], 403, 'thread access alone does not grant host job ownership')
        store.record_job(self.job_id, share, self.case.thread, guest_user='bob')
        self.assertEqual(self.case.call(path, self.payload(), user='bob')[0], 200)
        store.revoke_share('alice', share['id'])
        self.assertEqual(self.case.call(path, user='bob')[0], 503)


class DesktopQueueEditTests(unittest.TestCase):
    def setUp(self):
        self.case = desktop_fixture.QueueTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.b = desktop_fixture.bridge
        self.active = patch.object(self.b, 'HOME', self.case.root)
        self.active.start(); self.addCleanup(self.active.stop)
        bundle = self.b.asset_store().prepare_tool_input('old body', [image()])
        job = self.b.JOBS[desktop_fixture.JOB]
        job.update(draft_text='old body', input_text=bundle['input_text'], attachments=bundle['attachments'])
        self.b.asset_store().bind(bundle['attachments'], desktop_fixture.THREAD, job['id'], job['id'] + ':user', text='old body')
        self.path = self.b.QUEUE_DIR / (job['id'] + '.json')
        self.path.write_text(json.dumps(job), encoding='utf-8')

    def call(self, body=None, token='test-token'):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request('http://127.0.0.1:%d/jobs/%s/edit' % (self.case.server.server_port, desktop_fixture.JOB),
            data=data, headers={'Content-Type': 'application/json', 'X-Voiceide-Bridge-Token': token})
        try:
            response = urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return response.status, json.load(response)

    def payload(self, text='new body', version=0):
        return {'text': text, 'version': version, 'thread_id': desktop_fixture.THREAD}

    def test_edit_reload_and_claim_use_new_body_without_reordering_or_losing_suffix(self):
        original = self.b.JOBS[desktop_fixture.JOB]
        suffix = original['input_text'][len('old body'):]
        self.assertEqual(self.call()[1]['text'], 'old body')
        code, edited = self.call(self.payload())
        self.assertEqual((code, edited['version']), (200, 1))
        self.assertEqual(json.loads(self.path.read_text(encoding='utf-8'))['input_text'], 'new body' + suffix)
        self.b.JOBS.clear()
        with patch.object(self.b, 'queue_worker'):
            self.b.restore_queue()
        self.assertEqual(self.b.JOBS[desktop_fixture.JOB]['started_at'], original['started_at'])
        self.assertEqual(self.b.JOBS[desktop_fixture.JOB]['attachments'], original['attachments'])
        self.assertTrue(self.b.claim_waiting_job(desktop_fixture.JOB))
        self.assertEqual(self.call(self.payload(version=1))[0], 409)
        written = []
        def ipc(*args, **kwargs):
            written.append(json.loads(kwargs['input']))
            return SimpleNamespace(stdout=b'{"delivered":true}', returncode=0)
        with patch.object(self.b.subprocess, 'run', side_effect=ipc):
            self.b.send_claimed_job(desktop_fixture.JOB)
        self.assertEqual(written[0]['text'], 'new body' + suffix)
        restored = self.b.asset_store().enrich(desktop_fixture.THREAD, [{'id': desktop_fixture.JOB + ':user', 'role': 'user', 'text': 'adapter'}])[0]
        self.assertEqual(restored['text'], 'new body')

    def test_disk_failure_stale_version_and_missing_file_do_not_change_job(self):
        original = self.path.read_bytes()
        with patch.object(self.b.queue_edit.os, 'replace', side_effect=OSError('synthetic disk failure')):
            self.assertEqual(self.call(self.payload())[0], 503)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.call()[1]['text'], 'old body')
        self.assertEqual(self.call(self.payload())[0], 200)
        self.assertEqual(self.call(self.payload('stale'))[0], 409)
        self.assertEqual(self.call(token='wrong')[0], 403)
        self.path.unlink()
        self.assertEqual(self.call(self.payload(version=1))[0], 409)
        self.assertFalse(self.path.exists())


if __name__ == '__main__':
    unittest.main()
