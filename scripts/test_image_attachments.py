import base64
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services' / 'bridge'))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services' / 'api'))
from image_attachments import attachment_prompt, MAX_IMAGE_BYTES, MAX_FILE_BYTES, decode_attachments

PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l9sAAAAASUVORK5CYII=')
def image(raw=PNG, mime='image/png'):
    return {'data': 'data:' + mime + ';base64,' + base64.b64encode(raw).decode(), 'name': '../../escape.png'}


class AttachmentBudgetTests(unittest.TestCase):
    def file(self, raw):
        return {'name': 'renamed.bin', 'data': 'data:application/octet-stream;base64,' + base64.b64encode(raw).decode()}

    def test_large_screenshot_retains_original_bytes(self):
        raw = PNG + b'x' * (2 * 1024 * 1024)
        images, files = decode_attachments([image(raw)])
        self.assertEqual(images[0][0], raw)
        self.assertEqual(files, [])

    def test_exact_combined_budget_and_one_byte_over(self):
        raw = PNG + b'x' * (2 * 1024 * 1024 - len(PNG))
        ordinary = b'y' * (MAX_FILE_BYTES - len(raw))
        decoded, files = decode_attachments([image(raw)], [self.file(ordinary)])
        self.assertEqual(len(decoded[0][0]) + len(files[0][0]), MAX_FILE_BYTES)
        with self.assertRaises(ValueError):
            decode_attachments([image(raw)], [self.file(ordinary + b'y')])

    def test_renamed_image_files_do_not_bypass_image_count(self):
        with self.assertRaises(ValueError):
            decode_attachments([image()] * 4, [self.file(PNG)])

class ImageTests(unittest.TestCase):
    def test_roundtrip_multiple_images_uses_generated_local_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            prompt = attachment_prompt('看图', [image(), image()], directory)
            self.assertTrue(prompt.startswith('看图'))
            files = list(Path(directory).rglob('*.png'))
            self.assertEqual(len(files), 2)
            for path in files:
                self.assertEqual(path.read_bytes(), PNG)
                self.assertIn(str(path.resolve()), prompt)
            self.assertNotIn('escape.png', prompt)
            self.assertNotIn('base64', prompt)

    def test_image_only_and_plain_text(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertIn('请查看附图', attachment_prompt('', [image()], directory))
            self.assertEqual(attachment_prompt('plain', None, directory), 'plain')

    def test_invalid_attachments_leave_no_files(self):
        invalid = ['bad', [image()] * 5, [None], [{'data': 'data:image/png;base64,@@@'}],
                   [image(b'not an image')], [image(PNG, 'image/jpeg')],
                   [image(b'\x89PNG\r\n\x1a\n' + b'x' * MAX_IMAGE_BYTES)],
                   [image(b'\x89PNG\r\n\x1a\n' + b'x' * (MAX_IMAGE_BYTES // 2))] * 2]
        with tempfile.TemporaryDirectory() as directory:
            for images in invalid:
                with self.subTest(images=str(images)[:60]), self.assertRaises(ValueError):
                    attachment_prompt('hello', images, directory)
                self.assertEqual(list(Path(directory).iterdir()), [])

    def test_cli_queued_image_is_saved_on_the_target_machine(self):
        from test_claude_bridge import BridgeTests
        fixture = BridgeTests()
        fixture.setUp()
        try:
            result = fixture.submit(text='', images=[image()])
            job = fixture.bridge.STATE['jobs'][result['job_id']]
            self.assertEqual(job['input_text'], '', 'image input is separate from the original empty text')
            self.assertEqual(job['draft_text'], '')
            self.assertEqual(job['attachments'][0]['kind'], 'image')
            self.assertEqual(result['attachments'], job['attachments'])
            files = list(Path(fixture.tmp.name).rglob('*.png'))
            self.assertEqual(len(files), 1)
            self.assertEqual(files[0].read_bytes(), PNG)
        finally:
            fixture.doCleanups()

    def test_desktop_queue_keeps_image_path_and_bytes(self):
        import desktop_bridge as bridge
        import threading
        import urllib.request
        from http.server import ThreadingHTTPServer
        from unittest.mock import patch
        tid = '11111111-1111-1111-1111-111111111111'
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            token = home / 'token'
            token.write_text('test-token')
            with patch.object(bridge, 'HOME', home), patch.object(bridge, 'TOKEN_FILE', token), \
                 patch.object(bridge, 'QUEUE_DIR', home / 'pending'), patch.object(bridge, 'JOBS', {}), \
                 patch.object(bridge, 'queue_worker'), \
                 patch.object(bridge, 'visible_thread', return_value={'cwd': directory}):
                server = ThreadingHTTPServer(('127.0.0.1', 0), bridge.Handler)
                threading.Thread(target=server.serve_forever, daemon=True).start()
                try:
                    body = json.dumps({'text': '', 'confirmed': True, 'images': [image()], 'mode': 'queue'}).encode()
                    request = urllib.request.Request('http://127.0.0.1:' + str(server.server_address[1]) + '/threads/' + tid + '/turns',
                        data=body, headers={'Content-Type': 'application/json', 'X-Voiceide-Bridge-Token': 'test-token'})
                    with urllib.request.urlopen(request) as response:
                        self.assertEqual(response.status, 202)
                        result = json.load(response)
                    saved = json.loads((home / 'pending' / (result['job_id'] + '.json')).read_text(encoding='utf-8'))
                    files = list(home.rglob('*.png'))
                    self.assertEqual(len(files), 1)
                    self.assertEqual(files[0].read_bytes(), PNG)
                    paths=[json.loads(line)['path'] for line in saved['input_text'].splitlines() if line.startswith('{')]
                    self.assertIn(str(files[0].resolve()), paths)
                finally:
                    server.shutdown()
                    server.server_close()

    def test_cloud_forwards_large_image_to_selected_machine(self):
        from test_api_machines import MachineRoutingTests, THREAD
        fixture = MachineRoutingTests()
        fixture.setUp()
        try:
            payload = {'confirmed': True, 'text': '', 'images': [image(PNG + b'x' * 100000)]}
            status, response = fixture.call_json('/api/codex/threads/' + THREAD + '/turns?machine=218', payload)
            self.assertEqual(status, 200)
            self.assertEqual(response['bridge'], '218')
            self.assertEqual(fixture.b218.bodies[-1], payload)
            self.assertEqual(fixture.b217.seen, [])
        finally:
            fixture.tearDown()

if __name__ == '__main__':
    unittest.main()
