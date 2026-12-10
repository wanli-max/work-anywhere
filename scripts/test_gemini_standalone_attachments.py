"""Standalone Gemini HTTP/storage, isolated HOME and synthetic executor only."""
import base64
import importlib.util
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


from attachment_recovery_checks import check_resource_recovery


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
        with patch.object(self.module, 'BRIDGE', loaded):
            check_resource_recovery(self, self.module.asset_store().directory, TID, 'a' * 32,
                fixture.checkerboard_png(), lambda: self.call(resource))

    def test_synthetic_cli_public_body_and_file_bytes(self):
        payload = self.payload()
        document = b'%PDF-synthetic standalone bytes'
        payload['files'] = [{'id': 'b'*32, 'name': '报告.pdf', 'data': 'data:application/pdf;base64,' + base64.b64encode(document).decode()}]
        accepted = self.call('/threads/' + TID + '/turns', payload)[1]
        import sys
        payload['text'] = '编辑后由真实合成子进程接收'
        self.assertEqual(self.call('/jobs/' + accepted['job_id'] + '/edit', {
            'thread_id': TID, 'version': 0, 'text': payload['text']})[0], 200)
        job = self.bridge.state['jobs'][accepted['job_id']]
        captured = self.root / 'received-argv.json'
        script = self.root / 'synthetic_agy.py'
        script.write_text("import json,sys\nfrom pathlib import Path\nPath(" + repr(str(captured)) + ").write_text(json.dumps(sys.argv[1:],ensure_ascii=False),encoding='utf-8')\nprint(json.dumps({'event':'result','result':{'status':'SUCCESS','response':'R'*30080}}),flush=True)\n", encoding='utf-8')
        real_popen = self.module.subprocess.Popen
        def start(command, **kwargs): return real_popen([sys.executable, str(script), *command[1:]], **kwargs)
        with patch.object(self.module.subprocess, 'CREATE_NO_WINDOW', getattr(self.module.subprocess, 'CREATE_NO_WINDOW', 0), create=True), patch.object(self.module.subprocess, 'Popen', side_effect=start):
            self.bridge._execute(job)
        self.assertEqual(job['status'], 'completed', job.get('error'))
        received = json.loads(captured.read_text(encoding='utf-8'))
        self.assertEqual(received[0], '-p'); self.assertTrue(received[1].startswith(payload['text']))
        self.assertIn('[Work Anywhere 图片附件]', received[1])
        exported = self.call('/threads/' + TID + '/forward', {'message_ids': [job['reply_snapshot']['id']]})
        self.assertEqual(exported[0], 200, exported[1])
        self.assertEqual(exported[1]['package']['messages'][0]['text'], 'R'*30080)
        row = self.call('/threads/' + TID)[1]['messages'][0]
        self.assertEqual(row['text'], payload['text']); self.assertEqual(len(row['attachments']), 2)
        code, raw, headers = self.call('/threads/' + TID + '/attachments/' + 'b'*32)
        self.assertEqual(code, 200); self.assertEqual(raw, document)
        self.assertTrue(headers['Content-Disposition'].startswith('attachment'))

    def test_waiting_edit_conflicts_persistence_and_atomic_failure(self):
        accepted = self.call('/threads/' + TID + '/turns', self.payload())[1]
        jid = accepted['job_id']; path = '/jobs/' + jid + '/edit'
        code, before, _ = self.call(path); self.assertEqual(code, 200, before)
        old = dict(self.bridge.state['jobs'][jid])
        changed = {'thread_id': TID, 'text': '编辑后的原文', 'version': 0}
        self.assertEqual(self.call(path, changed)[0], 200)
        job = self.module.GeminiBridge().state['jobs'][jid]
        self.assertEqual(job['draft_text'], changed['text'])
        for field in ('id', 'thread_id', 'created_at', 'attachments'):
            self.assertEqual(job[field], old[field])
        self.assertEqual(job['input_text'][len(changed['text']):], old['input_text'][len(before['text']):])
        self.assertEqual(self.call(path, changed)[0], 409)
        self.assertEqual(self.call(path, {**changed, 'version': 1, 'thread_id': 'other'})[0], 409)
        self.assertEqual(self.call(path, {**changed, 'version': 1, 'text': 'x'*32001})[0], 400)
        with patch.object(self.module.queue_edit, 'atomic_json', side_effect=OSError('synthetic disk failure')):
            self.assertEqual(self.call(path, {**changed, 'version': 1, 'text': 'not saved'})[0], 503)
        self.assertEqual(self.call(path)[1]['text'], changed['text'])
        with patch.object(self.bridge, '_save', side_effect=OSError('synthetic cancel disk failure')):
            self.assertEqual(self.call('/jobs/' + jid + '/cancel', {})[0], 503)
        self.assertEqual(self.call(path)[1]['text'], changed['text'])
        self.assertEqual(self.call(path, token='wrong')[0], 403)
        self.assertEqual(self.call('/jobs/'+'f'*32+'/edit')[0], 404)
        with self.bridge.lock: self.bridge.state['jobs'][jid]['status'] = 'running'
        self.assertEqual(self.call(path, {**changed, 'version': 1})[0], 409)

    def test_edit_cancel_race_does_not_restore_canceled_job(self):
        from concurrent.futures import ThreadPoolExecutor
        accepted = self.call('/threads/' + TID + '/turns', self.payload())[1]
        jid = accepted['job_id']; barrier = threading.Barrier(2)
        def action(suffix, payload):
            barrier.wait(); return self.call('/jobs/' + jid + suffix, payload)[0]
        with ThreadPoolExecutor(max_workers=2) as pool:
            edit = pool.submit(action, '/edit', {'thread_id': TID, 'text': 'race edit', 'version': 0})
            cancel = pool.submit(action, '/cancel', {})
            self.assertIn(edit.result(), (200,409)); self.assertEqual(cancel.result(), 200)
        self.assertEqual(self.module.GeminiBridge().state['jobs'][jid]['status'], 'cancelled')
        self.assertEqual(self.call('/jobs/' + jid + '/cancel', {})[0], 200)
        self.assertEqual(self.call('/jobs/' + jid + '/edit')[0], 409)

    def test_claim_edit_race_uses_one_consistent_version(self):
        from concurrent.futures import ThreadPoolExecutor
        accepted = self.call('/threads/' + TID + '/turns', self.payload())[1]
        jid = accepted['job_id']; barrier = threading.Barrier(2)
        def claim():
            barrier.wait()
            with self.bridge.lock: return dict(self.bridge._claim_job())
        def edit():
            barrier.wait()
            return self.call('/jobs/' + jid + '/edit', {'thread_id': TID, 'text': 'claimed edit', 'version': 0})[0]
        with ThreadPoolExecutor(max_workers=2) as pool:
            claimed = pool.submit(claim); edited = pool.submit(edit)
            result, code = claimed.result(), edited.result()
        self.assertIn(code, (200,409)); self.assertEqual(result['id'], jid)
        self.assertEqual(self.bridge.user_text(result), 'claimed edit' if code == 200 else self.payload()['text'])
        self.assertEqual(self.call('/jobs/' + jid + '/cancel', {})[0], 409)
        self.assertEqual(self.module.GeminiBridge().state['jobs'][jid]['status'], 'running')

    def test_source_export_order_exact_assets_and_shared_scope(self):
        import hashlib
        self.bridge.state['threads'][TID]['messages'] = [{'id': 'source-answer', 'role': 'assistant',
            'text': '[PDF](report.pdf) ![image](image.png)', 'phase': 'final_answer'}]
        (self.root / 'report.pdf').write_bytes(b'%PDF-synthetic source')
        (self.root / 'image.png').write_bytes(fixture.checkerboard_png())
        project = next(p for p in self.bridge.projects_snapshot()['projects'] if any(t['id'] == TID for t in p['threads']))
        scope = {'project_id': project['id'], 'name': project['name'], 'provider': 'gemini',
                 'root_fingerprint': hashlib.sha256(project['root'].encode()).hexdigest()}
        payload = {'message_ids': ['source-answer'], 'shared_source_provider': 'gemini', 'shared_scope': scope}
        path = '/threads/' + TID + '/forward'
        code, packet, _ = self.call(path, payload); self.assertEqual(code, 200, packet)
        self.assertEqual(len(packet['assets']), 2); self.assertEqual(packet['package']['issues'], [])
        self.assertEqual({asset['name']: base64.b64decode(asset['data']) for asset in packet['assets']},
                         {'report.pdf': b'%PDF-synthetic source', 'image.png': fixture.checkerboard_png()})
        reference = hashlib.sha256(b'source-answer\0image.png').hexdigest()
        code, packet, _ = self.call(path, {**payload, 'image_reference': reference})
        self.assertEqual(code, 200, packet); self.assertEqual(len(packet['assets']), 1)
        self.assertEqual(packet['image_reference_enforced'], reference)
        with patch.object(self.bridge, 'history', side_effect=AssertionError('stale scope must stop before history')):
            self.assertEqual(self.call(path, {**payload, 'shared_scope': {**scope, 'root_fingerprint': '0'*64}})[0], 409)
            self.assertEqual(self.call(path, {**payload, 'shared_source_provider': 'codex'})[0], 403)
        self.assertEqual(self.call(path, {**payload, 'message_ids': ['unknown']})[0], 409)
        self.bridge.state['threads'][TID]['messages'].append({'id': 'too-long', 'role': 'assistant', 'phase': 'final_answer', 'text': 'Z'*30000})
        self.bridge.state['jobs']['c'*32] = {'id': 'c'*32, 'thread_id': TID, 'status': 'completed', 'reply_snapshot': {'id': 'too-long', 'role': 'assistant', 'phase': 'final_answer', 'text': 'Z'*32001}}
        self.assertEqual(self.call(path, {**payload, 'message_ids': ['too-long']})[0], 413)

    def test_uploaded_user_export_uses_bound_bytes_and_alias(self):
        accepted = self.call('/threads/' + TID + '/turns', self.payload())[1]
        alias = 'local:' + accepted['job_id']
        code, packet, _ = self.call('/threads/' + TID + '/forward', {'message_ids': [alias]})
        self.assertEqual(code, 200, packet)
        self.assertEqual(packet['package']['messages'][0]['text'], self.payload()['text'])
        self.assertEqual(base64.b64decode(packet['assets'][0]['data']), fixture.checkerboard_png())

    def test_native_full_text_export_and_missing_history_fail_closed(self):
        import sqlite3
        from contextlib import closing
        native = self.root / 'native' / 'conversations' / TID
        native.parent.mkdir(parents=True)
        database = native.parent.parent / 'conversation_summaries.db'
        with closing(sqlite3.connect(database)) as db, db:
            db.execute('CREATE TABLE conversations_fts (conversation_id TEXT,user_body TEXT,agent_body TEXT,user_step_byte_offsets TEXT,agent_step_byte_offsets TEXT,chunk_index TEXT)')
            db.execute('INSERT INTO conversations_fts VALUES (?,?,?,?,?,?)', (TID, '', 'N'*30080, '[]', '[[7,0]]', '0'))
        self.bridge.state['threads'][TID]['native_path'] = str(native)
        path = '/threads/' + TID + '/forward'; payload = {'message_ids': [TID + ':step:7']}
        self.assertEqual(len(self.call('/threads/' + TID)[1]['messages'][0]['text']), 30000)
        code, packet, _ = self.call(path, payload)
        self.assertEqual(code, 200, packet); self.assertEqual(packet['package']['messages'][0]['text'], 'N'*30080)
        database.rename(database.with_suffix('.offline'))
        self.assertEqual(self.call(path, payload)[0], 503)
        with patch.object(self.bridge, 'history', return_value={'messages': [], 'next_cursor': 'repeated'}):
            self.assertEqual(self.call(path, payload)[0], 503)

    def delivery_packet(self):
        return {'version': 1, 'target': {'kind': 'thread', 'thread_id': TID}, 'turn': {
            'text': '![source](file:///source/image.png)', 'images': self.payload()['images'],
            'forward_context': {'messages': [{'id': 'origin-message', 'role': 'assistant', 'attachments': ['a'*32],
                'links': [{'href': 'file:///source/image.png', 'attachment_id': 'a'*32}]}]}}}

    def test_target_delivery_replay_and_private_file_mapping(self):
        import uuid
        ident = uuid.uuid4().hex; path = '/forward-deliveries/' + ident; packet = self.delivery_packet()
        code, accepted, _ = self.call(path, packet); self.assertEqual(code, 202, accepted)
        self.assertEqual(accepted['job_id'], ident); self.assertEqual(accepted['thread_id'], TID)
        job = self.module.GeminiBridge().state['jobs'][ident]
        self.assertEqual(job['draft_text'], packet['turn']['text'])
        self.assertNotIn('/source/image.png', job['input_text'])
        self.assertEqual(job['attachments'][0]['delivery'], 'file_tool')
        self.assertEqual(self.call(path, packet)[0], 202)
        self.assertEqual(self.call(path)[0], 200)
        self.assertEqual(len(self.bridge.state['jobs']), 1)
        changed = {**packet, 'target': {'kind': 'quick', 'provider': 'gemini'}}
        self.assertEqual(self.call(path, changed)[0], 409)
        with self.bridge.lock: claimed = self.bridge._claim_job()
        self.assertEqual(claimed['id'], ident)

    def test_target_delivery_lost_receipt_gates_worker_and_recovers(self):
        import uuid
        ident = uuid.uuid4().hex; path = '/forward-deliveries/' + ident
        packet = {**self.delivery_packet(), 'target': {'kind': 'quick', 'provider': 'gemini'}}
        with patch.object(self.module.forward_delivery.DeliveryStore, '_accepted', side_effect=OSError('synthetic ledger interruption')):
            code, failure, _ = self.call(path, packet)
            self.assertEqual(code, 503, failure); self.assertTrue(failure['uncertain'])
            with self.bridge.lock: self.assertIsNone(self.bridge._claim_job())
        saved = self.module.GeminiBridge().state['jobs'][ident]
        code, recovered, _ = self.call(path); self.assertEqual(code, 200, recovered)
        self.assertEqual(recovered['thread_id'], saved['thread_id'])
        self.assertEqual(self.call(path, packet)[0], 202)
        self.assertEqual(len(self.bridge.state['jobs']), 1)
        with self.bridge.lock: self.assertEqual(self.bridge._claim_job()['id'], ident)

    def test_target_concurrent_delivery_and_instance_change(self):
        import uuid
        from concurrent.futures import ThreadPoolExecutor
        ident = uuid.uuid4().hex; path = '/forward-deliveries/' + ident; packet = self.delivery_packet()
        self.assertEqual(self.call(path, {**packet, 'instance_id': '0'*32})[0], 409)
        self.assertEqual(len(self.bridge.state['jobs']), 0)
        with ThreadPoolExecutor(max_workers=4) as pool:
            codes = list(pool.map(lambda _: self.call(path, packet)[0], range(4)))
        self.assertTrue(all(code in (202,409) for code in codes), codes)
        self.assertEqual(self.call(path)[0], 200); self.assertEqual(len(self.bridge.state['jobs']), 1)

    def test_known_rejected_model_can_retry_same_operation(self):
        import uuid
        ident = uuid.uuid4().hex; path = '/forward-deliveries/' + ident; packet = self.delivery_packet()
        packet['turn']['model'] = 'later-valid'
        code, failure, _ = self.call(path, packet)
        self.assertEqual(code, 400, failure); self.assertEqual(failure['delivery_state'], 'rejected')
        self.assertEqual(len(self.bridge.state['jobs']), 0)
        with patch.object(self.bridge, 'models', return_value=[{'id': 'later-valid'}]):
            self.assertEqual(self.call(path, packet)[0], 202)
        self.assertEqual(len(self.bridge.state['jobs']), 1)

    def test_attachment_only_and_storage_failure_rollback(self):
        accepted = self.call('/quick-chat', self.payload(''))[1]
        self.assertEqual(self.bridge.state['threads'][accepted['thread_id']]['title'], '附件消息')
        previous = json.dumps(self.bridge.state, sort_keys=True)
        with patch.object(self.bridge, '_save', side_effect=OSError('synthetic disk failure')):
            self.assertEqual(self.call('/quick-chat', self.payload(''))[0], 503)
        self.assertEqual(json.dumps(self.bridge.state, sort_keys=True), previous)


