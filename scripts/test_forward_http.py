"""Real isolated inbox HTTP, synthetic identities/copies; no source export or model yet."""
import json
import sqlite3
import threading
import unittest
from unittest.mock import patch
import uuid
import test_attachment_http as http_fixture
from test_forward_store import asset
import inbox
from forward_store import ForwardStore


class ForwardHTTPTests(unittest.TestCase):
    def setUp(self):
        self.case = http_fixture.AttachmentHTTPTests(); self.case.setUp(); self.addCleanup(self.case.doCleanups)
        workspaces = self.case.root / 'workspaces.json'
        users = json.loads(workspaces.read_text())
        users['carol'] = {'machines': [], 'device': 'different synthetic device'}
        workspaces.write_text(json.dumps(users))
        for name, value in (('INBOX_DIR', self.case.root / 'inbox'), ('WORKSPACES_FILE', workspaces)):
            active = patch.object(inbox, name, value); active.start(); self.addCleanup(active.stop)
        active = patch.object(self.case.api_module.Handler, 'on_inbox_received'); self.hook = active.start(); self.addCleanup(active.stop)
        self.store = inbox._forward_store()

    def call(self, path, body=None, user='alice'):
        status, raw, headers = self.case.call(path, body, user=user)
        if headers.get('Content-Type', '').startswith(('application/octet-stream', 'image/')): return status, raw, headers
        return status, json.loads(raw), headers

    def send(self, to='bob', operation=None, **extra):
        return self.call('/api/inbox/send', {'to': to, 'text': 'synthetic forwarded text',
                         'request_id': operation or uuid.uuid4().hex, **extra})

    def test_http_success_history_frequency_replay_auth_and_candidate_removal(self):
        for to in ['bob', 'bob', 'bob', 'carol', 'carol']: self.assertEqual(self.send(to)[0], 200)
        status, data, _ = self.call('/api/inbox/users')
        self.assertEqual(status, 200); self.assertEqual(data['preferred_recipient'], 'bob')
        operation = uuid.uuid4().hex
        status, accepted, _ = self.send('carol', operation)
        self.assertEqual(status, 200)
        self.assertEqual(self.send('carol', operation)[1]['id'], accepted['id'])
        self.assertEqual(self.call('/api/inbox/sent/' + operation)[1]['id'], accepted['id'])
        self.assertEqual(self.call('/api/inbox/sent/' + operation, user='carol')[0], 404)
        self.assertEqual(self.call('/api/inbox/users')[1]['preferred_recipient'], 'carol')
        self.assertEqual(len(self.store.list_messages('carol')), 3)
        self.assertEqual(self.hook.call_count, 6, 'duplicate response retry must not trigger a second agent hook')
        self.assertEqual(self.send('bob', operation)[0], 409)
        self.assertEqual(self.call('/api/inbox/users', user='bob')[1]['preferred_recipient'], None)
        self.assertEqual(self.call('/api/inbox/users', user=None)[0], 401)
        users = json.loads(inbox.WORKSPACES_FILE.read_text()); del users['carol']; inbox.WORKSPACES_FILE.write_text(json.dumps(users))
        self.assertEqual(self.call('/api/inbox/users')[1]['preferred_recipient'], 'bob')
        self.assertEqual(self.send('carol')[0], 400)
        replay = self.send('carol', operation)
        self.assertEqual(replay[0], 200); self.assertEqual(replay[1]['id'], accepted['id'])
        self.assertTrue(replay[1]['replayed'], 'revoking new deliveries must not hide an already committed receipt')

    def test_received_copy_binary_ownership_names_delete_and_receipt_without_source(self):
        assets = [asset(), asset('b' * 32, raw=b'different same-name bytes')]
        package = {'version': 1, 'messages': [{'id': 'source-message', 'role': 'user', 'text': 'with files',
                   'attachments': ['a' * 32, 'b' * 32]}], 'issues': [], 'source_machine_id': 'different sender machine'}
        draft = self.store.create_draft('alice', uuid.uuid4().hex, {'source_ids': ['source-message']}, package, assets)
        draft_path = '/api/inbox/drafts/' + draft['id'] + '/attachments/' + 'a' * 32
        self.assertEqual(self.call(draft_path)[1], b'original bytes')
        self.assertEqual(self.call(draft_path, user='bob')[0], 404)
        operation = uuid.uuid4().hex
        status, sent, _ = self.call('/api/inbox/send', {'to': 'bob', 'request_id': operation, 'draft_id': draft['id']})
        self.assertEqual(status, 200)
        received = self.call('/api/inbox', user='bob')[1]['messages'][0]
        self.assertEqual(received['id'], sent['id'])
        copied = received['forward_package']['assets']
        self.assertEqual([item['name'] for item in copied], ['同名 文件.dat'] * 2)
        for index, expected in enumerate([b'original bytes', b'different same-name bytes']):
            path = '/api/inbox/' + sent['id'] + '/attachments/' + copied[index]['id']
            code, raw, headers = self.call(path, user='bob')
            self.assertEqual((code, raw), (200, expected)); self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
            self.assertIn('filename*=UTF-8', headers['Content-Disposition'])
            for third in ('alice', 'carol'): self.assertEqual(self.call(path, user=third)[0], 404)
        self.assertEqual(self.call('/api/inbox/' + sent['id'] + '/delete', {}, user='carol')[0], 404)
        self.assertEqual(self.call('/api/inbox/' + sent['id'] + '/delete', {}, user='bob')[0], 200)
        self.assertEqual(self.call(path, user='bob')[0], 404)
        self.assertTrue(self.call('/api/inbox/sent/' + operation)[1]['deleted'])
        replay = self.call('/api/inbox/send', {'to': 'bob', 'request_id': operation, 'draft_id': draft['id']})
        self.assertEqual(replay[0], 200); self.assertTrue(replay[1]['replayed'])
        self.assertEqual(self.call('/api/inbox', user='bob')[1]['messages'], [])

    def test_legacy_agent_updates_preserved_and_new_forward_not_lost_to_old_snapshot(self):
        inbox.deliver_inbox_message('alice', 'bob', 'legacy synthetic collaboration', auto_reply=True)
        self.send()
        snapshot = inbox._load_inbox('bob')
        latest = self.send()[1]['id']
        for message in snapshot: message['agent'] = {'status': 'synthetic processed'}
        inbox._save_inbox('bob', snapshot)
        messages = inbox._load_inbox('bob')
        self.assertEqual(len(messages), 3); self.assertIn(latest, [message['id'] for message in messages])
        self.assertEqual(len(inbox._load_legacy_inbox('bob')), 1)
        self.assertTrue(next(message for message in messages if message.get('auto_reply'))['agent'])

    def test_storage_and_history_failures_are_explicit_and_do_not_fake_success(self):
        with patch.object(ForwardStore, '_update_stats', side_effect=sqlite3.OperationalError('synthetic disk failure')):
            self.assertEqual(self.send()[0], 503)
        self.assertEqual(self.store.list_messages('bob'), [])
        self.hook.assert_not_called()
        with patch.object(ForwardStore, 'recipients', side_effect=sqlite3.OperationalError('synthetic history failure')):
            code, data, _ = self.call('/api/inbox/users')
            self.assertEqual(code, 200); self.assertIsNone(data['preferred_recipient']); self.assertTrue(data['history_warning'])
            self.assertEqual(len(data['users']), 2)
        self.assertEqual(self.send(request_id='')[0], 400)
        self.assertEqual(self.call('/api/inbox/send', {'to': 'bob', 'text': '\ud800'})[0], 400)

    def test_api_maintenance_worker_reclaims_expired_private_staging_and_stops(self):
        package = {'version': 1, 'messages': [{'id': 'message', 'role': 'user', 'text': '', 'attachments': ['a' * 32]}], 'issues': []}
        draft = self.store.create_draft('alice', uuid.uuid4().hex, {}, package, [asset()], now=100)
        done = threading.Event(); original = self.store.cleanup
        def cleanup(): original(); done.set()
        with patch.object(inbox, '_forward_store', return_value=self.store), patch.object(self.store, 'cleanup', side_effect=cleanup):
            stop, worker = inbox.start_forward_cleanup(interval=.02)
            try:
                self.assertTrue(done.wait(2))
                with self.store._db() as db: self.assertEqual(db.execute('SELECT COUNT(*) FROM assets').fetchone()[0], 0)
            finally: stop.set(); worker.join(2)
        self.assertFalse(worker.is_alive())

    def test_legacy_same_second_order_and_new_collaboration_order_are_preserved(self):
        # Legacy files use whole seconds and their array order is the only tie evidence.
        newer = {'id': 'a' * 36, 'from': 'alice', 'text': 'newer legacy', 'created_at': 100}
        older = {'id': 'f' * 36, 'from': 'alice', 'text': 'older legacy', 'created_at': 100}
        inbox._save_inbox('bob', [newer, older])
        self.assertEqual([message['text'] for message in inbox._load_inbox('bob')], ['newer legacy', 'older legacy'])
        self.store.send_text('alice', 'bob', uuid.uuid4().hex, {'text': 'manual'}, now=200.1)
        with patch.object(inbox.time, 'time', return_value=200.2):
            inbox.deliver_inbox_message('alice', 'bob', 'later automatic collaboration', auto_reply=True)
        messages = inbox._load_inbox('bob')
        self.assertEqual(messages[0]['text'], 'later automatic collaboration')
        self.assertEqual(messages[1]['text'], 'manual')


