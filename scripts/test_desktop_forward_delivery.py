"""Desktop durable admission and synthetic IPC: no native user sessions or models."""
import json
import threading
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch
import test_desktop_structured_attachments as fixture
from test_attachment_store import image, PNG

bridge, THREAD = fixture.bridge, fixture.THREAD


class DesktopForwardDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixture.DesktopAssetTests(); self.fx.setUp(); self.addCleanup(self.fx.doCleanups)
        for active in (patch.object(bridge.GEMINI, 'has_thread', return_value=False),
                       patch.object(bridge.GEMINI, 'find_project', return_value=None),
                       patch.object(bridge, 'CHAT_ROOT', self.fx.root / 'quick'),
                       patch.object(bridge, 'project_roots', return_value=[{'id': THREAD, 'root': str(self.fx.root)}])):
            active.start(); self.addCleanup(active.stop)

    def packet(self, **changes):
        return {'version': 1, 'target': {'kind': 'thread', 'thread_id': THREAD},
                'turn': {'text': 'desktop source body', 'images': [image()]}, **changes}

    def call(self, ident, body=None, token='test-token'):
        code, raw, _ = self.fx.call('/forward-deliveries/' + ident, body, token=token)
        return code, json.loads(raw)

    def test_received_bytes_survive_queue_dispatch_and_receipt_does_not_repeat_ipc(self):
        ident = uuid.uuid4().hex; packet = self.packet()
        self.assertEqual(self.call(ident, packet, token='bad')[0], 403)
        code, accepted = self.call(ident, packet); self.assertEqual(code, 202, accepted)
        self.assertEqual(accepted['job_id'], ident); self.assertEqual(len(accepted['attachments']), 1)
        self.assertEqual(accepted['attachments'][0]['delivery'], 'file_tool')
        saved = json.loads((bridge.QUEUE_DIR / (ident + '.json')).read_text(encoding='utf-8'))
        self.assertTrue(saved['_forward_delivery']); self.assertEqual(saved['draft_text'], 'desktop source body')
        self.assertEqual(bridge.asset_store().read(THREAD, accepted['attachments'][0]['id'])[1], PNG)
        prompt = self.fx.dispatch(accepted)
        self.assertNotEqual(prompt, 'desktop source body'); bridge.JOBS.clear()
        self.fx.turns = [{'id': 'turn', 'status': 'completed', 'completedAt': 1, 'items': [self.fx.receipt(prompt)]}]
        row = bridge.history(THREAD, None)['messages'][0]
        self.assertEqual(row['text'], 'desktop source body'); self.assertEqual(row['attachments'], accepted['attachments'])
        with patch.object(bridge, 'queue_codex_task', side_effect=AssertionError('must not resubmit')):
            self.assertEqual(self.call(ident)[0], 200)
            self.assertEqual(self.call(ident, packet)[0], 202)

    def test_restart_recovers_from_persistent_queue_before_journal_ack(self):
        ident = uuid.uuid4().hex
        self.assertEqual(self.call(ident, self.packet())[0], 202)
        with bridge.forward_delivery_store()._db() as db:
            db.execute("UPDATE deliveries SET state='sending',result=NULL WHERE id=?", (ident,))
        bridge.JOBS.clear(); bridge.restore_queue()
        code, accepted = self.call(ident); self.assertEqual(code, 200, accepted)
        self.assertEqual(accepted['job_id'], ident); self.assertEqual(bridge.JOBS[ident]['status'], 'waiting')
        self.assertEqual(len(bridge.JOBS), 2, 'the pre-existing independent queue is preserved')

    def test_corrupt_queue_recovery_never_starts_or_recreates_native_work(self):
        ident = uuid.uuid4().hex; packet = self.packet()
        self.assertEqual(self.call(ident, packet)[0], 202)
        with bridge.forward_delivery_store()._db() as db:
            db.execute("UPDATE deliveries SET state='sending',result=NULL WHERE id=?", (ident,))
        (bridge.QUEUE_DIR / (ident + '.json')).write_text('{broken', encoding='utf-8'); bridge.JOBS.clear()
        with patch.object(bridge, 'queue_codex_task', side_effect=AssertionError('do not recreate work')):
            code, result = self.call(ident)
            self.assertEqual(code, 503, result); self.assertTrue(result['uncertain'])
            self.assertEqual(self.call(ident, packet)[0], 503)

    def test_new_quick_and_project_jobs_are_persisted_and_scheduled_once(self):
        for target in ({'kind': 'quick', 'provider': 'codex'}, {'kind': 'project', 'project_id': THREAD}):
            ident = uuid.uuid4().hex; completed = threading.Event(); calls = []
            def run(jid, tid, cwd, prompt):
                calls.append((jid, tid, cwd)); bridge.JOBS[jid]['status'] = 'delivered'; completed.set()
            with patch.object(bridge, 'run_turn', side_effect=run):
                code, result = self.call(ident, self.packet(target=target))
                self.assertEqual(code, 202, result); self.assertTrue(completed.wait(2))
                self.assertEqual(calls[0][0], ident); self.assertIsNone(calls[0][1])
                self.assertEqual(self.call(ident)[0], 200)
                self.assertEqual(self.call(ident, self.packet(target=target))[0], 202)
                self.assertEqual(len(calls), 1)

    def test_failed_queue_persistence_and_unsupported_provider_never_run_text_only(self):
        ident = uuid.uuid4().hex
        original = Path.replace
        def failed(path, destination):
            if path.parent == bridge.QUEUE_DIR: raise OSError('synthetic queue disk failure')
            return original(path, destination)
        with patch.object(Path, 'replace', failed), patch.object(bridge, 'queue_worker', side_effect=AssertionError('no accepted work')):
            code, error = self.call(ident, self.packet())
        self.assertEqual(code, 503); self.assertTrue(error['uncertain']); self.assertNotIn(ident, bridge.JOBS)
        self.assertEqual(self.call(ident)[0], 409)
        self.assertEqual(self.call(uuid.uuid4().hex, self.packet(target={'kind': 'quick', 'provider': 'gemini'}))[0], 501)

    def test_no_worker_can_consume_a_prepared_job_before_durable_admission(self):
        ident = uuid.uuid4().hex; packet = self.packet()
        store_type = type(bridge.forward_delivery_store())
        with patch.object(store_type, '_accepted', side_effect=OSError('synthetic admission disk failure')):
            self.assertEqual(self.call(ident, packet)[0], 503)
            self.assertEqual(bridge.JOBS[ident]['status'], 'forward_prepared')
            self.assertFalse(bridge.claim_queued_job(ident, 'run'))
            bridge.JOBS.clear(); bridge.restore_queue()
            self.assertEqual(bridge.JOBS[ident]['status'], 'forward_prepared')
        code, result = self.call(ident)
        self.assertEqual(code, 200, result); self.assertEqual(bridge.JOBS[ident]['status'], 'waiting')


if __name__ == '__main__': unittest.main()
