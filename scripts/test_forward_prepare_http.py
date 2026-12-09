"""Real isolated API/relay/source exports and recipient bytes; no model workers."""
import base64
import copy
import uuid
from unittest.mock import patch
import unittest
import test_forward_http as fixture
from test_attachment_store import image, PNG


class ForwardPrepareHTTPTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixture.ForwardHTTPTests(); self.fx.setUp(); self.addCleanup(self.fx.doCleanups)
        self.case, self.call = self.fx.case, self.fx.call
        self.b, self.tid = self.case.b, self.case.thread

    def seed(self):
        accepted = self.case.fixture.submit(self.tid, text='  用户原话  ', images=[image()], mode='queue')
        self.b.STATE['jobs'][accepted['job_id']]['status'] = 'completed'
        self.b.STATE['threads'][self.tid]['messages'].append({'id': accepted['job_id'] + ':user',
            'role': 'user', 'text': '  用户原话  ', 'attachments': accepted['attachments']})
        source = self.b.ROOT / '报告 空格 (v2).pdf'; source.write_bytes(b'%PDF-synthetic\0exact bytes')
        self.b.STATE['threads'][self.tid]['messages'].append(
            {'id': 'assistant-report', 'role': 'assistant', 'text': '[报告](<报告 空格 (v2).pdf>)'})
        return accepted['job_id'] + ':user', 'assistant-report', source

    def prepare(self, ids, operation=None, **extra):
        return self.call('/api/inbox/prepare', {'request_id': operation or uuid.uuid4().hex,
            'source_machine_id': 'host/device', 'source_thread_id': self.tid, 'message_ids': ids, **extra})

    def test_actual_source_order_private_preview_offline_copy_and_recipient_ownership(self):
        user, assistant, source = self.seed(); operation = uuid.uuid4().hex
        status, draft, _ = self.prepare([assistant, user], operation)
        self.assertEqual(status, 200, draft)
        package = draft['package']; self.assertEqual([m['id'] for m in package['messages']], [user, assistant])
        self.assertEqual(package['messages'][0]['text'], '  用户原话  ')
        self.assertEqual(package['issues'], [])
        self.assertEqual([a['name'] for a in package['assets']], ['截图.png', source.name])
        self.assertEqual(package['source_machine_id'], 'host/device')
        expected = [PNG, source.read_bytes()]
        for asset, raw in zip(package['assets'], expected):
            path = '/api/inbox/drafts/' + draft['id'] + '/attachments/' + asset['id']
            self.assertEqual(self.call(path)[1], raw)
            self.assertEqual(self.call(path, user='bob')[0], 404)
        with patch('forward_prepare.fetch_source', side_effect=AssertionError('offline source must not be revisited')):
            self.assertEqual(self.prepare([user, assistant], operation)[1]['id'], draft['id'])
        self.assertEqual(self.prepare([user], operation)[0], 409)
        self.case.relays.items['device']['local_port'] = 1
        source.unlink()
        status, sent, _ = self.call('/api/inbox/send', {'to': 'bob', 'request_id': uuid.uuid4().hex, 'draft_id': draft['id']})
        self.assertEqual(status, 200, sent)
        received = self.call('/api/inbox', user='bob')[1]['messages'][0]
        self.assertNotIn('agent', received, 'the fixture hook does not pretend that routing has completed')
        self.fx.hook.assert_called_once()
        recipient, packet = self.fx.hook.call_args.args
        self.assertEqual(recipient, 'bob')
        self.assertEqual(packet['forward_package'], received['forward_package'], 'default hook receives the complete package')
        import super_agent
        with patch.object(super_agent, 'call_router_llm', side_effect=AssertionError('must not route text without its attachments')), \
                patch.object(super_agent, '_update_inbox_agent_state') as update:
            result = super_agent.route_inbox_message('bob', received, store=None, lookup_workspace=None,
                workspace_machines_fn=None, bridge_request_fn=None, team_store=None,
                machine_names=None, archive_store=None)
        self.assertEqual(result['status'], 'need_human'); update.assert_called_once()
        for asset, raw in zip(received['forward_package']['assets'], expected):
            path = '/api/inbox/' + sent['id'] + '/attachments/' + asset['id']
            self.assertEqual(self.call(path, user='bob')[1], raw)
            for stranger in ('alice', 'carol'):
                self.assertEqual(self.call(path, user=stranger)[0], 404)

    def test_explicitly_unsupported_hosting_keeps_the_full_package_for_manual_delivery(self):
        user, assistant, _ = self.seed()
        code, draft, _ = self.prepare([user, assistant]); self.assertEqual(code, 200)
        with patch.object(self.case.api_module.Handler, 'package_dispatch_supported', False):
            capabilities = self.call('/api/inbox/users')[1]['forward_capabilities']
            self.assertFalse(capabilities['packages'])
            code, sent, _ = self.call('/api/inbox/send', {'to': 'bob', 'request_id': uuid.uuid4().hex, 'draft_id': draft['id']})
        self.assertEqual(code, 200, sent)
        received = self.call('/api/inbox', user='bob')[1]['messages'][0]
        self.assertEqual(received['agent']['status'], 'need_human')
        self.assertEqual(len(received['forward_package']['assets']), 2)
        self.fx.hook.assert_not_called()
        self.assertEqual(self.fx.store.pending_inbox_routes(), [])

    def test_missing_link_requires_explicit_omission_and_failed_source_has_no_delivery(self):
        self.b.STATE['threads'][self.tid]['messages'].append(
            {'id': 'missing', 'role': 'assistant', 'text': '[missing](missing.pdf)'})
        code, draft, _ = self.prepare(['missing']); self.assertEqual(code, 200, draft)
        issue = draft['package']['issues'][0]; self.assertIn('不存在', issue['error'])
        body = {'to': 'bob', 'request_id': uuid.uuid4().hex, 'draft_id': draft['id']}
        self.assertEqual(self.call('/api/inbox/send', body)[0], 422)
        self.assertEqual(self.fx.store.list_messages('bob'), [])
        body['omit_ids'] = [issue['id']]
        self.assertEqual(self.call('/api/inbox/send', body)[0], 200)
        self.assertEqual(self.prepare(['absent'])[0], 409)
        self.assertEqual(self.prepare(['missing'], source_machine_id='https://invalid.example')[0], 404)
        self.assertEqual(self.prepare(['missing'], source_machine_id='')[0], 400)
        self.assertEqual(self.call('/api/inbox/prepare', {}, user=None)[0], 401)

    def test_shared_source_requires_owned_thread_and_cannot_opt_in_to_host_file_reads(self):
        user, assistant, source = self.seed()
        team = self.case.api_module.Handler.team_store
        share = team.upsert_share('alice', 'host', 'bob', ['claude'])
        body = {'request_id': uuid.uuid4().hex, 'source_machine_id': share['machine_id'],
                'source_thread_id': self.tid, 'message_ids': [user, assistant], 'allow_local_links': True}
        self.assertEqual(self.call('/api/inbox/prepare', body, user='bob')[0], 403)
        team.record_thread(self.tid, share, 'claude')
        code, draft, _ = self.call('/api/inbox/prepare', body, user='bob')
        self.assertEqual(code, 200, draft)
        self.assertEqual(len(draft['package']['assets']), 1)
        self.assertIn('共享设备', draft['package']['issues'][0]['error'])
        self.assertEqual(draft['package']['assets'][0]['name'], '截图.png')

    def test_tampered_source_packet_cannot_stage_unverified_content(self):
        self.seed()
        packet = self.b.export_forward(self.tid, {'message_ids': ['assistant-report']})
        variants = []
        wrong = copy.deepcopy(packet); wrong['package']['source_thread_id'] = str(uuid.uuid4()); variants.append(wrong)
        wrong = copy.deepcopy(packet); wrong['assets'][0]['sha256'] = '0' * 64; variants.append(wrong)
        wrong = copy.deepcopy(packet); wrong['assets'][0]['data'] = '!'; variants.append(wrong)
        wrong = copy.deepcopy(packet); wrong['package']['messages'][0]['role'] = 'system'; variants.append(wrong)
        wrong = copy.deepcopy(packet); wrong['version'] = True; variants.append(wrong)
        for index, (wrong, expected) in enumerate(zip(variants, [502, 409, 502, 400, 502])):
            with self.subTest(packet=index), patch('forward_prepare.fetch_source', return_value=wrong):
                self.assertEqual(self.prepare(['assistant-report'])[0], expected)
        self.assertEqual(self.fx.store.list_messages('bob'), [])
        self.fx.hook.assert_not_called()

    def test_exact_20mib_source_copy_and_next_byte_requires_explicit_omission(self):
        raw = b'\x80' * (20 * 1024 * 1024)
        (self.b.ROOT / 'boundary.bin').write_bytes(raw)
        (self.b.ROOT / 'extra.bin').write_bytes(b'x')
        self.b.STATE['threads'][self.tid]['messages'].append({'id': 'boundary', 'role': 'assistant',
            'text': '[large](boundary.bin) [one more](extra.bin)'})
        code, draft, _ = self.prepare(['boundary']); self.assertEqual(code, 200, draft)
        self.assertEqual(draft['package']['assets'][0]['size'], len(raw))
        self.assertEqual(len(draft['package']['issues']), 1)
        self.assertIn('20 MiB', draft['package']['issues'][0]['error'])
        code, sent, _ = self.call('/api/inbox/send', {'to': 'bob', 'request_id': uuid.uuid4().hex,
            'draft_id': draft['id'], 'omit_ids': [draft['package']['issues'][0]['id']]})
        self.assertEqual(code, 200, sent)
        received = self.call('/api/inbox', user='bob')[1]['messages'][0]
        asset = received['forward_package']['assets'][0]
        self.assertEqual(self.call('/api/inbox/' + sent['id'] + '/attachments/' + asset['id'], user='bob')[1], raw)


if __name__ == '__main__': unittest.main()
