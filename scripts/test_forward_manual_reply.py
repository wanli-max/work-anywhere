"""Visible latest-reply API: real HTTP/source copies, synthetic accounts/tasks."""
from concurrent.futures import ThreadPoolExecutor
import json
import unittest
import uuid
from unittest.mock import patch
import test_forward_reply as fixture
import super_agent


class ManualReplyHTTPTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixture.ReplyHTTPTests(); self.fx.setUp(); self.addCleanup(self.fx.doCleanups)
        self.api = self.fx.fx.fx.case.api_module.Handler
        self.agent, self.watch, self.kwargs = self.fx.watcher()
        active = patch.object(self.api, 'super_agent_store', self.agent); active.start(); self.addCleanup(active.stop)
        self.message_id = self.watch['msg_id']; self.path = '/api/super-agent/reply/' + self.message_id
        super_agent._update_inbox_agent_state('alice', self.message_id, {
            'machine_id': self.watch['machine_id'], 'thread_id': self.watch['thread_id'],
            'job_id': self.watch['job_id'], 'status': 'need_human', 'reply_status': 'failed',
            'reply_to': 'bob', 'reason': 'Synthetic completed reply ready for manual forwarding'})

    def call(self, body=None, user='alice'):
        code, raw, _ = self.fx.fx.fx.case.call(self.path, body, user=user, timeout=30)
        return code, json.loads(raw)

    def send(self, operation=None, **extra):
        return self.call({'to': 'bob', 'request_id': operation or uuid.uuid4().hex, **extra})

    def test_api_requires_stable_identity_and_returns_full_copies_without_source_history(self):
        self.assertEqual(self.call({'to': 'bob'})[0], 400)
        self.assertEqual(self.call({'to': 'bob', 'request_id': uuid.uuid4().hex, 'text': 'forged'})[0], 400)
        operation = uuid.uuid4().hex
        bridge = self.api.super_agent_bridge_request
        def only_job(path, **kwargs):
            self.assertTrue(path.startswith('/jobs/'), 'exact executor ID must use scoped export, not a text history guess')
            return bridge(path, **kwargs)
        with patch.object(self.api, 'super_agent_bridge_request', staticmethod(only_job)), \
             patch.object(super_agent, '_deliver_auto_reply', side_effect=AssertionError('no text fallback')):
            code, result = self.send(operation)
        self.assertEqual(code, 200, result)
        message, = self.fx.store.list_messages('bob')
        self.assertEqual(result['reply_msg_id'], message['id'])
        self.assertEqual(message['forward_package']['messages'][0]['text'], self.fx.raw)
        self.assertEqual(len(message['forward_package']['assets']), 3)
        self.assertEqual(self.agent.get_latest_watch('alice', self.message_id)['status'], 'cancelled')

    def test_concurrent_initial_and_same_operation_retries_send_only_one_package(self):
        operation = uuid.uuid4().hex
        with ThreadPoolExecutor(max_workers=3) as pool:
            replies = list(pool.map(lambda _: self.send(operation), range(3)))
        self.assertEqual([code for code, _ in replies], [200] * 3, replies)
        self.assertEqual(len({result['reply_msg_id'] for _, result in replies}), 1)
        other, _ = self.send()
        self.assertEqual(other, 409)
        self.assertEqual(len(self.fx.store.list_messages('bob')), 1)

    def test_lost_banner_update_and_source_offline_recover_by_receipt_then_delete_stays_deleted(self):
        operation = uuid.uuid4().hex
        with patch.object(super_agent, '_update_inbox_agent_state', side_effect=OSError('synthetic lost banner ack')):
            self.assertEqual(self.send(operation)[0], 503)
        message, = self.fx.store.list_messages('bob')
        with patch.object(self.api, 'super_agent_bridge_request', side_effect=AssertionError('offline recovery must not query source')):
            code, state = self.call()
            self.assertEqual(code, 200); self.assertEqual(state['action']['state'], 'accepted')
            self.assertEqual(state['action']['request_id'], operation)
            self.assertEqual(self.send(operation)[1]['reply_msg_id'], message['id'])
            self.fx.store.delete('bob', message['id'])
            self.assertTrue(self.send(operation)[1]['deleted'])
        self.assertEqual(self.fx.store.list_messages('bob'), [])

    def test_explicit_repeat_is_cas_and_keeps_old_operations_replayable(self):
        original = uuid.uuid4().hex; code, first = self.send(original); self.assertEqual(code, 200, first)
        operations = [uuid.uuid4().hex, uuid.uuid4().hex]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda op: self.send(op, repeat_of=first['reply_msg_id']), operations))
        self.assertEqual(sorted(code for code, _ in results), [200, 409], results)
        self.assertEqual(len(self.fx.store.list_messages('bob')), 2)
        self.assertEqual(self.send(original)[1]['reply_msg_id'], first['reply_msg_id'])
        latest = self.call()[1]['action']
        self.assertNotEqual(latest['request_id'], original)
        self.assertEqual(latest['state'], 'accepted')
        self.assertEqual(self.call()[1]['agent']['reply_request_id'], latest['request_id'], 'old receipt replay cannot rewind the latest banner')

    def test_old_receipt_replay_cannot_cancel_a_newer_task_for_the_same_message(self):
        original = uuid.uuid4().hex; self.assertEqual(self.send(original)[0], 200)
        new_job = uuid.uuid4().hex
        new_watch = self.agent.create_watch(**{key: value for key, value in self.watch.items()
            if key in ('user', 'msg_id', 'reply_to', 'machine_id', 'thread_id', 'collab_id')},
            from_user='bob', job_id=new_job)
        self.assertEqual(self.agent.get_latest_watch('alice', self.message_id)['id'], new_watch['id'])
        super_agent._update_inbox_agent_state('alice', self.message_id,
            {'job_id': new_job, 'reply_status': 'watching'}, merge=True)
        code, replay = self.send(original); self.assertEqual(code, 200, replay)
        self.assertEqual(self.agent.get_latest_watch('alice', self.message_id)['status'], 'watching')
        self.assertEqual(replay['agent']['job_id'], new_job)
        self.assertEqual(replay['agent']['reply_status'], 'watching')

    def test_automatic_and_manual_first_reply_share_the_receipt(self):
        automatic = self.fx.send()
        code, manual = self.send()
        self.assertEqual(code, 200, manual)
        self.assertEqual(manual['reply_msg_id'], automatic['id'])
        self.assertEqual(len(self.fx.store.list_messages('bob')), 1)

    def test_owner_only_get_and_pending_retries_cannot_change_recipient(self):
        path = self.fx.source.ROOT / '报告 空格 (v2).pdf'; path.unlink()
        operation = uuid.uuid4().hex
        self.assertEqual(self.send(operation)[0], 422)
        with patch.object(self.api, 'super_agent_bridge_request', side_effect=AssertionError('GET must be side effect free')):
            code, state = self.call(); self.assertEqual(code, 200)
            self.assertEqual(state['action']['state'], 'pending')
            self.assertNotIn('operation_id', json.dumps(state))
            self.assertNotIn(str(self.fx.source.ROOT), json.dumps(state))
            self.assertEqual(self.call(user='carol')[0], 404)
            self.assertEqual(self.call(user='bob')[0], 404)
        self.assertEqual(self.call({'to': 'carol', 'request_id': operation})[0], 409)
        self.assertEqual(self.send()[0], 409)
        path.write_bytes(b'%PDF restored')
        self.assertEqual(self.send(operation)[0], 200)


def browser_fixture():
    import sys
    case = ManualReplyHTTPTests()
    try:
        case.setUp()
        print(json.dumps({'port': case.fx.fx.fx.case.api.server_port, 'id': case.message_id,
            'session': case.api.session_store.create('alice', False),
            'recipient_session': case.api.session_store.create('bob', False)}), flush=True)
        for line in sys.stdin:
            command = json.loads(line)
            if command['op'] == 'stop': break
            if command['op'] == 'new_task':
                job = uuid.uuid4().hex
                case.agent.create_watch(user='alice', from_user='bob', reply_to='bob', msg_id=case.message_id,
                    machine_id=case.watch['machine_id'], thread_id=case.watch['thread_id'], job_id=job)
                super_agent._update_inbox_agent_state('alice', case.message_id,
                    {'job_id': job, 'reply_status': 'watching'}, merge=True)
            print(json.dumps({'count': len(case.fx.store.list_messages('bob')),
                              'last': case.fx.store.list_messages('bob')[-1]['id'] if case.fx.store.list_messages('bob') else None}), flush=True)
    finally: case.doCleanups()


if __name__ == '__main__':
    import sys
    if '--browser-fixture' in sys.argv: browser_fixture()
    else: unittest.main()
