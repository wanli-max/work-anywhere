"""Agent report authorship is durable and separate from the CLI's input role."""
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'services/api'), str(ROOT / 'services/bridge')]
from forward_dispatch import build_packet
from forward_delivery import validate_context, DeliveryError
from attachment_store import AttachmentStore


class AgentReportTests(unittest.TestCase):
    def packet(self, automatic):
        message = {'from': 'admin', 'text': '完成检查', 'auto_reply': automatic,
                   'forward_package': {'messages': [{'id': 'answer', 'role': 'assistant', 'attachments': []}]}}
        raw, _ = build_packet(message, [], 'd' * 32, {'kind': 'thread', 'thread_id': 'thread'}, 'instance')
        return json.loads(raw)['turn']['forward_context']

    def test_only_automatic_agent_replies_carry_report_authorship(self):
        context = self.packet(True)
        self.assertEqual(context['source'], {'kind': 'agent_report', 'sender': 'admin'})
        validate_context(context, set())
        self.assertNotIn('source', self.packet(False))
        self.assertNotIn('source', self.packet('true'))
        context['messages'][0]['role'] = 'user'
        with self.assertRaises(DeliveryError): validate_context(context, set())

    def test_report_origin_survives_restart_native_ids_and_no_attachments(self):
        with tempfile.TemporaryDirectory() as folder:
            source = {'kind': 'agent_report', 'sender': 'admin'}
            store = AttachmentStore(folder)
            store.bind([], 'thread', 'job', 'job:user', message_source=source, timestamp=100)
            store.bind_message('job', 'thread', 'native')
            reopened = AttachmentStore(folder)
            report = {'id': 'turn:native', 'role': 'user', 'text': '完成检查', 'timestamp': 101}
            output = reopened.enrich('thread', [report])[0]
            self.assertEqual(output['message_source'], source)
            self.assertEqual(output['timestamp'], 101, 'native source time wins over delivery receipt time')
            self.assertEqual(output['role'], 'user', 'this is still input to the target agent')
            self.assertNotIn('message_source', report, 'do not mutate a cached native record')
            other = {'id': 'human', 'role': 'user', 'text': '完成检查'}
            self.assertEqual(reopened.enrich('thread', [other]), [other])
            self.assertEqual(reopened.enrich('other-thread', [report]), [report])
            reopened.bind_message('job', 'other-thread', 'native')
            self.assertEqual(reopened.enrich('other-thread', [report]), [report])

    def test_actual_bridge_acceptance_preserves_source_in_history(self):
        import test_claude_bridge
        fx = test_claude_bridge.BridgeTests()
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        b = fx.bridge
        initial = fx.submit()
        tid = initial['thread_id']
        ident = 'f' * 32
        source = {'kind': 'agent_report', 'sender': 'admin'}
        packet = {'version': 1, 'target': {'kind': 'thread', 'thread_id': tid},
                  'turn': {'text': '后台任务已完成', 'forward_context': self.packet(True)}}
        from forward_delivery import validate, fingerprint
        validate(packet)
        result = b.accept_forward_delivery(ident, fingerprint(packet), packet)
        self.assertEqual(result['job_id'], ident)
        read = fx._bridge_server()
        rows = read('/threads/' + tid)[1]['messages']
        report = next(row for row in rows if row['id'] == ident + ':user')
        self.assertEqual(report['message_source'], source)
        self.assertGreater(report['timestamp'], 0)
        self.assertEqual(report['role'], 'user')
        # Ordinary turn submissions cannot impersonate a report via an arbitrary payload field.
        ordinary = fx.submit(tid, text='后台任务已完成', message_source=source, mode='queue')
        rows = read('/threads/' + tid)[1]['messages']
        human = next(row for row in rows if row['id'] == ordinary['job_id'] + ':user')
        self.assertNotIn('message_source', human)

    def test_read_old_attachment_database_without_migration(self):
        with tempfile.TemporaryDirectory() as folder:
            store = AttachmentStore(folder)
            with closing(sqlite3.connect(store.database)) as db:
                db.executescript('CREATE TABLE assets(id TEXT,metadata TEXT);'
                                 'CREATE TABLE bindings(asset_id TEXT,thread_id TEXT,message_id TEXT,position INTEGER);')
            row = {'id': 'old', 'role': 'user', 'text': 'ordinary message'}
            self.assertEqual(store.enrich('thread', [row]), [row])


if __name__ == '__main__': unittest.main()
