import base64
import hashlib
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'services/bridge'), str(ROOT / 'services/api')]
from image_attachments import attachment_prompt, MAX_FILE_BYTES


def file(raw=b'answer 7429', name='notes.txt', mime='text/plain'):
    return {'name': name, 'type': mime, 'data': 'data:' + mime + ';base64,' + base64.b64encode(raw).decode()}


class FileAttachmentTests(unittest.TestCase):
    def test_arbitrary_types_binary_encoding_and_missing_extensions(self):
        names = ['archive.zip', 'table.xlsx', 'program.exe', 'no-extension', 'legacy.txt', 'not-a-real.pdf', 'long.' + 'x' * 230]
        raw = b'\x00\xff\x80arbitrary original bytes'
        with tempfile.TemporaryDirectory() as directory:
            prompt = attachment_prompt('', None, directory, [file(raw, name, 'application/octet-stream') for name in names])
            entries = [json.loads(line) for line in prompt.splitlines() if line.startswith('{')]
            self.assertEqual([entry['name'] for entry in entries], names)
            for entry in entries:
                self.assertEqual(Path(entry['path']).read_bytes(), raw)
                self.assertLess(len(Path(entry['path']).name), 255)

    def test_http_over_limit_is_413_before_body_read_or_forward(self):
        from test_api_machines import MachineRoutingTests, THREAD
        from test_desktop_queue import QueueTests
        cloud, desktop = MachineRoutingTests(), QueueTests()
        cloud.setUp()
        desktop.setUp()
        try:
            cases = [(cloud.api.server_port, '/api/codex/threads/' + THREAD + '/turns?machine=218', {'X-WorkAnywhere-User': 'jontyhuang'}),
                     (desktop.server.server_port, '/threads/' + THREAD + '/turns', {'X-Voiceide-Bridge-Token': 'test-token'})]
            for port, path, headers in cases:
                connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                try:
                    connection.request('POST', path, body=b'', headers={**headers, 'Content-Type': 'application/json', 'Content-Length': str(32 * 1024 * 1024 + 1)})
                    response = connection.getresponse()
                    self.assertEqual(response.status, 413)
                    self.assertIn('32 MiB', json.loads(response.read())['error'])
                finally:
                    connection.close()
            self.assertEqual(cloud.b218.seen, [])
        finally:
            desktop.doCleanups()
            cloud.tearDown()

    def test_codex_native_images_survive_queue_and_rejected_steer(self):
        from test_claude_bridge import BridgeTests
        fixture = BridgeTests()
        fixture.setUp()
        try:
            bridge = fixture.bridge
            bridge.MULTI = True
            capability = patch.object(bridge.native_sessions, "codex_attachment_ids_available", return_value=True)
            capability.start(); fixture.addCleanup(capability.stop)
            image = {'data': 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l9sAAAAASUVORK5CYII='}
            with bridge.LOCK:
                response = bridge.submit(None, {'text': 'read image', 'images': [image], 'confirmed': True},
                                         {'provider': 'codex', 'root': str(bridge.ROOT)})
                job = bridge.claim_job()
            paths = job['image_paths']
            self.assertEqual(len(paths), 1)
            self.assertEqual(bridge.codex_native.build_codex_input(job['input_text'], [], image_paths=paths)[1], {'type': 'localImage', 'path': paths[0]})
            self.assertEqual(Path(paths[0]).read_bytes(), base64.b64decode(image['data'].split(',')[1]))
            bridge.RUNNING[job['id']] = {'steer': lambda text, message_id: False}
            queued = bridge.post_turn(response['thread_id'], {'text': 'another image', 'images': [image], 'mode': 'steer', 'confirmed': True})
            self.assertEqual(queued['steer'], 'queued')
            restored = bridge.STATE['jobs'][queued['job_id']]
            self.assertEqual(len(restored['image_paths']), 1)
            persisted = json.loads(bridge.STATE_FILE.read_text(encoding='utf-8'))
            self.assertEqual(persisted['jobs'][restored['id']]['image_paths'], restored['image_paths'])
        finally:
            fixture.doCleanups()

    def test_file_names_are_metadata_and_original_bytes_survive(self):
        contents = ['中文 file answer 7429'.encode(), b'%PDF-1.4\nfixture bytes\n%%EOF']
        with tempfile.TemporaryDirectory() as directory:
            prompt = attachment_prompt('', None, directory, [file(contents[0], 'my notes.txt'), file(contents[1], 'sample.pdf', 'application/pdf')])
            entries = [json.loads(line) for line in prompt.splitlines() if line.startswith('{')]
            self.assertEqual([item['name'] for item in entries], ['my notes.txt', 'sample.pdf'])
            for entry, expected in zip(entries, contents):
                path = Path(entry['path'])
                self.assertTrue(path.is_relative_to(Path(directory)))
                self.assertNotIn(entry['name'], path.name)
                self.assertEqual(path.read_bytes(), expected)

    def test_invalid_batch_is_rejected_before_any_disk_write(self):
        invalid = [[file(name='../../escape.txt')], [file(name='bad\x00name')],
                   [file(b'x' * (MAX_FILE_BYTES + 1))],
                   [file(b'x' * (MAX_FILE_BYTES // 2 + 1))] * 2]
        with tempfile.TemporaryDirectory() as directory:
            for files in invalid:
                with self.subTest(name=files[0]['name']), self.assertRaises(ValueError):
                    attachment_prompt('read', None, directory, files)
                self.assertEqual(list(Path(directory).iterdir()), [])

    def test_exact_file_budget_and_empty_text_file(self):
        with tempfile.TemporaryDirectory() as directory:
            prompt = attachment_prompt('', None, directory, [file(b'x' * MAX_FILE_BYTES), file(b'', 'empty.md')])
            entries = [json.loads(line) for line in prompt.splitlines() if line.startswith('{')]
            self.assertEqual(Path(entries[0]['path']).stat().st_size, MAX_FILE_BYTES)
            self.assertEqual(Path(entries[1]['path']).read_bytes(), b'')

    def test_desktop_http_queue_persists_file_path_and_exact_bytes(self):
        import desktop_bridge as bridge
        from test_desktop_queue import QueueTests, THREAD
        fixture = QueueTests()
        fixture.setUp()
        try:
            raw = b'\x00\xffunique binary attachment 7429'
            with patch.object(bridge, 'HOME', fixture.root), patch.object(bridge, 'queue_worker'), \
                 patch.object(bridge, 'visible_thread', return_value={'cwd': str(fixture.root)}):
                request = urllib.request.Request('http://127.0.0.1:' + str(fixture.server.server_port) + '/threads/' + THREAD + '/turns',
                    data=json.dumps({'text': '', 'files': [file(raw, 'archive.zip', 'application/zip')], 'confirmed': True, 'mode': 'queue'}).encode(),
                    headers={'Content-Type': 'application/json', 'X-Voiceide-Bridge-Token': 'test-token'})
                with urllib.request.urlopen(request) as response:
                    self.assertEqual(response.status, 202)
                    result = json.load(response)
                pending = json.loads((bridge.QUEUE_DIR / (result['job_id'] + '.json')).read_text(encoding='utf-8'))
                entry = next(json.loads(line) for line in pending['input_text'].splitlines() if line.startswith('{'))
                self.assertEqual(hashlib.sha256(Path(entry['path']).read_bytes()).digest(), hashlib.sha256(raw).digest())
        finally:
            fixture.doCleanups()

    def test_cloud_preserves_file_payload_above_old_request_limit(self):
        from test_api_machines import MachineRoutingTests, THREAD
        fixture = MachineRoutingTests()
        fixture.setUp()
        try:
            payload = {'text': '', 'files': [file(b'x' * (17 * 1024 * 1024), 'arbitrary.bin', 'application/octet-stream')], 'confirmed': True}
            code, _ = fixture.call_json('/api/codex/threads/' + THREAD + '/turns?machine=218', payload)
            self.assertEqual(code, 200)
            self.assertEqual(fixture.b218.bodies[-1], payload)
            self.assertEqual(fixture.b217.seen, [])
        finally:
            fixture.tearDown()


if __name__ == '__main__':
    unittest.main()
