"""Account preferences over real HTTP, synthetic users and temporary storage only."""
import concurrent.futures
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / 'services/api')]
from user_preferences import PreferenceStore


class PreferenceTests(unittest.TestCase):
    def setUp(self):
        from test_api_machines import MachineRoutingTests
        self.fixture = MachineRoutingTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.store = self.fixture.app.Handler.preference_store

    def call(self, patch=None, user='jontyhuang', initialize=False):
        body = None if patch is None else {'settings': patch, 'initialize': initialize}
        return self.fixture.call_json('/api/preferences', body, user=user)

    def test_initialization_once_and_persistence_on_reload(self):
        self.assertEqual(self.call()[1]['revision'], 0)
        first = self.call({'theme': 'classic', 'sendMode': 'confirm'}, initialize=True)[1]
        self.assertEqual(first['revision'], 1)
        self.assertEqual(self.call({'theme': 'orange'}, initialize=True)[1], first)
        reloaded = PreferenceStore(self.store.directory)
        self.assertEqual(reloaded.get('jontyhuang')['settings']['theme'], 'classic')

    def test_users_are_isolated_and_untrusted_user_is_rejected(self):
        self.fixture.use({'jontyhuang': self.fixture.machine('217'), 'other': self.fixture.machine('218')})
        self.call({'theme': 'orange'})
        self.assertEqual(self.call(user='other')[1]['revision'], 0)
        self.call({'theme': 'classic'}, user='other')
        self.assertEqual(self.call()[1]['settings']['theme'], 'orange')
        self.assertEqual(self.call(user='nobody')[0], 401)
        code, _ = self.fixture.call_json('/api/preferences', {'user': 'other', 'settings': {'theme': 'classic'}})
        self.assertEqual(code, 400)

    def test_invalid_fields_values_and_payloads_do_not_write(self):
        for body in ({}, {'settings': {}}, {'settings': {'theme': 'bad'}}, {'settings': {'arbitrary': 'x'}},
                     {'settings': {'theme': []}}, {'settings': {'theme': 'classic'}, 'initialize': 'yes'},
                     {'settings': {'theme': 'x' * 3000}}):
            with self.subTest(body=str(body)[:70]):
                self.assertEqual(self.fixture.call_json('/api/preferences', body)[0], 400)
        self.assertEqual(self.call()[1]['revision'], 0)

    def test_concurrent_field_patches_merge_and_last_same_field_wins(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.call, [{'theme': 'gemini-dark'}, {'runningSend': 'steer'}]))
        self.assertTrue(all(code == 200 for code, _ in results))
        state = self.call()[1]
        self.assertEqual((state['settings']['theme'], state['settings']['runningSend']), ('gemini-dark', 'steer'))
        self.call({'theme': 'classic'})
        self.call({'theme': 'orange'})
        self.assertEqual(self.call()[1]['settings']['theme'], 'orange')

    def test_concurrent_migration_does_not_replace_winner(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda theme: self.call({'theme': theme}, initialize=True), ['classic', 'orange']))
        self.assertEqual(results[0][1], results[1][1])
        self.assertEqual(self.call()[1]['revision'], 1)

    def test_atomic_write_failure_preserves_saved_values_and_retry(self):
        first = self.call({'theme': 'classic'})[1]
        with patch('user_preferences.os.replace', side_effect=OSError('synthetic disk failure')):
            self.assertEqual(self.call({'theme': 'orange'})[0], 503)
        self.assertEqual(self.call()[1], first)
        self.assertEqual(list(self.store.directory.glob('*.tmp')), [])
        self.assertEqual(self.call({'theme': 'orange'})[0], 200)

    def test_corrupt_disk_is_not_silently_replaced(self):
        self.call({'theme': 'classic'})
        self.store.path('jontyhuang').write_text('{invalid', encoding='utf-8')
        self.assertEqual(self.call()[0], 503)
        self.assertEqual(self.call({'theme': 'orange'})[0], 503)
        self.assertEqual(self.store.path('jontyhuang').read_text(), '{invalid')


if __name__ == '__main__':
    unittest.main()
