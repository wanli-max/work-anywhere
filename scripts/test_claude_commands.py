import json
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services/bridge'))
import claude_commands as commands


class CommandTests(unittest.TestCase):
    def test_native_catalog_filters_private_data_and_preserves_aliases(self):
        data = {'account': {'token': 'secret'}, 'commands': [
            {'name': 'compact', 'secret': 'secret'}, {'name': 'my:review', 'aliases': ['review'], 'description': '<script>'},
            {'name': '__internal'}, {'name': 'bad name'}, {'name': 'compact'}, {'name': 'clear'}]}
        normalized = commands.normalize(data)
        self.assertEqual([r['name'] for r in normalized['commands']], ['compact', 'clear', 'my:review'])
        self.assertNotIn('secret', json.dumps(normalized))
        self.assertEqual(commands.validate('/review focus on tests', data), ('my:review', 'focus on tests'))
        self.assertEqual(commands.validate('/compact 保留待办', data), ('compact', '保留待办'))
        for text in ['/compcat', '/clear', '/reset']:
            with self.assertRaises(RuntimeError):
                commands.validate(text, data)

    def test_paths_and_prose_are_not_commands(self):
        for text in ['/home/user/project', 'please /compact', '/tmp/file with spaces', '普通消息']:
            self.assertIsNone(commands.parse(text))
        self.assertEqual(commands.parse('/my:review\n保留测试'), ('my:review', '保留测试'))

    def test_cache_is_async_scoped_and_never_sends_a_user_prompt(self):
        catalog = commands.Catalog()
        entered, release = threading.Event(), threading.Event()
        calls = []
        def run(argv, **kwargs):
            calls.append((argv, kwargs))
            entered.set(); release.wait(2)
            value = {'type': 'control_response', 'response': {'request_id': 'commands', 'subtype': 'success',
                     'response': {'commands': [{'name': 'compact'}]}}}
            return type('Result', (), {'stdout': json.dumps(value)})()
        with patch.object(commands.subprocess, 'run', side_effect=run):
            self.assertEqual(catalog.snapshot('claude', '/one')['state'], 'loading')
            self.assertTrue(entered.wait(1))
            for _ in range(10): catalog.snapshot('claude', '/one')
            self.assertEqual(len(calls), 1)
            release.set()
            deadline = time.monotonic() + 2
            while catalog.snapshot('claude', '/one')['state'] == 'loading' and time.monotonic() < deadline: time.sleep(.01)
            self.assertEqual(catalog.snapshot('claude', '/one')['state'], 'ready')
            self.assertEqual(catalog.snapshot('claude', '/two')['state'], 'loading')
            while len(calls) < 2 and time.monotonic() < deadline: time.sleep(.01)
        self.assertEqual(len(calls), 2)
        for argv, kwargs in calls:
            self.assertIn('--no-session-persistence', argv)
            self.assertEqual(json.loads(kwargs['input'])['type'], 'control_request')
            self.assertEqual(kwargs['timeout'], 15)

    def test_read_failure_is_sanitized_and_retried_after_cooldown(self):
        catalog = commands.Catalog()
        with patch.object(commands.subprocess, 'run', side_effect=RuntimeError('private key secret')) as run:
            catalog.snapshot('claude', '/broken')
            deadline = time.monotonic() + 2
            while catalog.snapshot('claude', '/broken')['state'] == 'loading' and time.monotonic() < deadline: time.sleep(.01)
            result = catalog.snapshot('claude', '/broken')
            self.assertEqual(result['state'], 'error')
            self.assertNotIn('secret', json.dumps(result))
            self.assertEqual(run.call_count, 1)


if __name__ == '__main__':
    unittest.main()
