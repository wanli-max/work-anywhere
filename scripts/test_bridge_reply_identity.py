"""Exact executor reply IDs and job-confirmed export snapshots; synthetic model streams."""
import json
import unittest
from unittest.mock import patch
import test_claude_bridge as fixture


class CLIReplyIdentityTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixture.BridgeTests(); self.fx.setUp(); self.addCleanup(self.fx.doCleanups)
        self.bridge = self.fx.bridge

    def execute(self, events):
        accepted = self.fx.submit(text='synthetic reply task')
        process, _ = self.fx.command_process(events)
        with patch.object(self.bridge.subprocess, 'Popen', return_value=process):
            self.bridge.execute(self.bridge.STATE['jobs'][accepted['job_id']])
        return self.bridge.STATE['jobs'][accepted['job_id']]

    def test_streamed_native_uuid_is_the_durable_reply_identity(self):
        job = self.execute([
            {'type': 'assistant', 'uuid': 'native-reply', 'message': {'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': 'exact answer'}]}},
            {'type': 'result', 'result': 'exact answer', 'is_error': False}])
        self.assertEqual(job['status'], 'completed')
        self.assertEqual(job['reply_message_id'], 'native-reply')
        saved = json.loads(self.bridge.STATE_FILE.read_text(encoding='utf-8'))
        self.assertEqual(saved['jobs'][job['id']]['reply_message_id'], 'native-reply')

    def test_unstreamed_final_snapshot_is_bound_to_completed_job_and_exportable(self):
        job = self.execute([{'type': 'result', 'result': '  original final reply  ', 'is_error': False}])
        expected = job['id'] + ':final'
        self.assertEqual(job['reply_message_id'], expected)
        item = self.bridge.STATE['threads'][job['thread_id']]
        native = self.bridge.ROOT / 'synthetic-native.jsonl'; native.write_text('{}')
        item['native_path'] = str(native)
        with patch.object(self.bridge.native_sessions, 'history', return_value=[
            {'id': 'later', 'role': 'assistant', 'phase': 'final_answer', 'text': 'do not pick this'}]):
            packet = self.bridge.export_forward(job['thread_id'], {'message_ids': [expected]})
        row, = packet['package']['messages']
        self.assertEqual(row['id'], expected); self.assertEqual(row['text'], '  original final reply  ')
        job['status'] = 'failed'
        with patch.object(self.bridge.native_sessions, 'history', return_value=[]), self.assertRaises(self.bridge.forward_export.ExportError):
            self.bridge.export_forward(job['thread_id'], {'message_ids': [expected]})

    def test_final_snapshot_preserves_exportable_text_beyond_ui_excerpt(self):
        original = 'x' * 31000
        job = self.execute([{'type': 'result', 'result': original, 'is_error': False}])
        self.assertEqual(len(job['reply_snapshot']['text']), 31000)
        packet = self.bridge.export_forward(job['thread_id'], {'message_ids': [job['reply_message_id']]})
        self.assertEqual(packet['package']['messages'][0]['text'], original)
        thread = self.bridge.STATE['threads'][job['thread_id']]
        native = self.bridge.ROOT / 'synthetic-native.jsonl'; native.write_text('{}')
        thread['native_path'] = str(native)
        with patch.object(self.bridge.native_sessions, 'history', return_value=[]):
            packet = self.bridge.export_forward(job['thread_id'], {'message_ids': [job['reply_message_id']]})
        self.assertEqual(packet['package']['messages'][0]['text'], original)

    def test_over_budget_final_is_not_advertised_as_a_complete_truncated_reply(self):
        job = self.execute([{'type': 'result', 'result': 'x' * 33000, 'is_error': False}])
        self.assertEqual(job['status'], 'completed')
        self.assertNotIn('reply_message_id', job)
        self.assertEqual(job['reply_export_error']['status'], 413)


if __name__ == '__main__': unittest.main()
