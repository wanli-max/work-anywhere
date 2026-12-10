"""Actual API/relay/bridge upload budget, synthetic queued jobs, no workers."""
import json
import http.client
import threading
import unittest
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
import test_attachment_http as fixture
from test_file_attachments import file


class UploadBudget(unittest.TestCase):
    def setUp(self):
        self.case = fixture.AttachmentHTTPTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.api = self.case.api_module
        self.path = self.case.base + '/turns?machine=host/device'
        self.raw = b'Z' * 1048576
        self.payload = {'confirmed': True, 'mode': 'queue', 'text': 'synthetic upload',
                        'files': [file(self.raw, 'synthetic.bin', 'application/octet-stream')]}

    def headers_only(self, user='alice'):
        connection = http.client.HTTPConnection('127.0.0.1', self.case.api.server_port, timeout=4)
        try:
            headers = {'Content-Type': 'application/json', 'Content-Length': str(2 * 1048576)}
            if user: headers['X-WorkAnywhere-User'] = user
            connection.request('POST', self.path, body=b'', headers=headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally: connection.close()

    def test_two_large_uploads_block_third_but_allow_small_message_and_recover(self):
        ready, release, lock = threading.Event(), threading.Event(), threading.Lock()
        arrivals = []
        original = self.api.Handler.bridge_request
        def held(handler, path, payload=None):
            if path.endswith('/turns') and payload and payload.get('files'):
                with lock:
                    arrivals.append(True)
                    if len(arrivals) == 2: ready.set()
                if not release.wait(10): raise RuntimeError('synthetic release missing')
            return original(handler, path, payload)
        count = len(self.case.b.STATE['jobs'])
        with patch.object(self.api.Handler, 'bridge_request', held), ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.case.call, self.path, self.payload) for _ in range(2)]
            try:
                self.assertTrue(ready.wait(5))
                # Neither authorization nor saturation should wait for a body.
                self.assertEqual(self.headers_only(user=None)[0], 401)
                code, body = self.headers_only()
                self.assertEqual(code, 503)
                self.assertEqual(body['code'], 'attachment_upload_busy')
                self.assertEqual(len(self.case.b.STATE['jobs']), count)
                small = {'confirmed': True, 'mode': 'queue', 'text': 'small message remains available'}
                self.assertEqual(self.case.call(self.path, small)[0], 202)
            finally: release.set()
            for future in futures:
                code, body, _ = future.result()
                self.assertEqual(code, 202)
                asset = json.loads(body)['attachments'][0]
                self.assertEqual(self.case.b.asset_store().read(self.case.thread, asset['id'])[1], self.raw)
        self.assertEqual(len(self.case.b.STATE['jobs']), count + 3)
        self.assertEqual(self.case.call(self.path, self.payload)[0], 202)

    def test_invalid_large_json_returns_slot(self):
        raw = b'{' * (1048576 + 1)
        request = urllib.request.Request('http://127.0.0.1:%d%s' % (self.case.api.server_port, self.path),
            data=raw, headers={'Content-Type': 'application/json', 'X-WorkAnywhere-User': 'alice'})
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(error.exception.code, 400)
        error.exception.close()
        acquired = 0
        try:
            for _ in range(2):
                self.assertTrue(self.api.LARGE_MESSAGE_UPLOADS.acquire(blocking=False))
                acquired += 1
        finally:
            for _ in range(acquired): self.api.LARGE_MESSAGE_UPLOADS.release()


if __name__ == '__main__':
    unittest.main()
