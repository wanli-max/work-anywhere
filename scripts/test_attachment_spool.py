"""Attachment transport bounds, disk errors, and response resource ownership."""
import io
import tempfile
import unittest
import threading
import time
from pathlib import Path
from urllib.parse import urlencode
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from types import SimpleNamespace
from unittest.mock import Mock, patch
import test_attachment_http as fixture


class Source(io.BytesIO):
    def __init__(self, body, length=None, mime='application/octet-stream'):
        super().__init__(body)
        self.headers = Message()
        self.headers['Content-Type'] = mime
        if length is not None:
            self.headers['Content-Length'] = str(length)
        self.status = 200
        self.read_sizes = []

    def read(self, size=-1):
        self.read_sizes.append(size)
        return super().read(size)


class SpoolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.case = fixture.AttachmentHTTPTests()
        cls.case.setUp()
        cls.api = cls.case.api_module

    @classmethod
    def tearDownClass(cls):
        cls.case.doCleanups()

    def setUp(self):
        self.created = []
        self.original_temp = tempfile.TemporaryFile

    def create(self, **kwargs):
        handle = self.original_temp(**kwargs)
        self.created.append(handle)
        return handle

    def fetch(self, source):
        with patch.object(self.api.urllib.request, 'urlopen', return_value=source), \
             patch.object(self.api.tempfile, 'TemporaryFile', side_effect=self.create):
            return self.api.bridge_attachment('/bound-resource', base='http://synthetic.test',
                token_file=self.case.root / 'gateway-token', spool=True)

    def test_success_is_disk_backed_bounded_and_caller_owned(self):
        raw = b'\x00\xff' * 100000
        source = Source(raw, len(raw))
        code, body, resource = self.fetch(source)
        self.assertEqual(code, 200)
        self.assertTrue(source.closed)
        self.assertTrue(all(0 < n <= 65536 for n in source.read_sizes))
        self.assertFalse(body.closed)
        self.assertEqual(resource[0], 'application/octet-stream')
        with body:
            self.assertEqual(body.read(), raw)
        self.assertTrue(body.closed)

    def test_undeclared_oversize_closes_spool(self):
        code, body, resource = self.fetch(Source(b'x' * (20 * 1024 * 1024 + 1)))
        self.assertEqual(code, 502)
        self.assertIsNone(resource)
        self.assertIn('大小限制', body['error'])
        self.assertTrue(all(handle.closed for handle in self.created))

    def test_declared_oversize_invalid_length_and_active_content_rejected_before_spool(self):
        for source in (Source(b'', 20 * 1024 * 1024 + 1), Source(b'', 'bad'), Source(b'x', 1, 'text/html')):
            self.assertEqual(self.fetch(source)[0], 502)
            self.assertEqual(self.created, [])

    def test_truncated_resource_never_becomes_success_and_closes_spool(self):
        code, body, resource = self.fetch(Source(b'short', 100))
        self.assertEqual(code, 502)
        self.assertIn('不完整', body['error'])
        self.assertIsNone(resource)
        self.assertTrue(self.created[0].closed)

    def test_source_disconnect_after_first_chunk_closes_spool(self):
        source = Source(b'')
        source.read = Mock(side_effect=[b'x' * 65536, OSError('source disconnected')])
        code, body, resource = self.fetch(source)
        self.assertEqual(code, 503)
        self.assertFalse(body['online'])
        self.assertIsNone(resource)
        self.assertTrue(source.closed)
        self.assertTrue(self.created[0].closed)

    def test_upstream_close_failure_does_not_abandon_temporary_file(self):
        class ClosingFailure(Source):
            def __exit__(self, *args):
                super().__exit__(*args)
                raise OSError('upstream close failed')
        code, body, resource = self.fetch(ClosingFailure(b'content', 7))
        self.assertEqual(code, 503)
        self.assertIsNone(resource)
        self.assertTrue(self.created[0].closed)

    def test_local_disk_creation_and_write_failure_are_not_reported_offline(self):
        source = Source(b'content')
        with patch.object(self.api.urllib.request, 'urlopen', return_value=source), \
             patch.object(self.api.tempfile, 'TemporaryFile', side_effect=OSError('private disk details')):
            code, body, resource = self.api.bridge_attachment('/bound', base='http://synthetic.test',
                token_file=self.case.root / 'gateway-token', spool=True)
        self.assertEqual(code, 503)
        self.assertIn('临时传输存储', body['error'])
        self.assertNotIn('online', body)
        broken = Mock()
        broken.write.side_effect = OSError('private disk details')
        with patch.object(self.api.urllib.request, 'urlopen', return_value=Source(b'content')), \
             patch.object(self.api.tempfile, 'TemporaryFile', return_value=broken):
            code, body, resource = self.api.bridge_attachment('/bound', base='http://synthetic.test',
                token_file=self.case.root / 'gateway-token', spool=True)
        self.assertEqual(code, 503)
        broken.close.assert_called_once()
        self.assertNotIn('private disk', str(body))

    def test_client_disconnect_and_header_failure_close_owned_file(self):
        for failing_header in (False, True):
            with self.subTest(header=failing_header):
                source = self.original_temp(mode='w+b')
                source.write(b'x' * 100000)
                handler = SimpleNamespace(send_response=Mock(), send_header=Mock(), end_headers=Mock(),
                    wfile=Mock())
                (handler.end_headers if failing_header else handler.wfile.write).side_effect = BrokenPipeError()
                with self.assertRaises(BrokenPipeError):
                    self.api.Handler._write_attachment_file(handler, 200, 'application/octet-stream', source)
                self.assertTrue(source.closed)

    def test_real_http_concurrency_budget_rejects_then_recovers(self):
        accepted = self.case.submit_image()
        asset_id = accepted['attachments'][0]['id']
        path = self.case.base + '/attachments/' + asset_id + '?machine=host/device'
        image = Path(self.case.b.STATE['threads'][self.case.thread]['cwd']) / 'budget-image.png'
        image.write_bytes(fixture.PNG)
        image_path = self.case.base + '/image?' + urlencode({'path': image.name, 'machine': 'host/device'})
        ready, release = threading.Event(), threading.Event()
        lock, arrivals = threading.Lock(), []
        original = self.api.Handler._write_attachment_file
        def held(handler, *args):
            with lock:
                arrivals.append(True)
                if len(arrivals) == 4:
                    ready.set()
            if not release.wait(10):
                raise RuntimeError('synthetic test release missing')
            return original(handler, *args)
        with patch.object(self.api.Handler, '_write_attachment_file', held), ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(self.case.call, path) for _ in range(4)]
            try:
                self.assertTrue(ready.wait(5))
                self.assertEqual(self.case.call(path, user=None)[0], 401)
                code, body, _ = self.case.call(path)
                self.assertEqual(code, 503)
                self.assertIn(b'attachment_transfer_busy', body)
                self.assertEqual(self.case.call(image_path)[0], 503, 'legacy images share the attachment budget')
            finally:
                release.set()
            for future in futures:
                code, body, _ = future.result()
                self.assertEqual((code, body), (200, fixture.PNG))
        self.assertEqual(self.case.call(path)[:2], (200, fixture.PNG))
        self.assertEqual(self.case.call(image_path)[:2], (200, fixture.PNG))
        # Receiving the final byte may precede the server's with-source exit.
        deadline = time.monotonic() + 2
        while list(self.api.ATTACHMENT_SPOOL_DIR.iterdir()) and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(list(self.api.ATTACHMENT_SPOOL_DIR.iterdir()), [])

    def test_disconnect_releases_transfer_budget_as_well_as_file(self):
        source = self.original_temp(mode='w+b')
        source.write(b'content')
        handler = SimpleNamespace(send_response=Mock(), send_header=Mock(), end_headers=Mock(),
            wfile=Mock(), send_json=Mock())
        handler.wfile.write.side_effect = BrokenPipeError()
        handler._write_attachment_file = lambda *args: self.api.Handler._write_attachment_file(handler, *args)
        handler._serve_bridge_attachment = lambda *args: self.api.Handler._serve_bridge_attachment(handler, *args)
        with patch.object(self.api, 'bridge_attachment', return_value=(200, source, ('application/octet-stream', None))):
            with self.assertRaises(BrokenPipeError):
                self.api.Handler._serve_bound_attachment(handler, {'base': '', 'token_file': ''}, 'thread', 'asset')
        self.assertTrue(source.closed)
        shared_source = self.original_temp(mode='w+b')
        shared_source.write(b'shared snapshot')
        with patch('shared_images.read', return_value=({'mime_type': 'image/png'}, shared_source)):
            with self.assertRaises(BrokenPipeError):
                self.api.Handler._serve_shared_image(handler, {}, 'thread', 'message', 'reference', self.case.root)
        self.assertTrue(shared_source.closed)
        held = 0
        try:
            for _ in range(4):
                self.assertTrue(self.api.ATTACHMENT_TRANSFERS.acquire(blocking=False))
                held += 1
        finally:
            for _ in range(held):
                self.api.ATTACHMENT_TRANSFERS.release()

    def test_non_raster_legacy_response_closes_spool_and_is_not_sent(self):
        source = self.original_temp(mode='w+b')
        source.write(b'not an image')
        handler = SimpleNamespace(send_json=Mock(), _write_attachment_file=Mock())
        with patch.object(self.api, 'bridge_attachment', return_value=(200, source, ('application/octet-stream', None))):
            self.api.Handler._serve_bridge_attachment(handler, {'base': '', 'token_file': ''}, '/image', raster_only=True)
        self.assertTrue(source.closed)
        self.assertEqual(handler.send_json.call_args.args[0], 502)
        handler._write_attachment_file.assert_not_called()


    def test_pdf_preview_preserves_stream_and_inline_disposition(self):
        for download in (False, True):
            source = self.original_temp(mode='w+b')
            raw = b'%PDF-1.7 synthetic bounded preview'
            source.write(raw); source.seek(0)
            handler = SimpleNamespace(send_json=Mock(), _write_attachment_file=Mock())
            with patch.object(self.api, 'bridge_attachment', return_value=(200, source, ('application/octet-stream', None))):
                self.api.Handler._serve_bridge_attachment(handler, {'base': '', 'token_file': ''}, '/pdf', pdf_only=True, download=download)
            args = handler._write_attachment_file.call_args.args
            self.assertEqual(args[:2], (200, 'application/pdf'))
            self.assertEqual(args[3], 'attachment' if download else 'inline')
            self.assertEqual(args[2].read(), raw)
            source.close()

    def test_invalid_pdf_is_rejected_and_spool_closed(self):
        source = self.original_temp(mode='w+b')
        source.write(b'<html>not PDF</html>'); source.seek(0)
        handler = SimpleNamespace(send_json=Mock(), _write_attachment_file=Mock())
        with patch.object(self.api, 'bridge_attachment', return_value=(200, source, ('application/pdf', None))):
            self.api.Handler._serve_bridge_attachment(handler, {'base': '', 'token_file': ''}, '/pdf', pdf_only=True)
        self.assertTrue(source.closed)
        self.assertEqual(handler.send_json.call_args.args[0], 502)
        handler._write_attachment_file.assert_not_called()


if __name__ == '__main__':
    unittest.main()
