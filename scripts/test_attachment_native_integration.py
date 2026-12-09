"""Regression for combining native mentions/speed with image attachments; no model calls."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services/bridge'))
import codex_native
import test_claude_bridge

class NativeAttachmentTests(unittest.TestCase):
    def setUp(self):
        fixture = test_claude_bridge.BridgeTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.bridge = fixture.bridge
    def test_one_input_preserves_text_mentions_and_native_images(self):
        mention = {'name': 'example', 'path': 'plugin://example'}
        items = codex_native.build_codex_input('inspect', [mention], image_paths=['/tmp/image.png'])
        self.assertEqual([item['type'] for item in items], ['text', 'mention', 'localImage'])
        self.assertIn('inspect', items[0]['text'])
        self.assertEqual(items[1], {'type': 'mention', **mention})
        self.assertEqual(items[2]['path'], '/tmp/image.png')

    def test_steer_fallback_keeps_speed_images_mentions_and_permission(self):
        bridge = self.bridge
        job = {'id': 'job', 'thread_id': 'thread', 'status': 'running', 'speed': 'fast', 'model': 'default', 'permission': 'full'}
        mention = {'name': 'example', 'path': 'plugin://example'}
        state = {'threads': {'thread': {'messages': []}}, 'jobs': {'job': job}}
        with patch.object(bridge, 'STATE', state), patch.object(bridge, 'RUNNING', {'job': {'steer': lambda *args: False}}), patch.object(bridge, 'save'):
            result = bridge.steer_running_job('thread', 'inspect', 'default', 'fast', image_paths=['/tmp/image.png'], mentions=[mention])
            self.assertEqual(result['status'], 'steered')
            bridge.requeue_steer(job, result['message_id'])
            queued = state['jobs'][job['steers'][0]['queued_as']]
            self.assertEqual((queued['speed'], queued['permission']), ('fast', 'full'))
            self.assertEqual(queued['image_paths'], ['/tmp/image.png'])
            self.assertEqual(queued['mentions'], [mention])
            self.assertEqual(queued['input_text'], 'inspect')
            bridge.requeue_steer(job, result['message_id'])
            self.assertEqual(len(state['jobs']), 2)

    def test_speed_change_does_not_steer_or_consume_attachment(self):
        bridge = self.bridge
        job = {'id': 'job', 'thread_id': 'thread', 'status': 'running', 'speed': 'fast'}
        state = {'threads': {'thread': {'messages': []}}, 'jobs': {'job': job}}
        with patch.object(bridge, 'STATE', state), patch.object(bridge, 'RUNNING', {'job': {'steer': lambda *args: True}}), patch.object(bridge, 'save') as save:
            self.assertIsNone(bridge.steer_running_job('thread', 'inspect', 'default', None, image_paths=['/tmp/image.png']))
            self.assertEqual(state['threads']['thread']['messages'], [])
            save.assert_not_called()

if __name__ == '__main__':
    unittest.main()
