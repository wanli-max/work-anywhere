"""Source/relay/API/owned copy -> independent target bridge, without model workers."""
import base64
from concurrent.futures import ThreadPoolExecutor
import json
import threading
from pathlib import Path
import unittest
import uuid
from unittest.mock import patch
import test_claude_bridge as bridge_fixture
import test_forward_prepare_http as source_fixture
import forward_dispatch
from forward_store import ForwardStore


class ForwardDispatchHTTPTests(unittest.TestCase):
    def setUp(self):
        self.fx = source_fixture.ForwardPrepareHTTPTests(); self.fx.setUp(); self.addCleanup(self.fx.doCleanups)
        self.source = self.fx.b; self.store = self.fx.fx.store
        self.target_fixture = bridge_fixture.BridgeTests(); self.target_fixture.setUp(); self.addCleanup(self.target_fixture.doCleanups)
        self.target = self.target_fixture.bridge
        active = patch.object(Path, 'home', return_value=self.target.STATE_FILE.parent)
        active.start(); self.addCleanup(active.stop)
        active = patch.object(self.target, 'model_catalog', return_value=[{'id': 'default', 'provider': 'claude'}])
        active.start(); self.addCleanup(active.stop)
        self.target_tid = self.target_fixture.submit(text='existing independent target task')['thread_id']
        self.target_server = self.fx.case.start(self.target.Handler)
        self.addCleanup(self.target_server.server_close); self.addCleanup(self.target_server.shutdown)
        self.workspaces = self.fx.fx.case.root / 'workspaces.json'
        users = json.loads(self.workspaces.read_text())
        machine = {'id': 'receiver', 'bridge_port': self.target_server.server_port,
                   'bridge_token_file': str(self.target.STATE_FILE.parent / 'token')}
        users['bob']['machines'] = [machine]
        users['carol']['machines'] = [{**machine, 'id': 'third'}]
        self.workspaces.write_text(json.dumps(users))

    def call(self, path, body=None, user='bob'):
        code, raw, _ = self.fx.case.call(path, body, user=user, timeout=30)
        return code, json.loads(raw)

    def received(self, ids=None):
        if ids is None:
            user, assistant, _ = self.fx.seed()
            bundle = self.source.asset_store().prepare('', files=[{'id': 'b' * 32, 'name': '截图.png',
                'data': 'data:application/octet-stream;base64,' + base64.b64encode(b'distinct same-name bytes').decode()}])
            self.source.asset_store().bind(bundle['attachments'], self.fx.tid, uuid.uuid4().hex, 'same-name', text='')
            self.source.STATE['threads'][self.fx.tid]['messages'].append(
                {'id': 'same-name', 'role': 'user', 'text': '', 'attachments': bundle['attachments']})
            ids = ['same-name', assistant, user]
        code, draft, _ = self.fx.prepare(ids); self.assertEqual(code, 200, draft)
        code, sent = self.call('/api/inbox/send', {'to': 'bob', 'request_id': uuid.uuid4().hex, 'draft_id': draft['id']}, user='alice')
        self.assertEqual(code, 200, sent)
        return sent['id']

    def body(self, operation=None, **extra):
        return {'request_id': operation or uuid.uuid4().hex, 'target_machine_id': 'receiver',
                'target': {'kind': 'thread', 'thread_id': self.target_tid}, **extra}

    def dispatch(self, mid, body=None, user='bob'):
        return self.call('/api/inbox/' + mid + '/dispatch', body or self.body(), user=user)

    def test_distinct_operations_compete_for_one_default_delivery_and_explicit_repeat_is_cas(self):
        mid = self.received(); before = len(self.target.STATE['jobs'])
        first, second = self.body(), self.body(target={'kind': 'quick', 'provider': 'claude'})
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda body: self.dispatch(mid, body), [first, second]))
        self.assertEqual(sorted(code for code, _ in results), [202, 409], results)
        winner = [data for code, data in results if code == 202][0]
        self.assertEqual(len(self.target.STATE['jobs']), before + 1)
        repeated = [self.body(repeat_of=winner['request_id']) for _ in range(2)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda body: self.dispatch(mid, body), repeated))
        self.assertEqual(sorted(code for code, _ in results), [202, 409], results)
        self.assertEqual(len(self.target.STATE['jobs']), before + 2)
        original = first if first['request_id'] == winner['request_id'] else second
        self.assertEqual(self.dispatch(mid, original)[0], 202)
        self.assertEqual(len(self.target.STATE['jobs']), before + 2)

    def test_uncertain_default_delivery_cannot_be_replaced_with_new_id(self):
        mid = self.received(); original = ForwardStore.finish_dispatch
        def lost(store, recipient, operation, state, **kwargs):
            if state == 'accepted': raise OSError('synthetic receipt loss')
            return original(store, recipient, operation, state, **kwargs)
        first = self.body()
        with patch.object(ForwardStore, 'finish_dispatch', lost):
            self.assertEqual(self.dispatch(mid, first)[0], 503)
        before = len(self.target.STATE['jobs'])
        self.assertEqual(self.dispatch(mid, self.body())[0], 409)
        self.assertEqual(self.dispatch(mid, self.body(repeat_of=first['request_id']))[0], 409)
        self.assertEqual(len(self.target.STATE['jobs']), before)
        self.assertEqual(self.dispatch(mid, first)[0], 202)

    def test_recent_attempts_are_owned_read_only_and_preserve_model_after_packet_clear(self):
        mid = self.received(); path = '/api/inbox/' + mid + '/dispatches'
        self.assertEqual(self.call(path), (200, {'attempts': []}))
        body = self.body(model='default')
        code, accepted = self.dispatch(mid, body); self.assertEqual(code, 202, accepted)
        stored = self.store.dispatch_attempt('bob', body['request_id'], packet=True)
        self.assertIsNone(stored['packet'])
        with patch.object(forward_dispatch.Route, 'request', side_effect=AssertionError('history must be local')):
            code, history = self.call(path)
            self.assertEqual(code, 200, history)
            self.assertEqual(self.call(path, user='alice')[0], 404)
            self.assertEqual(self.call(path, user='carol')[0], 404)
        row, = history['attempts']
        self.assertEqual(row['request_id'], body['request_id'])
        self.assertEqual(row['target_machine_id'], 'receiver')
        self.assertEqual(row['target'], body['target']); self.assertEqual(row['model'], 'default')
        self.assertEqual(row['result']['job_id'], accepted['job_id'])
        self.assertEqual(row['delivery_state'], 'accepted')
        self.assertEqual(set(row), {'request_id', 'target_machine_id', 'target', 'model', 'delivery_state',
                                    'created_at', 'code', 'error', 'result', 'repeat_of', 'origin'})
        second = self.body(model='default', repeat_of=body['request_id']); original = ForwardStore.finish_dispatch
        def lost_receipt(store, recipient, operation, state, **kwargs):
            if state == 'accepted': raise OSError('synthetic missing cloud acknowledgement')
            return original(store, recipient, operation, state, **kwargs)
        with patch.object(ForwardStore, 'finish_dispatch', lost_receipt):
            self.assertEqual(self.dispatch(mid, second)[0], 503)
        self.store.finish_dispatch('bob', second['request_id'], 'uncertain', error='/private/token/config', code=503)
        before = len(self.target.STATE['jobs'])
        with patch.object(forward_dispatch.Route, 'request', side_effect=AssertionError('history must not retry')):
            code, recovered = self.call(path)
        self.assertEqual(code, 200); self.assertEqual(recovered['attempts'][0]['request_id'], second['request_id'])
        self.assertEqual(recovered['attempts'][0]['delivery_state'], 'uncertain')
        self.assertNotIn('/private/token/config', json.dumps(recovered))
        self.assertEqual(len(self.target.STATE['jobs']), before)
        self.assertEqual(self.call('/api/inbox/' + mid + '/delete', {}, user='bob')[0], 200)
        self.assertEqual(self.call(path)[0], 404)

    def test_actual_cross_machine_bytes_names_message_groups_and_receipt_survive_source_offline(self):
        mid = self.received(); self.fx.case.relays.items['device']['local_port'] = 1
        before = set(self.target.STATE['jobs']); body = self.body()
        code, result = self.dispatch(mid, body); self.assertEqual(code, 202, result)
        self.assertEqual(result['delivery_state'], 'accepted'); self.assertEqual(result['machine_id'], 'receiver')
        self.assertEqual(len(self.target.STATE['jobs']), len(before) + 1)
        job = self.target.STATE['jobs'][result['job_id']]
        self.assertEqual(job['thread_id'], self.target_tid); self.assertEqual(job['status'], 'waiting')
        self.assertEqual(len(job['attachments']), 3)
        self.assertEqual([asset['name'] for asset in job['attachments']], ['截图.png', '报告 空格 (v2).pdf', '截图.png'])
        from test_attachment_store import PNG
        for asset, expected in zip(job['attachments'], [PNG, b'%PDF-synthetic\0exact bytes', b'distinct same-name bytes']):
            self.assertEqual(self.target.asset_store().read(self.target_tid, asset['id'])[1], expected)
        self.assertIn('[转发消息与目标附件对应关系]', job['input_text'])
        self.assertNotIn('[转发消息与目标附件对应关系]', job['draft_text'])
        self.assertIn('[报告](<报告 空格 (v2).pdf>)', job['draft_text'])
        self.assertNotIn('[报告](<报告 空格 (v2).pdf>)', job['input_text'])
        self.assertIn('[报告](<file:', job['input_text'])
        for asset in job['attachments']: self.assertIn(asset['id'], job['input_text'])
        groups = [json.loads(line) for line in job['input_text'].split('[转发消息与目标附件对应关系]')[1].splitlines() if line.startswith('{')]
        self.assertEqual([group['role'] for group in groups], ['user', 'assistant', 'user'])
        self.assertEqual([[asset['id'] for asset in group['attachments']] for group in groups], [[asset['id']] for asset in job['attachments']])
        for group in groups:
            for asset in group['attachments']: self.assertTrue(Path(asset['path']).is_file())
        self.assertNotIn(str(self.target.STATE_FILE.parent), json.dumps(result))
        self.assertNotIn('route_binding', result); self.assertNotIn('instance_id', result)
        self.assertIsNone(self.store.dispatch_attempt('bob', body['request_id'], packet=True)['packet'])
        with patch.object(forward_dispatch.Route, 'request', side_effect=AssertionError('accepted receipt is local and stable')):
            self.assertEqual(self.dispatch(mid, body)[0], 202)
            self.assertEqual(self.call('/api/inbox/dispatches/' + body['request_id'])[0], 200)
        self.assertEqual(self.call('/api/inbox/dispatches/' + body['request_id'], user='alice')[0], 404)
        self.assertEqual(self.call('/api/inbox/dispatches/' + body['request_id'], user='carol')[0], 404)
        changed = {**body, 'target': {'kind': 'thread', 'thread_id': str(uuid.uuid4())}}
        self.assertEqual(self.dispatch(mid, changed)[0], 409)
        self.assertEqual(len(self.target.STATE['jobs']), len(before) + 1)

    def test_same_operation_concurrent_posts_create_one_target_job_and_no_other_user_copy(self):
        mid = self.received(); body = self.body(); before = len(self.target.STATE['jobs'])
        with ThreadPoolExecutor(max_workers=5) as pool:
            replies = list(pool.map(lambda _: self.dispatch(mid, body), range(5)))
        self.assertTrue(all(code in (202, 409) for code, _ in replies), replies)
        self.assertEqual(len(self.target.STATE['jobs']), before + 1)
        self.assertEqual(self.call('/api/inbox/dispatches/' + body['request_id'])[0], 200)
        other = self.body(target_machine_id='third')
        self.assertEqual(self.dispatch(mid, other, user='carol')[0], 404)
        self.assertEqual(len(self.target.STATE['jobs']), before + 1)
        self.assertEqual(self.dispatch(mid, {**self.body(), 'files': [{'data': 'untrusted'}]})[0], 400)

    def test_lost_target_reply_and_failed_cloud_ack_recover_without_source_or_second_job(self):
        mid = self.received(); before = len(self.target.STATE['jobs']); body = self.body()
        real = forward_dispatch.Route.request
        def lost(route, path, packet=None, **kwargs):
            result = real(route, path, packet, **kwargs)
            if packet is not None: raise forward_dispatch.DispatchError(503, 'synthetic lost target reply', uncertain=True)
            return result
        with patch.object(forward_dispatch.Route, 'request', lost):
            self.assertEqual(self.dispatch(mid, body)[0], 503)
        self.assertEqual(self.store.dispatch_attempt('bob', body['request_id'])['state'], 'uncertain')
        self.assertEqual(self.call('/api/inbox/' + mid + '/delete', {})[0], 200)
        code, recovered = self.call('/api/inbox/dispatches/' + body['request_id'])
        self.assertEqual(code, 200, recovered); self.assertEqual(len(self.target.STATE['jobs']), before + 1)
        mid = self.received(['same-name']); second = self.body()
        original = ForwardStore.finish_dispatch
        def failed(store, recipient, operation, state, **kwargs):
            if state == 'accepted': raise OSError('synthetic cloud acknowledgement disk failure')
            return original(store, recipient, operation, state, **kwargs)
        with patch.object(ForwardStore, 'finish_dispatch', failed): self.assertEqual(self.dispatch(mid, second)[0], 503)
        code, recovered = self.call('/api/inbox/dispatches/' + second['request_id'])
        self.assertEqual(code, 200, recovered); self.assertEqual(len(self.target.STATE['jobs']), before + 2)

    def test_device_rebinding_cannot_redirect_an_uncertain_operation(self):
        mid = self.received(); body = self.body(); real = ForwardStore.finish_dispatch
        def failed(store, recipient, operation, state, **kwargs):
            if state == 'accepted': raise OSError('synthetic missing cloud receipt')
            return real(store, recipient, operation, state, **kwargs)
        with patch.object(ForwardStore, 'finish_dispatch', failed): self.assertEqual(self.dispatch(mid, body)[0], 503)
        before = len(self.target.STATE['jobs'])
        with self.target.forward_delivery_store()._db() as db:
            db.execute('UPDATE metadata SET value=? WHERE key=?', (uuid.uuid4().hex, 'instance'))
        code, error = self.dispatch(mid, body)
        self.assertEqual(code, 409, error); self.assertTrue(error['uncertain'])
        self.assertEqual(len(self.target.STATE['jobs']), before)
        # Token changes are checked before any network request, too.
        (self.target.STATE_FILE.parent / 'token').write_text('rotated synthetic token')
        with patch.object(forward_dispatch.Route, 'request', side_effect=AssertionError('must not contact a rebound route')):
            self.assertEqual(self.dispatch(mid, body)[0], 409)

    def test_unsupported_bridge_expiry_and_deleted_pending_copy_never_send_text_only(self):
        mid = self.received(); before = len(self.target.STATE['jobs'])
        with patch.object(forward_dispatch.Route, 'request', return_value=(404, {'error': 'Not found'})):
            code, unsupported = self.dispatch(mid)
            self.assertEqual(code, 501); self.assertIs(unsupported['uncertain'], False)
        body = self.body(); real = forward_dispatch.Route.request
        def offline(route, path, packet=None, **kwargs):
            if packet is not None: raise forward_dispatch.DispatchError(503, 'synthetic offline before acceptance', uncertain=True)
            return real(route, path, packet, **kwargs)
        with patch.object(forward_dispatch.Route, 'request', offline): self.assertEqual(self.dispatch(mid, body)[0], 503)
        self.assertIsNotNone(self.store.dispatch_attempt('bob', body['request_id'], packet=True)['packet'])
        self.assertEqual(self.call('/api/inbox/' + mid + '/delete', {})[0], 200)
        self.assertIsNone(self.store.dispatch_attempt('bob', body['request_id'], packet=True)['packet'])
        self.assertEqual(self.dispatch(mid, body)[0], 410)
        self.assertEqual(len(self.target.STATE['jobs']), before)
        mid = self.received(['same-name'])
        with self.store._db(write=True) as db: db.execute('UPDATE messages SET expires=1 WHERE id=?', (mid,))
        self.assertEqual(self.dispatch(mid)[0], 410); self.assertEqual(len(self.target.STATE['jobs']), before)

    def test_incomplete_target_ack_is_not_reported_as_complete_and_retry_receipt_recovers(self):
        mid = self.received(); before = len(self.target.STATE['jobs']); body = self.body()
        real = forward_dispatch.Route.request
        def incomplete(route, path, packet=None, **kwargs):
            code, result = real(route, path, packet, **kwargs)
            if packet is not None: result = {**result, 'attachments': result['attachments'][:-1]}
            return code, result
        with patch.object(forward_dispatch.Route, 'request', incomplete):
            code, error = self.dispatch(mid, body)
        self.assertEqual(code, 502, error); self.assertTrue(error['uncertain'])
        self.assertEqual(len(self.target.STATE['jobs']), before + 1)
        code, result = self.call('/api/inbox/dispatches/' + body['request_id'])
        self.assertEqual(code, 200, result); self.assertEqual(len(result['attachments']), 3)

    def test_shared_projects_resolve_only_to_authorized_sandbox_and_keep_stable_target(self):
        from team_share import effective_project_name, virtual_team_project_id
        mid = self.received(); team = self.fx.case.api_module.Handler.team_store
        share = team.upsert_share('carol', 'third', 'bob', ['claude'])
        folder = self.target.STATE_FILE.parent / 'sandbox'; folder.mkdir()
        private, sandbox = self.target.project_id('claude', str(self.target.ROOT)), self.target.project_id('claude', str(folder))
        catalog = {private: {'id': private, 'root': str(self.target.ROOT), 'name': 'private-host', 'provider': 'claude', 'threads': []},
                   sandbox: {'id': sandbox, 'root': str(folder), 'name': effective_project_name(share, 'bob'), 'provider': 'claude', 'threads': []}}
        with patch.object(self.target, 'catalog', side_effect=lambda: json.loads(json.dumps(catalog))):
            body = self.body(target_machine_id=share['machine_id'], target={'kind': 'project', 'project_id': private})
            self.assertEqual(self.dispatch(mid, body)[0], 403)
            body = self.body(target_machine_id=share['machine_id'], target={'kind': 'project', 'project_id': sandbox})
            code, result = self.dispatch(mid, body); self.assertEqual(code, 202, result)
            self.assertEqual(self.target.STATE['threads'][result['thread_id']]['cwd'], str(folder))
            self.assertTrue(team.owns_thread('bob', share['id'], result['thread_id']))
            virtual = virtual_team_project_id(share['id'], 'claude')
            body = self.body(target_machine_id=share['machine_id'], target={'kind': 'project', 'project_id': virtual}, repeat_of=result['request_id'])
            code, result = self.dispatch(mid, body); self.assertEqual(code, 202, result)
            self.assertEqual(self.target.STATE['threads'][result['thread_id']]['cwd'], str(folder))

    def test_corrupt_received_asset_is_rejected_before_any_target_post(self):
        mid = self.received(); before = len(self.target.STATE['jobs'])
        with self.store._db(write=True) as db:
            db.execute("UPDATE assets SET body=? WHERE owner_kind='message' AND owner_id=?", (b'corrupt', mid))
        code, error = self.dispatch(mid)
        self.assertEqual(code, 409, error); self.assertEqual(len(self.target.STATE['jobs']), before)

    def test_instance_change_between_probe_and_post_is_rejected_by_target_itself(self):
        mid = self.received(); before = len(self.target.STATE['jobs']); real = forward_dispatch.Route.request
        def changed(route, path, packet=None, **kwargs):
            if packet is not None:
                with self.target.forward_delivery_store()._db() as db:
                    db.execute('UPDATE metadata SET value=? WHERE key=?', (uuid.uuid4().hex, 'instance'))
            return real(route, path, packet, **kwargs)
        with patch.object(forward_dispatch.Route, 'request', changed):
            code, error = self.dispatch(mid)
        self.assertEqual(code, 409, error); self.assertTrue(error['uncertain'])
        self.assertEqual(len(self.target.STATE['jobs']), before)

    def test_late_failure_cannot_downgrade_another_confirmed_same_operation(self):
        mid = self.received(); body = self.body(); before = len(self.target.STATE['jobs'])
        real = forward_dispatch.Route.request; seen, release = threading.Event(), threading.Event(); first = True
        lock = threading.Lock()
        def delayed(route, path, packet=None, **kwargs):
            nonlocal first
            response = real(route, path, packet, **kwargs)
            if packet is not None:
                with lock: hold, first = first, False
                if hold:
                    seen.set()
                    if not release.wait(8): raise AssertionError('test release timeout')
                    raise forward_dispatch.DispatchError(503, 'late synthetic response failure', uncertain=True)
            return response
        with patch.object(forward_dispatch.Route, 'request', delayed), ThreadPoolExecutor(max_workers=2) as pool:
            pending = pool.submit(self.dispatch, mid, body)
            self.assertTrue(seen.wait(8))
            try: self.assertEqual(self.dispatch(mid, body)[0], 202)
            finally: release.set()
            self.assertEqual(pending.result(timeout=8)[0], 202)
        self.assertEqual(self.store.dispatch_attempt('bob', body['request_id'])['state'], 'accepted')
        self.assertEqual(len(self.target.STATE['jobs']), before + 1)

    def test_pending_transport_bytes_expire_without_erasing_received_text(self):
        mid = self.received(); body = self.body(); real = forward_dispatch.Route.request
        def offline(route, path, packet=None, **kwargs):
            if packet is not None: raise forward_dispatch.DispatchError(503, 'synthetic pending', uncertain=True)
            return real(route, path, packet, **kwargs)
        with patch.object(forward_dispatch.Route, 'request', offline): self.assertEqual(self.dispatch(mid, body)[0], 503)
        with self.store._db(write=True) as db: db.execute('UPDATE dispatches SET expires=1 WHERE request_id=?', (body['request_id'],))
        self.store.cleanup()
        self.assertIsNone(self.store.dispatch_attempt('bob', body['request_id'], packet=True)['packet'])
        self.assertEqual(self.dispatch(mid, body)[0], 410)
        self.assertTrue(next(message for message in self.store.list_messages('bob') if message['id'] == mid)['text'])

    def test_corrupt_pending_packet_cannot_redirect_files_to_a_different_thread(self):
        mid = self.received(); body = self.body(); real = forward_dispatch.Route.request
        def offline(route, path, packet=None, **kwargs):
            if packet is not None: raise forward_dispatch.DispatchError(503, 'synthetic pending packet', uncertain=True)
            return real(route, path, packet, **kwargs)
        with patch.object(forward_dispatch.Route, 'request', offline): self.assertEqual(self.dispatch(mid, body)[0], 503)
        other = self.target_fixture.submit(text='unrelated target')['thread_id']
        snapshot = self.store.dispatch_attempt('bob', body['request_id'], packet=True)
        packet = json.loads(snapshot['packet']); packet['target']['thread_id'] = other
        with self.store._db(write=True) as db:
            db.execute('UPDATE dispatches SET packet=? WHERE request_id=?', (json.dumps(packet).encode(), body['request_id']))
        before = len(self.target.STATE['jobs'])
        code, error = self.dispatch(mid, body)
        self.assertEqual(code, 409, error); self.assertIn('校验', error['error'])
        self.assertEqual(len(self.target.STATE['jobs']), before)

    def test_fresh_api_module_and_listener_recover_persisted_uncertain_operation(self):
        import importlib.util
        import os
        mid = self.received(); body = self.body(); real = forward_dispatch.Route.request
        def lost(route, path, packet=None, **kwargs):
            result = real(route, path, packet, **kwargs)
            if packet is not None: raise forward_dispatch.DispatchError(503, 'synthetic lost reply before cloud restart', uncertain=True)
            return result
        with patch.object(forward_dispatch.Route, 'request', lost): self.assertEqual(self.dispatch(mid, body)[0], 503)
        before = len(self.target.STATE['jobs'])
        with patch.dict(os.environ, VOICEIDE_WORKSPACES=str(self.workspaces),
                VOICEIDE_PREFERENCES=str(self.fx.case.root / 'preferences'), VOICEIDE_SESSIONS=str(self.fx.case.root / 'sessions.sqlite3')):
            spec = importlib.util.spec_from_file_location('reopened_forward_api', Path(__file__).parents[1] / 'services/api/app.py')
            reopened = importlib.util.module_from_spec(spec); spec.loader.exec_module(reopened)
        active = patch.object(reopened.Handler, 'on_inbox_received', self.fx.fx.hook); active.start(); self.addCleanup(active.stop)
        self.fx.case.api.shutdown(); self.fx.case.api = self.fx.case.start(reopened.Handler)
        code, result = self.call('/api/inbox/dispatches/' + body['request_id'])
        self.assertEqual(code, 200, result); self.assertEqual(len(self.target.STATE['jobs']), before)

    def test_shared_target_thread_ownership_and_provider_are_not_bypassed(self):
        mid = self.received(); team = self.fx.case.api_module.Handler.team_store
        share = team.upsert_share('carol', 'third', 'bob', ['codex', 'claude'])
        body = self.body(target_machine_id=share['machine_id'])
        self.assertEqual(self.dispatch(mid, body)[0], 403)
        team.record_thread(self.target_tid, share, 'claude')
        code, result = self.dispatch(mid, body); self.assertEqual(code, 202, result)
        self.assertTrue(team.owns_job('bob', share['id'], result['job_id']))
        quick = self.body(target_machine_id=share['machine_id'], target={'kind': 'quick', 'provider': 'gemini'})
        self.assertEqual(self.dispatch(mid, quick)[0], 403)
        home = self.target.STATE_FILE.parent / 'home'; home.mkdir()
        with patch.object(Path, 'home', return_value=home):
            quick['request_id'] = uuid.uuid4().hex; quick['target']['provider'] = 'claude'; quick['repeat_of'] = result['request_id']
            code, created = self.dispatch(mid, quick)
        self.assertEqual(code, 202, created)
        self.assertTrue(team.owns_thread('bob', share['id'], created['thread_id']))
        self.assertEqual(self.store.delivery_provider('bob', created['job_id']), 'claude')
        team.revoke_share('carol', share['id'])
        self.assertEqual(self.dispatch(mid, {**body, 'request_id': uuid.uuid4().hex})[0], 404)
        self.assertEqual(self.dispatch(mid, body)[0], 202, 'historical acceptance remains readable after revocation')

    def test_exact_twenty_mib_cross_machine_delivery_is_verified_by_target_bytes(self):
        raw = b'\x9a' * (20 * 1024 * 1024)
        (self.source.ROOT / 'boundary.bin').write_bytes(raw)
        self.source.STATE['threads'][self.fx.tid]['messages'].append(
            {'id': 'boundary', 'role': 'assistant', 'text': '[boundary](boundary.bin)'})
        mid = self.received(['boundary'])
        code, result = self.dispatch(mid); self.assertEqual(code, 202, result)
        job = self.target.STATE['jobs'][result['job_id']]
        self.assertEqual(job['attachments'][0]['size'], len(raw))
        self.assertEqual(self.target.asset_store().read(self.target_tid, job['attachments'][0]['id'])[1], raw)
        self.assertFalse((self.target.ROOT / 'boundary.bin').exists(), 'target uses received bytes, not a copied source path')

    def test_target_relay_and_same_uuid_on_source_do_not_mix_machine_or_asset_identity(self):
        mid = self.received(); alias = self.fx.tid
        self.target.STATE['threads'][alias] = {**self.target.STATE['threads'][self.target_tid], 'id': alias}
        self.fx.case.relays.items['target-device'] = {'id': 'target-device', 'label': 'independent target',
            'local_port': self.target_server.server_port, 'token': self.target.TOKEN}
        users = json.loads(self.workspaces.read_text())
        users['bob']['machines'] = [{'id': 'receiver', 'bridge_port': self.fx.case.gateway.server_port,
                                    'bridge_token_file': str(self.fx.case.root / 'gateway-token')}]
        self.workspaces.write_text(json.dumps(users))
        self.fx.case.relays.items['device']['local_port'] = 1
        source_jobs = set(self.source.STATE['jobs'])
        body = self.body(target_machine_id='receiver/target-device', target={'kind': 'thread', 'thread_id': alias})
        code, result = self.dispatch(mid, body); self.assertEqual(code, 202, result)
        self.assertEqual(result['machine_id'], 'receiver/target-device'); self.assertEqual(result['thread_id'], alias)
        self.assertEqual(set(self.source.STATE['jobs']), source_jobs)
        for asset in result['attachments']: self.assertEqual(len(self.target.asset_store().read(alias, asset['id'])[1]), asset['size'])

    def test_cloud_to_desktop_retains_file_tool_disclosure_and_trusted_history_assets(self):
        import test_desktop_structured_attachments as desktop_fixture
        desktop = desktop_fixture.DesktopAssetTests(); desktop.setUp(); self.addCleanup(desktop.doCleanups)
        bridge = desktop_fixture.bridge; mid = self.received()
        users = json.loads(self.workspaces.read_text())
        users['bob']['machines'] = [{'id': 'receiver', 'bridge_port': desktop.fixture.server.server_port,
                                    'bridge_token_file': str(desktop.root / 'token')}]
        self.workspaces.write_text(json.dumps(users))
        body = self.body(target={'kind': 'thread', 'thread_id': desktop_fixture.THREAD})
        with patch.object(bridge.GEMINI, 'has_thread', return_value=False):
            code, result = self.dispatch(mid, body)
        self.assertEqual(code, 202, result); self.assertEqual(len(result['attachments']), 3)
        self.assertEqual(result['attachments'][0]['delivery'], 'file_tool')
        for asset in result['attachments']:
            self.assertEqual(len(bridge.asset_store().read(desktop_fixture.THREAD, asset['id'])[1]), asset['size'])
        prompt = desktop.dispatch(result)
        desktop.turns = [{'id': 'turn', 'status': 'completed', 'completedAt': 1, 'items': [desktop.receipt(prompt)]}]
        row = bridge.history(desktop_fixture.THREAD, None)['messages'][0]
        self.assertEqual(row['text'], bridge.JOBS[result['job_id']]['draft_text'])
        self.assertNotIn('[转发消息与目标附件对应关系]', row['text'])
        self.assertEqual(len(row['attachments']), 3)


