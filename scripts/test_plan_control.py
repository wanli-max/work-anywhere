"""Plan control authorization, stale state, runtime and readback boundaries."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services/bridge'))
from plan_control import PlanControl
from codex_plan import ModeConflict


class Controls(unittest.TestCase):
    def setUp(self):
        self.value = {'known': True, 'mode': 'default', 'revision': 'a' * 64}
        self.runtime = {'state': 'idle', 'pending': False, 'writer_busy': False}
        self.auth = Mock()
        self.calls = []
        def write(target, **kwargs):
            self.calls.append((target, kwargs))
            self.value = {'known': True, 'mode': target, 'revision': 'b' * 64}
            return self.value
        self.control = PlanControl(self.id(), self.auth, lambda: self.value, lambda: self.runtime, write)
        self.payload = {'mode': 'plan', 'expected_mode': 'default', 'expected_revision': 'a' * 64}

    def test_native_write_and_persistent_readback(self):
        code, result = self.control.mutate(self.payload)
        self.assertEqual(code, 200)
        self.assertEqual(result['mode'], 'plan')
        self.assertTrue(result['changed'])
        self.assertEqual(self.calls, [('plan', {'expected_mode': 'default', 'expected_revision': 'a' * 64})])

    def test_busy_pending_unknown_never_write(self):
        for runtime in ({'state': 'running'}, {'state': 'idle', 'pending': True},
                        {'state': 'idle', 'writer_busy': True}, {'state': 'unknown'}, None):
            with self.subTest(runtime=runtime):
                self.runtime = runtime
                self.assertEqual(self.control.mutate(self.payload)[0], 409)
        self.assertEqual(self.calls, [])

    def test_authorization_rechecked_before_write(self):
        self.auth.side_effect = [None, None, PermissionError('provider changed')]
        with self.assertRaises(PermissionError):
            self.control.mutate(self.payload)
        self.assertEqual(self.calls, [])

    def test_unknown_native_mode_not_assumed_default(self):
        self.value = {'known': False}
        code, result = self.control.mutate(self.payload)
        self.assertEqual(code, 503)
        self.assertIsNone(result['mode'])
        self.assertEqual(self.calls, [])

    def test_stale_revision_rejected(self):
        self.payload['expected_revision'] = 'c' * 64
        self.assertEqual(self.control.mutate(self.payload)[0], 409)
        self.assertEqual(self.calls, [])

    def test_world_state_without_configured_revision_still_uses_expected_mode(self):
        self.value['revision'] = None
        self.payload['expected_revision'] = None
        self.assertEqual(self.control.mutate(self.payload)[0], 200)
        self.assertEqual(self.calls[0][1]['expected_mode'], 'default')

    def test_same_mode_retry_does_not_write_even_when_busy(self):
        self.value['mode'] = 'plan'
        self.runtime = {'state': 'running'}
        code, result = self.control.mutate(self.payload)
        self.assertEqual(code, 200)
        self.assertFalse(result['changed'])
        self.assertEqual(self.calls, [])

    def test_native_conflict_and_failure_are_not_success(self):
        for error, expected in ((ModeConflict('stale'), 'plan_conflict'), (RuntimeError('private path or token'), 'plan_write_unconfirmed')):
            self.control.writer = Mock(side_effect=error)
            code, result = self.control.mutate(self.payload)
            self.assertEqual(code, 409)
            self.assertEqual(result['code'], expected)
            self.assertNotIn('private path', str(result))

    def test_ack_without_native_or_persistent_readback_not_success(self):
        for result in ({}, {'known': True, 'mode': 'plan'}):
            self.control.writer = Mock(return_value=result)
            self.assertEqual(self.control.mutate(self.payload)[0], 503)

    def test_concurrent_control_and_injected_start_fields_rejected(self):
        self.control.lock.acquire()
        try:
            self.assertEqual(self.control.mutate(self.payload)[0], 409)
        finally:
            self.control.lock.release()
        with self.assertRaises(ValueError):
            self.control.mutate({**self.payload, 'start': True})
        self.assertEqual(self.calls, [])


if __name__ == '__main__':
    unittest.main()
