from contextlib import closing
"""Native history receipt tests with temporary stores; no CLI/model execution."""
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
import test_claude_bridge as fixture
from test_attachment_store import image, PNG

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services/bridge'))
import native_sessions as native
from image_attachments import attachment_client_id, attachment_message_id


class CodexAttachmentIdentityTests(unittest.TestCase):
    def test_native_start_and_receipt_preserve_image_and_original_body(self):
        f = fixture.BridgeTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        b = f.bridge
        b.MULTI = True
        with b.LOCK, patch.object(native, 'codex_attachment_ids_available', return_value=True):
            accepted = b.submit(None, {'text': '', 'confirmed': True, 'images': [image()]},
                                {'provider': 'codex', 'root': str(b.ROOT)})
        job = b.STATE['jobs'][accepted['job_id']]
        subscriber = b.subscribe_events(accepted['thread_id'])
        self.addCleanup(b.unsubscribe_events, subscriber)
        def replies(msg):
            method = msg.get('method')
            if method == 'initialize':
                return [{'id': 1, 'result': {}}]
            if method == 'thread/start':
                return [{'id': 2, 'result': {'thread': {'id': 'native-thread'}}}]
            if method == 'turn/start':
                return [{'id': 3, 'result': {'turn': {'id': 'turn'}}},
                        {'method': 'item/completed', 'params': {'threadId': 'native-thread', 'item': {
                            'id': 'arbitrary-native-item', 'type': 'userMessage', 'clientId': msg['params']['clientUserMessageId']}}},
                        {'method': 'turn/completed', 'params': {'turn': {'id': 'turn', 'status': 'completed'}}}, None]
            return []
        Process, written = f._scripted_process(replies)
        with patch.object(native, 'codex_binary', return_value='synthetic-codex'), patch.object(b.subprocess, 'Popen', side_effect=lambda *a, **k: Process()):
            b.execute(job)
        self.assertEqual(job['status'], 'completed', job.get('error'))
        params = next(m['params'] for m in written if m.get('method') == 'turn/start')
        self.assertEqual(params['clientUserMessageId'], attachment_client_id(job['id']))
        local = next(i for i in params['input'] if i['type'] == 'localImage')
        self.assertEqual(Path(local['path']).read_bytes(), PNG)
        events = [p for k, p in subscriber.drain(0.1) if k == 'stream' and p.get('attachments')]
        self.assertTrue(events)
        self.assertEqual(events[-1]['id'], job['id'] + ':user')
        self.assertEqual(events[-1]['text'], '')
        self.assertEqual(events[-1]['attachments'], accepted['attachments'])
        # Raw native history is resolved through the persistent asset index, not text/path guessing.
        rows = native._parse_codex_tail_lines([(0, json.dumps({'type': 'event_msg', 'payload': {
            'type': 'user_message', 'message': '', 'client_id': params['clientUserMessageId']}}))], 'native-thread')
        restored = b.asset_store().enrich(accepted['thread_id'], rows)
        self.assertEqual(restored[0]['attachments'], accepted['attachments'])
        self.assertEqual(restored[0]['text'], '')

    def test_capability_requires_start_and_steer_schema_support(self):
        def generated(command, **kwargs):
            root = Path(command[-1]) / 'v2'
            root.mkdir()
            for name in ('TurnStartParams', 'TurnSteerParams'):
                (root / (name + '.json')).write_text(json.dumps({'properties': {
                    'clientUserMessageId': {}} if name in supported else {}}), encoding='utf-8')
        for index, supported in enumerate([{'TurnStartParams'}, {'TurnStartParams', 'TurnSteerParams'}]):
            with patch.object(native.subprocess, 'run', side_effect=generated):
                self.assertEqual(native._has_attachment_client_ids('synthetic', index), len(supported) == 2)
        native._has_attachment_client_ids.cache_clear()

    def test_unsupported_native_version_rejects_before_creating_job(self):
        f = fixture.BridgeTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        b = f.bridge
        b.MULTI = True
        with patch.object(native, 'codex_attachment_ids_available', return_value=False):
            with self.assertRaisesRegex(ValueError, '尚未发送'):
                b.submit(None, {'text': '', 'confirmed': True, 'images': [image()]},
                         {'provider': 'codex', 'root': str(b.ROOT)})
        self.assertFalse(b.STATE['jobs'])

    def test_namespace_does_not_guess_unrelated_receipts(self):
        for value in (None, '', 'a' * 32, 'workanywhere-attachment:../file',
                      'workanywhere-attachment:' + 'x' * 32):
            self.assertIsNone(attachment_message_id(value))
        job = 'a' * 32
        steer = '11111111-2222-3333-4444-555555555555'
        self.assertEqual(attachment_message_id(attachment_client_id(job)), job + ':user')
        self.assertEqual(attachment_message_id(attachment_client_id(steer)), steer)

    def test_rollout_and_incremental_preserve_empty_and_same_caption_images(self):
        ids = ['a' * 32, 'b' * 32, '11111111-2222-3333-4444-555555555555']
        rows = [{'type': 'event_msg', 'payload': {'type': 'user_message',
                 'message': text, 'client_id': attachment_client_id(mid)}}
                for mid, text in zip(ids, ['', 'same caption', 'same caption'])]
        # Unknown clients cannot turn an otherwise empty record into a message.
        rows.append({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': '', 'client_id': 'unrelated'}})
        lines = [json.dumps(row) + '\n' for row in rows]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'rollout.jsonl'
            path.write_text(''.join(lines), encoding='utf-8')
            full = native.codex_rollout(path, 'synthetic-thread')
            tail = native._parse_codex_tail_lines(enumerate(lines), 'synthetic-thread')
        expected = [(ids[0] + ':user', ''), (ids[1] + ':user', 'same caption'), (ids[2], 'same caption')]
        self.assertEqual([(r['id'], r['text']) for r in full], expected)
        self.assertEqual([(r['id'], r['text']) for r in tail], expected)

    def test_sqlite_full_and_incremental_keep_canonical_identity(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(native, 'HOME', Path(folder)):
            path = Path(folder) / '.codex/thread_history_1.sqlite'
            path.parent.mkdir()
            with closing(sqlite3.connect(path)) as db:
                db.execute('CREATE TABLE thread_items(thread_id TEXT, turn_id TEXT, rollout_ordinal INTEGER, item_json TEXT)')
                db.execute('CREATE TABLE thread_turns(thread_id TEXT, turn_id TEXT, rollout_ordinal INTEGER, status TEXT, completed_at INTEGER)')
                db.execute('INSERT INTO thread_turns VALUES (?, ?, 0, ?, NULL)', ('thread', 'turn', 'inProgress'))
                db.commit()
            item = {'provider': 'codex', 'native_id': 'thread', 'id': 'thread'}
            state = {}
            native.tail_native(item, state)
            row = {'id': 'native-unrelated-id', 'type': 'userMessage', 'content': [],
                   'clientId': attachment_client_id('c' * 32)}
            with closing(sqlite3.connect(path)) as db:
                db.execute('INSERT INTO thread_items VALUES (?, ?, 1, ?)', ('thread', 'turn', json.dumps(row)))
                db.commit()
            # WSL/DrvFS can coalesce the create/write timestamps within one tick.
            stamp = path.stat()
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))
            full = native._read_history(item)
            tail, reset = native.tail_native(item, state)
            self.assertFalse(reset)
            self.assertEqual([(r['id'], r['text']) for r in full], [('c' * 32 + ':user', '')])
            self.assertEqual([(r['id'], r['text']) for r in tail], [('c' * 32 + ':user', '')])


if __name__ == '__main__':
    unittest.main()
