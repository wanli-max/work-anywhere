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

    def test_account_avatar_revision_and_explicit_reset(self):
        self.fixture.use({'jontyhuang': self.fixture.machine('217'), 'other': self.fixture.machine('218')})
        route = '/api/preferences/avatar'
        def read(user='jontyhuang'):
            return self.fixture.call_json(route, user=user)
        def save(choice, rev, user='jontyhuang'):
            return self.fixture.call_json(route, dict(expected_user='jontyhuang', revision=rev, choice=choice), user=user)
        self.assertEqual(read()[1]['choice'], None)
        self.assertEqual(read('unknown')[0], 401)
        self.assertEqual(save('tabby', 0, 'other')[0], 409)
        self.assertEqual(save('tabby', 0)[1]['revision'], 1)
        self.assertEqual(save('tabby', 0)[1]['revision'], 1)
        self.assertEqual(save('sun', 0)[0], 409)
        self.assertEqual(read('other')[1]['choice'], None)
        self.assertEqual(self.call()[1]['revision'], 0)
        self.assertEqual(self.store.avatar_response('jontyhuang', known='1')[1],
                         {'user': 'jontyhuang', 'revision': 1, 'unchanged': True})
        self.assertEqual(save('coder', 1)[1]['revision'], 2)
        self.assertEqual(save('panda', 0)[0], 409)
        self.assertEqual(PreferenceStore(self.store.directory).avatar_response('jontyhuang')[1]['choice'], 'coder')
        with patch('user_preferences.os.replace', side_effect=OSError('disk unavailable')):
            self.assertEqual(save('orbit', 2)[0], 503)
        self.assertEqual(read()[1]['revision'], 2)

    def test_avatar_is_limited_to_known_choices_and_square_jpeg_thumbnails(self):
        path = '/api/preferences/avatar'
        for value in ('fake', {}, 'https://example.org/photo.jpg', 'data:image/svg+xml,<svg/>',
                      'data:image/jpeg;base64,/9j/AA==', 'data:image/jpeg;base64,%%%%', 'x' * 100000):
            with self.subTest(value=str(value)[:40]):
                body = dict(expected_user='jontyhuang', revision=0, choice=value)
                self.assertEqual(self.fixture.call_json(path, body)[0], 400)
        self.assertEqual(self.fixture.call_json(path)[1]['revision'], 0)

    def test_initialization_once_and_persistence_on_reload(self):
        self.assertEqual(self.call()[1]['revision'], 0)
        first = self.call({'theme': 'classic', 'sendMode': 'confirm'}, initialize=True)[1]
        self.assertEqual(first['revision'], 1)
        self.assertEqual(self.call({'theme': 'orange'}, initialize=True)[1], first)
        reloaded = PreferenceStore(self.store.directory)
        self.assertEqual(reloaded.get('jontyhuang')['settings']['theme'], 'classic')

    def test_model_defaults_are_optional_scoped_and_resettable(self):
        self.call({'theme': 'classic'})
        first, second = 'model:codex:217', 'model:codex:218'
        self.assertEqual(self.call({first: 'gpt-a', second: 'gpt-b'})[0], 200)
        self.call({'model:gemini:217': 'agy-x', 'model:claude:217': 'opus'})
        saved = PreferenceStore(self.store.directory).get('jontyhuang')['settings']
        self.assertEqual(saved[first], 'gpt-a')
        self.assertEqual(saved['theme'], 'classic')
        for patch in ({first: ['x']}, {first: 'bad\nvalue'}, {first: 'x'*161},
                      {'model:other:217': 'x'}, {'model:codex:../../foo': 'x'}):
            self.assertEqual(self.call(patch)[0], 400)
        saved = self.call({first: ''})[1]['settings']
        self.assertNotIn(first, saved)
        self.assertEqual(saved[second], 'gpt-b')
        self.assertEqual(saved['model:gemini:217'], 'agy-x')

    def test_visible_agents_provider_mode_and_language_sync(self):
        self.call({'theme': 'classic'})
        code, body = self.call({'visibleAgents': 'codex,gemini', 'providerMode': 'multi', 'uiLanguage': 'en'})
        self.assertEqual(code, 200)
        self.assertEqual(body['settings']['visibleAgents'], 'codex,gemini')
        self.assertEqual(body['settings']['providerMode'], 'multi')
        self.assertEqual(body['settings']['uiLanguage'], 'en')
        reloaded = PreferenceStore(self.store.directory).get('jontyhuang')['settings']
        self.assertEqual(reloaded['visibleAgents'], 'codex,gemini')
        for bad in ({'visibleAgents': 'codex,codex'}, {'visibleAgents': 'unknown'}, {'visibleAgents': 'codex,'},
                    {'providerMode': 'both'}, {'uiLanguage': 'fr'}):
            self.assertEqual(self.call(bad)[0], 400)
        cleared = self.call({'visibleAgents': '', 'providerMode': '', 'uiLanguage': ''})[1]['settings']
        self.assertNotIn('visibleAgents', cleared)
        self.assertNotIn('providerMode', cleared)
        self.assertNotIn('uiLanguage', cleared)

    def test_selected_agents_machines_permission_and_thinking_sync(self):
        self.call({'theme': 'classic'})
        patch_ok = {
            'selectedAgents': 'claude,codex,gemini',
            'selectedMachines': '217,218,host/other',
            'defaultPermission': 'ask',
            'thinking:codex:gpt-5.4': 'high',
            'thinking:claude:claude-opus-4-6': 'max',
        }
        code, body = self.call(patch_ok)
        self.assertEqual(code, 200)
        for key, value in patch_ok.items():
            self.assertEqual(body['settings'][key], value)
        reloaded = PreferenceStore(self.store.directory).get('jontyhuang')['settings']
        for key, value in patch_ok.items():
            self.assertEqual(reloaded[key], value)
        for bad in (
            {'selectedAgents': 'codex,codex'},
            {'selectedAgents': 'unknown'},
            {'selectedAgents': 'codex,'},
            {'selectedMachines': '217,217'},
            {'selectedMachines': 'bad machine'},
            {'selectedMachines': '217,'},
            {'selectedMachines': ','.join(f'm{i}' for i in range(51))},
            {'defaultPermission': 'root'},
            {'thinking:other:gpt-5': 'high'},
            {'thinking:codex:gpt-5': 'turbo'},
            {'thinking:codex:bad model': 'high'},
        ):
            with self.subTest(bad=bad):
                self.assertEqual(self.call(bad)[0], 400)
        cleared = self.call({k: '' for k in patch_ok})[1]['settings']
        for key in patch_ok:
            self.assertNotIn(key, cleared)

    def test_origin_and_deep_json_rejected(self):
        # Reject foreign Origin on POST and deeply nested JSON without 500.
        req_url = f'http://127.0.0.1:{self.fixture.api.server_port}/api/preferences'
        import urllib.request, urllib.error
        bad_origin = urllib.request.Request(
            req_url, data=json.dumps({'settings': {'theme': 'classic'}}).encode(),
            headers={'Content-Type': 'application/json', 'Origin': 'https://evil.example', 'X-WorkAnywhere-User': 'jontyhuang'})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(bad_origin)
        self.assertEqual(ctx.exception.code, 403)
        deep = urllib.request.Request(
            req_url, data=('[' * 1020 + ']' * 1020).encode(),
            headers={'Content-Type': 'application/json', 'X-WorkAnywhere-User': 'jontyhuang'})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(deep)
        self.assertEqual(ctx.exception.code, 400)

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


