"""Full-package desktop IPC receipts -> native turn proof -> durable reply export."""
import base64
import json
from pathlib import Path
import sys
import unittest
import uuid
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'services/api'), str(ROOT / 'services/bridge')]
import test_desktop_forward_delivery as fixture
from forward_reply import select_message
from forward_store import ForwardError

bridge, THREAD = fixture.bridge, fixture.THREAD


class DesktopReplyIdentityTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixture.DesktopForwardDeliveryTests(); self.fx.setUp(); self.addCleanup(self.fx.doCleanups)

    def sent(self):
        job_id = uuid.uuid4().hex
        code, accepted = self.fx.call(job_id, self.fx.packet(turn={'text': 'same forwarded body', 'images': [], 'files': []}))
        self.assertEqual(code, 202, accepted)
        return job_id, self.fx.fx.dispatch(accepted)

    def turns(self, wire, *, completed=True, later=False):
        items = [self.fx.fx.receipt(wire), {'id': 'answer', 'type': 'agentMessage', 'phase': 'final_answer',
                 'text': '  final reply [report](report.pdf)  '}]
        if later:
            items += [{'id': 'next', 'type': 'userMessage', 'content': [{'type': 'text', 'text': 'another task'}]},
                      {'id': 'wrong', 'type': 'agentMessage', 'phase': 'final_answer', 'text': 'unrelated later answer'}]
        return [{'id': 'native-turn', 'status': 'completed' if completed else 'inProgress',
                 **({'completedAt': 1} if completed else {}), 'items': items}]

    def job(self, job_id):
        code, raw, _ = self.fx.fx.call('/jobs/' + job_id)
        self.assertEqual(code, 200, raw)
        self.assertNotIn(b'work_anywhere_delivery', raw); self.assertNotIn(b'nonce', raw)
        return json.loads(raw)

    def test_zero_attachment_input_restores_original_body_and_waits_for_completed_turn(self):
        job_id, wire = self.sent(); self.assertIn('<work_anywhere_delivery>', wire)
        self.fx.fx.turns = self.turns(wire, completed=False)
        data = self.job(job_id); self.assertTrue(data['reply_identity_pending'])
        self.assertNotIn('reply_message_id', data)
        rows = bridge.history(THREAD, None)['messages']
        with self.assertRaises(ForwardError): select_message(rows, {'job_id': job_id}, data)
        self.assertEqual(rows[0]['text'], 'same forwarded body')
        self.assertFalse(any(key.startswith('_bridge_') for row in rows for key in row))
        self.fx.fx.turns = self.turns(wire, later=True)
        data = self.job(job_id)
        self.assertFalse(data['reply_identity_pending'])
        self.assertEqual(data['reply_message_id'], 'native-turn:answer')
        self.assertEqual(data['reply_user_message_id'], 'native-turn:receipt')

    def test_identical_bodies_get_distinct_private_receipts_and_distinct_native_turns(self):
        first, wire_one = self.sent(); second, wire_two = self.sent()
        self.assertNotEqual(wire_one, wire_two)
        one, two = self.turns(wire_one), self.turns(wire_two)
        two[0]['id'] = 'second-turn'
        self.fx.fx.turns = two + one
        self.assertEqual(self.job(first)['reply_message_id'], 'native-turn:answer')
        self.assertEqual(self.job(second)['reply_message_id'], 'second-turn:answer')

    def test_confirmed_snapshot_survives_memory_reset_and_exports_exact_file_bytes(self):
        job_id, wire = self.sent(); self.fx.fx.turns = self.turns(wire)
        original = self.job(job_id); bridge.JOBS.clear()
        (self.fx.fx.root / 'report.pdf').write_bytes(b'%PDF exact desktop reply')
        with patch.object(bridge, 'history', side_effect=RuntimeError('synthetic native interface unavailable')):
            restored = self.job(job_id)
            self.assertEqual(restored['reply_message_id'], original['reply_message_id'])
            self.assertEqual(restored['status'], 'delivered')
            code, raw, _ = self.fx.fx.call('/threads/' + THREAD + '/forward', {'message_ids': [original['reply_message_id']]})
        self.assertEqual(code, 200, raw)
        packet = json.loads(raw); row, = packet['package']['messages']
        self.assertEqual(row['text'], '  final reply [report](report.pdf)  ')
        self.assertEqual(base64.b64decode(packet['assets'][0]['data']), b'%PDF exact desktop reply')

    def test_ordinary_user_text_and_tampered_receipt_do_not_claim_task_reply(self):
        job_id, wire = self.sent()
        self.fx.fx.turns = self.turns(wire)
        self.fx.fx.turns[0]['items'][0] = {'id': 'ordinary', 'type': 'userMessage', 'content': [{'type': 'text', 'text': wire}]}
        self.assertTrue(self.job(job_id)['reply_identity_pending'])
        self.fx.fx.turns = self.turns(wire + ' changed')
        self.assertTrue(self.job(job_id)['reply_identity_pending'])

    def test_full_export_does_not_silently_use_the_ui_excerpt(self):
        job_id, wire = self.sent(); self.fx.fx.turns = self.turns(wire)
        full = 'x' * 31000; self.fx.fx.turns[0]['items'][1]['text'] = full
        data = self.job(job_id)
        self.assertEqual(len(bridge.history(THREAD, None)['messages'][1]['text']), 30000)
        code, raw, _ = self.fx.fx.call('/threads/' + THREAD + '/forward', {'message_ids': [data['reply_message_id']]})
        self.assertEqual(code, 200, raw)
        self.assertEqual(json.loads(raw)['package']['messages'][0]['text'], full)

    def test_known_interruption_requires_a_recorded_end_and_never_claims_a_final_answer(self):
        job_id, wire = self.sent(); self.fx.fx.turns = self.turns(wire, completed=False)
        self.fx.fx.turns[0]['status'] = 'interrupted'
        self.assertTrue(self.job(job_id)['reply_identity_pending'])
        self.fx.fx.turns[0]['completedAt'] = 2
        data = self.job(job_id)
        self.assertEqual(data['status'], 'cancelled'); self.assertNotIn('reply_message_id', data)

    def test_job_resolves_exact_reply_on_an_older_native_page(self):
        job_id, wire = self.sent(); calls = []
        def paged(method, params):
            calls.append(params.get('cursor'))
            if not params.get('cursor'):
                return {'data': [{'id': 'newer', 'items': [{'id': 'unrelated', 'type': 'agentMessage',
                        'text': 'unrelated answer', 'phase': 'final_answer'}]}], 'nextCursor': 'older'}
            return {'data': self.turns(wire)}
        with patch.object(bridge, 'rpc', side_effect=paged):
            self.assertEqual(self.job(job_id)['reply_message_id'], 'native-turn:answer')
        self.assertEqual(calls, [None, 'older'])

    def test_oversized_native_reply_is_explicitly_held_without_a_truncated_final(self):
        job_id, wire = self.sent(); self.fx.fx.turns = self.turns(wire)
        self.fx.fx.turns[0]['items'][1]['text'] = 'x' * 32001
        data = self.job(job_id)
        self.assertEqual(data['reply_export_error']['status'], 413)
        self.assertNotIn('reply_message_id', data)
        with self.assertRaises(ForwardError): select_message([], {'job_id': job_id}, data)


if __name__ == '__main__': unittest.main()
