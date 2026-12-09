"""Real desktop export HTTP with synthetic native IPC pages and isolated assets."""
import json
from unittest.mock import patch
import unittest
import test_desktop_structured_attachments as fixture

bridge, THREAD = fixture.bridge, fixture.THREAD


class DesktopForwardExportTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixture.DesktopAssetTests(); self.fx.setUp(); self.addCleanup(self.fx.doCleanups)
        self.call = self.fx.call
        for name, value in [('project_roots', lambda: []),
                            ('match_project', lambda *args: {'root': str(self.fx.root)})]:
            active = patch.object(bridge, name, value); active.start(); self.addCleanup(active.stop)

    def export(self, ids, **extra):
        code, raw, _ = self.call('/threads/' + THREAD + '/forward', {'message_ids': ids, **extra})
        return code, json.loads(raw)

    def test_real_history_trusted_attachment_receipt_and_link_bytes(self):
        accepted = self.fx.submit(text=''); prompt = self.fx.dispatch(accepted)
        path = self.fx.root / 'report.pdf'; path.write_bytes(b'%PDF exact desktop bytes')
        self.fx.turns = [{'id': 'turn', 'status': 'completed', 'completedAt': 1, 'items': [
            self.fx.receipt(prompt), {'id': 'assistant', 'type': 'agentMessage', 'text': '[report](report.pdf)'}]}]
        code, packet = self.export(['turn:assistant', 'turn:receipt'])
        self.assertEqual(code, 200, packet)
        self.assertEqual([m['id'] for m in packet['package']['messages']], ['turn:receipt', 'turn:assistant'])
        self.assertEqual(packet['package']['messages'][0]['text'], '')
        self.assertEqual([a['name'] for a in packet['assets']], ['截图.png', 'report.pdf'])
        self.assertEqual(packet['package']['issues'], [])
        self.assertNotIn('_bridge_delivery', json.dumps(packet))
        self.assertEqual(self.call('/threads/' + THREAD + '/forward', {'message_ids': ['turn:receipt']}, token='bad')[0], 403)

    def test_selected_older_pages_are_read_in_native_order_and_repeated_cursor_fails(self):
        calls = []
        def history(tid, cursor, limit, *, export_text=False):
            self.assertTrue(export_text)
            calls.append(cursor)
            return ({'messages': [{'id': 'new', 'role': 'assistant', 'text': 'later'}], 'next_cursor': 'older'}
                if cursor is None else {'messages': [{'id': 'old', 'role': 'user', 'text': 'earlier'}]})
        with patch.object(bridge, 'history', side_effect=history):
            code, packet = self.export(['new', 'old'])
        self.assertEqual(code, 200, packet)
        self.assertEqual(calls, [None, 'older'])
        self.assertEqual([m['id'] for m in packet['package']['messages']], ['old', 'new'])
        with patch.object(bridge, 'history', return_value={'messages': [], 'next_cursor': 'same'}):
            self.assertEqual(self.export(['not-present'])[0], 503)

    def test_waiting_body_is_current_and_running_unreceived_message_is_not_guessed(self):
        accepted = self.fx.submit(text='new body'); jid = accepted['job_id']
        code, packet = self.export(['local:' + jid])
        self.assertEqual(code, 200, packet)
        self.assertEqual(packet['package']['messages'][0]['text'], 'new body')
        self.assertEqual(len(packet['assets']), 1)
        bridge.JOBS[jid]['status'] = 'running'
        self.assertEqual(self.export(['local:' + jid])[0], 409)


if __name__ == '__main__': unittest.main()
