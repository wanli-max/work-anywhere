"""Synthetic routing decisions; real recipient storage and independent target HTTP admission."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'services/api'), str(ROOT / 'services/bridge')]
import super_agent
import forward_dispatch
import test_forward_dispatch_http as fixture


class AutomaticPackageTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixture.ForwardDispatchHTTPTests(); self.fx.setUp(); self.addCleanup(self.fx.doCleanups)
        self.mid = self.fx.received()
        self.msg = self.fx.store.list_messages('bob')[0]
        self.handler = object.__new__(self.fx.fx.case.api_module.Handler)
        # The incoming request is Alice's. Dispatch must still resolve Bob's machines.
        self.handler.workspace = lambda: ('alice', self.handler.lookup_workspace('alice'))
        self.agent = super_agent.SuperAgentStore(self.fx.workspaces.parent / 'automatic.sqlite3')
        self.target = {'machine_id': 'receiver', 'machine_label': 'Bob receiver', 'project_id': '',
                       'project_name': 'synthetic target', 'thread_id': self.fx.target_tid, 'title': 'existing',
                       'provider': 'claude', 'running': True, 'model': 'default',
                       'machine': {'base': 'http://127.0.0.1:' + str(self.fx.target_server.server_port),
                                   'token_file': self.fx.target.STATE_FILE.parent / 'token'}}
        self.router = Mock(return_value={'action': 'route_thread', 'target_index': 1})
        self.candidates = ([self.target], [])

    def route(self):
        def history_only(path, *args, **kwargs):
            self.assertTrue(path.startswith('/threads/') and '?limit=' in path, 'no legacy text dispatch')
            self.assertFalse(args)
            return 200, {'messages': []}
        with patch.object(super_agent, 'collect_user_targets', return_value=self.candidates), \
             patch.object(super_agent, 'call_router_llm', side_effect=AssertionError('no real router calls')), \
             patch.object(super_agent, 'call_summarizer_llm', side_effect=AssertionError('no real summarizer calls')):
            return super_agent.route_inbox_message('bob', self.msg, store=self.agent,
                lookup_workspace=self.handler.lookup_workspace,
                workspace_machines_fn=self.handler.super_agent_workspace_machines,
                bridge_request_fn=history_only,
                team_store=self.handler.team_store, machine_names=self.handler.machine_names,
                archive_store=self.handler.archive_store, router_fn=self.router,
                package_dispatch_fn=self.handler.super_agent_package_dispatch)

    def test_recipient_identity_full_assets_and_replay_without_router_or_new_watch(self):
        before = len(self.fx.target.STATE['jobs'])
        first = self.route(); self.assertEqual(first['status'], 'routed', first)
        self.assertEqual(first['machine_id'], 'receiver'); self.assertEqual(first['provider'], 'claude')
        self.assertEqual(first['thread_id'], self.fx.target_tid)
        self.assertEqual(first['reply_status'], 'watching')
        self.assertEqual(len(self.fx.target.STATE['jobs']), before + 1)
        job, = [job for key, job in self.fx.target.STATE['jobs'].items() if key != next(iter(self.fx.target.STATE['jobs']))]
        self.assertEqual(len(job['attachments']), 3)
        self.assertIn('[转发消息与目标附件对应关系]', job['input_text'])
        prompt = self.router.call_args.args[0]
        self.assertIn('截图.png', prompt); self.assertIn('报告 空格 (v2).pdf', prompt)
        second = self.route(); self.assertEqual(second['status'], 'routed', second)
        self.assertEqual(second['watch_id'], first['watch_id'])
        self.assertEqual(self.router.call_count, 1)
        self.assertEqual(len(self.agent.list_active_watches()), 1)
        self.assertEqual(len(self.fx.target.STATE['jobs']), before + 1)
        self.agent.update_watch(first['watch_id'], status='replied', reply_preview='synthetic completed reply')
        replayed = self.route(); self.assertEqual(replayed['reply_status'], 'sent')
        self.assertEqual(replayed['reply_preview'], 'synthetic completed reply')
        self.assertEqual(len(self.agent.list_active_watches()), 0, 'a completed reply is not rearmed')
        self.assertEqual(self.router.call_count, 1)

    def test_manual_and_automatic_race_has_one_complete_delivery(self):
        before = len(self.fx.target.STATE['jobs'])
        with ThreadPoolExecutor(max_workers=2) as pool:
            automatic = pool.submit(self.route)
            manual = pool.submit(self.fx.dispatch, self.mid, self.fx.body())
            routed, (code, data) = automatic.result(), manual.result()
        self.assertEqual(len(self.fx.target.STATE['jobs']), before + 1)
        self.assertTrue((routed['status'] == 'routed' and code == 409) or
                        (routed['status'] == 'held' and code == 202), (routed, code, data))
        if code == 202:
            self.assertEqual(self.route()['status'], 'held')
            self.assertEqual(len(self.fx.target.STATE['jobs']), before + 1)

    def test_unavailable_capability_never_uses_legacy_text_dispatch(self):
        before = len(self.fx.target.STATE['jobs'])
        with patch.object(forward_dispatch.Route, 'request', return_value=(404, {'error': 'unsupported'})):
            result = self.route()
        self.assertEqual(result['status'], 'held', result)
        self.assertEqual(len(self.fx.target.STATE['jobs']), before)
        self.assertEqual(len(self.fx.store.list_messages('bob')[0]['forward_package']['assets']), 3)

    def test_unknown_auto_receipt_resumes_original_target_without_another_router_call(self):
        before = len(self.fx.target.STATE['jobs']); original = type(self.fx.store).finish_dispatch
        def lost(store, recipient, operation, state, **kwargs):
            if state == 'accepted': raise OSError('synthetic missing cloud acceptance')
            return original(store, recipient, operation, state, **kwargs)
        with patch.object(type(self.fx.store), 'finish_dispatch', lost):
            self.assertEqual(self.route()['status'], 'held')
        self.assertEqual(len(self.fx.target.STATE['jobs']), before + 1)
        self.router.return_value = {'action': 'new_thread', 'target_index': 0}
        resumed = self.route(); self.assertEqual(resumed['status'], 'routed', resumed)
        self.assertEqual(resumed['thread_id'], self.fx.target_tid)
        self.assertEqual(self.router.call_count, 1)
        self.assertEqual(len(self.fx.target.STATE['jobs']), before + 1)

    def test_manual_receipt_prevents_router_call_and_new_automatic_job(self):
        before = len(self.fx.target.STATE['jobs'])
        self.assertEqual(self.fx.dispatch(self.mid)[0], 202)
        self.assertEqual(self.route()['status'], 'held'); self.assertEqual(self.router.call_count, 0)
        self.assertEqual(len(self.fx.target.STATE['jobs']), before + 1)

    def test_new_project_and_quick_chat_preserve_complete_package_and_actual_provider(self):
        bridge = self.fx.target; project_id = bridge.project_id('claude', str(bridge.ROOT))
        catalog = {project_id: {'id': project_id, 'name': 'synthetic target', 'provider': 'claude',
                                'root': str(bridge.ROOT), 'threads': []}}
        project = {**self.target, 'project_id': project_id, 'repo_key': 'synthetic-repo', 'recent_titles': []}
        self.agent.upsert_summary('bob', 'synthetic-repo', project_name='synthetic target', summary='synthetic')
        with patch.object(bridge, 'catalog', return_value=catalog), patch.object(Path, 'home', return_value=bridge.ROOT):
            for kind in ('project', 'quick'):
                with self.subTest(kind=kind):
                    if kind == 'quick':
                        self.mid = self.fx.received(['same-name']); self.msg = self.fx.store.list_messages('bob')[0]
                        self.assertFalse(super_agent._is_trivial_confirmation(self.msg))
                    self.candidates = ([], [project] if kind == 'project' else [])
                    self.router.return_value = {'action': 'new_thread', 'target_index': 1 if kind == 'project' else 0}
                    before = set(bridge.STATE['jobs'])
                    result = self.route(); self.assertEqual(result['status'], 'new_thread', result)
                    self.assertEqual(result['provider'], 'claude')
                    job_id, = set(bridge.STATE['jobs']) - before; job = bridge.STATE['jobs'][job_id]
                    self.assertEqual(len(job['attachments']), 3 if kind == 'project' else 1)
                    self.assertEqual(bridge.STATE['threads'][job['thread_id']]['provider'], 'claude')
                    for actual, source in zip(job['attachments'], self.msg['forward_package']['assets']):
                        self.assertEqual(bridge.asset_store().read(job['thread_id'], actual['id'])[1],
                                         self.fx.store.asset('bob', 'message', self.mid, source['id'])[1])


if __name__ == '__main__': unittest.main()