class StandaloneSharedExport(unittest.TestCase):
    def setUp(self):
        import test_forward_prepare_http
        self.api = test_forward_prepare_http.ForwardPrepareHTTPTests(); self.api.setUp(); self.addCleanup(self.api.doCleanups)
        self.local = StandaloneAttachments(); self.local.setUp(); self.addCleanup(self.local.doCleanups)
        self.api.case.bridge.shutdown(); self.api.case.bridge.server_close()
        self.api.case.relays.items['device'].update(local_port=self.local.server.server_port, token='synthetic-token')
        self.team = self.api.case.api_module.Handler.team_store
        self.share = self.team.upsert_share('alice', 'host', 'bob', ['gemini'])
        root = self.local.root / self.share['project_name']; root.mkdir()
        self.picture = root / '图片.png'; self.picture.write_bytes(fixture.checkerboard_png())
        self.pdf = root / '报告 空格.pdf'; self.pdf.write_bytes(b'%PDF-synthetic shared standalone')
        self.local.bridge.state['threads'][TID].update(cwd=str(root), messages=[{'id': 'guest-output',
            'role': 'assistant', 'phase': 'final_answer', 'text': '[报告](<报告 空格.pdf>) ![图片](图片.png)'}])
        self.team.record_thread(TID, self.share, 'gemini')

    def test_api_private_copy_and_shared_original_image(self):
        import uuid
        from urllib.parse import urlencode
        code, draft, _ = self.api.call('/api/inbox/prepare', {'request_id': uuid.uuid4().hex,
            'source_machine_id': self.share['machine_id'], 'source_thread_id': TID,
            'message_ids': ['guest-output']}, user='bob')
        self.assertEqual(code, 200, draft); self.assertEqual(draft['package']['issues'], [])
        expected = {self.picture.name: self.picture.read_bytes(), self.pdf.name: self.pdf.read_bytes()}
        self.assertEqual(len(draft['package']['assets']), 2)
        for asset in draft['package']['assets']:
            url = '/api/inbox/drafts/' + draft['id'] + '/attachments/' + asset['id']
            self.assertEqual(self.api.call(url, user='bob')[1], expected[asset['name']])
            self.assertEqual(self.api.call(url, user='carol')[0], 404)
        image = '/api/codex/threads/' + TID + '/image?' + urlencode({'machine': self.share['machine_id'],
                 'message_id': 'guest-output', 'image_href': '图片.png'})
        code, raw, _ = self.api.case.call(image, user='bob')
        self.assertEqual(code, 200); self.assertEqual(raw, self.picture.read_bytes())
        self.api.case.relays.items['device']['local_port'] = 1
        self.assertEqual(self.api.case.call(image, user='bob')[1], raw)
        self.team.upsert_share('alice', 'host', 'bob', ['codex'])
        self.assertEqual(self.api.case.call(image, user='bob')[0], 403)


