"""Original legacy upload records need an independent native imageView in the same turn."""
import json
import base64
import os
from pathlib import Path
import sys
import unittest
import uuid
from unittest.mock import patch

import test_desktop_structured_attachments as fixture
from test_attachment_http import checkerboard_png


class LegacyImageTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixture.DesktopAssetTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.root = self.fx.root
        self.spool = self.root / '.config/voice-ide/images'
        self.image = self.spool / ('a' * 32) / '1.png'
        self.image.parent.mkdir(parents=True)
        self.image.write_bytes(checkerboard_png())
        self.wire = '原话保留\n\n[用户粘贴的图片]\n请使用图片查看工具读取以下本机图片，再回答用户：\n' + str(self.image)
        self.receipt = self.fx.receipt(self.wire, ident='legacy-receipt')
        self.view = {'type': 'imageView', 'id': 'native-view', 'path': str(self.image)}
        self.turn = {'id': 'legacy-turn', 'status': 'completed', 'completedAt': 123,
                     'items': [self.receipt, self.view]}
        self.fx.turns[:] = [self.turn]

    def history(self):
        code, raw, _ = self.fx.call('/threads/' + fixture.THREAD)
        self.assertEqual(code, 200, raw)
        return json.loads(raw)['messages']

    def test_original_message_has_bound_image_copy_and_survives_source_removal(self):
        row = next(r for r in self.history() if r.get('role') == 'user')
        self.assertEqual(row['text'], '原话保留')
        self.assertEqual(len(row['attachments']), 1)
        asset = row['attachments'][0]
        path = '/threads/' + fixture.THREAD + '/attachments/' + asset['id']
        code, raw, _ = self.fx.call(path)
        self.assertEqual((code, raw), (200, checkerboard_png()))
        self.image.unlink()
        again = next(r for r in self.history() if r.get('role') == 'user')
        self.assertEqual(again['attachments'], row['attachments'])
        self.assertEqual(again['text'], '原话保留')
        self.assertEqual(self.fx.call(path)[1], checkerboard_png())
        self.assertEqual(self.fx.call(path.replace(fixture.THREAD, fixture.OTHER))[0], 404)
        self.assertEqual(self.fx.call(path, token='wrong')[0], 403)

    def test_text_or_unrelated_native_records_never_grant_file_access(self):
        cases = [
            [self.receipt],
            [self.view, self.receipt],
            [self.receipt, self.view | {'path': str(self.root / 'other.png')}],
            [self.receipt | {'namespace': 'other'}, self.view],
            [self.fx.receipt(self.wire, thread=fixture.OTHER), self.view],
            [{'type': 'userMessage', 'id': 'ordinary', 'content': [{'type': 'text', 'text': self.wire}]}, self.view],
        ]
        with patch.object(fixture.bridge.legacy_images, 'read_link') as opened:
            # Native fixture RPC already holds its data; no source image should be opened.
            for items in cases:
                with self.subTest(items=len(items)):
                    self.turn['items'] = items
                    rows = self.history()
                    self.assertTrue(all(not r.get('attachments') for r in rows))
            opened.assert_not_called()

    def test_two_inputs_in_one_turn_consume_only_their_own_later_image_views(self):
        second = self.spool / ('b' * 32) / '1.png'
        second.parent.mkdir()
        second.write_bytes(checkerboard_png())
        wire = self.wire.replace(str(self.image), str(second)).replace('原话保留', '第二条原话')
        receipt = self.fx.receipt(wire, ident='second-receipt')
        view = self.view | {'id': 'second-view', 'path': str(second)}
        self.turn['items'] = [self.receipt, self.view, receipt, view]
        users = [row for row in self.history() if row['role'] == 'user']
        self.assertEqual([row['text'] for row in users], ['原话保留', '第二条原话'])
        self.assertNotEqual(users[0]['attachments'][0]['id'], users[1]['attachments'][0]['id'])

    def test_one_image_view_cannot_bind_both_pending_inputs(self):
        # Same text/path is not enough: the native observation belongs to the latest input only.
        self.turn['items'] = [self.receipt, self.receipt | {'id': 'second-receipt'}, self.view]
        users = [row for row in self.history() if row['role'] == 'user']
        self.assertFalse(users[0].get('attachments'))
        self.assertEqual(len(users[1]['attachments']), 1)

    def test_other_turn_and_nonspool_paths_are_not_attachment_authority(self):
        with patch.object(fixture.bridge.legacy_images, 'read_link') as opened:
            self.turn['items'] = [self.receipt]
            self.fx.turns.append({'id': 'other-turn', 'items': [self.view]})
            self.assertTrue(all(not row.get('attachments') for row in self.history()))
            self.fx.turns.pop()
            other = self.root / 'private.png'
            other.write_bytes(checkerboard_png())
            wire = self.wire.replace(str(self.image), str(other))
            self.turn['items'] = [self.fx.receipt(wire), self.view | {'path': str(other)}]
            self.assertTrue(all(not row.get('attachments') for row in self.history()))
            opened.assert_not_called()

    def test_symlink_escape_cannot_copy_private_image(self):
        private = self.root / 'outside.png'
        private.write_bytes(checkerboard_png())
        self.image.unlink()
        try:
            self.image.symlink_to(private)
        except OSError:
            self.skipTest('File symlink privilege unavailable')
        rows = self.history()
        self.assertTrue(all(not row.get('attachments') for row in rows))
        self.assertFalse(fixture.bridge.asset_store().database.exists())

    def test_failed_read_does_not_hide_original_or_publish_partial_assets(self):
        self.image.unlink()
        row = next(r for r in self.history() if r.get('role') == 'user')
        self.assertEqual(row['text'], '原话保留')
        unavailable, = row['attachments']
        self.assertIn('不存在', unavailable['unavailable'])
        self.assertNotIn('sha256', unavailable)
        self.assertFalse(fixture.bridge.asset_store().for_message(fixture.THREAD, row['id']))
        with patch.object(fixture.bridge, 'project_roots', return_value=[{'root': str(self.root)}]):
            packet = fixture.bridge.export_forward(fixture.THREAD, {'message_ids': [row['id']]})
        self.assertEqual(packet['assets'], [])
        self.assertEqual(len(packet['package']['issues']), 1)
        self.image.write_bytes(checkerboard_png())
        recovered = next(r for r in self.history() if r.get('role') == 'user')
        self.assertEqual(recovered['text'], '原话保留')
        self.assertEqual(len(recovered['attachments']), 1)
        self.assertEqual(recovered['attachments'][0]['id'], unavailable['id'])
        self.assertNotIn('unavailable', recovered['attachments'][0])

    def test_symlink_to_another_upload_is_not_the_witnessed_attachment(self):
        other = self.spool / ('b' * 32) / '1.png'
        other.parent.mkdir()
        other.write_bytes(checkerboard_png())
        self.image.unlink()
        try:
            self.image.symlink_to(other)
        except OSError:
            self.skipTest('File symlink privilege unavailable')
        self.assertTrue(all(not row.get('attachments') for row in self.history()))

    def test_cloud_prepare_blocks_missing_image_then_copies_recovered_bytes_privately(self):
        import test_forward_prepare_http
        cloud = test_forward_prepare_http.ForwardPrepareHTTPTests()
        cloud.setUp()
        self.addCleanup(cloud.doCleanups)
        cloud.case.relays.items['device'].update(local_port=self.fx.fixture.server.server_port,
                                                token=fixture.bridge.TOKEN_FILE.read_text().strip())
        self.image.unlink()
        body = {'request_id': uuid.uuid4().hex, 'source_machine_id': 'host/device',
                'source_thread_id': fixture.THREAD, 'message_ids': ['legacy-turn:legacy-receipt']}
        with patch.object(fixture.bridge, 'project_roots', return_value=[{'root': str(self.root)}]):
            status, missing, _ = cloud.call('/api/inbox/prepare', body)
            self.assertEqual(status, 200, missing)
            self.assertEqual(missing['package']['assets'], [])
            self.assertEqual(len(missing['package']['issues']), 1)
            send = {'request_id': uuid.uuid4().hex, 'to': 'bob', 'draft_id': missing['id']}
            self.assertEqual(cloud.call('/api/inbox/send', send)[0], 422)
            self.assertEqual(cloud.fx.store.list_messages('bob'), [])
            cloud.fx.hook.assert_not_called()
            self.image.write_bytes(checkerboard_png())
            # Existing previews are immutable; recovery requires a newly prepared operation.
            self.assertEqual(len(cloud.call('/api/inbox/prepare', body)[1]['package']['issues']), 1)
            status, ready, _ = cloud.call('/api/inbox/prepare', body | {'request_id': uuid.uuid4().hex})
            self.assertEqual(status, 200, ready)
            self.assertEqual(ready['package']['issues'], [])
            asset, = ready['package']['assets']
            path = '/api/inbox/drafts/' + ready['id'] + '/attachments/' + asset['id']
            self.assertEqual(cloud.call(path)[1], checkerboard_png())
            self.assertEqual(cloud.call(path, user='bob')[0], 404)
            self.assertEqual(cloud.call(path, user='carol')[0], 404)
            self.assertEqual(ready['package']['messages'][0]['text'], '原话保留')


