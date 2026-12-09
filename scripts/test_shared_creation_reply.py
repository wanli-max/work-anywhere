"""Shared async desktop create: real HTTP/journals, synthetic IPC/native turns."""
import json
from concurrent.futures import ThreadPoolExecutor
import threading
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch
import test_forward_dispatch_http as cloud_fixture
import test_desktop_forward_delivery as desktop_fixture
from forward_reply import reply_sender
from forward_dispatch import DispatchError, Route
import super_agent


class SharedCreationReplyTests(unittest.TestCase):
    def setUp(self):
        self.fx = cloud_fixture.ForwardDispatchHTTPTests(); self.fx.setUp(); self.addCleanup(self.fx.doCleanups)
        self.desktop = desktop_fixture.DesktopForwardDeliveryTests(); self.desktop.setUp(); self.addCleanup(self.desktop.doCleanups)
        self.bridge = desktop_fixture.bridge; self.api = self.fx.fx.case.api_module.Handler
        users = json.loads(self.fx.workspaces.read_text())
        users['carol']['machines'] = [{'id': 'third', 'bridge_port': self.desktop.fx.fixture.server.server_port,
            'bridge_token_file': str(self.desktop.fx.root / 'token')}]
        self.fx.workspaces.write_text(json.dumps(users))
        self.share = self.api.team_store.upsert_share('carol', 'third', '*', ['codex'])
        self.mid = self.fx.received(); self.tid = str(uuid.uuid4()); self.wire = None
        self.args = []; event = threading.Event()
        original = self.bridge.run_turn
        def stopped(*args): self.args.append(args); event.set()
        body = self.fx.body(target_machine_id=self.share['machine_id'], target={'kind': 'quick', 'provider': 'codex'})
        with patch.object(self.bridge, 'run_turn', side_effect=stopped):
            code, self.accepted = self.fx.dispatch(self.mid, body)
            self.assertEqual(code, 202, self.accepted); self.assertTrue(event.wait(2))
        self.original = original; self.job = self.accepted['job_id']; self.operation = body['request_id']
        self.assertIsNone(self.accepted['thread_id'])
        self.assertEqual(self.api.team_store.job_thread('bob', self.share['id'], self.job), '')
        self.assertFalse(self.api.team_store.owns_thread('bob', self.share['id'], self.tid))
        visible = self.bridge.visible_thread
        for active in (patch.object(self.bridge, 'THREAD_CACHE', {desktop_fixture.THREAD: {}}),
                       patch.object(self.bridge, 'visible_thread', side_effect=lambda tid:
                           {'cwd': str(self.bridge.CHAT_ROOT), 'title': 'synthetic shared create'} if tid == self.tid else visible(tid))):
            active.start(); self.addCleanup(active.stop)
        self.agent = super_agent.SuperAgentStore(self.fx.workspaces.parent / 'shared-created-watch.sqlite3')
        self.agent.set_config('alice', enabled=False)
        self.watch = self.agent.create_watch(user='bob', from_user='alice', reply_to='alice', msg_id=self.mid,
            machine_id=self.share['machine_id'], thread_id='', job_id=self.job, collab_id=str(uuid.uuid4()))
        self.kwargs = dict(store=self.agent, lookup_workspace=self.api.lookup_workspace,
            workspace_machines_fn=self.api.super_agent_workspace_machines, bridge_request_fn=self.api.super_agent_bridge_request,
            team_store=self.api.team_store, reply_package_fn=reply_sender(self.api))

    def complete(self):
        def ipc(*args, **kwargs):
            sent = json.loads(kwargs['input']); self.assertEqual(sent['action'], 'create'); self.wire = sent['text']
            return SimpleNamespace(stdout=json.dumps({'delivered': True, 'thread_id': self.tid}).encode(), returncode=0)
        with patch.object(self.bridge.subprocess, 'run', side_effect=ipc): self.original(*self.args[0])
        self.assertEqual(self.bridge.JOBS[self.job]['status'], 'delivered')
        self.desktop.fx.turns = [{'id': 'created-turn', 'status': 'completed', 'completedAt': 1, 'items': [
            {'id': 'input', 'type': 'userMessage', 'content': [{'type': 'text', 'text': self.wire}]},
            {'id': 'answer', 'type': 'agentMessage', 'phase': 'final_answer', 'text': '  exact shared-created reply  '}]}]

    def test_actual_creation_is_bound_from_private_receipt_and_complete_input_assets_survive(self):
        self.complete()
        code, receipt = self.desktop.call(self.job); self.assertEqual(code, 200, receipt)
        self.assertEqual(receipt['thread_id'], self.tid)
        for asset in receipt['attachments']:
            self.assertEqual(len(self.bridge.asset_store().read(self.tid, asset['id'])[1]), asset['size'])
        self.assertEqual(len(receipt['attachments']), 3)
        self.assertEqual(super_agent.poll_watch_once(self.watch, **self.kwargs), 'replied')
        self.assertTrue(self.api.team_store.owns_thread('bob', self.share['id'], self.tid))
        self.assertEqual(self.api.team_store.job_thread('bob', self.share['id'], self.job), self.tid)
        saved = self.fx.store.dispatch_attempt('bob', self.operation)
        self.assertEqual(saved['result']['thread_id'], self.tid)
        received, = self.fx.store.list_messages('alice')
        self.assertEqual(received['forward_package']['messages'][0]['text'], '  exact shared-created reply  ')
        self.assertEqual(received['source_thread_id'], self.tid)
        self.bridge.JOBS.clear()
        self.assertEqual(self.desktop.call(self.job)[1]['thread_id'], self.tid, 'private creation binding survives memory reset')

    def test_unconfirmed_creation_receipt_keeps_the_same_watch_pending_without_history_access(self):
        self.complete()
        with patch.object(self.bridge, 'forward_delivery_receipt', return_value=None):
            self.assertEqual(super_agent.poll_watch_once(self.watch, **self.kwargs), 'watching')
        self.assertEqual(self.api.team_store.job_thread('bob', self.share['id'], self.job), '')
        self.assertFalse(self.api.team_store.owns_thread('bob', self.share['id'], self.tid))
        self.assertEqual(self.agent.get_latest_watch('bob', self.mid)['status'], 'watching')
        self.assertEqual(super_agent.poll_watch_once(self.watch, **self.kwargs), 'replied')
        self.assertEqual(len(self.fx.store.list_messages('alice')), 1)

    def test_transient_private_capability_failure_retains_the_original_watch(self):
        self.complete()
        with patch.object(Route, 'capabilities', side_effect=DispatchError(503, 'synthetic temporarily offline')):
            self.assertEqual(super_agent.poll_watch_once(self.watch, **self.kwargs), 'watching')
        self.assertEqual(self.api.team_store.job_thread('bob', self.share['id'], self.job), '')
        self.assertEqual(self.agent.get_latest_watch('bob', self.mid)['status'], 'watching')
        self.assertEqual(super_agent.poll_watch_once(self.watch, **self.kwargs), 'replied')

    def test_already_bound_source_instance_change_is_rejected_before_any_native_job_read(self):
        self.complete()
        data = json.loads(self.desktop.fx.call('/jobs/' + self.job)[1])
        current = {**self.watch, 'thread_id': self.tid}
        reply_sender(self.api).machine(current, job=data)
        self.kwargs['bridge_request_fn'] = lambda *args, **kwargs: self.fail('changed source must not receive native job/history reads')
        with patch.object(type(self.bridge.forward_delivery_store()), 'instance_id', return_value='e' * 32):
            self.assertEqual(super_agent.poll_watch_once(current, **self.kwargs), 'failed')
        self.assertEqual(self.fx.store.list_messages('alice'), [])

    def test_bound_source_provider_revocation_or_token_change_cannot_read_native_jobs(self):
        self.complete()
        data = json.loads(self.desktop.fx.call('/jobs/' + self.job)[1])
        current = {**self.watch, 'thread_id': self.tid}
        reply_sender(self.api).machine(current, job=data)
        self.kwargs['bridge_request_fn'] = lambda *args, **kwargs: self.fail('changed source authorization must fail before native reads')
        token = self.desktop.fx.root / 'token'; token.write_text('synthetic different token')
        self.assertEqual(super_agent.poll_watch_once(current, **self.kwargs), 'failed')
        token.write_text('test-token')
        self.api.team_store.upsert_share('carol', 'third', '*', ['claude'])
        self.assertEqual(super_agent.poll_watch_once(current, **self.kwargs), 'failed')
        self.assertEqual(self.fx.store.list_messages('alice'), [])

    def test_plain_job_response_cannot_grant_a_different_thread_without_matching_receipt(self):
        self.complete(); wrong = str(uuid.uuid4())
        def forged(path, **kwargs):
            self.assertTrue(path.startswith('/jobs/'), 'must not read unconfirmed thread history')
            return 200, {'id': self.job, 'thread_id': wrong, 'status': 'completed', 'reply_message_id': 'bad'}
        self.kwargs['bridge_request_fn'] = forged
        self.assertEqual(super_agent.poll_watch_once(self.watch, **self.kwargs), 'failed')
        self.assertFalse(self.api.team_store.owns_thread('bob', self.share['id'], wrong))
        self.assertEqual(self.api.team_store.job_thread('bob', self.share['id'], self.job), '')
        self.assertEqual(self.fx.store.list_messages('alice'), [])

    def test_a_stale_watch_cannot_select_another_owned_thread_for_an_already_bound_job(self):
        self.complete()
        self.assertEqual(super_agent.poll_watch_once(self.watch, **self.kwargs), 'replied')
        self.fx.store.delete('alice', self.fx.store.list_messages('alice')[0]['id'])
        other = str(uuid.uuid4())
        self.api.team_store.record_thread(other, self.share, 'codex', guest_user='bob')
        altered = {**self.watch, 'id': 'synthetic-stale', 'msg_id': str(uuid.uuid4()), 'thread_id': other}
        def forged(path, **kwargs):
            self.assertTrue(path.startswith('/jobs/'), 'an owned thread still needs this job binding')
            return 200, {'id': self.job, 'thread_id': other, 'status': 'completed', 'reply_message_id': 'bad'}
        self.kwargs['bridge_request_fn'] = forged
        self.assertEqual(super_agent.poll_watch_once(altered, **self.kwargs), 'failed')
        self.assertEqual(self.api.team_store.job_thread('bob', self.share['id'], self.job), self.tid)

    def test_valid_private_receipt_cannot_take_another_guests_existing_thread(self):
        self.complete(); self.api.team_store.record_thread(self.tid, self.share, 'codex', guest_user='alice')
        self.assertEqual(super_agent.poll_watch_once(self.watch, **self.kwargs), 'failed')
        self.assertTrue(self.api.team_store.owns_thread('alice', self.share['id'], self.tid))
        self.assertFalse(self.api.team_store.owns_thread('bob', self.share['id'], self.tid))
        self.assertEqual(self.api.team_store.job_thread('bob', self.share['id'], self.job), '')

    def test_manual_reply_also_confirms_the_actual_shared_thread_before_export(self):
        self.complete(); operation = uuid.uuid4().hex
        super_agent._update_inbox_agent_state('bob', self.mid, {'machine_id': self.share['machine_id'],
            'thread_id': '', 'job_id': self.job, 'reply_status': 'failed', 'status': 'need_human'})
        with patch.object(self.api, 'super_agent_store', self.agent):
            code, reply = self.fx.call('/api/super-agent/reply/' + self.mid,
                                      {'to': 'alice', 'request_id': operation})
        self.assertEqual(code, 200, reply)
        self.assertEqual(self.api.team_store.job_thread('bob', self.share['id'], self.job), self.tid)
        self.assertEqual(self.fx.store.list_messages('alice')[0]['source_thread_id'], self.tid)

    def test_concurrent_first_thread_bindings_never_register_two_actual_threads(self):
        candidates = [str(uuid.uuid4()), str(uuid.uuid4())]
        def bind(tid):
            try:
                self.api.team_store.record_forward_delivery(self.job, self.share, tid, 'codex', 'bob', creating=True)
                return tid
            except ValueError: return None
        with ThreadPoolExecutor(max_workers=2) as pool: results = list(pool.map(bind, candidates))
        winner, = [tid for tid in results if tid]
        self.assertEqual(self.api.team_store.job_thread('bob', self.share['id'], self.job), winner)
        self.assertEqual(self.api.team_store.guest_thread_ids('bob', self.share['id']), {winner})

    def test_provider_revocation_and_instance_changes_do_not_grant_new_thread_access(self):
        self.complete()
        with patch.object(type(self.bridge.forward_delivery_store()), 'instance_id', return_value='f' * 32):
            self.assertEqual(super_agent.poll_watch_once(self.watch, **self.kwargs), 'failed')
        self.assertFalse(self.api.team_store.owns_thread('bob', self.share['id'], self.tid))
        self.api.team_store.upsert_share('carol', 'third', '*', ['claude'])
        self.assertEqual(super_agent.poll_watch_once(self.watch, **self.kwargs), 'failed')
        self.assertFalse(self.api.team_store.owns_thread('bob', self.share['id'], self.tid))

    def test_stale_empty_thread_watch_recovers_committed_reply_offline_after_lost_ack(self):
        self.complete(); original = self.agent.update_watch
        def lost(ident, **fields):
            if fields.get('status') == 'replied': raise OSError('synthetic lost watch acknowledgement')
            return original(ident, **fields)
        with patch.object(self.agent, 'update_watch', side_effect=lost), self.assertRaises(OSError):
            super_agent.poll_watch_once(self.watch, **self.kwargs)
        received, = self.fx.store.list_messages('alice')
        self.kwargs['bridge_request_fn'] = lambda *args, **kwargs: self.fail('committed receipt recovery must not read the source')
        self.assertEqual(super_agent.poll_watch_once(self.watch, **self.kwargs), 'replied')
        self.assertEqual(self.agent.get_latest_watch('bob', self.mid)['thread_id'], self.tid)
        self.assertEqual(len(self.fx.store.list_messages('alice')), 1)
        self.fx.store.delete('alice', received['id'])
        self.assertEqual(super_agent.poll_watch_once(self.watch, **self.kwargs), 'replied')
        self.assertEqual(self.agent.get_latest_watch('bob', self.mid)['thread_id'], self.tid)
        self.assertEqual(self.fx.store.list_messages('alice'), [])


if __name__ == '__main__': unittest.main()
