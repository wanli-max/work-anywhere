"""Actual API -> relay -> bridge -> persistent assets. Synthetic data, no workers/models."""
import base64
import importlib.util
import json
import os
from pathlib import Path
import sys
import threading
import struct
import unittest
import urllib.error
import urllib.request
import uuid
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'services/api'), str(ROOT / 'services/bridge')]
import test_claude_bridge as fixture
from test_attachment_store import PNG, AID, image
from relays import Relays
from attachment_recovery_checks import check_resource_recovery


class AttachmentHTTPTests(unittest.TestCase):
    def start(self, handler):
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def setUp(self):
        self.fixture = fixture.BridgeTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.b = self.fixture.bridge
        self.root = self.b.STATE_FILE.parent
        models = patch.object(self.b, 'model_catalog', return_value=[{'id': 'default', 'provider': 'claude'}])
        models.start(); self.addCleanup(models.stop)
        self.thread = self.fixture.submit()['thread_id']
        self.bridge = self.start(self.b.Handler)
        self.relays = Relays(self.root / 'relays.json')
        self.relays.items['device'] = {'id': 'device', 'label': 'device',
            'local_port': self.bridge.server_address[1], 'token': self.b.TOKEN}
        relays = self.relays

        class Gateway(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def send_json(self, code, value):
                body = json.dumps(value).encode()
                self.send_response(code); self.send_header('Content-Length', str(len(body)))
                self.end_headers(); self.wfile.write(body)
            def do_GET(self):
                if self.headers.get('X-Voiceide-Bridge-Token') != 'gateway-token':
                    return self.send_json(403, {'error': 'Forbidden'})
                if not self.path.startswith('/relay/'):
                    self.path = '/relay/device' + self.path
                relays.proxy(self, 'GET')
            def do_POST(self):
                if self.headers.get('X-Voiceide-Bridge-Token') != 'gateway-token':
                    return self.send_json(403, {'error': 'Forbidden'})
                if not self.path.startswith('/relay/'):
                    self.path = '/relay/device' + self.path
                relays.proxy(self, 'POST')

        self.gateway = self.start(Gateway)
        (self.root / 'gateway-token').write_text('gateway-token')
        machines = [{'id': 'host', 'bridge_port': self.gateway.server_address[1],
                     'bridge_token_file': str(self.root / 'gateway-token')}]
        (self.root / 'workspaces.json').write_text(json.dumps({'alice': {'machines': machines}, 'bob': {'machines': []}}))
        with patch.dict(os.environ, VOICEIDE_WORKSPACES=str(self.root / 'workspaces.json'),
                        VOICEIDE_PREFERENCES=str(self.root / 'preferences'),
                        VOICEIDE_SESSIONS=str(self.root / 'sessions.sqlite3')):
            spec = importlib.util.spec_from_file_location('attachment_api_test', ROOT / 'services/api/app.py')
            self.api_module = importlib.util.module_from_spec(spec); spec.loader.exec_module(self.api_module)
        class SyntheticLoginGateway(self.api_module.Handler):
            """The test's nginx identity boundary, with an opaque temporary session for browser downloads."""
            def workspace(self):
                identity = super().workspace()
                if identity: return identity
                cookies = SimpleCookie(); cookies.load(self.headers.get('Cookie', ''))
                token = cookies['lab-session'].value if 'lab-session' in cookies else None
                login = self.session_store.user(token)
                workspace = self.lookup_workspace(login) if login else None
                return (login, workspace) if workspace is not None else None
        self.api = self.start(SyntheticLoginGateway)
        self.api_module.ALLOWED_ORIGIN = 'http://127.0.0.1:' + str(self.api.server_address[1])
        self.api_module.Handler.allowed_origin = self.api_module.ALLOWED_ORIGIN
        self.base = '/api/codex/threads/' + self.thread

    def call(self, path, payload=None, user='alice', server=None, token=None, timeout=8):
        headers = {'X-WorkAnywhere-User': user} if user else {}
        if token: headers['X-Voiceide-Bridge-Token'] = token
        body = json.dumps(payload).encode() if payload is not None else None
        if body is not None: headers['Content-Type'] = 'application/json'
        request = urllib.request.Request('http://127.0.0.1:%d%s' % ((server or self.api).server_address[1], path),
                                         data=body, headers=headers)
        try:
            response = urllib.request.urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return response.status, response.read(), dict(response.headers)

    def submit_image(self):
        code, raw, _ = self.call(self.base + '/turns?machine=host/device',
            {'text': '  exact original  ', 'images': [image()], 'mode': 'queue', 'confirmed': True})
        self.assertEqual(code, 202, raw)
        return json.loads(raw)

    def test_large_image_and_file_share_exact_twenty_mib_budget(self):
        original = PNG + b'x' * (2 * 1024 * 1024 - len(PNG))
        ordinary = b'y' * (18 * 1024 * 1024)
        item = {'id': 'b' * 32, 'name': 'mixed.bin',
                'data': 'data:application/octet-stream;base64,' + base64.b64encode(ordinary).decode()}
        payload = {'text': 'large screenshot', 'images': [image(original)], 'files': [item],
                   'mode': 'queue', 'confirmed': True}
        code, raw, _ = self.call(self.base + '/turns?machine=host/device', payload, timeout=30)
        self.assertEqual(code, 202, raw[:300])
        accepted = json.loads(raw)
        self.assertEqual(len(accepted['attachments']), 2)
        for aid, expected in ((AID, original), ('b' * 32, ordinary)):
            code, data, _ = self.call(self.base + '/attachments/' + aid + '?machine=host/device', timeout=30)
            self.assertEqual(code, 200)
            self.assertEqual(data, expected)
        item['data'] = 'data:application/octet-stream;base64,' + base64.b64encode(ordinary + b'y').decode()
        code, raw, _ = self.call(self.base + '/turns?machine=host/device', payload, timeout=30)
        self.assertEqual(code, 400, raw[:300])
        self.assertIn('20 MiB', raw.decode())
        # The rejected request must leave the accepted source assets intact.
        self.assertEqual(self.b.asset_store().read(self.thread, AID)[1], original)
        self.bridge.shutdown(); self.bridge.server_close()
        with patch.dict(os.environ, WORKANYWHERE_CONFIG=str(self.root / 'config.json')):
            spec = importlib.util.spec_from_file_location('reopened_large_asset_bridge', ROOT / 'services/bridge/claude_bridge.py')
            reopened = importlib.util.module_from_spec(spec); spec.loader.exec_module(reopened)
        server = self.start(reopened.Handler)
        self.relays.items['device']['local_port'] = server.server_address[1]
        code, raw, _ = self.call(self.base + '?machine=host/device')
        self.assertEqual(code, 200)
        row = next(m for m in json.loads(raw)['messages'] if m['id'] == accepted['job_id'] + ':user')
        self.assertEqual(row['attachments'], accepted['attachments'])
        import forward_export
        packet = forward_export.build(self.thread, [row], {'message_ids': [row['id']]},
                                      reopened.asset_store(), self.root, allowed_roots=[])
        self.assertEqual(packet['package']['issues'], [])
        self.assertEqual(sorted(base64.b64decode(asset['data']) for asset in packet['assets']), sorted([original, ordinary]))

    def test_queue_history_and_resource_survive_reload(self):
        accepted = self.submit_image()
        code, raw, _ = self.call(self.base + '?machine=host/device')
        self.assertEqual(code, 200, raw)
        row = next(m for m in json.loads(raw)['messages'] if m['id'] == accepted['job_id'] + ':user')
        self.assertEqual(row['text'], '  exact original  ')
        self.assertEqual(row['attachments'], accepted['attachments'])
        code, raw, headers = self.call(self.base + '/attachments/' + AID + '?machine=host/device')
        self.assertEqual((code, raw), (200, PNG))
        self.assertEqual(headers['Content-Type'], 'image/png')
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
        self.assertTrue(headers['Content-Disposition'].startswith('inline;'))
        self.assertNotIn(str(self.root).encode(), json.dumps(accepted).encode())
        state = json.loads(self.b.STATE_FILE.read_text(encoding='utf-8'))
        self.assertEqual(state['jobs'][accepted['job_id']]['draft_text'], '  exact original  ')
        self.assertEqual(self.b.asset_store().read(self.thread, AID)[1], PNG)
        # Reload bridge code/state in a new listener, retaining only the temporary disk data.
        self.bridge.shutdown(); self.bridge.server_close()
        with patch.dict(os.environ, WORKANYWHERE_CONFIG=str(self.root / 'config.json')):
            spec = importlib.util.spec_from_file_location('reopened_asset_bridge', ROOT / 'services/bridge/claude_bridge.py')
            reopened = importlib.util.module_from_spec(spec); spec.loader.exec_module(reopened)
        server = self.start(reopened.Handler)
        self.relays.items['device']['local_port'] = server.server_address[1]
        self.assertEqual(reopened.STATE['jobs'][accepted['job_id']]['attachments'], accepted['attachments'])
        code, raw, _ = self.call(self.base + '/attachments/' + AID + '?machine=host/device')
        self.assertEqual((code, raw), (200, PNG))

    def test_no_login_wrong_machine_other_account_or_thread_are_denied(self):
        self.submit_image()
        path = self.base + '/attachments/' + AID
        self.assertEqual(self.call(path + '?machine=host/device', user=None)[0], 401)
        self.assertEqual(self.call(path + '?machine=host/device', user='bob')[0], 503)
        self.assertEqual(self.call(path + '?machine=absent')[0], 404)
        other = self.fixture.submit()['thread_id']
        self.assertEqual(self.call(path.replace(self.thread, other) + '?machine=host/device')[0], 404)
        self.assertEqual(self.call(path.replace(self.thread, str(uuid.uuid4())) + '?machine=host/device')[0], 404)
        self.assertEqual(self.call('/threads/' + self.thread + '/attachments/' + AID,
                                   server=self.bridge, token='wrong')[0], 403)

    def test_cold_attachment_missing_corrupt_and_repaired_source(self):
        accepted = self.submit_image()
        asset_id = accepted['attachments'][0]['id']
        path = self.base + '/attachments/' + asset_id + '?machine=host/device'
        check_resource_recovery(self, self.b.asset_store().directory, self.thread, asset_id, PNG,
            lambda: self.call(path))

    def test_shared_machine_requires_thread_ownership_and_revocation_is_immediate(self):
        self.submit_image()
        store = self.api_module.Handler.team_store
        share = store.upsert_share('alice', 'host', 'bob', ['claude'])
        path = self.base + '/attachments/' + AID + '?machine=' + share['machine_id']
        self.assertEqual(self.call(path, user='bob')[0], 403)
        store.record_thread(self.thread, share, 'claude')
        self.assertEqual(self.call(path, user='bob')[:2], (200, PNG))
        store.revoke_share('alice', share['id'])
        self.assertEqual(self.call(path, user='bob')[0], 503)

    def test_corrupt_attachment_index_reports_retriable_error_without_path_leaks(self):
        self.submit_image()
        self.b.asset_store().database.write_bytes(b'not a SQLite database')
        for path in (self.base, self.base + '/attachments/' + AID):
            code, raw, _ = self.call(path + '?machine=host/device')
            self.assertEqual(code, 503, raw)
            self.assertIn('error', json.loads(raw))
            self.assertNotIn(str(self.root).encode(), raw)

    def test_arbitrary_file_is_downloaded_not_executed_and_identity_conflicts_do_not_overwrite(self):
        raw = b'<html><script>alert(1)</script></html>'
        payload = {'text': '', 'confirmed': True, 'mode': 'queue', 'files': [
            {'id': 'b' * 32, 'name': 'example.html', 'type': 'text/html',
             'data': 'data:text/html;base64,' + base64.b64encode(raw).decode()}]}
        code, body, _ = self.call(self.base + '/turns?machine=host/device', payload)
        self.assertEqual(code, 202, body)
        code, body, headers = self.call(self.base + '/attachments/' + 'b' * 32 + '?machine=host/device')
        self.assertEqual((code, body), (200, raw))
        self.assertEqual(headers['Content-Type'], 'application/octet-stream')
        self.assertTrue(headers['Content-Disposition'].startswith('attachment;'))
        before = len(self.b.STATE['jobs'])
        payload['files'][0]['data'] = 'data:text/html;base64,' + base64.b64encode(b'changed').decode()
        self.assertEqual(self.call(self.base + '/turns?machine=host/device', payload)[0], 409)
        self.assertEqual(len(self.b.STATE['jobs']), before)
        self.assertEqual(self.b.asset_store().read(self.thread, 'b' * 32)[1], raw)

    def test_native_image_only_history_survives_full_and_incremental_parsing(self):
        accepted = self.fixture.submit(text='', images=[image()])
        native_id = str(uuid.UUID(accepted['job_id']))
        row = {'uuid': native_id, 'type': 'user', 'message': {'content': [
            {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png',
                                       'data': base64.b64encode(PNG).decode()}}]}}
        path = self.root / 'native.jsonl'
        path.write_text(json.dumps(row) + '\n', encoding='utf-8')
        item = {'provider': 'claude', 'native_path': str(path)}
        native = self.b.native_sessions
        for rows in (native._read_history(item), native._parse_claude_tail_lines([(0, json.dumps(row))])):
            self.assertEqual(len(rows), 1)
            enriched = self.b.asset_store().enrich(accepted['thread_id'], rows)
            self.assertEqual(enriched[0]['text'], '')
            self.assertEqual(enriched[0]['attachments'], accepted['attachments'])