def browser_fixture():
    import test_attachment_http
    case = test_attachment_http.AttachmentHTTPTests()
    legacy = LegacyImageTests()
    try:
        case.setUp()
        legacy.setUp()
        if os.environ.get('LEGACY_SOURCE_MISSING'):
            legacy.image.unlink()
        bridge = fixture.bridge
        case.relays.items['device'].update(local_port=legacy.fx.fixture.server.server_port,
                                          token=bridge.TOKEN_FILE.read_text().strip())
        catalog = {'provider': 'multi', 'desktop_ui': True, 'online': True,
            'image_paste': True, 'file_attachments': True, 'shared_project_exports': 1, 'message_image_exports': 1,
            'providers': [{'id': 'codex', 'name': 'Codex', 'ready': True}],
            'projects': [{'id': 'legacy-project', 'name': 'legacy synthetic', 'root': str(legacy.root), 'provider': 'codex',
                'threads': [{'id': fixture.THREAD, 'title': 'legacy original', 'provider': 'codex',
                    'status': {'type': 'idle'}, 'runtime_phase': 'idle', 'can_accept_input': True}]}]}
        with patch.object(bridge, 'get_projects_snapshot', return_value=catalog), \
             patch.object(bridge, 'model_catalog', return_value={'models': [{'id': 'default', 'name': 'Default', 'provider': 'codex'}]}), \
             patch.object(bridge, 'project_roots', return_value=[{'root': str(legacy.root)}]):
            print(json.dumps({'port': case.api.server_port,
                'session': case.api_module.Handler.session_store.create('alice', False),
                'png': base64.b64encode(checkerboard_png()).decode()}), flush=True)
            for line in sys.stdin:
                command = json.loads(line)
                if command['op'] == 'stop':
                    break
                if command['op'] == 'remove_source':
                    legacy.image.unlink(missing_ok=True)
                    print(json.dumps({'removed': True}), flush=True)
                elif command['op'] == 'restore_source':
                    legacy.image.write_bytes(checkerboard_png())
                    print(json.dumps({'restored': True}), flush=True)
                elif command['op'] == 'new_missing':
                    legacy.image.unlink(missing_ok=True)
                    legacy.turn['id'] = 'legacy-turn-second'
                    print(json.dumps({'message_id': legacy.turn['id'] + ':legacy-receipt'}), flush=True)
                elif command['op'] == 'export':
                    packet = bridge.export_forward(fixture.THREAD, {'message_ids': [legacy.turn['id'] + ':legacy-receipt']})
                    print(json.dumps({'text': packet['package']['messages'][0]['text'],
                        'assets': len(packet['assets'])}), flush=True)
    finally:
        legacy.doCleanups()
        case.doCleanups()


if __name__ == '__main__':
    if '--browser-fixture' in sys.argv:
        browser_fixture()
    else:
        unittest.main()
