"""Actual isolated history HTTP failures; no native CLI or production data."""
import json
import sqlite3
import unittest
from unittest.mock import patch
import test_desktop_structured_attachments as fixture
from reply_identity import ReplyIdentityStore

b, THREAD = fixture.bridge, fixture.THREAD


class HistoryFailureTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixture.DesktopAssetTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.fx.turns = [{'id': 'turn', 'status': 'completed', 'completedAt': 1,
                         'items': [{'id': 'input', 'type': 'userMessage',
                                    'content': [{'type': 'text', 'text': 'original input'}]},
                                   {'id': 'answer', 'type': 'agentMessage', 'text': 'original answer'}]}]
        item = patch.object(b, 'reply_identity_store', return_value=ReplyIdentityStore(self.fx.root / 'receipts'))
        item.start()
        self.addCleanup(item.stop)

    def read(self, token='test-token'):
        code, body, _ = self.fx.call('/threads/' + THREAD + '?limit=2', token=token)
        return code, json.loads(body)

    def test_project_names_fall_back_only_when_native_name_is_empty(self):
        home = self.fx.root
        registered = home / 'registered'
        fallback = home / 'fallback'
        registered.mkdir()
        fallback.mkdir()
        db = sqlite3.connect(home / 'state_5.sqlite')
        try:
            db.executescript("""
                CREATE TABLE projects (id, name, position);
                CREATE TABLE project_roots (project_id, path, position);
                INSERT INTO projects VALUES ('a', 'Native title', 0), ('b', '   ', 1);
            """)
            db.executemany('INSERT INTO project_roots VALUES (?, ?, 0)',
                           [('a', str(registered)), ('b', str(fallback))])
            db.commit()
        finally:
            db.close()
        with (patch.object(b, 'CODEX_HOME', home), patch.object(b, 'HOME', home),
              patch.object(b, 'CHAT_ROOT', home / 'absent'), patch.object(b, '_load_custom_projects', return_value=[])):
            self.assertEqual([project['name'] for project in b.project_roots()], ['Native title', 'fallback'])

    def test_snapshot_combines_registered_roots_without_rewriting_thread_cwd(self):
        roots = [self.fx.root / str(i) for i in range(4)]
        for root in roots:
            root.mkdir()
        projects = [{'id': owner, 'native_project_id': owner, 'name': 'Shared title', 'root': str(root)}
                    for owner, root in zip(('registered', 'registered', 'registered', 'other'), roots)]
        rows = [{'id': str(i), 'name': str(i), 'cwd': str(root), 'native_project_id': project['id']}
                for i, (root, project) in enumerate(zip(roots, projects))]
        with (patch.object(b, 'project_roots', return_value=projects),
              patch.object(b, '_codex_thread_metadata', return_value=[*rows, rows[0]]),
              patch.object(b.subprocess, 'run', side_effect=OSError),
              patch.object(b, 'apply_recorded_runtime'), patch.object(b, 'gemini_ready', return_value=False),
              patch.object(b.codex_native, 'read_goals_sqlite', return_value={})):
            grouped = b.threads_snapshot(include_cwd=True)['projects']
        self.assertEqual([group['id'] for group in grouped], ['registered', 'other'])
        self.assertEqual([[thread['id'] for thread in group['threads']] for group in grouped], [['0', '1', '2'], ['3']])
        self.assertEqual(grouped[0]['roots'], list(map(str, roots[:3])))
        self.assertEqual([thread['cwd'] for thread in grouped[0]['threads']], list(map(str, roots[:3])))

    def test_native_catalog_keeps_local_sessions_when_list_rpc_times_out(self):
        home = self.fx.root
        db = sqlite3.connect(home / 'state_5.sqlite')
        try:
            db.execute('CREATE TABLE threads (id, name, title, cwd, updated_at, model, source, archived, project_id)')
            db.executemany('INSERT INTO threads VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?)', [
                ('new', 'Latest session', '', str(home), 3, 'vscode', 0, 'registered'),
                ('old', 'Archived', '', str(home), 2, 'vscode', 1, 'registered'),
                ('agent', 'Internal', '', str(home), 1, 'subagent', 0, 'registered'),
            ])
            db.commit()
        finally:
            db.close()
        failure = b.codex_native.CodexRpcError('list unavailable')
        with (patch.object(b, 'CODEX_HOME', home), patch.object(b, 'THREAD_METADATA_READER', None),
              patch.object(b, 'rpc', side_effect=failure)):
            rows = list(b._codex_thread_metadata())
            self.assertEqual([(row['id'], row['native_project_id']) for row in rows], [('new', 'registered')])
            (home / 'state_5.sqlite').unlink()
            with self.assertRaises(b.codex_native.CodexRpcError):
                list(b._codex_thread_metadata())

    def test_attachment_index_failure_keeps_body_and_recovery_clears_warning(self):
        store = b.asset_store()
        with patch.object(store, 'enrich_delivery', side_effect=sqlite3.OperationalError('private DB path')), \
                patch.object(b, 'asset_store', return_value=store):
            code, data = self.read()
        self.assertEqual(code, 200)
        self.assertEqual([m['text'] for m in data['messages'] if m['role'] != 'system'],
                         ['original input', 'original answer'])
        self.assertTrue(data['attachment_warning'])
        self.assertNotIn('private DB path', json.dumps(data))
        self.assertFalse(any(k.startswith('_bridge_') for m in data['messages'] for k in m))
        self.assertNotIn('attachment_warning', self.read()[1])

    def test_legacy_index_failure_does_not_hide_native_body(self):
        with patch.object(b.legacy_images, 'bind_turn', side_effect=sqlite3.OperationalError('offline')):
            code, data = self.read()
        self.assertEqual(code, 200)
        self.assertTrue(data['attachment_warning'])
        self.assertIn('original answer', [m['text'] for m in data['messages']])

    def test_attachment_failure_preserves_verified_public_body_not_private_receipt(self):
        identity = ReplyIdentityStore(self.fx.root / 'receipts')
        wire = identity.prepare('a' * 32, None, 'public body', 'private model body')
        identity.confirm('a' * 32, THREAD)
        self.fx.turns[0]['items'][0]['content'][0]['text'] = wire
        store = b.asset_store()
        with patch.object(store, 'enrich_delivery', side_effect=sqlite3.OperationalError('offline')), \
                patch.object(b, 'asset_store', return_value=store), \
                patch.object(b, 'reply_identity_store', return_value=identity):
            code, data = self.read()
        self.assertEqual(code, 200)
        self.assertIn('public body', [m['text'] for m in data['messages']])
        self.assertNotIn('private model body', json.dumps(data))
        self.assertNotIn('work_anywhere_delivery', json.dumps(data))

    def test_unverified_created_attachment_prompt_stays_closed_when_index_fails(self):
        self.fx.turns[0]['items'][0]['content'][0]['text'] = (
            'original input\n\n[Work Anywhere 图片附件]\nprivate/local/path.png')
        store = b.asset_store()
        with patch.object(store, 'enrich_delivery', side_effect=sqlite3.OperationalError('offline')), \
                patch.object(b, 'asset_store', return_value=store):
            code, data = self.read()
        self.assertEqual(code, 503)
        self.assertNotIn('messages', data)
        self.assertNotIn('private/local/path.png', json.dumps(data))

    def test_native_failure_is_not_reported_as_attachment_failure(self):
        with patch.object(b, 'rpc', side_effect=b.codex_native.CodexRpcError('private startup path')):
            code, data = self.read()
        self.assertEqual(code, 502)
        self.assertEqual(data['code'], 'codex_history_unavailable')
        self.assertNotIn('private startup path', json.dumps(data))

    def test_startup_failure_has_its_own_http_code(self):
        with patch.object(b, 'rpc', side_effect=b.codex_native.CodexStartupError('private startup path')):
            code, data = self.read()
        self.assertEqual(code, 503)
        self.assertEqual(data['code'], 'codex_startup_unavailable')
        self.assertNotIn('private startup path', json.dumps(data))

    def test_identity_failure_stays_closed(self):
        identity = ReplyIdentityStore(self.fx.root / 'receipts')
        with patch.object(identity, 'enrich', side_effect=sqlite3.OperationalError('private identity path')), \
                patch.object(b, 'reply_identity_store', return_value=identity):
            code, data = self.read()
        self.assertEqual(code, 503)
        self.assertEqual(data['code'], 'history_identity_unavailable')
        self.assertNotIn('messages', data)
        self.assertNotIn('private identity path', json.dumps(data))

    def test_unauthenticated_history_stays_rejected(self):
        with patch.object(b, 'rpc') as rpc:
            code, _ = self.read(token='wrong')
        self.assertEqual(code, 403)
        rpc.assert_not_called()


if __name__ == '__main__':
    unittest.main()
