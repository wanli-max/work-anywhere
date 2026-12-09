"""Native reply identity -> actual source export -> atomic recipient-owned reply."""
from concurrent.futures import ThreadPoolExecutor
import uuid
import time
import tempfile
from pathlib import Path
from unittest.mock import patch
import unittest
from test_attachment_store import image, PNG
from test_attachment_http import checkerboard_png
import test_forward_dispatch_http as fixture
from forward_reply import select_message, send_reply
from forward_reply import reply_sender
from forward_store import ForwardError
import super_agent
import inbox


class ReplySelectionTests(unittest.TestCase):
    def test_packaged_ack_uses_original_text_and_respects_real_notes_and_assets(self):
        message = {'auto_reply': True, 'text': '[消息 1 · 助手]\n收到。',
                   'note': 'Super Agent 完成后自动转发 · 第 3 轮（synthetic）',
                   'forward_package': {'version': 1, 'assets': [], 'messages': [{'role': 'assistant', 'text': '收到。'}]}}
        self.assertTrue(super_agent._is_trivial_confirmation(message))
        self.assertFalse(super_agent._is_trivial_confirmation({**message, 'auto_reply': False, 'note': '请继续运行测试'}))
        message['forward_package']['assets'] = [{'id': 'image'}]
        self.assertFalse(super_agent._is_trivial_confirmation(message))

    def test_packaged_ack_never_calls_router_or_summary_models(self):
        message = {'id': str(uuid.uuid4()), 'from': 'alice', 'auto_reply': True, 'text': '[消息 1 · 助手]\nOK',
                   'note': 'Super Agent 完成后自动转发',
                   'forward_package': {'version': 1, 'assets': [], 'messages': [{'role': 'assistant', 'text': 'OK'}]}}
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(super_agent, '_update_inbox_agent_state'), \
             patch.object(super_agent, 'call_router_llm', side_effect=AssertionError('ack must not call model')), \
             patch.object(super_agent, 'collect_user_targets', side_effect=AssertionError('ack must not start target discovery')):
            result = super_agent.route_inbox_message('bob', message,
                store=super_agent.SuperAgentStore(Path(directory) / 'agent.sqlite3'), lookup_workspace=None,
                workspace_machines_fn=None, bridge_request_fn=None, team_store=None, machine_names=None, archive_store=None,
                package_dispatch_fn=lambda *args: None)
        self.assertEqual(result['status'], 'no_action')

    def test_original_turn_boundary_including_attachment_only_reply(self):
        watch = {'job_id': 'a' * 32, 'sent_text_prefix': 'same prompt'}
        chosen = {'id': 'reply-one', 'role': 'assistant', 'phase': 'final_answer', 'text': '', 'attachments': [{'id': 'image'}]}
        rows = [{'id': 'a' * 32 + ':user', 'role': 'user', 'text': 'same prompt'}, chosen,
                {'id': 'next-user', 'role': 'user', 'text': 'same prompt'},
                {'id': 'next-answer', 'role': 'assistant', 'phase': 'final_answer', 'text': 'must not forward'}]
        self.assertIs(select_message(rows, watch), chosen)
        with self.assertRaises(ForwardError): select_message(rows, {'sent_text_prefix': 'same prompt'})
        with self.assertRaises(ForwardError): select_message(rows[2:], watch)

    def test_native_turn_and_explicit_id_never_fall_back_to_another_reply(self):
        rows = [{'id': 'turn-a:answer', 'role': 'assistant', 'phase': 'final_answer', 'text': '  exact  '},
                {'id': 'turn-b:answer', 'role': 'assistant', 'phase': 'final_answer', 'text': 'later'}]
        self.assertEqual(select_message(rows, {}, {'current_turn_id': 'turn-a'})['text'], '  exact  ')
        with self.assertRaises(ForwardError): select_message(rows, {}, {'assistant_message_id': 'missing'})
        with self.assertRaises(ForwardError):
            select_message([{'id': 'note', 'role': 'assistant', 'phase': 'commentary', 'text': 'working'}], {}, {'assistant_message_id': 'note'})
        with self.assertRaises(ForwardError): select_message([{'id': 'note', 'role': 'assistant', 'phase': 'commentary', 'text': 'working'}], {})


class ReplyHTTPTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixture.ForwardDispatchHTTPTests(); self.fx.setUp(); self.addCleanup(self.fx.doCleanups)
        self.source, self.store = self.fx.source, self.fx.store
        self.thread = self.fx.fx.tid; self.job = uuid.uuid4().hex
        incoming, _ = self.store.send_text('bob', 'alice', uuid.uuid4().hex, {'text': 'Please reply with files'})
        self.watch = {'id': uuid.uuid4().hex, 'user': 'alice', 'reply_to': 'bob', 'msg_id': incoming['id'],
                      'job_id': self.job, 'machine_id': 'host/device', 'thread_id': self.thread,
                      'collab_id': incoming['collab_id'], 'collab_round': 2, 'project_name': 'synthetic',
                      'thread_title': 'reply', 'source_thread_id': self.fx.target_tid, 'source_machine_id': 'receiver',
                      'sent_text_prefix': 'original task'}
        self.raw = '  Final reply\n[report](<报告 空格 (v2).pdf>)\n  '
        (self.source.ROOT / '报告 空格 (v2).pdf').write_bytes(b'%PDF exact automatic reply')
        self.png = checkerboard_png()
        bundle = self.source.asset_store().prepare('', images=[image(self.png)], files=[
            {'id': 'b' * 32, 'name': '截图.png', 'data': 'data:application/octet-stream;base64,ZGlzdGluY3Q='}])
        self.source.asset_store().bind(bundle['attachments'], self.thread, self.job, 'assistant-final', text=self.raw)
        self.rows = [{'id': self.job + ':user', 'role': 'user', 'text': 'original task'},
                     {'id': 'assistant-final', 'role': 'assistant', 'phase': 'final_answer', 'text': self.raw, 'attachments': bundle['attachments']},
                     {'id': 'later-user', 'role': 'user', 'text': 'original task'},
                     {'id': 'later-answer', 'role': 'assistant', 'phase': 'final_answer', 'text': 'unrelated later reply'}]
        self.source.STATE['threads'][self.thread]['messages'] = self.rows
        self.source.STATE['jobs'][self.job] = {'id': self.job, 'thread_id': self.thread, 'status': 'completed',
            'reply_message_id': 'assistant-final', 'final_message': self.raw, 'created_at': time.time()}

    def send(self, rows=None, **kwargs):
        return send_reply(self.fx.fx.case.api_module.Handler, self.watch, self.rows if rows is None else rows,
                          {'status': 'completed'}, store=self.store, eligible={'alice', 'bob', 'carol'}, **kwargs)

    def watcher(self):
        api = self.fx.fx.case.api_module.Handler
        agent = super_agent.SuperAgentStore(self.fx.workspaces.parent / 'reply-watcher.sqlite3')
        agent.set_config('bob', enabled=False)
        watch = agent.create_watch(**{key: value for key, value in self.watch.items() if key != 'id'}, from_user='bob')
        kwargs = dict(store=agent, lookup_workspace=api.lookup_workspace,
                      workspace_machines_fn=api.super_agent_workspace_machines,
                      bridge_request_fn=api.super_agent_bridge_request, team_store=api.team_store,
                      machine_names=api.machine_names, archive_store=api.archive_store,
                      reply_package_fn=reply_sender(api))
        return agent, watch, kwargs

    def test_full_reply_bytes_atomic_metadata_and_offline_replay_after_delete(self):
        message = self.send(); self.assertTrue(message['auto_reply'])
        self.assertEqual(message['collab_id'], self.watch['collab_id']); self.assertEqual(message['collab_round'], 3)
        self.assertEqual(message['reply_to_msg_id'], self.watch['msg_id'])
        self.assertEqual(message['return_thread_id'], self.fx.target_tid)
        package = message['forward_package']; self.assertEqual(len(package['messages']), 1)
        self.assertEqual(package['messages'][0]['text'], self.raw)
        self.assertEqual(package['messages'][0]['id'], 'assistant-final')
        self.assertEqual(len(package['assets']), 3)
        copied = [self.store.asset('bob', 'message', message['id'], asset['id'])[1] for asset in package['assets']]
        self.assertCountEqual(copied, [self.png, b'distinct', b'%PDF exact automatic reply'])
        for asset in package['assets']:
            for other in ('alice', 'carol'):
                with self.assertRaises(ForwardError): self.store.asset(other, 'message', message['id'], asset['id'])
        self.fx.fx.case.relays.items['device']['local_port'] = 1
        self.assertEqual(self.send(rows=[])['id'], message['id'])
        self.assertEqual(len(self.store.list_messages('bob')), 1)
        self.store.delete('bob', message['id'])
        replay = self.send(rows=[]); self.assertTrue(replay['deleted'])
        self.assertEqual(self.store.list_messages('bob'), [])

    def test_concurrent_retries_use_one_source_selection_and_one_received_reply(self):
        with ThreadPoolExecutor(max_workers=4) as pool: results = list(pool.map(lambda _: self.send(), range(4)))
        self.assertEqual(len({message['id'] for message in results}), 1)
        self.assertEqual(len(self.store.list_messages('bob')), 1)
        self.assertEqual(self.store.recipients('alice', ['bob'])[0]['successes'], 1)
        with self.store._db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM drafts WHERE sender=?', ('alice',)).fetchone()[0], 0)

    def test_exact_completed_reply_can_be_exported_when_omitted_from_the_current_page(self):
        job = dict(self.source.STATE['jobs'][self.job])
        message = send_reply(self.fx.fx.case.api_module.Handler, self.watch, self.rows[2:], job,
                             store=self.store, eligible={'bob'})
        self.assertEqual(message['forward_package']['messages'][0]['id'], 'assistant-final')
        self.assertEqual(len(message['forward_package']['assets']), 3)

    def test_only_confirmed_executor_identity_can_use_an_off_page_export(self):
        for job in ({'status': 'running', 'reply_message_id': 'assistant-final'},
                    {'status': 'completed', 'reply_message_id': 'assistant-final', 'reply_identity_pending': True},
                    {'status': 'completed', 'assistant_message_id': 'assistant-final'},
                    {'status': 'completed', 'reply_message_id': 'assistant-final', 'reply_export_error': {'status': 413}}):
            with self.assertRaises(ForwardError):
                send_reply(self.fx.fx.case.api_module.Handler, self.watch, self.rows[2:], job,
                           store=self.store, eligible={'bob'})
        self.assertEqual(self.store.list_messages('bob'), [])

    def test_authoritative_completed_snapshot_is_usable_when_native_history_is_unavailable(self):
        job = self.source.STATE['jobs'][self.job]
        job['reply_snapshot'] = dict(self.rows[1])
        native = self.source.ROOT / 'synthetic-native.jsonl'; native.write_text('{}')
        self.source.STATE['threads'][self.thread]['native_path'] = str(native)
        with patch.object(self.source.native_sessions, 'history', side_effect=OSError('synthetic unavailable history')):
            message = send_reply(self.fx.fx.case.api_module.Handler, self.watch, [], dict(job),
                                 store=self.store, eligible={'bob'})
        self.assertEqual(message['forward_package']['messages'][0]['text'], self.raw)
        self.assertEqual(len(message['forward_package']['assets']), 3)

    def test_unavailable_native_history_never_uses_an_unconfirmed_cached_assistant(self):
        job = dict(self.source.STATE['jobs'][self.job])
        native = self.source.ROOT / 'synthetic-native.jsonl'; native.write_text('{}')
        self.source.STATE['threads'][self.thread]['native_path'] = str(native)
        with patch.object(self.source.native_sessions, 'history', side_effect=OSError('synthetic unavailable history')):
            with self.assertRaises(ForwardError) as failed:
                send_reply(self.fx.fx.case.api_module.Handler, self.watch, [], job, store=self.store, eligible={'bob'})
        self.assertEqual(failed.exception.status, 503)
        self.assertEqual(self.store.list_messages('bob'), [])

    def test_authoritative_export_cannot_change_the_confirmed_reply_into_user_content(self):
        self.source.STATE['threads'][self.thread]['messages'][1]['role'] = 'user'
        job = dict(self.source.STATE['jobs'][self.job])
        with self.assertRaises(ForwardError):
            send_reply(self.fx.fx.case.api_module.Handler, self.watch, self.rows[2:], job,
                       store=self.store, eligible={'bob'})
        self.assertEqual(self.store.list_messages('bob'), [])

    def test_an_existing_reply_operation_cannot_change_recipient_or_collaboration(self):
        operation = uuid.uuid4().hex
        first = self.send(request_id=operation)
        self.watch['reply_to'] = 'carol'
        with self.assertRaises(ForwardError) as failed: self.send(request_id=operation)
        self.assertEqual(failed.exception.status, 409)
        self.assertEqual(self.store.list_messages('carol'), [])
        self.watch['reply_to'] = 'bob'; self.watch['collab_round'] += 1
        with self.assertRaises(ForwardError): self.send(request_id=operation)
        self.assertEqual(self.store.list_messages('bob')[0]['id'], first['id'])

    def test_missing_attachment_never_sends_only_text_and_retry_keeps_selected_reply(self):
        path = self.source.ROOT / '报告 空格 (v2).pdf'; path.unlink()
        with self.assertRaises(ForwardError) as failed: self.send()
        self.assertEqual(failed.exception.status, 422); self.assertEqual(self.store.list_messages('bob'), [])
        with patch('forward_reply.select_message', side_effect=AssertionError('selection is already fixed')):
            with self.assertRaises(ForwardError): self.send(rows=[])
        self.assertEqual(self.store.list_messages('bob'), [])
        path.write_bytes(b'%PDF repaired synthetic file')
        with patch('forward_reply.select_message', side_effect=AssertionError('do not choose a newer reply')):
            repaired = self.send(rows=[])
        self.assertEqual(repaired['forward_package']['messages'][0]['id'], 'assistant-final')
        self.assertEqual(len(repaired['forward_package']['assets']), 3)

    def test_real_watch_poll_exports_reply_and_recovers_without_source_after_lost_watch_update(self):
        agent, watch, kwargs = self.watcher()
        update = agent.update_watch
        def lost_update(identifier, **fields):
            if fields.get('status') == 'replied': raise OSError('synthetic lost watch acknowledgement')
            return update(identifier, **fields)
        with patch.object(agent, 'update_watch', side_effect=lost_update), self.assertRaises(OSError):
            super_agent.poll_watch_once(watch, **kwargs)
        message, = self.store.list_messages('bob'); self.assertEqual(len(message['forward_package']['assets']), 3)
        saved = agent.get_latest_watch('alice', watch['msg_id']); self.assertEqual(saved['status'], 'watching')
        self.fx.fx.case.relays.items['device']['local_port'] = 1
        kwargs['bridge_request_fn'] = lambda *args, **kwargs: self.fail('receipt recovery must not contact source')
        self.assertEqual(super_agent.poll_watch_once(saved, **kwargs), 'replied')
        self.assertEqual(agent.get_latest_watch('alice', watch['msg_id'])['reply_msg_id'], message['id'])
        self.assertEqual(len(self.store.list_messages('bob')), 1)
        self.store.delete('bob', message['id'])
        self.assertEqual(super_agent.poll_watch_once(watch, **kwargs), 'replied')
        self.assertEqual(self.store.list_messages('bob'), [])

    def test_watch_rejects_missing_reply_file_instead_of_legacy_text_send(self):
        api = self.fx.fx.case.api_module.Handler
        agent = super_agent.SuperAgentStore(self.fx.workspaces.parent / 'reply-watcher.sqlite3')
        watch = agent.create_watch(**{key: value for key, value in self.watch.items() if key != 'id'}, from_user='bob')
        (self.source.ROOT / '报告 空格 (v2).pdf').unlink()
        with patch.object(super_agent, '_deliver_auto_reply', side_effect=AssertionError('no text-only fallback')):
            result = super_agent.poll_watch_once(watch, store=agent, lookup_workspace=api.lookup_workspace,
                workspace_machines_fn=api.super_agent_workspace_machines, bridge_request_fn=api.super_agent_bridge_request,
                team_store=api.team_store, reply_package_fn=reply_sender(api))
        self.assertEqual(result, 'failed'); self.assertEqual(self.store.list_messages('bob'), [])
        self.assertEqual(agent.get_latest_watch('alice', watch['msg_id'])['status'], 'failed')

    def test_attachment_only_assistant_reply_is_exported_by_the_actual_watcher(self):
        bundle = self.source.asset_store().prepare('', images=[{**image(), 'id': 'c' * 32}])
        self.source.asset_store().bind(bundle['attachments'], self.thread, self.job, 'pure-final', text='')
        self.source.STATE['threads'][self.thread]['messages'] = [self.rows[0],
            {'id': 'pure-final', 'role': 'assistant', 'phase': 'final_answer', 'text': '', 'attachments': bundle['attachments']}]
        self.source.STATE['jobs'][self.job].update(reply_message_id='pure-final', final_message='')
        _, watch, kwargs = self.watcher()
        self.assertEqual(super_agent.poll_watch_once(watch, **kwargs), 'replied')
        message, = self.store.list_messages('bob')
        self.assertEqual(message['forward_package']['messages'][0]['text'], '')
        asset, = message['forward_package']['assets']
        self.assertEqual(self.store.asset('bob', 'message', message['id'], asset['id'])[1], PNG)

    def test_shared_job_cannot_rebind_watcher_to_another_unowned_thread(self):
        api = self.fx.fx.case.api_module.Handler; team = api.team_store
        share = team.upsert_share('alice', 'host', 'bob', ['claude'])
        team.record_thread(self.thread, share, 'claude', guest_user='bob')
        team.record_job(self.job, share, self.thread, guest_user='bob')
        incoming, _ = self.store.send_text('alice', 'bob', uuid.uuid4().hex, {'text': 'shared synthetic request'})
        agent = super_agent.SuperAgentStore(self.fx.workspaces.parent / 'shared-watcher.sqlite3')
        watch = agent.create_watch(user='bob', from_user='alice', reply_to='alice', msg_id=incoming['id'],
            machine_id=share['machine_id'], thread_id=self.thread, job_id=self.job, collab_id=incoming['collab_id'])
        def wrong_thread(path, *args, **kwargs):
            self.assertTrue(path.startswith('/jobs/'), 'must not read another guest thread history')
            return 200, {'id': self.job, 'status': 'completed', 'thread_id': str(uuid.uuid4())}
        result = super_agent.poll_watch_once(watch, store=agent, lookup_workspace=api.lookup_workspace,
            workspace_machines_fn=api.super_agent_workspace_machines, bridge_request_fn=wrong_thread,
            team_store=team, reply_package_fn=reply_sender(api))
        self.assertEqual(result, 'failed')
        self.assertEqual(agent.get_latest_watch('bob', incoming['id'])['thread_id'], self.thread)
        self.assertFalse(any(message.get('auto_reply') for message in self.store.list_messages('alice')))

    def test_owned_machine_job_response_must_still_match_the_requested_job(self):
        _, watch, kwargs = self.watcher()
        def wrong_job(path, **options):
            self.assertTrue(path.startswith('/jobs/'), 'must not read an unrelated task history')
            return 200, {'id': uuid.uuid4().hex, 'thread_id': self.thread, 'status': 'completed',
                         'reply_message_id': 'assistant-final'}
        kwargs['bridge_request_fn'] = wrong_job
        self.assertEqual(super_agent.poll_watch_once(watch, **kwargs), 'failed')
        self.assertEqual(self.store.list_messages('bob'), [])

    def test_existing_legacy_reply_without_atomic_receipt_is_not_automatically_duplicated(self):
        legacy = inbox.deliver_inbox_message('alice', 'bob', 'old text-only reply', auto_reply=True,
            reply_to_msg_id=self.watch['msg_id'], collab_id=self.watch['collab_id'], collab_round=3)
        agent, watch, kwargs = self.watcher()
        kwargs['bridge_request_fn'] = lambda *args, **kwargs: self.fail('legacy acceptance must be checked before source access')
        self.assertEqual(super_agent.poll_watch_once(watch, **kwargs), 'failed')
        saved = agent.get_latest_watch('alice', watch['msg_id'])
        self.assertIn('旧版回复记录', saved['error'])
        self.assertEqual(self.store.list_messages('bob'), [])
        old, = inbox._load_inbox('bob'); self.assertEqual(old['id'], legacy['id'])


def browser_fixture():
    import json, sys
    case = ReplyHTTPTests()
    try:
        case.setUp(); agent, watch, kwargs = case.watcher()
        assert super_agent.poll_watch_once(watch, **kwargs) == 'replied'
        message, = case.store.list_messages('bob')
        case.fx.fx.case.relays.items['device']['local_port'] = 1
        api = case.fx.fx.case.api_module.Handler
        active = patch.object(api, 'super_agent_store', agent); active.start(); case.addCleanup(active.stop)
        print(json.dumps({'port': case.fx.fx.case.api.server_port, 'id': message['id'],
            'session': api.session_store.create('bob', False), 'text': case.raw}), flush=True)
        for line in sys.stdin:
            command = json.loads(line)
            if command['op'] == 'stop': break
            if command['op'] == 'poll': assert super_agent.poll_watch_once(watch, **kwargs) == 'replied'
            print(json.dumps({'count': len(case.store.list_messages('bob'))}), flush=True)
    finally: case.doCleanups()


if __name__ == '__main__':
    import sys
    if '--browser-fixture' in sys.argv: browser_fixture()
    else: unittest.main()