class StandaloneTargetIntegration(unittest.TestCase):
    def setUp(self):
        import test_forward_dispatch_http
        self.fx = test_forward_dispatch_http.ForwardDispatchHTTPTests(); self.fx.setUp(); self.addCleanup(self.fx.doCleanups)
        self.local = StandaloneAttachments(); self.local.setUp(); self.addCleanup(self.local.doCleanups)
        users = json.loads(self.fx.workspaces.read_text())
        users['bob']['machines'] = [{'id': 'receiver', 'bridge_port': self.local.server.server_port, 'bridge_token_file': str(self.local.token)}]
        self.fx.workspaces.write_text(json.dumps(users))

    def test_independent_source_cloud_copy_to_standalone_target(self):
        from test_attachment_store import PNG
        mid = self.fx.received()
        request = self.fx.body(); request['target']['thread_id'] = TID
        code, result = self.fx.dispatch(mid, request); self.assertEqual(code, 202, result)
        job = self.local.bridge.state['jobs'][result['job_id']]
        self.assertEqual(len(job['attachments']), 3)
        for asset, expected in zip(job['attachments'], [PNG, b'%PDF-synthetic\0exact bytes', b'distinct same-name bytes']):
            self.assertEqual(self.local.module.asset_store().read(TID, asset['id'])[1], expected)
        self.assertEqual(job['attachments'][0]['delivery'], 'file_tool')
        self.assertIn('[报告](<报告 空格 (v2).pdf>)', job['draft_text'])
        self.assertNotIn('[报告](<报告 空格 (v2).pdf>)', job['input_text'])
        self.assertEqual(self.fx.dispatch(mid, request)[0], 202)
        self.assertEqual(len(self.local.bridge.state['jobs']), 1)