def browser_fixture(package_mode=False):
    import sys
    case = ForwardHTTPTests()
    try:
        case.setUp()
        b = case.case.b
        b.MULTI = True
        for job in b.STATE['jobs'].values(): job['status'] = 'completed'
        b.STATE['threads'][case.case.thread].update(provider='codex', messages=[{
            'id': 'source-answer', 'role': 'assistant', 'phase': 'final_answer', 'text': '合成转发消息，用来验证常用接收人和幂等。'}])
        for active in (
            patch.object(b.native_sessions, 'HOME', case.case.root),
            patch.object(b.native_sessions, 'discover', return_value=[]),
            patch.object(b.native_sessions, 'codex_binary', return_value='synthetic-codex'),
            patch.object(b, 'managed_project_paths', return_value=[]),
            patch.object(b, 'model_catalog', return_value=[{'id': 'default', 'provider': 'codex'}]),
            patch.object(b.codex_native, 'probe_capabilities', return_value={}),
            patch.object(b.codex_native, 'get_goal', return_value={'goal': None})):
            active.start(); case.addCleanup(active.stop)
        if package_mode:
            import base64
            from test_attachment_store import image
            from http.server import BaseHTTPRequestHandler
            class OfflineRecipientBridge(BaseHTTPRequestHandler):
                def log_message(self, *args): pass
                def do_GET(self):
                    body = b'{"error":"synthetic recipient executor offline"}'
                    self.send_response(503); self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)
            recipient_bridge = case.case.start(OfflineRecipientBridge)
            users = json.loads(inbox.WORKSPACES_FILE.read_text())
            users['bob']['machines'] = [{'id': 'bob-device', 'bridge_port': recipient_bridge.server_port,
                'bridge_token_file': str(case.case.root / 'gateway-token')}]
            inbox.WORKSPACES_FILE.write_text(json.dumps(users))
            bundle = b.asset_store().prepare('', [image(http_fixture.checkerboard_png())], [{'id': 'b' * 32, 'name': '截图.png',
                'data': 'data:application/pdf;base64,' + base64.b64encode(b'same name file bytes').decode()}])
            b.asset_store().bind(bundle['attachments'], case.case.thread, uuid.uuid4().hex, 'source-image', text='')
            (b.ROOT / '报告 空格 (v2).pdf').write_bytes(b'%PDF synthetic exact linked bytes')
            b.STATE['threads'][case.case.thread]['messages'] = [
                {'id': 'source-image', 'role': 'user', 'text': '', 'attachments': bundle['attachments']},
                {'id': 'source-answer', 'role': 'assistant', 'phase': 'final_answer',
                 'text': '[报告](<报告 空格 (v2).pdf>) [missing](missing.pdf) [web](https://example.invalid)\n`<script>window.forwardExecuted=1</script>`'},
                {'id': 'not-selected', 'role': 'assistant', 'phase': 'final_answer', 'text': 'Do not select new messages automatically'}]
        original_users = inbox.WORKSPACES_FILE.read_text()
        def reset():
            case.case.relays.items['device']['local_port'] = case.case.bridge.server_port
            inbox.WORKSPACES_FILE.write_text(original_users)
            with case.store._db(write=True) as db:
                for table in ('assets', 'drafts', 'messages', 'receipts', 'recipient_stats'): db.execute('DELETE FROM ' + table)
            for index, to in enumerate(['bob', 'bob', 'bob', 'carol', 'carol']):
                case.store.send_text('alice', to, uuid.uuid4().hex, {'text': 'synthetic successful history'}, now=100+index)
            case.hook.reset_mock()
        reset()
        print(json.dumps({'port': case.case.api.server_port, 'thread': case.case.thread,
            'session': case.case.api_module.Handler.session_store.create('alice', False),
            'bob_session': case.case.api_module.Handler.session_store.create('bob', False)}), flush=True)
        for line in sys.stdin:
            command = json.loads(line)
            if command['op'] == 'stop': break
            if command['op'] == 'reset': reset()
            if command['op'] == 'offline': case.case.relays.items['device']['local_port'] = 1
            if command['op'] == 'file_uri' and package_mode:
                b.STATE['threads'][case.case.thread]['messages'][1]['text'] = (
                    '[报告](<' + (b.ROOT / '报告 空格 (v2).pdf').as_uri() + '>) [missing](missing.pdf) '
                    '[web](https://example.invalid)\n`<script>window.forwardExecuted=1</script>`')
            if command['op'] == 'expire':
                with case.store._db(write=True) as db: db.execute('UPDATE messages SET expires=1')
            if command['op'] == 'remove_carol':
                users = json.loads(inbox.WORKSPACES_FILE.read_text()); users.pop('carol', None)
                inbox.WORKSPACES_FILE.write_text(json.dumps(users))
            print(json.dumps({'history': case.store.recipients('alice', ['bob', 'carol']), 'hooks': case.hook.call_count,
                'messages': case.store.list_messages('bob'),
                'hook_packages': [call.args[1].get('forward_package') for call in case.hook.call_args_list]}), flush=True)
    finally: case.doCleanups()


if __name__ == '__main__':
    import sys
    if '--browser-fixture' in sys.argv: browser_fixture('--packages' in sys.argv)
    else: unittest.main()
