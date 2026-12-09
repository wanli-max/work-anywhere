"""Desktop Gemini durable delivery with isolated state, never real model work."""
import json
from pathlib import Path
import unittest
import urllib.error
import urllib.request
import uuid
from unittest.mock import patch
import test_gemini_queue_edit as fixture
from test_attachment_store import image, PNG

bridge = fixture.fixture.bridge
THREAD = fixture.fixture.THREAD


class GeminiForwardDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.case = fixture.GeminiQueueEditTests(); self.case.setUp(); self.addCleanup(self.case.doCleanups)
        self.root, self.provider = self.case.root, self.case.provider
        self.server, self.token, self.module, self.bridge = self.case.fixture.server, self.case.fixture.token, bridge, self.provider
        self.provider.state['jobs'] = {}
        with self.provider.lock: self.provider._save()
        for active in (patch.object(self.provider, 'models', return_value=[{'id': 'default'}]),
                       patch.object(fixture.gemini, 'is_ready', return_value=True),
                       patch.object(bridge, 'CHAT_ROOT', self.root / 'quick'),
                       patch.object(bridge, 'rpc', side_effect=AssertionError('Gemini must not enter Codex IPC')),
                       patch.object(bridge, 'project_roots', return_value=[{'id': THREAD, 'root': str(self.root), 'name': 'synthetic target'}]),
                       patch.object(bridge, 'get_projects_snapshot', side_effect=lambda: {'provider': 'multi', 'desktop_ui': True,
                           'device': 'synthetic Gemini target', 'providers': [{'id': 'gemini', 'ready': True}],
                           'projects': self.provider.projects([{'id': THREAD, 'root': str(self.root), 'name': 'synthetic target'}])}),
                       patch.object(bridge, 'model_catalog', return_value={'models': [{'id': 'default', 'provider': 'gemini'}]})):
            active.start(); self.addCleanup(active.stop)

    def packet(self, target=None):
        return {'version': 1, 'target': target or {'kind': 'thread', 'thread_id': THREAD}, 'turn': {
            'text': '![source](file:///source/image.png)', 'images': [image()],
            'forward_context': {'messages': [{'id': 'origin', 'role': 'assistant', 'attachments': ['a'*32],
                'links': [{'href': 'file:///source/image.png', 'attachment_id': 'a'*32}]}]}}}

    def call(self, ident, packet=None):
        request = urllib.request.Request('http://127.0.0.1:%d/forward-deliveries/%s' % (self.case.fixture.server.server_port, ident),
            data=json.dumps(packet).encode() if packet is not None else None,
            headers={'Content-Type': 'application/json', 'X-Voiceide-Bridge-Token': 'test-token'})
        try: response = urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as error: response = error
        with response: return response.status, json.load(response)

    def test_thread_delivery_replay_uses_gemini_state_and_bound_bytes(self):
        ident = uuid.uuid4().hex; packet = self.packet()
        code, result = self.call(ident, packet); self.assertEqual(code, 202, result)
        self.assertEqual(result['job_id'], ident); self.assertEqual(result['thread_id'], THREAD)
        job = fixture.gemini.GeminiProvider().state['jobs'][ident]
        self.assertEqual(job['draft_text'], packet['turn']['text']); self.assertNotIn('/source/image.png', job['input_text'])
        self.assertEqual(job['attachments'][0]['delivery'], 'file_tool')
        self.assertEqual(bridge.asset_store().read(THREAD, job['attachments'][0]['id'])[1], PNG)
        self.assertEqual(self.call(ident, packet)[0], 202); self.assertEqual(self.call(ident)[0], 200)
        self.assertEqual(len(self.provider.state['jobs']), 1)
        self.assertNotIn(ident, bridge.JOBS)

    def test_quick_lost_receipt_does_not_claim_before_durable_acceptance(self):
        ident = uuid.uuid4().hex; packet = self.packet({'kind': 'quick', 'provider': 'gemini'})
        with patch.object(bridge.forward_delivery.DeliveryStore, '_accepted', side_effect=OSError('synthetic receipt failure')):
            code, failed = self.call(ident, packet); self.assertEqual(code, 503, failed)
            with self.provider.lock: self.assertIsNone(self.provider._claim_job())
        saved = fixture.gemini.GeminiProvider().state['jobs'][ident]
        code, recovered = self.call(ident); self.assertEqual(code, 200, recovered)
        self.assertEqual(recovered['thread_id'], saved['thread_id'])
        self.assertEqual(self.call(ident, packet)[0], 202)
        self.assertEqual(len(self.provider.state['jobs']), 1)
        with self.provider.lock: self.assertEqual(self.provider._claim_job()['id'], ident)


    def test_unusable_gemini_state_does_not_break_other_provider_receipts(self):
        ident = uuid.uuid4().hex
        with patch.dict(self.provider.state, jobs=None):
            self.assertFalse(self.provider.has_job(ident))
            self.assertIsNone(bridge.forward_delivery_receipt(ident, 'f'*64))
            with self.assertRaises(RuntimeError): self.provider.reply_snapshots(THREAD, ['unknown'])
            code, failed = self.call(ident, self.packet())
            self.assertEqual(code, 409, failed)
        self.assertEqual(len(self.provider.state['jobs']), 0)
        with patch.dict(self.provider.state, jobs={ident: None}):
            self.assertIsNone(bridge.forward_delivery_receipt(ident, 'f'*64))

    def test_gemini_source_cannot_export_codex_pending_same_thread_uuid(self):
        import forward_export
        with self.assertRaises(forward_export.ExportError) as denied:
            bridge.export_forward(THREAD, {'message_ids': ['local:' + fixture.fixture.JOB],
                'shared_source_provider': 'gemini', 'allow_local_links': False})
        self.assertEqual(denied.exception.status, 409)

    def test_native_full_text_and_missing_database_are_not_truncated_or_guessed(self):
        import sqlite3
        from contextlib import closing
        native = self.root / 'native' / 'conversations' / THREAD; native.parent.mkdir(parents=True)
        database = native.parent.parent / 'conversation_summaries.db'
        with closing(sqlite3.connect(database)) as db, db:
            db.execute('CREATE TABLE conversations_fts (conversation_id TEXT,user_body TEXT,agent_body TEXT,user_step_byte_offsets TEXT,agent_step_byte_offsets TEXT,chunk_index TEXT)')
            db.execute('INSERT INTO conversations_fts VALUES (?,?,?,?,?,?)', (THREAD, '', 'N'*30080, '[]', '[[7,0]]', '0'))
        self.provider.state['threads'][THREAD].update(native_path=str(native), native_id=THREAD)
        self.assertEqual(len(self.provider.history(THREAD, None)['messages'][0]['text']), 30000)
        packet = bridge.export_forward(THREAD, {'message_ids': [THREAD + ':step:7']})
        self.assertEqual(packet['package']['messages'][0]['text'], 'N'*30080)
        with closing(sqlite3.connect(database)) as db, db:
            db.execute('UPDATE conversations_fts SET agent_body=?', ('N'*33000,))
        import forward_export
        with self.assertRaises(forward_export.ExportError) as oversized:
            bridge.export_forward(THREAD, {'message_ids': [THREAD + ':step:7']})
        self.assertEqual(oversized.exception.status, 413)
        database.rename(database.with_suffix('.offline'))
        import forward_export
        with self.assertRaises(forward_export.ExportError) as unavailable:
            bridge.export_forward(THREAD, {'message_ids': [THREAD + ':step:7']})
        self.assertEqual(unavailable.exception.status, 503)

    def test_project_delivery_and_existing_codex_job_are_isolated(self):
        project = self.provider.projects(bridge.project_roots())[0]
        ident = uuid.uuid4().hex; packet = self.packet({'kind': 'project', 'project_id': project['id']})
        code, result = self.call(ident, packet); self.assertEqual(code, 202, result)
        self.assertNotEqual(result['thread_id'], THREAD)
        self.assertEqual(self.provider.state['threads'][result['thread_id']]['cwd'], str(self.root.resolve()))
        self.assertEqual(bridge.asset_store().read(result['thread_id'], result['attachments'][0]['id'])[1], PNG)
        before = dict(bridge.JOBS[fixture.fixture.JOB])
        self.assertEqual(self.call(fixture.fixture.JOB, self.packet())[0], 409)
        self.assertEqual(bridge.JOBS[fixture.fixture.JOB], before)
        self.assertEqual(len(self.provider.state['jobs']), 1)

    def test_failed_state_write_rejects_without_ghost_then_retries_same_id(self):
        ident = uuid.uuid4().hex; packet = self.packet({'kind': 'quick', 'provider': 'gemini'})
        before = json.dumps(self.provider.state, sort_keys=True)
        with patch.object(self.provider, '_save', side_effect=OSError('synthetic state write failure')):
            code, failed = self.call(ident, packet)
            self.assertEqual(code, 503, failed); self.assertEqual(failed['delivery_state'], 'rejected')
        self.assertEqual(json.dumps(self.provider.state, sort_keys=True), before)
        self.assertEqual(self.call(ident, packet)[0], 202)
        self.assertEqual(len(self.provider.state['jobs']), 1)

    def test_concurrent_and_model_rejection_retry(self):
        from concurrent.futures import ThreadPoolExecutor
        ident = uuid.uuid4().hex; packet = self.packet()
        self.assertEqual(self.call(ident, {**packet, 'instance_id': '0'*32})[0], 409)
        self.assertEqual(len(self.provider.state['jobs']), 0)
        with ThreadPoolExecutor(max_workers=4) as pool: codes = list(pool.map(lambda _: self.call(ident, packet)[0], range(4)))
        self.assertTrue(all(code in (202,409) for code in codes), codes)
        self.assertEqual(len(self.provider.state['jobs']), 1)
        other = uuid.uuid4().hex; packet['turn']['model'] = 'later-valid'
        self.assertEqual(self.call(other, packet)[0], 400)
        with patch.object(self.provider, 'models', return_value=[{'id': 'later-valid'}]):
            self.assertEqual(self.call(other, packet)[0], 202)
        self.assertEqual(len(self.provider.state['jobs']), 2)

    def test_real_synthetic_process_reply_identity_and_full_export(self):
        import sys
        ident = uuid.uuid4().hex
        code, result = self.call(ident, self.packet()); self.assertEqual(code, 202, result)
        with self.provider.lock: job = self.provider._claim_job()
        script = self.root / 'synthetic_agy.py'; received = self.root / 'argv.json'
        script.write_text("import json,sys\nfrom pathlib import Path\nPath(" + repr(str(received)) + ").write_text(json.dumps(sys.argv[1:]),encoding='utf-8')\nprint(json.dumps({'event':'result','result':{'status':'SUCCESS','response':'R'*30080}}),flush=True)\n", encoding='utf-8')
        real_popen = fixture.gemini.subprocess.Popen
        def start(command, **kwargs): return real_popen([sys.executable, str(script), *command[1:]], **kwargs)
        with patch.object(fixture.gemini.subprocess, 'CREATE_NO_WINDOW', getattr(fixture.gemini.subprocess, 'CREATE_NO_WINDOW', 0), create=True), patch.object(fixture.gemini.subprocess, 'Popen', side_effect=start):
            self.provider._execute(job)
        self.assertEqual(job['status'], 'completed', job.get('error'))
        self.assertNotIn('/source/image.png', json.loads(received.read_text())[1])
        self.assertEqual(self.provider.get_job(ident)['reply_message_id'], job['reply_snapshot']['id'])
        packet = bridge.export_forward(THREAD, {'message_ids': [job['reply_message_id']]})
        self.assertEqual(packet['package']['messages'][0]['text'], 'R'*30080)