def checkerboard_png():
    # A visible, non-private checkerboard; a one-pixel fixture cannot prove useful image layout.
    width, height = 320, 180
    pixels = b''.join(b'\0' + bytes(channel for x in range(width)
        for channel in ((32, 120, 220) if (x // 40 + y // 30) % 2 else (245, 185, 50)))
        for y in range(height))
    def chunk(kind, data):
        return struct.pack('!I', len(data)) + kind + data + struct.pack('!I', zlib.crc32(kind + data))
    picture = b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('!2I5B', width, height, 8, 2, 0, 0, 0))
    picture += chunk(b'IDAT', zlib.compress(pixels)) + chunk(b'IEND', b'')
    return picture


def browser_fixture():
    """A real isolated HTTP stack; completion writes a synthetic native transcript, never invokes a model."""
    case = AttachmentHTTPTests()
    try:
        case.setUp()
        home_patch = patch('pathlib.Path.home', return_value=case.root)
        home_patch.start(); case.addCleanup(home_patch.stop)
        codex = os.environ.get('ASSET_BACKEND') == 'codex'
        case.b.MULTI = codex
        if codex:
            for active in (patch.object(case.b.native_sessions, 'HOME', case.root),
                           patch.object(case.b.native_sessions, 'discover', return_value=[]),
                           patch.object(case.b.native_sessions, 'codex_binary', return_value='synthetic-codex'),
                           patch.object(case.b.codex_native, 'probe_capabilities', return_value={}),
                           patch.object(case.b, 'managed_project_paths', return_value=[]),
                           patch.object(case.b.native_sessions, 'codex_attachment_ids_available', return_value=True),
                           patch.object(case.b, 'model_catalog', return_value=[{'id': 'default', 'provider': 'codex'}])):
                active.start(); case.addCleanup(active.stop)
            case.b.STATE['threads'][case.thread]['provider'] = 'codex'
            case.b.STATE['threads'][case.thread]['native_id'] = case.thread
        picture = checkerboard_png()
        accepted = case.fixture.submit(tid=case.thread, text='  exact original  ', images=[image(raw=picture)], mode='queue')
        rows = []
        native_path = case.root / 'browser-native.jsonl'

        def settle():
            count = 0; added = []
            for job in case.b.STATE['jobs'].values():
                if job['status'] != 'waiting': continue
                if codex:
                    from image_attachments import attachment_client_id
                    rows.append({'type': 'event_msg', 'payload': {'type': 'user_message',
                        'message': job['input_text'], 'client_id': attachment_client_id(job['id']) if job.get('attachments') else None}})
                else:
                    content = case.b.asset_store().claude_content(job['input_text'], job['thread_id'], job.get('attachments', []))
                    rows.append({'uuid': str(uuid.UUID(job['id'])), 'parentUuid': rows[-1]['uuid'] if rows else None,
                                 'type': 'user', 'message': {'content': content}})
                added.append(rows[-1])
                job['status'] = 'completed'; count += 1
            native_path.write_text('\n'.join(json.dumps(row) for row in rows) + '\n', encoding='utf-8')
            case.b.STATE['threads'][case.thread]['native_path'] = str(native_path)
            with case.b.LOCK: case.b.save({})
            lines = [(i, json.dumps(row)) for i, row in enumerate(added)]
            parsed = (case.b.native_sessions._parse_codex_tail_lines(lines, case.thread) if codex else
                      case.b.native_sessions._parse_claude_tail_lines(lines))
            for message in parsed: case.b.emit_stream_message(case.thread, message)
            return count

        settle()
        print(json.dumps({'port': case.api.server_address[1], 'thread': case.thread, 'asset': AID,
                          'session': case.api_module.Handler.session_store.create('alice', False),
                          'png': base64.b64encode(picture).decode(),
                          'boundary': 'real HTTP/storage; synthetic native transcript; no model'}), flush=True)
        for line in sys.stdin:
            command = json.loads(line)
            if command['op'] == 'settle': print(json.dumps({'settled': settle()}), flush=True)
            elif command['op'] == 'fail':
                job = case.b.STATE['jobs'][command['job']]
                job['status'] = 'failed'; job['error'] = 'synthetic queued failure ' + job['id']
                job.pop('started_at', None)
                with case.b.LOCK: case.b.save({})
                print(json.dumps({'failed': job['id']}), flush=True)
            elif command['op'] == 'stop': break
    finally:
        case.doCleanups()


if __name__ == '__main__':
    if '--browser-fixture' in sys.argv: browser_fixture()
    else: unittest.main()
