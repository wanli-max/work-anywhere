"""Durable target acceptance over real HTTP; no model workers or real accounts."""
import base64
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
from pathlib import Path
import sqlite3
import struct
import threading
import unittest
import urllib.error
import urllib.request
import uuid
from unittest.mock import patch
from http.server import ThreadingHTTPServer
import test_claude_bridge as fixture
from test_attachment_store import PNG, image
import forward_delivery as delivery
from image_attachments import decode_attachments


class ForwardDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixture.BridgeTests(); self.fx.setUp(); self.addCleanup(self.fx.doCleanups)
        self.b = self.fx.bridge; self.root = Path(self.fx.tmp.name)
        self.home = self.root / 'home'; self.home.mkdir()
        for active in (patch.object(self.b, 'model_catalog', return_value=[{'id': 'default', 'provider': 'claude'}]),
                       patch.object(Path, 'home', return_value=self.home)):
            active.start(); self.addCleanup(active.stop)
        self.tid = self.fx.submit()['thread_id']
        self.server = self.start(self.b.Handler)

    def start(self, handler):
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close); self.addCleanup(server.shutdown)
        return server

    def packet(self, **changes):
        return {'version': 1, 'target': {'kind': 'thread', 'thread_id': self.tid},
                'turn': {'text': '保留角色与附件的转发', 'images': [image()]}, **changes}

    def call(self, ident, packet=None, token='test-token', server=None):
        headers = {'X-Voiceide-Bridge-Token': token}
        raw = None
        if packet is not None: raw = json.dumps(packet).encode(); headers['Content-Type'] = 'application/json'
        request = urllib.request.Request('http://127.0.0.1:%d/forward-deliveries/%s' % ((server or self.server).server_port, ident),
                                         data=raw, headers=headers)
        try: response = urllib.request.urlopen(request, timeout=20)
        except urllib.error.HTTPError as error: response = error
        with response: return response.status, json.load(response)

    def test_async_creation_receipt_only_fills_one_complete_matching_thread(self):
        store = delivery.DeliveryStore(self.root / 'async-creation')
        ident, thread = uuid.uuid4().hex, str(uuid.uuid4())
        packet = self.packet(target={'kind': 'quick', 'provider': 'claude'}, turn={'text': 'synthetic', 'images': []})
        result = {'job_id': ident, 'thread_id': None, 'status': 'waiting', 'attachments': [], 'attachment_schema': 1}
        store.submit(ident, packet, lambda *args: result, lambda *args: None)
        self.assertIsNone(store.receipt(ident, lambda *args: None)['thread_id'])
        with self.assertRaises(delivery.DeliveryError):
            store.receipt(ident, lambda *args: {**result, 'job_id': 'f' * 32, 'thread_id': thread})
        with self.assertRaises(delivery.DeliveryError):
            store.receipt(ident, lambda *args: {**result, 'thread_id': thread,
                'attachments': [{'id': 'a' * 32, 'name': 'unexpected', 'kind': 'file', 'mime_type': 'application/octet-stream',
                                 'size': 1, 'sha256': '0' * 64}]})
        filled = store.receipt(ident, lambda *args: {**result, 'thread_id': thread})
        self.assertEqual(filled['thread_id'], thread)
        self.assertEqual(store.receipt(ident, lambda *args: self.fail('bound receipt must not retarget'))['thread_id'], thread)
        self.assertEqual(store.submit(ident, packet, lambda *args: self.fail('never submit twice'), lambda *args: None)['thread_id'], thread)

    def test_authenticated_exact_acceptance_replay_concurrency_and_identity(self):
        ident = uuid.uuid4().hex; packet = self.packet(); before = len(self.b.STATE['jobs'])
        self.assertEqual(self.call(ident, packet, token='wrong')[0], 403)
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.call(ident, packet), range(6)))
        self.assertTrue(all(code in (202, 409) for code, _ in results), results)
        self.assertEqual(len(self.b.STATE['jobs']), before + 1)
        self.assertEqual(self.call(ident)[0], 200)
        code, replay = self.call(ident, packet)
        self.assertEqual(code, 202); self.assertTrue(replay['replayed']); self.assertEqual(replay['job_id'], ident)
        job = self.b.STATE['jobs'][ident]
        self.assertEqual(job['draft_text'], packet['turn']['text']); self.assertEqual(job['status'], 'waiting')
        self.assertEqual(self.b.asset_store().read(self.tid, packet['turn']['images'][0]['id'])[1], PNG)
        self.assertNotIn(str(self.root), json.dumps(replay)); self.assertNotIn('_forward_delivery', replay)
        changed = self.packet(target={'kind': 'thread', 'thread_id': str(uuid.uuid4())})
        self.assertEqual(self.call(ident, changed)[0], 409)

    def test_restart_and_missing_final_journal_write_recover_only_durable_job(self):
        ident = uuid.uuid4().hex
        self.assertEqual(self.call(ident, self.packet())[0], 202)
        store = self.b.forward_delivery_store()
        with store._db() as db: db.execute("UPDATE deliveries SET state='sending',result=NULL WHERE id=?", (ident,))
        import os
        with patch.dict(os.environ, WORKANYWHERE_CONFIG=str(self.root / 'config.json')):
            spec = importlib.util.spec_from_file_location('forward_reopened', Path(fixture.__file__).parents[1] / 'services/bridge/claude_bridge.py')
            reopened = importlib.util.module_from_spec(spec); spec.loader.exec_module(reopened)
        server = self.start(reopened.Handler)
        with patch.object(reopened, 'submit', side_effect=AssertionError('receipt recovery must never resubmit')):
            code, recovered = self.call(ident, server=server)
            self.assertEqual(code, 200); self.assertEqual(recovered['job_id'], ident)
            self.assertEqual(self.call(ident, self.packet(), server=server)[0], 202)
        self.assertEqual(reopened.asset_store().read(self.tid, recovered['attachments'][0]['id'])[1], PNG)

    def test_corrupt_durable_state_is_explicit_uncertainty_not_permission_to_resubmit(self):
        ident = uuid.uuid4().hex; packet = self.packet()
        self.assertEqual(self.call(ident, packet)[0], 202)
        with self.b.forward_delivery_store()._db() as db:
            db.execute("UPDATE deliveries SET state='sending',result=NULL WHERE id=?", (ident,))
        self.b.STATE_FILE.write_text('{broken', encoding='utf-8')
        with patch.object(self.b, 'submit', side_effect=AssertionError('corrupt state is not a retry permit')):
            code, result = self.call(ident)
            self.assertEqual(code, 503, result); self.assertTrue(result['uncertain'])
            self.assertEqual(self.call(ident, packet)[0], 503)

    def test_failed_state_write_never_exposes_or_blindly_retries_unpersisted_work(self):
        ident = uuid.uuid4().hex; old_jobs = set(self.b.STATE['jobs'])
        with patch.object(self.b, 'save', side_effect=OSError('synthetic disk failure')):
            code, error = self.call(ident, self.packet())
        self.assertEqual(code, 503); self.assertTrue(error['uncertain'])
        self.assertEqual(set(self.b.STATE['jobs']), old_jobs)
        self.assertNotIn(ident, json.loads(self.b.STATE_FILE.read_text())['jobs'])
        with patch.object(self.b, 'submit', side_effect=AssertionError('unknown results must not be retried')):
            self.assertEqual(self.call(ident)[0], 409)
            self.assertEqual(self.call(ident, self.packet())[0], 409)

    def test_validation_rejection_can_retry_but_an_unrelated_job_is_never_overwritten(self):
        missing = str(uuid.uuid4()); ident = uuid.uuid4().hex
        packet = self.packet(target={'kind': 'thread', 'thread_id': missing})
        self.assertEqual(self.call(ident, packet)[0], 404)
        self.b.STATE['threads'][missing] = {**self.b.STATE['threads'][self.tid], 'id': missing}
        self.assertEqual(self.call(ident, packet)[0], 202)
        unrelated = self.fx.submit(text='other')['job_id']
        self.assertEqual(self.call(unrelated, self.packet())[0], 409)
        self.assertEqual(self.b.STATE['jobs'][unrelated]['input_text'], 'other')
        invalid = self.packet(target={'kind': 'quick', 'provider': 'claude', 'cwd': str(self.root)})
        self.assertEqual(self.call(uuid.uuid4().hex, invalid)[0], 400)

    def test_quick_and_project_creation_have_exactly_one_queued_job(self):
        ident = uuid.uuid4().hex; packet = self.packet(target={'kind': 'quick', 'provider': 'claude'})
        code, result = self.call(ident, packet); self.assertEqual(code, 202, result)
        self.assertEqual(Path(self.b.STATE['threads'][result['thread_id']]['cwd']), self.home / '.workanywhere-chat')
        self.assertEqual(self.call(ident, packet)[1]['thread_id'], result['thread_id'])
        pid = str(uuid.uuid4()); second = uuid.uuid4().hex
        with patch.object(self.b, 'catalog', return_value={pid: {'root': str(self.root), 'provider': 'claude'}}):
            code, result = self.call(second, self.packet(target={'kind': 'project', 'project_id': pid}))
        self.assertEqual(code, 202, result); self.assertEqual(self.b.STATE['jobs'][second]['thread_id'], result['thread_id'])

    def test_whole_forward_package_accepts_more_than_four_images_without_losing_any(self):
        # Eight valid, uncompressed PNGs exceed the old single-paste image budget.
        import test_attachment_http
        import zlib
        source = test_attachment_http.checkerboard_png(); position = 8; chunks = []
        while position < len(source):
            size = struct.unpack('!I', source[position:position+4])[0]
            kind, raw = source[position+4:position+8], source[position+8:position+8+size]
            if kind == b'IDAT': raw = zlib.compress(zlib.decompress(raw), level=0)
            chunks.append(struct.pack('!I', len(raw)) + kind + raw + struct.pack('!I', zlib.crc32(kind+raw)))
            position += size + 12
        raw = source[:8] + b''.join(chunks)
        images = [image(raw, uuid.uuid4().hex) for _ in range(8)]
        with self.assertRaises(ValueError): decode_attachments(images)
        packet = self.packet(turn={'text': '8 original images', 'images': images})
        code, result = self.call(uuid.uuid4().hex, packet); self.assertEqual(code, 202, result)
        self.assertEqual(len(result['attachments']), 8)
        for asset in result['attachments']: self.assertEqual(self.b.asset_store().read(self.tid, asset['id'])[1], raw)
        content = self.b.asset_store().claude_content('forwarded images', self.tid, result['attachments'])
        blocks = [item for item in content if item['type'] == 'image']
        self.assertEqual(len(blocks), 8)
        self.assertTrue(all(base64.b64decode(item['source']['data']) == raw for item in blocks))
        job = self.b.STATE['jobs'][result['job_id']]
        native = self.b.codex_native.build_codex_input(job['input_text'], [], image_paths=job['image_paths'])
        self.assertEqual(len([item for item in native if item['type'] == 'localImage']), 8)
        # An ordinary turn cannot opt into this policy with untrusted JSON flags.
        ordinary = {**packet['turn'], 'confirmed': True, 'mode': 'queue', 'forwarded': True}
        request = urllib.request.Request('http://127.0.0.1:%d/threads/%s/turns' % (self.server.server_port, self.tid),
            data=json.dumps(ordinary).encode(), headers={'Content-Type': 'application/json', 'X-Voiceide-Bridge-Token': 'test-token'})
        with self.assertRaises(urllib.error.HTTPError) as error: urllib.request.urlopen(request, timeout=10)
        self.assertEqual(error.exception.code, 400)
        error.exception.close()

    def test_twenty_mib_target_file_and_combined_image_overflow_are_not_text_fallbacks(self):
        raw = b'\x91' * (20 * 1024 * 1024); aid = uuid.uuid4().hex
        file = {'id': aid, 'name': '目标 文件.bin', 'data': 'data:application/octet-stream;base64,' + base64.b64encode(raw).decode()}
        packet = self.packet(turn={'text': 'file only', 'files': [file]})
        ident = uuid.uuid4().hex; code, result = self.call(ident, packet)
        self.assertEqual(code, 202, result); self.assertEqual(self.b.asset_store().read(self.tid, aid)[1], raw)
        before = len(self.b.STATE['jobs'])
        packet['turn']['images'] = [image()]
        self.assertEqual(self.call(uuid.uuid4().hex, packet)[0], 400)
        self.assertEqual(len(self.b.STATE['jobs']), before)

    def test_private_file_link_rewrite_never_changes_public_text_or_filename_metadata(self):
        aid = uuid.uuid4().hex; name = '[name](do-not-rewrite.pdf)'
        text = '[linked](from.pdf) [missing](missing.pdf) `[literal](missing.pdf)`'
        file = {'id': aid, 'name': name, 'type': 'application/pdf',
                'data': 'data:application/pdf;base64,' + base64.b64encode(b'exact file bytes').decode()}
        context = {'messages': [{'id': 'source', 'role': 'assistant', 'attachments': [aid],
                                 'links': [{'href': 'from.pdf', 'attachment_id': aid}]}]}
        packet = self.packet(turn={'text': text, 'files': [file], 'forward_context': context})
        code, result = self.call(uuid.uuid4().hex, packet); self.assertEqual(code, 202, result)
        job = self.b.STATE['jobs'][result['job_id']]
        self.assertEqual(job['draft_text'], text)
        self.assertIn('[linked](file:', job['input_text'])
        self.assertIn('[missing](about:blank#not-forwarded)', job['input_text'])
        self.assertIn('`[literal](missing.pdf)`', job['input_text'])
        self.assertIn(json.dumps({'name': name}, ensure_ascii=False)[1:-1], job['input_text'])


if __name__ == '__main__': unittest.main()
