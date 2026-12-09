"""Gemini source/destination protocol rounds over real isolated HTTP and journals."""
import json
import os
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import patch
import test_forward_hosting as hosting
from forward_dispatch import account_context
import super_agent


class DesktopGeminiHostingTests(hosting.DefaultHostingTests):
    backend = 'desktop'

    def setUp(self):
        super().setUp()
        if self.backend == 'desktop':
            import test_gemini_forward_delivery as target
            self.local = target.GeminiForwardDeliveryTests(); self.local.setUp(); self.addCleanup(self.local.doCleanups)
            provider, module, tid = self.local.provider, target.bridge, target.THREAD
        else:
            import test_gemini_standalone_attachments as target
            self.local = target.StandaloneAttachments(); self.local.setUp(); self.addCleanup(self.local.doCleanups)
            provider, module, tid = self.local.bridge, self.local.module, target.TID
        self.fx.target = SimpleNamespace(STATE=provider.state, LOCK=provider.lock,
            asset_store=module.asset_store, save=provider._save)
        self.fx.target_tid = tid
        users = json.loads(self.fx.workspaces.read_text())
        users['bob']['machines'] = [{'id': 'receiver', 'bridge_port': self.local.server.server_port,
                                    'bridge_token_file': str(self.local.token)}]
        self.fx.workspaces.write_text(json.dumps(users))
        def targets(user, **kwargs):
            machine_id, thread = ('receiver', tid) if user == 'bob' else ('host/device', self.fx.fx.tid)
            machine, _, error = account_context(self.api, user).machine_target(machine_id)
            self.assertIsNone(error)
            return ([{'machine_id': machine_id, 'machine_label': user + ' synthetic device', 'project_id': '',
                'project_name': user + ' project', 'thread_id': thread, 'title': 'synthetic task',
                'provider': 'gemini' if user == 'bob' else 'claude', 'model': 'default',
                'running': False, 'machine': machine}], [])
        active = patch.object(super_agent, 'collect_user_targets', side_effect=targets); active.start(); self.addCleanup(active.stop)
        # Hosting can finish while fixtures are closing; join before any adapter cleanup.
        self.addCleanup(self.join_workers)

    def test_manual_reply_and_automatic_watch_share_one_complete_package(self):
        mid = self.send_initial(); self.wait_agent('bob', mid, 'routed')
        watch = self.agent.get_latest_watch('bob', mid)
        self.complete(self.fx.target, watch['job_id'], '请检查Gemini回复附件', assets=True)
        operation = uuid.uuid4().hex
        path = '/api/super-agent/reply/' + mid
        code, sent = self.fx.call(path, {'to': 'alice', 'request_id': operation}, user='bob')
        self.assertEqual(code, 200, sent)
        returned, = self.fx.store.list_messages('alice')
        self.assertEqual(sent['reply_msg_id'], returned['id'])
        self.assertEqual(len(returned['forward_package']['assets']), 2)
        self.assertEqual(returned['forward_package']['messages'][0]['text'], '请检查Gemini回复附件')
        self.assertEqual(self.agent.get_latest_watch('bob', mid)['status'], 'cancelled')
        self.assertEqual(self.fx.call(path, {'to': 'alice', 'request_id': operation}, user='bob')[1]['reply_msg_id'], returned['id'])
        self.poll(watch); self.join_workers()
        self.assertEqual(len(self.fx.store.list_messages('alice')), 1)
        self.assertEqual(self.router.call_count, 2)


class StandaloneGeminiHostingTests(DesktopGeminiHostingTests):
    backend = 'standalone'


def browser_fixture():
    import sys
    case = StandaloneGeminiHostingTests() if os.environ.get('GEMINI_ROUND_BACKEND') == 'standalone' else DesktopGeminiHostingTests()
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
