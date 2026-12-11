"""Isolated checks for the already-live owner handoff implementation."""
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

import workanywhere_identity as identity
import sprout_auth


class OwnerIdentityTests(unittest.TestCase):
    def test_ticket_integrity_audience_and_single_use(self):
        with tempfile.TemporaryDirectory() as directory, sqlite3.connect(':memory:') as db:
            key = Path(directory) / 'test.key'; key.write_bytes(b'test-only-handoff-key')
            with patch.object(identity, 'KEY_PATH', key):
                ticket = identity.issue('workanywhere')
                with self.assertRaises(ValueError): identity.consume(ticket, 'sprout', db)
                with self.assertRaises(ValueError): identity.consume(ticket + 'x', 'workanywhere', db)
                self.assertEqual(identity.consume(ticket, 'workanywhere', db)['wa_user'], identity.OWNER_WA)
                with self.assertRaises(ValueError): identity.consume(ticket, 'workanywhere', db)

    def test_expired_ticket_cannot_create_session(self):
        with tempfile.TemporaryDirectory() as directory, sqlite3.connect(':memory:') as db:
            key = Path(directory) / 'test.key'; key.write_bytes(b'test-only-handoff-key')
            with patch.object(identity, 'KEY_PATH', key):
                with patch.object(identity.time, 'time', return_value=100): ticket = identity.issue('workanywhere')
                with patch.object(identity.time, 'time', return_value=161), self.assertRaises(ValueError):
                    identity.consume(ticket, 'workanywhere', db)

    def test_origin_and_other_signed_in_account_are_not_replaced(self):
        handler = Mock(allowed_origin='https://workanywhere.test')
        handler.headers = {'Origin': 'https://wrong.test', 'Content-Type': 'application/json'}
        self.assertTrue(sprout_auth.handle(handler, '/api/auth/sprout-session'))
        self.assertEqual(handler.send_json.call_args.args[0], 403)
        handler.headers = {'Origin': handler.allowed_origin, 'Content-Type': 'application/json', 'Content-Length': '2'}
        handler.rfile = io.BytesIO(b'{}'); handler.session_user.return_value = 'another-user'
        self.assertTrue(sprout_auth.handle(handler, '/api/auth/sprout-session'))
        self.assertEqual(handler.send_json.call_args.args[0], 403)
        handler.session_store.create.assert_not_called()


if __name__ == '__main__':
    unittest.main()
