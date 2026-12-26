import os
import sys
import json
from unittest.mock import patch
from pathlib import Path
import tempfile
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services' / 'bridge'))
from file_preview import MAX_BYTES, PreviewError, normalize_path, preview_file, normalize_markdown_links, normalize_message_links


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        # Never inherit a developer's real per-device preview grants.
        home = patch('file_preview.Path.home', return_value=Path(self.temp.name))
        home.start()
        self.addCleanup(home.stop)
        self.root = Path(self.temp.name) / 'project'
        self.root.mkdir()
        self.file = self.root / '笔记.md'
        self.file.write_bytes('# 标题\n正文'.encode('utf-8-sig'))

    def denied(self, path, status):
        with self.assertRaises(PreviewError) as result:
            preview_file(path, self.root)
        self.assertEqual(result.exception.status, status)

    def test_relative_absolute_and_file_uri(self):
        for path in ('笔记.md', str(self.file), self.file.as_uri(), str(self.file) + ':12', str(self.file) + '#L12'):
            with self.subTest(path=path):
                data = preview_file(path, self.root)
                self.assertEqual(data['text'], '# 标题\n正文')
                self.assertTrue(data['markdown'])

    def test_linux_path_normalization_without_assuming_windows_drive(self):
        with patch('file_preview.os.name', 'posix'):
            for value, expected in [('/srv/my project/中文.txt', '/srv/my project/中文.txt'),
                                    ('notes/report.txt:7', 'notes/report.txt'),
                                    ('file:///srv/my%20project/%E4%B8%AD%E6%96%87.txt#L9', '/srv/my project/中文.txt')]:
                with self.subTest(value=value):
                    self.assertEqual(normalize_path(value), expected)
            with self.assertRaises(PreviewError) as error:
                normalize_path('E:/windows-only.txt')
            self.assertEqual(error.exception.status, 400)

    @unittest.skipUnless(os.name == 'nt', 'Windows path formats')
    def test_windows_paths(self):
        for path in ('/' + self.file.as_posix(), '\\\\?\\' + str(self.file)):
            self.assertEqual(preview_file(path, self.root)['name'], self.file.name)

    def test_traversal_and_secret_paths(self):
        outside = self.root.parent / 'outside.md'
        outside.write_text('outside')
        self.denied('../outside.md', 403)
        self.denied(str(outside), 403)
        secret = self.root / '.codex'
        secret.mkdir()
        (secret / 'auth.json').write_text('{}')
        self.denied('.codex/auth.json', 403)
        (self.root / 'registration.private.json').write_text('{}')
        self.denied('registration.private.json', 403)

    def test_symlink_escape(self):
        outside = self.root.parent / 'outside.md'
        outside.write_text('outside')
        try:
            (self.root / 'escape.md').symlink_to(outside)
        except OSError:
            self.skipTest('Symlink creation not permitted')
        self.denied('escape.md', 403)

    @unittest.skipUnless(os.name == 'nt', 'Windows directory junction')
    def test_windows_junction_escape_uses_real_target_boundary(self):
        import subprocess
        outside = self.root.parent / 'junction-outside'
        outside.mkdir()
        (outside / 'notes.md').write_text('not authorized')
        link = self.root / 'junction'
        result = subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(outside)], capture_output=True)
        if result.returncode:
            self.skipTest('Directory junction creation unavailable: ' + result.stderr.decode(errors='replace'))
        try:
            self.denied(str(link / 'notes.md'), 403)
            self.assertTrue((outside / 'notes.md').exists())
        finally:
            link.rmdir()

    def test_missing_binary_size_and_encoding(self):
        self.denied('missing.md', 404)
        self.file.write_bytes(b'\x00bad')
        self.denied(str(self.file), 415)
        self.file.write_bytes(b'\xff')
        self.denied(str(self.file), 415)
        self.file.write_bytes(b'a' * (MAX_BYTES + 1))
        self.denied(str(self.file), 413)
        self.denied('https://example.com/test.md', 400)
        self.denied('file://server/share/test.md', 403)

    def test_explicit_migrated_project_grant_and_ignored_file(self):
        other = self.root.parent / 'new project 中文'
        notes = other / 'ignore_docs'
        notes.mkdir(parents=True)
        target = notes / 'GOAL.md'
        target.write_text('# goal', encoding='utf-8')
        with patch('file_preview.configured_preview_roots', return_value=[]):
            self.denied(str(target), 403)
        result = preview_file(str(target), self.root, allowed_roots=[other])
        self.assertEqual(result['text'], '# goal')
        self.assertEqual(preview_file(target.as_uri(), self.root, allowed_roots=[other])['name'], 'GOAL.md')
        with self.assertRaises(PreviewError) as error:
            preview_file('../new project 中文/ignore_docs/GOAL.md', self.root, allowed_roots=[other])
        self.assertEqual(error.exception.status, 403)
        sibling = self.root.parent / 'unapproved.md'
        sibling.write_text('no')
        with self.assertRaises(PreviewError) as error:
            preview_file(str(sibling), self.root, allowed_roots=[other])
        self.assertEqual(error.exception.status, 403)
        secret = other / '.ssh'
        secret.mkdir()
        (secret / 'notes.md').write_text('no')
        with self.assertRaises(PreviewError) as error:
            preview_file(str(secret / 'notes.md'), self.root, allowed_roots=[other])
        self.assertEqual(error.exception.status, 403)

    @unittest.skipIf(os.name == 'nt', 'Unix project symlinks')
    def test_project_file_requires_exact_project_reference_and_resolved_target(self):
        from forward_export import read_link
        storage = self.root.parent / 'storage'
        storage.mkdir()
        original = storage / 'README.md'
        original.write_bytes(b'original')
        (storage / 'other.md').write_bytes(b'other')
        other = self.root.parent / 'other'
        other.mkdir()
        for base in [self.root, other]:
            (base / 'outputs').symlink_to(storage, target_is_directory=True)
        name = 'outputs/README.md'
        self.denied(name, 403)
        config = self.root.parent / '.config/voice-ide/file-preview-roots.json'
        config.parent.mkdir(parents=True)
        entry = dict(project=str(self.root.resolve()), path=name, target=str(original.resolve()))
        config.write_text(json.dumps(dict(roots=[], project_files=[entry])))
        for value in (name, './'+name, str(self.root / name), (self.root / name).as_uri()):
            self.assertEqual(preview_file(value, self.root)['text'], 'original')
            self.assertEqual(read_link(value, self.root, None, MAX_BYTES, preview_request=True)[1], b'original')
        for value in ('outputs/other.md', '../storage/README.md', 'outputs/../storage/README.md', str(original)):
            self.denied(value, 403)
        with self.assertRaises(PreviewError):
            preview_file(name, other)
        with self.assertRaises(PreviewError):
            preview_file(name, self.root, allowed_roots=[])
        with self.assertRaises(PreviewError):
            read_link(name, self.root, None, MAX_BYTES)  # no export authorization
        original.unlink()
        original.symlink_to(storage / 'other.md')
        self.denied(name, 403)
        original.unlink()
        original.write_bytes(b'original')
        config.unlink()
        self.denied(name, 403)

    def test_grant_config_is_reloaded_and_can_be_revoked(self):
        other = self.root.parent / 'new-project'
        other.mkdir()
        target = other / 'GOAL.md'
        target.write_text('target')
        config = self.root.parent / '.config' / 'voice-ide' / 'file-preview-roots.json'
        config.parent.mkdir(parents=True)
        with patch('file_preview.Path.home', return_value=self.root.parent):
            self.denied(str(target), 403)
            config.write_text(json.dumps({'roots': [str(other)]}))
            self.assertEqual(preview_file(str(target), self.root)['text'], 'target')
            config.write_text('{bad')
            self.denied(str(target), 503)
            config.write_text(json.dumps({'roots': []}))
            self.denied(str(target), 403)

    def test_desktop_endpoint_reads_authorized_file_and_rejects_unknown_thread(self):
        import desktop_bridge as bridge
        import threading
        import urllib.request
        import urllib.error
        from urllib.parse import urlencode
        from http.server import ThreadingHTTPServer
        token = self.root / 'token'
        token.write_text('test-token')
        tid = '11111111-1111-1111-1111-111111111111'
        other = self.root.parent / 'authorized'
        other.mkdir()
        target = other / 'GOAL.md'
        target.write_text('# actual content', encoding='utf-8')
        with patch.object(bridge, 'TOKEN_FILE', token), \
             patch.object(bridge, 'visible_thread', side_effect=lambda value: {'cwd': str(self.root)} if value == tid else None), \
             patch.object(bridge, 'project_roots', return_value=[{'root': str(self.root)}]), \
             patch('file_preview.configured_preview_roots', return_value=[str(other)]):
            server = ThreadingHTTPServer(('127.0.0.1', 0), bridge.Handler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                endpoint = 'http://127.0.0.1:' + str(server.server_address[1]) + '/threads/'
                headers = {'X-Voiceide-Bridge-Token': 'test-token'}
                req = urllib.request.Request(endpoint + tid + '/file?' + urlencode({'path': str(target)}), headers=headers)
                with urllib.request.urlopen(req) as response:
                    self.assertEqual(json.load(response)['text'], '# actual content')
                # Histories must normalize Windows backslashes/spaces before
                # markdown-it consumes them; an unused helper is insufficient.
                text = r'[GOAL](E:\my project\ignore_docs\GOAL.md)'
                with patch.object(bridge, 'history', return_value={'messages': [{'role': 'assistant', 'text': text}]}):
                    req = urllib.request.Request(endpoint + tid, headers=headers)
                    with urllib.request.urlopen(req) as response:
                        message = json.load(response)['messages'][0]['text']
                    self.assertEqual(message, '[GOAL](E:/my%20project/ignore_docs/GOAL.md)')
                req = urllib.request.Request(endpoint + '22222222-2222-2222-2222-222222222222/file?' + urlencode({'path': str(target)}), headers=headers)
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(req)
                self.assertEqual(error.exception.code, 404)
            finally:
                server.shutdown()
                server.server_close()

    def test_invalid_session_directory_differs_from_missing_file(self):
        for cwd in (None, '', self.root / 'missing-directory', self.file):
            with self.subTest(cwd=cwd), self.assertRaises(PreviewError) as error:
                preview_file(str(self.file), cwd)
            self.assertEqual(error.exception.status, 409)
        self.denied('missing.md', 404)

    def test_spaced_windows_and_linux_links(self):
        self.assertEqual(normalize_markdown_links('[MD](F:/OneDrive - University/my notes.md)'),
                         '[MD](F:/OneDrive%20-%20University/my%20notes.md)')
        self.assertEqual(normalize_markdown_links('[MD](/srv/my project/notes (final).md)'),
                         '[MD](/srv/my%20project/notes%20%28final%29.md)')
        self.assertEqual(normalize_markdown_links(r'[MD](C:\notes\my file.md:12)'),
                         '[MD](C:/notes/my%20file.md:12)')

    def test_supported_text_extensions_use_the_same_link_normalization(self):
        for suffix in ('.txt', '.py', '.json', '.csv', '.ps1', '.markdown'):
            with self.subTest(suffix=suffix):
                value = '[file](C:\\my project\\notes' + suffix + ':7)'
                self.assertEqual(normalize_markdown_links(value), '[file](C:/my%20project/notes' + suffix + ':7)')

    def test_preserve_web_code_and_user_text(self):
        text = '[web](https://example.com/my file.md)\n`[code](/my file.md)`\n```md\n[x](/my file.md)\n```'
        self.assertEqual(normalize_markdown_links(text), text)
        data = {'messages': [{'role': 'user', 'text': '[MD](/my file.md)'},
                             {'role': 'assistant', 'text': '[MD](/my file.md)'}]}
        out = normalize_message_links(data)
        self.assertEqual(out['messages'][0]['text'], data['messages'][0]['text'])
        self.assertEqual(out['messages'][1]['text'], '[MD](/my%20file.md)')
        self.assertEqual(data['messages'][1]['text'], '[MD](/my file.md)')

    def test_gemini_artifact_roots_scopes_to_own_conversation_and_blocks_system_logs(self):
        from file_preview import gemini_artifact_roots, MAX_BYTES
        from forward_export import read_link
        fake_home = self.root.parent / 'fake-home'
        own_id = '498b5bc7-a242-490b-9ae2-b23dd5772f9c'
        other_id = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
        own_dir = fake_home / '.gemini' / 'antigravity-cli' / 'brain' / own_id
        other_dir = fake_home / '.gemini' / 'antigravity-cli' / 'brain' / other_id
        sys_dir = own_dir / '.system_generated' / 'logs'
        sys_dir.mkdir(parents=True)
        other_dir.mkdir(parents=True)
        artifact = own_dir / 'report.md'
        artifact.write_text('# Artifact OK')
        transcript = sys_dir / 'transcript.jsonl'
        transcript.write_text('{"secret":true}\n')
        other_artifact = other_dir / 'other.md'
        other_artifact.write_text('# Other secret')
        outside = fake_home / 'outside.md'
        outside.write_text('outside')
        escaped = own_dir / 'escape.md'
        escaped.symlink_to(outside)

        extras = gemini_artifact_roots(own_id, home=fake_home)
        self.assertEqual(len(extras), 1)
        self.assertEqual(gemini_artifact_roots('../' + own_id, home=fake_home), ())
        self.assertEqual(gemini_artifact_roots(own_id, home=fake_home, store='../other'), ())
        with patch('file_preview.Path.home', return_value=fake_home):
            # Own conversation artifact succeeds for preview_file and preview read_link.
            self.assertEqual(preview_file(str(artifact), self.root, extra_roots=extras)['text'], '# Artifact OK')
            self.assertEqual(read_link(str(artifact), self.root, None, MAX_BYTES, preview_request=True, extra_roots=extras)[1], b'# Artifact OK')
            # Internal .system_generated logs, sibling conversation, outside symlink, and frozen export remain blocked.
            for forbidden in (transcript, other_artifact, escaped):
                with self.assertRaises(PreviewError) as err:
                    preview_file(str(forbidden), self.root, extra_roots=extras)
                self.assertEqual(err.exception.status, 403)
            with self.assertRaises(PreviewError) as err:
                preview_file(str(artifact), self.root, allowed_roots=[], extra_roots=extras)
            self.assertEqual(err.exception.status, 403)
            with self.assertRaises(PreviewError) as err:
                read_link(str(artifact), self.root, None, MAX_BYTES, preview_request=False, extra_roots=extras)
            self.assertEqual(err.exception.status, 403)


if __name__ == '__main__':
    unittest.main()
