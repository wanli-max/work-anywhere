"""Default inbox hook and two full-package rounds over actual isolated bridges."""
import base64
from concurrent.futures import ThreadPoolExecutor
import json
import time
import unittest
import uuid
from unittest.mock import Mock, patch
from pathlib import Path
import test_forward_dispatch_http as fixture
from test_attachment_store import image
from test_attachment_http import checkerboard_png
from forward_dispatch import account_context, package_dispatcher, reply_route
from forward_reply import reply_sender
from forward_store import ForwardStore
import forward_hosting
import super_agent


class DefaultHostingTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixture.ForwardDispatchHTTPTests(); self.fx.setUp(); self.addCleanup(self.fx.doCleanups)
        self.api = self.fx.fx.case.api_module.Handler
        self.agent = super_agent.SuperAgentStore(self.fx.workspaces.parent / 'default-hosting.sqlite3')
        self.workers = []; self.router = Mock(return_value={'action': 'route_thread', 'target_index': 1})
        def targets(user, **kwargs):
            machine_id, tid = ('receiver', self.fx.target_tid) if user == 'bob' else ('host/device', self.fx.fx.tid)
            machine, _, error = account_context(self.api, user).machine_target(machine_id)
            self.assertIsNone(error)
            return ([{'machine_id': machine_id, 'machine_label': user + ' synthetic device', 'project_id': '',
                'project_name': user + ' project', 'thread_id': tid, 'title': 'synthetic task', 'provider': 'claude',
                'model': 'default', 'running': True, 'machine': machine}], [])
        original = forward_hosting.spawn
        def capture(*args):
            worker = original(*args)
            if worker: self.workers.append(worker)
            return worker
        for active in (patch.object(self.api, 'super_agent_store', self.agent),
                       patch.object(self.api, 'on_inbox_received', super_agent.SuperAgentMixin.on_inbox_received),
                       patch.object(super_agent, 'collect_user_targets', side_effect=targets),
                       patch.object(super_agent, 'call_router_llm', self.router),
                       patch.object(super_agent, 'call_summarizer_llm', side_effect=AssertionError('no real summary model')),
                       patch.object(forward_hosting, 'spawn', side_effect=capture)):
            active.start(); self.addCleanup(active.stop)
        self.addCleanup(self.join_workers)

    def join_workers(self):
        for worker in self.workers:
            worker.join(10); self.assertFalse(worker.is_alive(), 'temporary hosting worker must finish')

    def send_initial(self, *, lose_hook=False):
        user, assistant, _ = self.fx.fx.seed()
        bundle = self.fx.source.asset_store().prepare('', files=[{'id': 'b' * 32, 'name': '截图.png',
            'data': 'data:application/octet-stream;base64,' + base64.b64encode(b'distinct same-name bytes').decode()}])
        self.fx.source.asset_store().bind(bundle['attachments'], self.fx.fx.tid, uuid.uuid4().hex, 'same-name', text='')
        self.fx.source.STATE['threads'][self.fx.fx.tid]['messages'].append(
            {'id': 'same-name', 'role': 'user', 'text': '', 'attachments': bundle['attachments']})
        code, draft, _ = self.fx.fx.prepare(['same-name', assistant, user]); self.assertEqual(code, 200, draft)
        self.body = {'to': 'bob', 'request_id': uuid.uuid4().hex, 'draft_id': draft['id']}
        if lose_hook:
            with patch.object(self.api, 'on_inbox_received', side_effect=OSError('synthetic crash after commit')):
                code, sent = self.fx.call('/api/inbox/send', self.body, user='alice')
        else: code, sent = self.fx.call('/api/inbox/send', self.body, user='alice')
        self.assertEqual(code, 200, sent)
        return sent['id']

    def wait_agent(self, user, mid, status):
        until = time.monotonic() + 12
        while time.monotonic() < until:
            message = next((m for m in self.fx.store.list_messages(user) if m['id'] == mid), {})
            if message.get('agent', {}).get('status') == status:
                self.join_workers(); return message
            time.sleep(.03)
        self.fail('default hook did not reach ' + status + ': ' + repr(message.get('agent')))

    def complete(self, bridge, job_id, text, *, assets=False):
        job = bridge.STATE['jobs'][job_id]; mid = uuid.uuid4().hex
        thread = bridge.STATE['threads'][job['thread_id']]
        if not any(row.get('id') == job_id + ':user' for row in thread['messages']):
            thread['messages'].append({'id': job_id + ':user', 'role': 'user', 'text': job['draft_text']})
        metadata = []
        if assets:
            bundle = bridge.asset_store().prepare('', images=[image(checkerboard_png())], files=[{
                'id': uuid.uuid4().hex, 'name': '回复 报告.pdf',
                'data': 'data:application/pdf;base64,' + base64.b64encode(b'%PDF exact default reply').decode()}])
            metadata = bundle['attachments']; bridge.asset_store().bind(metadata, job['thread_id'], job_id, mid, text=text)
        row = {'id': mid, 'role': 'assistant', 'phase': 'final_answer', 'text': text, 'attachments': metadata}
        thread['messages'].append(row)
        job.update(status='completed', reply_message_id=mid, reply_snapshot=dict(row), final_message=text)
        with bridge.LOCK: bridge.save()
        return row

    def poll(self, watch, *, peer=None):
        return super_agent.poll_watch_once(watch, store=self.agent, lookup_workspace=self.api.lookup_workspace,
            workspace_machines_fn=self.api.super_agent_workspace_machines, bridge_request_fn=self.api.super_agent_bridge_request,
            team_store=self.api.team_store, machine_names=self.api.machine_names, archive_store=self.api.archive_store,
            reply_package_fn=reply_sender(self.api), package_dispatch_fn=package_dispatcher(self.api),
            spawn_route_fn=peer or (lambda user, msg: forward_hosting.receive(self.api, user, msg)))

    def test_default_hook_routes_full_package_then_two_rounds_stop_on_zero_model_ack(self):
        mid = self.send_initial(); initial = self.wait_agent('bob', mid, 'routed')
        self.assertTrue(self.fx.call('/api/inbox/users', user='alice')[1]['forward_capabilities']['packages'])
        first_job = self.fx.target.STATE['jobs'][initial['agent']['job_id']]
        self.assertEqual(len(first_job['attachments']), 3)
        source_bytes = [self.fx.store.asset('bob', 'message', mid, asset['id'])[1] for asset in initial['forward_package']['assets']]
        target_bytes = [self.fx.target.asset_store().read(self.fx.target_tid, asset['id'])[1] for asset in first_job['attachments']]
        self.assertCountEqual(source_bytes, target_bytes)
        self.assertEqual(self.fx.call('/api/inbox/send', self.body, user='alice')[1]['id'], mid)
        self.assertEqual(self.router.call_count, 1)
        watch_one = self.agent.get_latest_watch('bob', mid)
        self.complete(self.fx.target, watch_one['job_id'], '请核对附件并继续下一轮', assets=True)
        self.assertEqual(self.poll(watch_one), 'replied')
        returned, = self.fx.store.list_messages('alice')
        returned = self.wait_agent('alice', returned['id'], 'routed')
        self.assertTrue(returned['auto_reply']); self.assertEqual(returned['collab_round'], 2)
        self.assertEqual(returned['collab_id'], initial['collab_id'])
        second_job = self.fx.source.STATE['jobs'][returned['agent']['job_id']]
        self.assertEqual(len(second_job['attachments']), 2)
        expected = [self.fx.store.asset('alice', 'message', returned['id'], a['id'])[1] for a in returned['forward_package']['assets']]
        actual = [self.fx.source.asset_store().read(self.fx.fx.tid, a['id'])[1] for a in second_job['attachments']]
        self.assertCountEqual(expected, actual)
        watch_two = self.agent.get_latest_watch('alice', returned['id'])
        self.complete(self.fx.source, watch_two['job_id'], '收到。')
        self.assertEqual(self.poll(watch_two), 'replied')
        ack = next(m for m in self.fx.store.list_messages('bob') if m['id'] != mid)
        ack = self.wait_agent('bob', ack['id'], 'no_action')
        self.assertEqual(ack['collab_round'], 3); self.assertEqual(ack['forward_package']['assets'], [])
        self.assertEqual(self.router.call_count, 2, 'final ACK must not call a router or execute another task')
        self.assertEqual(self.fx.store.pending_inbox_routes(), [])

    def test_commit_without_hook_recovers_from_durable_pending_after_store_reopen(self):
        mid = self.send_initial(lose_hook=True)
        self.assertEqual(self.router.call_count, 0)
        reopened = ForwardStore(self.fx.store.directory)
        self.assertEqual(reopened.pending_inbox_routes()[0][1]['id'], mid)
        self.assertEqual(forward_hosting.recover_once(self.api), 1)
        self.wait_agent('bob', mid, 'routed')
        self.assertEqual(forward_hosting.recover_once(self.api), 0)
        self.assertEqual(self.router.call_count, 1)

    def test_reply_committed_and_watch_marked_before_peer_spawn_failure_recovers_once(self):
        mid = self.send_initial(); self.wait_agent('bob', mid, 'routed')
        watch = self.agent.get_latest_watch('bob', mid)
        self.complete(self.fx.target, watch['job_id'], '请核对附件后继续', assets=True)
        def lost(*args): raise OSError('synthetic peer startup lost after watch mark')
        with self.assertRaises(OSError): self.poll(watch, peer=lost)
        self.assertEqual(self.agent.get_latest_watch('bob', mid)['status'], 'replied')
        reply, = self.fx.store.list_messages('alice')
        self.assertEqual(len(reply['forward_package']['assets']), 2)
        self.assertEqual(forward_hosting.recover_once(self.api), 1)
        self.wait_agent('alice', reply['id'], 'routed')
        self.assertEqual(forward_hosting.recover_once(self.api), 0)
        self.assertEqual(self.router.call_count, 2)
        self.assertEqual(len(self.fx.store.list_messages('alice')), 1)

    def test_disabled_or_deleted_inbound_packages_never_start_a_router(self):
        self.agent.set_config('bob', enabled=False)
        mid = self.send_initial()
        self.assertEqual(self.fx.store.pending_inbox_routes(), [])
        self.assertEqual(self.router.call_count, 0)
        self.agent.set_config('bob', enabled=True)
        self.assertEqual(forward_hosting.recover_once(self.api), 0, 'enabling later does not replay old disabled deliveries')
        self.fx.store.delete('bob', mid)
        self.assertEqual(forward_hosting.recover_once(self.api), 0)

    def test_pending_deleted_package_and_unmarked_legacy_history_do_not_recover(self):
        mid = self.send_initial(lose_hook=True)
        self.fx.store.delete('bob', mid)
        self.assertEqual(forward_hosting.recover_once(self.api), 0)
        self.assertEqual(self.router.call_count, 0)
        # Simulate a pre-upgrade stored package with no new-version pending row.
        other = self.send_initial(lose_hook=True)
        self.fx.store.finish_inbox_route('bob', other)
        self.assertEqual(forward_hosting.recover_once(self.api), 0)
        self.assertEqual(self.router.call_count, 0)

    def test_stopped_control_notice_and_round_limit_do_not_call_router(self):
        mid = self.send_initial(lose_hook=True)
        message = next(m for m in self.fx.store.list_messages('bob') if m['id'] == mid)
        self.agent.stop_collab(message['collab_id'], 'bob')
        self.assertEqual(forward_hosting.recover_once(self.api), 0)
        self.assertEqual(self.fx.store.pending_inbox_routes(), [])
        notice = {**message, 'human_notice': True}
        self.assertFalse(forward_hosting.receive(self.api, 'bob', notice))
        self.agent.stop_collab('different synthetic', 'bob')
        # The direct router path also enforces the maximum before discovery/model.
        from inbox import deliver_inbox_message
        incoming = deliver_inbox_message('alice', 'bob', 'synthetic over-limit',
            collab_id=str(uuid.uuid4()), collab_round=super_agent.MAX_COLLAB_ROUNDS + 1)
        result = super_agent.route_inbox_message('bob', incoming, store=self.agent,
            lookup_workspace=self.api.lookup_workspace, workspace_machines_fn=self.api.super_agent_workspace_machines,
            bridge_request_fn=self.api.super_agent_bridge_request, team_store=self.api.team_store,
            machine_names=self.api.machine_names, archive_store=self.api.archive_store,
            package_dispatch_fn=package_dispatcher(self.api))
        self.assertEqual(result['status'], 'need_human'); self.assertEqual(self.router.call_count, 0)

    def test_route_lease_is_single_owner_and_expired_old_release_cannot_unlock_new_owner(self):
        mid = self.send_initial(lose_hook=True)
        first = self.fx.store.claim_inbox_route('bob', mid, lease_seconds=1, now=100)
        self.assertIsNotNone(first)
        self.assertIsNone(self.fx.store.claim_inbox_route('alice', mid, now=100))
        self.assertIsNone(self.fx.store.claim_inbox_route('bob', mid, now=100))
        second = self.fx.store.claim_inbox_route('bob', mid, now=102); self.assertIsNotNone(second)
        self.fx.store.release_inbox_route('bob', mid, first[1])
        self.assertIsNone(self.fx.store.claim_inbox_route('bob', mid, now=103))
        self.fx.store.release_inbox_route('bob', mid, second[1])
        self.assertIsNotNone(self.fx.store.claim_inbox_route('bob', mid, now=103))

    def test_independent_store_claims_have_one_winner(self):
        mid = self.send_initial(lose_hook=True)
        def claim(_): return ForwardStore(self.fx.store.directory).claim_inbox_route('bob', mid)
        with ThreadPoolExecutor(max_workers=4) as pool: results = list(pool.map(claim, range(4)))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertEqual(self.router.call_count, 0)

    def test_ordinary_opaque_job_ids_do_not_become_package_delivery_proofs(self):
        fake = Mock()
        fake.delivery_attempt.side_effect = AssertionError('opaque ordinary jobs do not enter the forwarding namespace')
        self.assertIsNone(reply_route(None, {'job_id': 'ordinary-job-with-legacy-id'}, fake, {}))
        fake.delivery_attempt.assert_not_called()


def browser_fixture():
    import sys
    case = DefaultHostingTests()
    try:
        case.setUp(); case.test_default_hook_routes_full_package_then_two_rounds_stop_on_zero_model_ack()
        returned, = case.fx.store.list_messages('alice')
        users = json.loads(case.fx.workspaces.read_text()); users['bob']['machines'][0]['bridge_port'] = 1
        case.fx.workspaces.write_text(json.dumps(users))
        print(json.dumps({'port': case.fx.fx.case.api.server_port, 'id': returned['id'],
            'session': case.api.session_store.create('alice', False)}), flush=True)
        for line in sys.stdin:
            command = json.loads(line)
            if command['op'] == 'stop': break
            print(json.dumps({'router_calls': case.router.call_count,
                'pending': len(case.fx.store.pending_inbox_routes())}), flush=True)
    finally: case.doCleanups()


if __name__ == '__main__':
    import sys
    if '--browser-fixture' in sys.argv: browser_fixture()
    else: unittest.main()
