"""Private nonce receipts: durable native IDs without matching ordinary user text."""
from pathlib import Path
import sys
from types import SimpleNamespace
import tempfile
import unittest

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / 'services/bridge')]
from reply_identity import ReplyIdentityStore, ReplyIdentityError

THREAD = '11111111-1111-4111-a111-111111111111'
OTHER = '22222222-2222-4222-a222-222222222222'


class ReplyIdentityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.store = ReplyIdentityStore(Path(temp.name) / 'reply')
        self.assets = SimpleNamespace(enrich_delivery=lambda thread, rows: [
            {key: value for key, value in row.items() if key not in ('_bridge_delivery', '_bridge_creation')} for row in rows])

    def rows(self, wire, completed=True, ident='turn:input'):
        return [{'id': ident, 'role': 'user', 'text': wire, '_bridge_delivery': True,
                 '_bridge_turn_id': 'turn', '_bridge_turn_completed': completed},
                {'id': 'turn:answer', 'role': 'assistant', 'text': '  reply  ', 'phase': 'final_answer', '_bridge_turn_id': 'turn'}]

    def test_identical_public_bodies_have_distinct_receipts_and_restore_public_text(self):
        wire = self.store.prepare('a' * 32, THREAD, 'same body', 'private model body')
        other = self.store.prepare('b' * 32, THREAD, 'same body', 'private model body')
        self.assertNotEqual(wire, other)
        rows = self.store.enrich(THREAD, self.rows(wire), self.assets)
        self.assertEqual(rows[0]['text'], 'same body')
        self.assertFalse(any(key.startswith('_bridge_') for row in rows for key in row))
        record = ReplyIdentityStore(self.store.directory).get('a' * 32)
        self.assertEqual(record['native_id'], 'turn:input'); self.assertEqual(record['reply']['id'], 'turn:answer')
        self.assertEqual(record['reply']['text'], '  reply  ')

    def test_target_mode_and_exact_wire_proof_are_required(self):
        wire = self.store.prepare('a' * 32, THREAD, 'original', 'model')
        self.store.enrich(OTHER, self.rows(wire), self.assets)
        wrong = self.rows(wire); wrong[0].pop('_bridge_delivery'); wrong[0]['_bridge_creation'] = True
        self.store.enrich(THREAD, wrong, self.assets)
        changed = self.rows(wire + ' changed'); self.store.enrich(THREAD, changed, self.assets)
        self.assertIsNone(self.store.get('a' * 32)['native_id'])
        with self.assertRaises(ReplyIdentityError): self.store.confirm('a' * 32, OTHER)

    def test_running_turn_has_no_reply_and_later_copy_cannot_retarget_existing_binding(self):
        wire = self.store.prepare('a' * 32, THREAD, 'original', 'model')
        self.store.enrich(THREAD, self.rows(wire, completed=False), self.assets)
        self.assertIsNone(self.store.get('a' * 32)['reply'])
        self.store.enrich(THREAD, self.rows(wire), self.assets)
        self.store.enrich(THREAD, self.rows(wire, ident='later:copy'), self.assets)
        self.assertEqual(self.store.get('a' * 32)['native_id'], 'turn:input')
        self.assertEqual(self.store.get('a' * 32)['reply']['id'], 'turn:answer')

    def test_ambiguous_receipts_and_next_user_boundary_never_guess_a_reply(self):
        wire = self.store.prepare('a' * 32, THREAD, 'original', 'model')
        rows = self.rows(wire) + self.rows(wire, ident='another:input')
        self.store.enrich(THREAD, rows, self.assets)
        self.assertIsNone(self.store.get('a' * 32)['native_id'])
        rows = self.rows(wire); rows.insert(1, {'id': 'next-user', 'role': 'user', 'text': 'new task'})
        self.store.enrich(THREAD, rows, self.assets)
        self.assertIsNone(self.store.get('a' * 32)['reply'])



    def test_creation_requires_confirmed_actual_thread_and_cannot_be_rebound(self):
        wire = self.store.prepare('c' * 32, None, 'new task', 'model')
        rows = self.rows(wire); rows[0].pop('_bridge_delivery'); rows[0]['_bridge_creation'] = True
        self.store.enrich(THREAD, rows, self.assets)
        self.assertIsNone(self.store.get('c' * 32)['native_id'])
        self.store.confirm('c' * 32, THREAD)
        self.store.enrich(THREAD, rows, self.assets)
        self.assertEqual(self.store.get('c' * 32)['reply']['id'], 'turn:answer')
        with self.assertRaises(ReplyIdentityError): self.store.confirm('c' * 32, OTHER)

    def test_private_creation_confirmation_is_bound_to_the_original_delivery_intent(self):
        self.store.prepare('f' * 32, None, 'new task', 'model', delivery_intent='1' * 64)
        self.assertIsNone(self.store.confirmed_creation('f' * 32, '1' * 64))
        self.store.confirm('f' * 32, THREAD)
        self.assertEqual(self.store.confirmed_creation('f' * 32, '1' * 64), THREAD)
        self.assertIsNone(self.store.confirmed_creation('f' * 32, '2' * 64))
        with self.assertRaises(ReplyIdentityError):
            self.store.prepare('f' * 32, None, 'new task', 'model', delivery_intent='2' * 64)

    def test_only_verified_question_reply_can_continue_the_same_task(self):
        for verified in (False, True):
            job = ('d' if verified else 'e') * 32
            wire = self.store.prepare(job, THREAD, 'task', 'model')
            rows = self.rows(wire)
            rows.insert(1, {'id': 'question-answer', 'role': 'user', 'text': 'answer',
                            '_bridge_question_reply': verified, '_bridge_turn_id': 'turn'})
            self.store.enrich(THREAD, rows, self.assets)
            self.assertEqual(self.store.get(job)['reply'] is not None, verified)


if __name__ == '__main__': unittest.main()