def browser_fixture():
    from http.cookies import SimpleCookie
    import os
    import tempfile
    from test_api_machines import MachineRoutingTests
    case = MachineRoutingTests()
    with tempfile.TemporaryDirectory(prefix='workanywhere-preferences-browser-') as home:
        with patch.dict(os.environ, VOICEIDE_SESSIONS=str(Path(home) / 'sessions.sqlite3')):
            case.setUp()
        try:
            case.use({'jontyhuang': {'machines': [case.machine('217'), case.machine('218')]}, 'bob': case.machine('218')})
            for target in (case.b217, case.b218):
                original = target.server.RequestHandlerClass
                class MetadataHandler(original):
                    def do_GET(self, desktop_ui=target.name == '218'):
                        if self.path == '/models':
                            body = json.dumps({'models': [{'provider': tool, 'id': tool + '-test', 'name': tool + ' test'}
                                                          for tool in ('codex', 'claude', 'gemini')]}).encode()
                            self.send_response(200)
                            self.send_header('Content-Type', 'application/json')
                            self.send_header('Content-Length', str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)
                        elif self.path == '/projects':
                            body = json.dumps({'provider': 'multi', 'desktop_ui': desktop_ui, 'device': 'Synthetic bridge',
                                'providers': [{'id': 'claude', 'ready': True}], 'projects': []}).encode()
                            self.send_response(200)
                            self.send_header('Content-Type', 'application/json')
                            self.send_header('Content-Length', str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)
                        else:
                            super().do_GET()
                target.server.RequestHandlerClass = MetadataHandler
            base = case.app.Handler
            class LabHandler(base):
                def workspace(self):
                    # Simulate the edge proxy's identity using test sessions only.
                    cookies = SimpleCookie(self.headers.get('Cookie', ''))
                    token = cookies['lab-session'].value if 'lab-session' in cookies else None
                    user = self.session_store.user(token)
                    entry = self.lookup_workspace(user) if user else None
                    return (user, entry) if entry is not None else None
                def log_message(self, *args):
                    pass
            case.api.RequestHandlerClass = LabHandler
            LabHandler.allowed_origin = f'http://127.0.0.1:{case.api.server_port}'
            LabHandler.allowed_sidebar_origin = LabHandler.allowed_origin
            tokens = {user: LabHandler.session_store.create(user, False) for user in ('jontyhuang', 'bob')}
            print(json.dumps({'port': case.api.server_port, 'sessions': tokens}), flush=True)
            for line in sys.stdin:
                command = json.loads(line)
                if command['op'] == 'stop':
                    break
                if command['op'] == 'reload-store':
                    LabHandler.preference_store = PreferenceStore(LabHandler.preference_store.directory)
                print(json.dumps({user: LabHandler.preference_store.get(user) for user in tokens}), flush=True)
        finally:
            case.tearDown()


if __name__ == '__main__':
    if '--browser-fixture' in sys.argv: browser_fixture()
    else: unittest.main()