def target_browser_fixture():
    import sys
    import super_agent
    if os.environ.get('TARGET_BACKEND') == 'gemini-desktop':
        from test_gemini_forward_delivery import GeminiTargetIntegration, THREAD as target_tid
        case = GeminiTargetIntegration()
    else:
        target_tid = TID
        case = StandaloneTargetIntegration()
    try:
        case.setUp(); mid = case.fx.received()
        users = json.loads(case.fx.workspaces.read_text()); users['bob']['machines'].append({**users['bob']['machines'][0], 'id': 'mirror'})
        case.fx.workspaces.write_text(json.dumps(users))
        agent = super_agent.SuperAgentStore(case.fx.workspaces.parent / 'browser-agent.sqlite3')
        agent.set_config('bob', enabled=True, auto_reply=False)
        target = {'machine_id': 'receiver', 'machine_label': 'synthetic Gemini receiver', 'project_id': '',
                  'project_name': 'synthetic target', 'thread_id': target_tid, 'title': 'hello', 'provider': 'gemini',
                  'running': False, 'model': 'default', 'machine': {'base': 'http://127.0.0.1:' + str(case.local.server.server_port), 'token_file': case.local.token}}
        for active in (patch.object(case.fx.fx.case.api_module.Handler, 'super_agent_store', agent),
                       patch.object(super_agent, 'collect_user_targets', return_value=([target], [])),
                       patch.object(super_agent, 'call_router_llm', return_value={'action': 'route_thread', 'target_index': 1}),
                       patch.object(super_agent, 'call_summarizer_llm', side_effect=AssertionError('no real summarizer'))):
            active.start(); case.addCleanup(active.stop)
        print(json.dumps({'port': case.fx.fx.case.api.server_port, 'mid': mid, 'thread': target_tid,
            'session': case.fx.fx.case.api_module.Handler.session_store.create('bob', False)}), flush=True)
        for line in sys.stdin:
            command = json.loads(line)
            if command['op'] == 'stop': break
            if command['op'] == 'new': mid = case.fx.received()
            jobs = case.local.bridge.state['jobs']
            print(json.dumps({'mid': mid, 'count': len(case.fx.store.list_messages('bob')), 'new_jobs': len(jobs),
                'attachments': [len(job.get('attachments', [])) for job in jobs.values()]}), flush=True)
    finally: case.doCleanups()


def shared_browser_fixture():
    import sys
    case = StandaloneSharedExport()
    try:
        case.setUp()
        print(json.dumps({'port': case.api.case.api.server_port, 'thread': TID, 'machine': case.share['machine_id'],
            'provider': 'gemini', 'session': case.api.case.api_module.Handler.session_store.create('bob', False),
            'recipient_session': case.api.case.api_module.Handler.session_store.create('carol', False),
            'png': base64.b64encode(case.picture.read_bytes()).decode(), 'pdf': base64.b64encode(case.pdf.read_bytes()).decode()}), flush=True)
        for line in sys.stdin:
            command = json.loads(line)
            if command['op'] == 'stop': break
            if command['op'] == 'offline': case.api.case.relays.items['device']['local_port'] = 1
            if command['op'] == 'online': case.api.case.relays.items['device']['local_port'] = case.local.server.server_port
            print(json.dumps({'ok': True}), flush=True)
    finally: case.doCleanups()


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
    if '--target-browser-fixture' in sys.argv: target_browser_fixture()
    elif '--shared-browser-fixture' in sys.argv: shared_browser_fixture()
    elif '--browser-fixture' in sys.argv: browser_fixture()
    else: unittest.main()