def browser_fixture():
    import sys
    case = ForwardDispatchHTTPTests()
    try:
        case.setUp(); mid = case.received(); target = case.target
        for active in (
            patch.object(target.native_sessions, 'HOME', case.target.STATE_FILE.parent),
            patch.object(target.native_sessions, 'discover', return_value=[]),
            patch.object(target, 'managed_project_paths', return_value=[]),
            patch.object(target.codex_native, 'probe_capabilities', return_value={}),
            patch.object(target.codex_native, 'get_goal', return_value={'goal': None})):
            active.start(); case.addCleanup(active.stop)
        users = json.loads(case.workspaces.read_text())
        users['bob']['machines'].append({**users['bob']['machines'][0], 'id': 'mirror'})
        case.workspaces.write_text(json.dumps(users))
        import super_agent
        agent = super_agent.SuperAgentStore(case.workspaces.parent / 'browser-agent.sqlite3')
        agent.set_config('bob', enabled=True, auto_reply=False)
        routed_target = {'machine_id': 'receiver', 'machine_label': 'synthetic receiver',
                         'project_id': '', 'project_name': 'synthetic target', 'thread_id': case.target_tid,
                         'title': 'existing', 'provider': 'claude', 'running': True, 'model': 'default',
                         'machine': {'base': 'http://127.0.0.1:' + str(case.target_server.server_port),
                                     'token_file': target.STATE_FILE.parent / 'token'}}
        for active in (
            patch.object(case.fx.case.api_module.Handler, 'super_agent_store', agent),
            patch.object(super_agent, 'collect_user_targets', return_value=([routed_target], [])),
            patch.object(super_agent, 'call_router_llm', return_value={'action': 'route_thread', 'target_index': 1}),
            patch.object(super_agent, 'call_summarizer_llm', side_effect=AssertionError('no real summarizer'))):
            active.start(); case.addCleanup(active.stop)
        before = len(target.STATE['jobs'])
        print(json.dumps({'port': case.fx.case.api.server_port, 'mid': mid, 'thread': case.target_tid,
            'session': case.fx.case.api_module.Handler.session_store.create('bob', False)}), flush=True)
        for line in sys.stdin:
            command = json.loads(line)
            if command['op'] == 'stop': break
            if command['op'] == 'new': mid = case.received()
            print(json.dumps({'mid': mid, 'count': len(case.store.list_messages('bob')), 'new_jobs': len(target.STATE['jobs'])-before,
                'attachments': [len(job.get('attachments', [])) for job in target.STATE['jobs'].values() if job.get('forward_delivery_id') or job.get('attachments')]}), flush=True)
    finally: case.doCleanups()


if __name__ == '__main__':
    import sys
    if '--browser-fixture' in sys.argv: browser_fixture()
    else: unittest.main()
