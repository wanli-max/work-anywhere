"""Opt-in actual native metadata test. No turn/start or model requests."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / 'services/bridge')]
from codex_session import NativeSession, SessionError


@unittest.skipUnless(os.environ.get('WORK_ANYWHERE_CODEX_BINARY'), 'native binary must be explicitly selected')
class NativeGoalSessionTests(unittest.TestCase):
    def test_same_owner_metadata_and_competing_writer(self):
        binary = os.environ['WORK_ANYWHERE_CODEX_BINARY']
        evidence = {'model_calls': 0, 'turn_start_calls': 0, 'methods': []}
        with tempfile.TemporaryDirectory(prefix='wa-goal-owner-') as directory, ExitStack() as stack:
            root = Path(directory)
            profile = root / 'profile'; profile.mkdir()
            project = root / 'project'; project.mkdir()
            (profile / 'config.toml').write_text('[features]\ngoals = true\n', encoding='utf-8')
            env = dict(os.environ, CODEX_HOME=str(profile))
            for key in list(env):
                if key.startswith(('OPENAI_', 'ANTHROPIC_')) or key in ('CODEX_API_KEY', 'CHATGPT_AUTH_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN'):
                    env.pop(key, None)
            def open_owner():
                proc = subprocess.Popen([binary, 'app-server', '--stdio'], env=env,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, text=True, encoding='utf-8')
                session = NativeSession(proc)
                def close():
                    proc.stdin.close()
                    try: proc.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        proc.terminate(); proc.wait(timeout=5)  # This test's isolated owner only.
                    session._reader.join(timeout=3)
                    proc.stdout.close()
                stack.callback(close)
                session.call('initialize', {'clientInfo': {'name': 'wa-owner-metadata-test', 'version': '1'},
                                            'capabilities': {'experimentalApi': True}})
                session.send({'method': 'initialized', 'params': {}})
                return session
            owner = open_owner()
            allowed = {'thread/start', 'thread/inject_items', 'thread/goal/set', 'thread/goal/get', 'thread/goal/clear'}
            def rpc(session, method, params):
                self.assertIn(method, allowed)
                evidence['methods'].append(method)
                if method in ('thread/goal/set', 'thread/goal/clear'):
                    params = {**params, 'origin': 'user'}
                return session.call(method, params)
            tid = rpc(owner, 'thread/start', {'cwd': str(project), 'ephemeral': False})['thread']['id']
            rpc(owner, 'thread/inject_items', {'threadId': tid, 'items': [{
                'type': 'message', 'role': 'user',
                'content': [{'type': 'input_text', 'text': 'Isolated metadata test, no model call.'}]}]})
            initial = rpc(owner, 'thread/goal/set', {'threadId': tid, 'objective': 'Owner metadata test', 'status': 'paused'})['goal']
            for status in ('active', 'paused', 'blocked', 'active', 'paused'):
                rpc(owner, 'thread/goal/set', {'threadId': tid, 'status': status})
                goal = rpc(owner, 'thread/goal/get', {'threadId': tid})['goal']
                self.assertEqual(goal['status'], status)
                self.assertEqual(goal['objective'], initial['objective'])
                self.assertEqual(goal.get('tokensUsed'), initial.get('tokensUsed'))
            competitor = open_owner()
            with self.assertRaisesRegex(SessionError, 'active writer|thread-store conflict'):
                rpc(competitor, 'thread/goal/set', {'threadId': tid, 'status': 'blocked'})
            # Exercise the actual isolated HTTP handler -> GoalControl -> this
            # already-open native owner, not a separately mocked RPC adapter.
            import test_desktop_queue as fixture
            from unittest.mock import patch
            import urllib.request
            case = fixture.QueueTests(); case.setUp()
            stack.callback(case.doCleanups)
            bridge = fixture.bridge
            stack.enter_context(patch.object(bridge, 'visible_thread', lambda thread_id: {
                'id': tid, 'cwd': str(project), 'status': {'type': 'idle'}} if thread_id == tid else None))
            stack.enter_context(patch.object(bridge.GEMINI, 'has_thread', return_value=False))
            stack.enter_context(patch.object(bridge, 'GOAL_RUNNERS', {tid: {
                'stop': __import__('threading').Event(), 'proc': owner.process,
                'session': owner, 'ready': True, 'turn_id': None}}))
            def post(body, clear=False):
                request = urllib.request.Request('http://127.0.0.1:%d/threads/%s/goal%s' % (
                    case.server.server_port, tid, '/clear' if clear else ''),
                    data=json.dumps(body).encode(), headers={'Content-Type': 'application/json',
                                                          'X-Voiceide-Bridge-Token': 'test-token'})
                with urllib.request.urlopen(request, timeout=10) as response:
                    self.assertEqual(response.status, 200)
                    return json.load(response)
            with patch.object(bridge.codex_native, 'rpc_call', side_effect=AssertionError('competing RPC fallback')):
                for status in ('blocked', 'active', 'paused'):
                    result = post({'status': status})
                    self.assertEqual(result['goal']['status'], status)
                    self.assertEqual(result['goal']['tokens_used'], initial.get('tokensUsed'))
                self.assertTrue(post({}, clear=True)['cleared'])
            self.assertIsNone(rpc(owner, 'thread/goal/get', {'threadId': tid})['goal'])
            evidence['same_owner_metadata'] = 'passed'
            evidence['competing_writer_rejected'] = True
            evidence['isolated_http_same_native_owner'] = 'passed'
        destination = os.environ.get('NATIVE_GOAL_EVIDENCE')
        if destination:
            Path(destination).write_text(json.dumps(evidence, indent=2), encoding='utf-8')


if __name__ == '__main__':
    unittest.main()
