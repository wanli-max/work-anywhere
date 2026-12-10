"""Private forward copies and durable exactly-once user success accounting."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services/api'))
from forward_store import ForwardStore, ForwardError, MAX_BYTES


def asset(identifier='a' * 32, name='同名 文件.dat', raw=b'original bytes', kind='file'):
    return ({'id': identifier, 'name': name, 'kind': kind,
             'mime_type': 'application/octet-stream' if kind == 'file' else 'image/png',
             'size': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}, raw)


class ForwardStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name); self.store = ForwardStore(self.root / 'forward')
        self.now = time.time()

    def draft(self, assets=None, text='保留原始正文', issues=None):
        assets = assets if assets is not None else [asset(), asset('b' * 32, raw=b'other bytes')]
        issues = issues or []
        refs = [metadata['id'] for metadata, _ in assets] + [issue['id'] for issue in issues]
        package = {'version': 1, 'source_thread_id': '11111111-1111-4111-a111-111111111111',
                   'source_machine_id': 'sender-device', 'source_title': '合成会话',
                   'messages': [{'id': 'message-1', 'role': 'user', 'text': text, 'attachments': refs},
                                {'id': 'message-2', 'role': 'assistant', 'text': '第二条', 'attachments': refs[:1]}],
                   'issues': issues}
        package['private_adapter_data'] = 'must not leave source'
        package['messages'][0]['private_native_prompt'] = 'must not enter recipient text'
        return self.store.create_draft('alice', uuid.uuid4().hex, {'message_ids': ['message-1', 'message-2']}, package, assets)

    def test_cleanup_waits_for_forward_copy_and_preserves_live_recipient_assets(self):
        draft=self.draft()
        old=self.draft()
        with self.store._db(write=True) as db:
            db.execute('UPDATE drafts SET expires=? WHERE id=?',(self.now-1,old['id']))
        entered=threading.Event();release=threading.Event();cleanup_started=threading.Event()
        original=self.store._update_stats
        connect=sqlite3.connect;cleanup_thread=[None]
        def traced_connect(*args,**kwargs):
            db=connect(*args,**kwargs)
            if threading.get_ident()==cleanup_thread[0]:
                db.set_trace_callback(lambda sql: cleanup_started.set() if sql=='BEGIN IMMEDIATE' else None)
            return db
        def hold(*args,**kwargs):
            original(*args,**kwargs)
            entered.set()
            if not release.wait(5):raise AssertionError('copy release timed out')
        def cleanup():
            cleanup_thread[0]=threading.get_ident()
            ForwardStore(self.store.directory).cleanup(now=self.now+1)
        operation=uuid.uuid4().hex
        with ThreadPoolExecutor(max_workers=2) as pool:
            with patch.object(self.store,'_update_stats',side_effect=hold), patch('forward_store.sqlite3.connect',side_effect=traced_connect):
                sending=pool.submit(self.store.send_draft,'alice','bob',operation,draft['id'],now=self.now)
                try:
                    self.assertTrue(entered.wait(5))
                    cleaning=pool.submit(cleanup)
                    self.assertTrue(cleanup_started.wait(5))
                    self.assertFalse(sending.done())
                finally:release.set()
                message,created=sending.result(timeout=10)
                cleaning.result(timeout=10)
        self.assertTrue(created)
        restarted=ForwardStore(self.store.directory)
        for meta,expected in zip(message['forward_package']['assets'],(b'original bytes',b'other bytes')):
            self.assertEqual(restarted.asset('bob','message',message['id'],meta['id'],now=self.now+1)[1],expected)
            for user in ('alice','carol'):
                with self.assertRaises(ForwardError):restarted.asset(user,'message',message['id'],meta['id'],now=self.now+1)
        replay,created=restarted.send_draft('alice','bob',operation,draft['id'],now=self.now+2)
        self.assertFalse(created);self.assertEqual(replay['id'],message['id'])
        self.assertEqual(restarted.recipients('alice',['bob'])[0]['successes'],1)
        with restarted._db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM assets WHERE owner_kind='draft'").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM assets WHERE owner_kind='message'").fetchone()[0],2)
        restarted.cleanup(now=message['attachments_expires_at']+1)
        self.assertTrue(restarted.list_messages('bob',now=message['attachments_expires_at']+1)[0]['attachments_expired'])
        with self.assertRaises(ForwardError):restarted.asset('bob','message',message['id'],message['forward_package']['assets'][0]['id'],now=message['attachments_expires_at']+1)

    def test_internal_reply_metadata_is_atomic_persistent_and_part_of_retry_identity(self):
        draft = self.draft(); operation = uuid.uuid4().hex
        metadata = {'auto_reply': True, 'reply_to_msg_id': str(uuid.uuid4()), 'collab_id': str(uuid.uuid4()),
                    'collab_round': 3, 'return_thread_id': str(uuid.uuid4()), 'return_machine_id': 'receiver/desk'}
        def send(_):
            return ForwardStore(self.store.directory).send_draft('alice', 'bob', operation, draft['id'], automation=metadata)
        with ThreadPoolExecutor(max_workers=4) as pool: results = list(pool.map(send, range(4)))
        self.assertEqual(sum(created for _, created in results), 1)
        message, = ForwardStore(self.store.directory).list_messages('bob')
        self.assertEqual({key: message[key] for key in metadata}, metadata)
        self.assertEqual(self.store.recipients('alice', ['bob'])[0]['successes'], 1)
        self.assertEqual(len(message['forward_package']['assets']), 2)
        for index, raw in enumerate((b'original bytes', b'other bytes')):
            self.assertEqual(self.store.asset('bob', 'message', message['id'], message['forward_package']['assets'][index]['id'])[1], raw)
        with self.assertRaises(ForwardError) as changed:
            self.store.send_draft('alice', 'bob', operation, draft['id'], automation={**metadata, 'collab_round': 4})
        self.assertEqual(changed.exception.status, 409)

    def test_invalid_reply_metadata_cannot_override_identity_or_consume_preview(self):
        draft = self.draft()
        metadata = {'auto_reply': True, 'reply_to_msg_id': str(uuid.uuid4()), 'collab_id': str(uuid.uuid4()),
                    'collab_round': 2, 'return_thread_id': '', 'return_machine_id': ''}
        for change in ({'from': 'carol'}, {'id': str(uuid.uuid4())}, {'collab_round': True},
                       {'reply_to_msg_id': 'not-an-id'}, {'return_machine_id': 'machine\nsecret'}, {'auto_reply': False}):
            with self.subTest(change=change), self.assertRaises(ForwardError):
                self.store.send_draft('alice', 'bob', uuid.uuid4().hex, draft['id'], automation={**metadata, **change})
        self.assertEqual(self.store.list_messages('bob'), [])
        self.assertEqual(self.store.draft('alice', draft['id'])['id'], draft['id'])

    def test_copies_names_bytes_message_roles_and_owner_grants_without_source(self):
        draft = self.draft()
        self.assertEqual(self.store.asset('alice', 'draft', draft['id'], 'a' * 32)[1], b'original bytes')
        with self.assertRaises(ForwardError): self.store.asset('bob', 'draft', draft['id'], 'a' * 32)
        message, created = self.store.send_draft('alice', 'bob', uuid.uuid4().hex, draft['id'])
        self.assertTrue(created)
        package = message['forward_package']
        self.assertNotIn('private_adapter_data', package)
        self.assertNotIn('private_native_prompt', package['messages'][0])
        self.assertEqual([item['role'] for item in package['messages']], ['user', 'assistant'])
        self.assertEqual([item['name'] for item in package['assets']], ['同名 文件.dat'] * 2)
        self.assertEqual(package['messages'][0]['attachments'][0], package['messages'][1]['attachments'][0])
        ids = [item['id'] for item in package['assets']]
        self.assertEqual(len(set(ids)), 2); self.assertNotIn('a' * 32, ids)
        restarted = ForwardStore(self.store.directory)
        self.assertEqual(restarted.asset('bob', 'message', message['id'], ids[0])[1], b'original bytes')
        self.assertEqual(restarted.asset('bob', 'message', message['id'], ids[1])[1], b'other bytes')
        for user in ('alice', 'carol'):
            with self.assertRaises(ForwardError): restarted.asset(user, 'message', message['id'], ids[0])
        self.assertEqual(self.store.list_messages('alice'), [])

    def test_atomic_failure_and_replay_do_not_duplicate_package_or_frequency(self):
        draft = self.draft(); operation = uuid.uuid4().hex
        with patch.object(self.store, '_update_stats', side_effect=sqlite3.OperationalError('synthetic full disk')):
            with self.assertRaises(sqlite3.Error): self.store.send_draft('alice', 'bob', operation, draft['id'])
        self.assertIsNone(self.store.receipt('alice', operation))
        self.assertEqual(self.store.list_messages('bob'), [])
        self.assertEqual(self.store.recipients('alice', ['bob']), [])
        self.assertEqual(self.store.draft('alice', draft['id'])['id'], draft['id'])
        message, _ = self.store.send_draft('alice', 'bob', operation, draft['id'])
        replay, created = ForwardStore(self.store.directory).send_draft('alice', 'bob', operation, draft['id'])
        self.assertFalse(created); self.assertEqual(replay['id'], message['id'])
        self.assertEqual(self.store.recipients('alice', ['bob'])[0]['successes'], 1)
        with self.assertRaises(ForwardError): self.store.send_draft('alice', 'carol', operation, draft['id'])

    def test_missing_assets_require_explicit_omission_and_zero_content_is_rejected(self):
        issue = {'id': 'c' * 32, 'message_id': 'message-1', 'name': '缺少 文件.pdf', 'error': '原机文件不存在'}
        draft = self.draft(assets=[], issues=[issue]); operation = uuid.uuid4().hex
        with self.assertRaises(ForwardError) as failure:
            self.store.send_draft('alice', 'bob', operation, draft['id'])
        self.assertEqual(failure.exception.status, 422); self.assertEqual(failure.exception.issues, [issue])
        self.assertEqual(self.store.recipients('alice', ['bob']), [])
        message, _ = self.store.send_draft('alice', 'bob', operation, draft['id'], omit=['c' * 32])
        self.assertEqual(message['forward_package']['omitted_count'], 1)
        self.assertEqual(message['forward_package']['assets'], [])

    def test_success_frequency_not_recency_isolated_durable_and_concurrent_once(self):
        for index, to in enumerate(['bob', 'bob', 'bob', 'carol', 'carol']):
            self.store.send_text('alice', to, uuid.uuid4().hex, {'text': 'synthetic'}, now=self.now + index)
        restarted = ForwardStore(self.store.directory)
        self.assertEqual([r['recipient'] for r in restarted.recipients('alice', ['bob', 'carol'])], ['bob', 'carol'])
        restarted.send_text('alice', 'carol', uuid.uuid4().hex, {'text': 'tie'}, now=self.now + 10)
        self.assertEqual(restarted.recipients('alice', ['bob', 'carol'])[0]['recipient'], 'carol')
        self.assertEqual(restarted.recipients('alice', ['bob'])[0]['recipient'], 'bob')
        self.assertEqual(restarted.recipients('dave', ['bob', 'carol']), [])
        operation = uuid.uuid4().hex
        def send(_): return ForwardStore(self.store.directory).send_text('dave', 'bob', operation, {'text': 'one action'})
        with ThreadPoolExecutor(max_workers=4) as pool: results = list(pool.map(send, range(4)))
        self.assertEqual(sum(created for _, created in results), 1)
        self.assertEqual(len({result['id'] for result, _ in results}), 1)
        self.assertEqual(self.store.recipients('dave', ['bob'])[0]['successes'], 1)

    def test_delete_and_expiry_remove_bytes_but_keep_nonreplaying_receipt(self):
        draft = self.draft(); operation = uuid.uuid4().hex
        message, _ = self.store.send_draft('alice', 'bob', operation, draft['id'])
        aid = message['forward_package']['assets'][0]['id']
        self.assertFalse(self.store.delete('carol', message['id']))
        self.assertTrue(self.store.delete('bob', message['id']))
        with self.assertRaises(ForwardError): self.store.asset('bob', 'message', message['id'], aid)
        replay, created = self.store.send_draft('alice', 'bob', operation, draft['id'])
        self.assertFalse(created); self.assertTrue(replay['deleted'])
        self.assertEqual(self.store.recipients('alice', ['bob'])[0]['successes'], 1)
        next_draft = self.draft()
        expiring, _ = self.store.send_draft('alice', 'bob', uuid.uuid4().hex, next_draft['id'])
        after = expiring['attachments_expires_at'] + 1
        self.store.cleanup(now=after)
        stored = self.store.list_messages('bob', now=after)
        self.assertEqual(len(stored), 1); self.assertTrue(stored[0]['attachments_expired'])
        self.assertEqual(stored[0]['text'], expiring['text'], 'file expiry must not delete the forwarded conversation text')
        with self.store._db() as db: self.assertEqual(db.execute('SELECT COUNT(*) FROM assets').fetchone()[0], 0)

    def test_budget_hash_binding_validation_and_immutable_source_fields(self):
        wrong = asset(); wrong[0]['sha256'] = '0' * 64
        with self.assertRaises(ForwardError) as failure: self.draft([wrong])
        self.assertEqual(failure.exception.status, 409)
        with self.assertRaises(ForwardError) as failure: self.draft([asset(raw=b'x' * (MAX_BYTES + 1))])
        self.assertEqual(failure.exception.status, 413)
        draft = self.draft(text='')
        message, _ = self.store.send_draft('alice', 'bob', uuid.uuid4().hex, draft['id'])
        self.store.update_messages('bob', [{**message, 'read': True, 'text': 'spoofed', 'from': 'carol', 'forward_package': {}}])
        stored = self.store.list_messages('bob')[0]
        self.assertTrue(stored['read']); self.assertEqual(stored['from'], 'alice')
        self.assertEqual(stored['text'], message['text']); self.assertEqual(stored['forward_package'], message['forward_package'])

    def test_draft_corruption_and_message_limit_do_not_fake_delivery_or_orphan_bytes(self):
        draft = self.draft(); operation = uuid.uuid4().hex
        with self.store._db(write=True) as db:
            db.execute("UPDATE assets SET body=? WHERE owner_kind='draft' AND owner_id=? AND id=?", (b'corrupted', draft['id'], 'a' * 32))
        with self.assertRaises(ForwardError) as failure: self.store.send_draft('alice', 'bob', operation, draft['id'])
        self.assertEqual(failure.exception.status, 409)
        self.assertIsNone(self.store.receipt('alice', operation)); self.assertEqual(self.store.list_messages('bob'), [])
        self.assertEqual(self.store.recipients('alice', ['bob']), [])
        with self.store._db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM assets WHERE owner_kind='message'").fetchone()[0], 0)
        # Retention keeps the newly accepted message even when the clock moves backwards.
        for index in range(50):
            self.store.send_text('alice', 'bob', uuid.uuid4().hex, {'text': 'retained ' + str(index)}, now=100 + index * 61)
        current, _ = self.store.send_text('dave', 'bob', uuid.uuid4().hex, {'text': 'accepted with earlier clock'}, now=50)
        messages = self.store.list_messages('bob')
        self.assertEqual(len(messages), 50); self.assertIn(current['id'], [message['id'] for message in messages])

    def test_pure_attachment_exact_budget_and_prepare_replay_are_durable(self):
        raw = b'z' * MAX_BYTES
        attached = asset(raw=raw)
        package = {'version': 1, 'messages': [{'id': 'pure-file', 'role': 'user', 'text': '', 'attachments': ['a' * 32]}], 'issues': []}
        selection = {'message_ids': ['pure-file']}; prepare = uuid.uuid4().hex
        draft = self.store.create_draft('alice', prepare, selection, package, [attached])
        self.assertEqual(self.store.draft_for_request('alice', prepare, selection)['id'], draft['id'])
        with self.assertRaises(ForwardError): self.store.draft_for_request('alice', prepare, {'message_ids': ['other']})
        message, _ = self.store.send_draft('alice', 'bob', uuid.uuid4().hex, draft['id'])
        copied = message['forward_package']['assets'][0]
        self.assertEqual(copied['size'], MAX_BYTES)
        self.assertEqual(self.store.asset('bob', 'message', message['id'], copied['id'])[1], raw)


if __name__ == '__main__': unittest.main()
