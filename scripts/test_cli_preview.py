"""Authenticated native CLI preview routes with synthetic sessions only."""
from pathlib import Path
import sys
import unittest
import urllib.error
from urllib.parse import urlencode
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services/bridge'))


class CliPreviewTests(unittest.TestCase):
    def setUp(self):
        from test_claude_bridge import BridgeTests
        self.fixture = BridgeTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.bridge = self.fixture.bridge
        self.tid = self.fixture.submit()['thread_id']
        parent = Path(self.fixture.tmp.name)
        self.original = parent / 'original project'
        self.original.mkdir()
        self.extra = parent / 'authorized migrated project'
        self.extra.mkdir()
        self.bridge.STATE['threads'][self.tid]['cwd'] = str(self.original)
        self.request = self.fixture._bridge_server()

    def get(self, path):
        return self.request('/threads/' + self.tid + '/file?' + urlencode({'path': str(path)}))

    def test_native_cli_reads_relative_and_explicitly_authorized_paths(self):
        target = self.original / 'notes with space.txt'
        target.write_text('native CLI fixture answer 5817', encoding='utf-8')
        extra = self.extra / 'different.md'
        extra.write_text('# migrated fixture', encoding='utf-8')
        with patch('file_preview._preview_config', return_value={'roots': [str(self.extra)], 'project_files': []}):
            for value in [target.name, target, target.as_uri(), str(target) + ':7']:
                with self.subTest(path=value):
                    code, data = self.get(value)
                    self.assertEqual(code, 200)
                    self.assertEqual(data['text'], target.read_bytes().decode('utf-8'))
            self.assertEqual(self.get(extra)[1]['text'], '# migrated fixture')
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.get('../authorized migrated project/different.md')
            self.assertEqual(error.exception.code, 403)
            error.exception.close()

    def test_native_cli_missing_context_is_not_defaulted_to_machine_root(self):
        self.bridge.STATE['threads'][self.tid].pop('cwd')
        self.assertTrue(self.bridge.catalog(), 'project discovery keeps its original fallback behavior')
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.get('missing.txt')
        self.assertEqual(error.exception.code, 409)
        error.exception.close()


if __name__ == '__main__':
    unittest.main()