class GeminiTargetIntegration(unittest.TestCase):
    def setUp(self):
        import test_forward_dispatch_http
        self.fx = test_forward_dispatch_http.ForwardDispatchHTTPTests(); self.fx.setUp(); self.addCleanup(self.fx.doCleanups)
        self.local = GeminiForwardDeliveryTests(); self.local.setUp(); self.addCleanup(self.local.doCleanups)
        users = json.loads(self.fx.workspaces.read_text())
        users['bob']['machines'] = [{'id': 'receiver', 'bridge_port': self.local.server.server_port, 'bridge_token_file': str(self.local.token)}]
        self.fx.workspaces.write_text(json.dumps(users))

    def test_independent_source_private_copy_to_desktop_gemini(self):
        mid = self.fx.received(); request = self.fx.body(); request['target']['thread_id'] = THREAD
        code, result = self.fx.dispatch(mid, request); self.assertEqual(code, 202, result)
        job = self.local.provider.state['jobs'][result['job_id']]
        self.assertEqual(len(job['attachments']), 3)
        for asset, expected in zip(job['attachments'], [PNG, b'%PDF-synthetic\0exact bytes', b'distinct same-name bytes']):
            self.assertEqual(bridge.asset_store().read(THREAD, asset['id'])[1], expected)
        self.assertEqual(job['attachments'][0]['delivery'], 'file_tool')
        self.assertEqual(self.fx.dispatch(mid, request)[0], 202); self.assertEqual(len(self.local.provider.state['jobs']), 1)


if __name__ == '__main__': unittest.main()
