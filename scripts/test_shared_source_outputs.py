"""Actual shared selected-message export; synthetic guest files, no model workers."""
import json
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
import uuid
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
import test_forward_prepare_http as fixture
from test_attachment_http import checkerboard_png
import forward_export
from file_preview import PreviewError


class SharedSourceOutputTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixture.ForwardPrepareHTTPTests(); self.fx.setUp(); self.addCleanup(self.fx.doCleanups)
        self.b, self.tid = self.fx.b, self.fx.tid
        self.team = self.fx.case.api_module.Handler.team_store
        self.share = self.team.upsert_share('alice', 'host', 'bob', ['claude'])
        self.root = self.b.ROOT / self.share['project_name']; self.root.mkdir()
        self.pdf = self.root / '报告 空格.pdf'; self.pdf.write_bytes(b'%PDF-synthetic guest-only output')
        self.picture = self.root / '图片.png'; self.picture.write_bytes(checkerboard_png())
        self.b.STATE['threads'][self.tid]['cwd'] = str(self.root)
        self.b.STATE['threads'][self.tid]['messages'] = [{'id': 'guest-output', 'role': 'assistant',
            'phase': 'final_answer', 'text': '[报告](<报告 空格.pdf>) ![图片](图片.png)'}]
        self.team.record_thread(self.tid, self.share, 'claude')
        for active in (patch.object(self.b.native_sessions, 'HOME', self.b.ROOT),
                       patch.object(self.b.native_sessions, 'discover', return_value=[])):
            active.start(); self.addCleanup(active.stop)

    def prepare(self, **extra):
        return self.fx.call('/api/inbox/prepare', {'request_id': uuid.uuid4().hex,
            'source_machine_id': self.share['machine_id'], 'source_thread_id': self.tid,
            'message_ids': ['guest-output'], **extra}, user='bob')

    def image_url(self, mid='guest-output', href='图片.png'):
        from urllib.parse import urlencode
        reference = hashlib.sha256((mid + '\0' + href).encode()).hexdigest()
        return '/api/codex/threads/' + self.tid + '/image?' + urlencode({
            'machine': self.share['machine_id'], 'message_id': mid, 'reference': reference})

    def test_shared_original_image_is_scoped_retained_and_revocable(self):
        with patch('forward_export.read_link', wraps=forward_export.read_link) as reader:
            code, raw, headers = self.fx.case.call(self.image_url(), user='bob')
        self.assertEqual(code, 200, raw); self.assertEqual(raw, self.picture.read_bytes())
        self.assertEqual(reader.call_count, 1)
        self.assertEqual(headers['Content-Type'], 'image/png')
        self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
        self.assertIn(self.fx.case.call(self.image_url(), user='carol')[0], (403,404,503))
        self.picture.unlink()
        with patch.object(self.b, 'export_forward', side_effect=AssertionError('use immutable cached copy')):
            self.assertEqual(self.fx.case.call(self.image_url(), user='bob')[1], raw)
        self.team.revoke_share('alice', self.share['id'])
        self.assertIn(self.fx.case.call(self.image_url(), user='bob')[0], (403,404,503))

    def test_shared_cached_image_uses_budget_and_recovers_after_slow_clients(self):
        url = self.image_url()
        expected = self.picture.read_bytes()
        self.assertEqual(self.fx.case.call(url, user='bob')[:2], (200, expected))
        self.picture.unlink()  # Recovery must use the independent retained snapshot.
        api = self.fx.case.api_module
        ready, release, lock = threading.Event(), threading.Event(), threading.Lock()
        arrivals = []
        original = api.Handler._write_attachment_file
        def hold(handler, *args):
            with lock:
                arrivals.append(True)
                if len(arrivals) == 4: ready.set()
            if not release.wait(10): raise RuntimeError('synthetic release missing')
            return original(handler, *args)
        with patch.object(api.Handler, '_write_attachment_file', hold), ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(self.fx.case.call, url, user='bob') for _ in range(4)]
            try:
                self.assertTrue(ready.wait(5))
                code, body, _ = self.fx.case.call(url, user='bob')
                self.assertEqual(code, 503)
                self.assertIn(b'attachment_transfer_busy', body)
            finally: release.set()
            for future in futures:
                self.assertEqual(future.result()[:2], (200, expected))
        self.assertEqual(self.fx.case.call(url, user='bob')[:2], (200, expected))

    def test_shared_image_href_encoding_and_unknown_message(self):
        from urllib.parse import urlencode
        url = '/api/codex/threads/' + self.tid + '/image?' + urlencode({
            'machine': self.share['machine_id'], 'message_id': 'guest-output', 'image_href': '图片.png'})
        self.assertEqual(self.fx.case.call(url, user='bob')[1], self.picture.read_bytes())
        with patch('forward_export.read_link', side_effect=AssertionError('unknown message cannot read')):
            self.assertEqual(self.fx.case.call(self.image_url(mid='not-native'), user='bob')[0], 409)

    def test_cached_image_provider_revocation_and_bad_bytes(self):
        original = self.b.export_forward
        def damaged(tid, payload):
            result = original(tid, payload)
            if result.get('assets'): result['assets'][0]['sha256'] = '0' * 64
            return result
        with patch.object(self.b, 'export_forward', side_effect=damaged):
            self.assertEqual(self.fx.case.call(self.image_url(), user='bob')[0], 502)
        self.assertEqual(self.fx.case.call(self.image_url(), user='bob')[0], 200)
        self.team.upsert_share('alice', 'host', 'bob', ['codex'])
        with patch.object(self.b, 'export_forward', side_effect=AssertionError('revoked provider no read')):
            self.assertEqual(self.fx.case.call(self.image_url(), user='bob')[0], 403)

    def test_shared_image_old_cap_and_missing_ack_fail_closed(self):
        original = self.b.snapshot
        def old():
            result = original(); result.pop('message_image_exports', None); return result
        with patch.object(self.b, 'snapshot', side_effect=old), patch.object(self.b, 'export_forward', side_effect=AssertionError('old bridge no reads')):
            self.assertEqual(self.fx.case.call(self.image_url(), user='bob')[0], 409)
        exporter = self.b.export_forward
        def no_ack(tid, payload):
            result = exporter(tid, payload); result.pop('image_reference_enforced', None); return result
        with patch.object(self.b, 'export_forward', side_effect=no_ack):
            self.assertEqual(self.fx.case.call(self.image_url(), user='bob')[0], 502)
        self.assertEqual(self.fx.case.call(self.image_url(href='not-linked.png'), user='bob')[0], 409)

    def test_guest_project_assistant_outputs_become_exact_private_copies(self):
        code, draft, _ = self.prepare()
        self.assertEqual(code, 200, draft)
        self.assertEqual(draft['package']['issues'], [])
        self.assertEqual(len(draft['package']['assets']), 2)
        expected = {self.pdf.name: self.pdf.read_bytes(), self.picture.name: self.picture.read_bytes()}
        for asset in draft['package']['assets']:
            resource = '/api/inbox/drafts/' + draft['id'] + '/attachments/' + asset['id']
            self.assertEqual(self.fx.call(resource, user='bob')[1], expected[asset['name']])
            self.assertEqual(self.fx.call(resource, user='carol')[0], 404)

    def test_unbound_recipient_has_authenticated_inbox_entry(self):
        code, raw, _ = self.fx.case.call('/', user='carol')
        self.assertEqual(code, 200); self.assertIn(b'href="/inbox"', raw)
        code, raw, _ = self.fx.case.call('/inbox', user='carol')
        self.assertEqual(code, 200); self.assertIn(b'id="inboxButton"', raw)
        self.assertEqual(self.fx.case.call('/inbox', user=None)[0], 401)

    def scope(self):
        project = next(p for p in self.b.catalog().values() if p['root'] == str(self.root))
        return {'project_id': project['id'], 'name': project['name'], 'provider': 'claude',
                'root_fingerprint': hashlib.sha256(project['root'].encode()).hexdigest()}

    def test_host_and_other_directories_stay_denied_even_with_global_preview_grant(self):
        secret = self.b.ROOT / 'host-only.pdf'; secret.write_bytes(b'host-only synthetic bytes')
        for link in ('../host-only.pdf', str(secret), secret.as_uri()):
            self.b.STATE['threads'][self.tid]['messages'][0]['text'] = '[host](<' + link + '>)'
            with patch('file_preview.configured_preview_roots', return_value=[str(self.b.ROOT)]):
                code, draft, _ = self.prepare(allow_local_links=True, shared_scope={'project_id': 'forged'})
            self.assertEqual(code, 200, draft)
            self.assertEqual(draft['package']['assets'], [])
            self.assertEqual(len(draft['package']['issues']), 1)

    def test_common_directory_remains_bound_assets_only(self):
        self.b.STATE['threads'][self.tid]['cwd'] = str(self.b.ROOT)
        self.b.STATE['threads'][self.tid]['messages'][0]['text'] = '![image](<' + self.picture.as_uri() + '>)'
        with patch('forward_export.read_link', side_effect=AssertionError('common directory must not grant raw file access')):
            code, draft, _ = self.prepare()
        self.assertEqual(code, 200, draft)
        self.assertFalse(draft['package']['assets'])
        self.assertTrue(draft['package']['issues'])

    def test_explicitly_omitted_links_do_not_need_project_discovery(self):
        packet = self.b.export_forward(self.tid, {'message_ids': ['guest-output'], 'allow_local_links': False})
        omitted = [issue['id'] for issue in packet['package']['issues']]
        self.assertEqual(len(omitted), 2)
        with patch('forward_prepare.shared_project_scope', side_effect=AssertionError('no unresolved file to authorize')):
            code, draft, _ = self.prepare(omit_ids=omitted)
        self.assertEqual(code, 200, draft); self.assertEqual(draft['package']['assets'], [])

    def test_old_bridge_capability_never_receives_a_local_file_grant(self):
        snapshot = self.b.snapshot
        def old_snapshot():
            result = snapshot(); result.pop('shared_project_exports', None); return result
        with patch.object(self.b, 'snapshot', side_effect=old_snapshot), patch('forward_export.read_link', side_effect=AssertionError('old bridge must remain bound-only')):
            code, draft, _ = self.prepare()
        self.assertEqual(code, 200, draft); self.assertEqual(draft['package']['assets'], [])
        self.assertTrue(draft['package']['issues'])

    def test_missing_scope_acknowledgment_cannot_stage_output_bytes(self):
        original = self.b.export_forward
        def missing_proof(tid, payload):
            result = original(tid, payload); result.pop('shared_scope_enforced', None); return result
        operation = uuid.uuid4().hex
        with patch.object(self.b, 'export_forward', side_effect=missing_proof):
            code, _, _ = self.prepare(request_id=operation)
        self.assertEqual(code, 502)
        self.assertIsNone(self.fx.fx.store.draft_for_request('bob', operation, {
            'source_machine_id': self.share['machine_id'], 'source_thread_id': self.tid,
            'message_ids': ['guest-output'], 'omit_ids': []}))

    def test_another_guest_namespace_cannot_be_claimed_as_a_subproject(self):
        workspaces = self.fx.case.root / 'workspaces.json'
        users = json.loads(workspaces.read_text()); users['bob-extra'] = {'machines': []}
        workspaces.write_text(json.dumps(users))
        other = self.b.ROOT / 'wa-team-bob-extra'; other.mkdir()
        (other / self.pdf.name).write_bytes(self.pdf.read_bytes())
        (other / self.picture.name).write_bytes(self.picture.read_bytes())
        self.b.STATE['threads'][self.tid]['cwd'] = str(other)
        code, draft, _ = self.prepare()
        self.assertEqual(code, 200, draft)
        self.assertEqual(draft['package']['assets'], [])
        self.assertTrue(draft['package']['issues'])

    def test_case_variant_of_another_guest_namespace_is_also_denied(self):
        workspaces = self.fx.case.root / 'workspaces.json'
        users = json.loads(workspaces.read_text()); users['bob-extra'] = {'machines': []}
        workspaces.write_text(json.dumps(users))
        other = self.b.ROOT / 'wa-team-bob-ExTrA'; other.mkdir()
        (other / self.picture.name).write_bytes(self.picture.read_bytes())
        self.b.STATE['threads'][self.tid]['cwd'] = str(other)
        self.b.STATE['threads'][self.tid]['messages'][0]['text'] = '![image](图片.png)'
        code, draft, _ = self.prepare()
        self.assertEqual(code, 200, draft); self.assertEqual(draft['package']['assets'], [])

    def test_project_containing_another_registered_guest_root_is_not_exclusive(self):
        other = self.root / 'wa-team-carol'; other.mkdir()
        other_tid = self.fx.case.fixture.submit()['thread_id']
        self.b.STATE['threads'][other_tid]['cwd'] = str(other)
        code, draft, _ = self.prepare()
        self.assertEqual(code, 200, draft); self.assertEqual(draft['package']['assets'], [])

    def test_truncated_guest_names_do_not_prove_exclusive_ownership(self):
        first, second = 'long-guest-' + 'x' * 40 + 'a', 'long-guest-' + 'x' * 40 + 'b'
        workspaces = self.fx.case.root / 'workspaces.json'
        users = json.loads(workspaces.read_text()); users.update({first: {'machines': []}, second: {'machines': []}})
        workspaces.write_text(json.dumps(users))
        share = self.team.upsert_share('alice', 'host', first, ['claude'])
        root = self.b.ROOT / share['project_name']; root.mkdir(); (root / 'image.png').write_bytes(self.picture.read_bytes())
        tid = self.fx.case.fixture.submit()['thread_id']
        self.b.STATE['threads'][tid].update(cwd=str(root), messages=[{'id': 'output', 'role': 'assistant', 'text': '![image](image.png)'}])
        self.team.record_thread(tid, share, 'claude')
        code, draft, _ = self.fx.call('/api/inbox/prepare', {'request_id': uuid.uuid4().hex,
            'source_machine_id': share['machine_id'], 'source_thread_id': tid, 'message_ids': ['output']}, user=first)
        self.assertEqual(code, 200, draft); self.assertEqual(draft['package']['assets'], [])

    def test_provider_revoke_stops_before_source_read(self):
        self.team.upsert_share('alice', 'host', 'bob', ['codex'])
        with patch.object(self.b, 'export_forward', side_effect=AssertionError('revoked provider must not read history')):
            self.assertEqual(self.prepare()[0], 403)

    def test_share_revoke_blocks_new_reads_but_keeps_private_prepared_copy(self):
        code, draft, _ = self.prepare(); self.assertEqual(code, 200, draft)
        self.team.revoke_share('alice', self.share['id'])
        with patch.object(self.b, 'export_forward', side_effect=AssertionError('revoked share must not read source')):
            self.assertIn(self.prepare()[0], (403, 404, 503))
        asset = next(a for a in draft['package']['assets'] if a['name'] == self.picture.name)
        self.assertEqual(self.fx.call('/api/inbox/drafts/' + draft['id'] + '/attachments/' + asset['id'], user='bob')[1], self.picture.read_bytes())

    def test_changed_project_and_provider_are_rejected_before_native_history(self):
        scope, catalog = self.scope(), self.b.catalog()
        native = self.root / 'synthetic-native.jsonl'; native.write_text('{}\n')
        self.b.STATE['threads'][self.tid]['native_path'] = str(native)
        self.b.STATE['threads'][self.tid]['cwd'] = str(self.b.ROOT)
        with patch.object(self.b, 'catalog', return_value=catalog), patch.object(self.b.native_sessions, 'history', side_effect=AssertionError('outside scope')):
            with self.assertRaises(forward_export.ExportError) as error:
                self.b.export_forward(self.tid, {'message_ids': ['guest-output'], 'shared_scope': scope, 'shared_source_provider': 'claude'})
            self.assertEqual(error.exception.status, 403)
        self.b.STATE['threads'][self.tid]['provider'] = 'codex'
        with patch.object(self.b.native_sessions, 'history', side_effect=AssertionError('changed provider')):
            with self.assertRaises(forward_export.ExportError) as error:
                self.b.export_forward(self.tid, {'message_ids': ['guest-output'], 'shared_source_provider': 'claude', 'allow_local_links': False})
            self.assertEqual(error.exception.status, 403)

    def test_stale_project_fingerprint_never_reads_files(self):
        scope = {**self.scope(), 'root_fingerprint': '0' * 64}
        with patch('forward_export.read_link', side_effect=AssertionError('stale root')):
            with self.assertRaises(forward_export.ExportError) as error:
                self.b.export_forward(self.tid, {'message_ids': ['guest-output'], 'shared_scope': scope})
        self.assertEqual(error.exception.status, 409)

    def test_frozen_root_detects_directory_symlink_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve(); safe = base / 'scope'; outside = base / 'outside'; relocated = base / 'relocated'
            safe.mkdir(); outside.mkdir(); (outside / 'out.pdf').write_bytes(b'do not read')
            self.assertTrue(safe.resolve().is_relative_to(base)); self.assertTrue(relocated.resolve().is_relative_to(base))
            safe.rename(relocated)
            try: os.symlink(outside, safe, target_is_directory=True)
            except OSError: self.skipTest('directory symlink unavailable')
            with self.assertRaises(PreviewError) as error:
                forward_export.read_link('out.pdf', str(safe), str(safe), 1024, allowed_roots=[], frozen_root=str(safe))
            self.assertEqual(error.exception.status, 403)


class DesktopSharedOutputTests(unittest.TestCase):
    def test_actual_desktop_export_checks_project_before_ipc(self):
        import test_desktop_structured_attachments as desktop
        case = desktop.DesktopAssetTests(); case.setUp(); self.addCleanup(case.doCleanups)
        picture = case.root / 'image.png'; picture.write_bytes(checkerboard_png())
        project = {'id': str(uuid.uuid4()), 'name': 'wa-team-bob', 'root': str(case.root)}
        scope = {'project_id': project['id'], 'name': project['name'], 'provider': 'codex',
                 'root_fingerprint': hashlib.sha256(project['root'].encode()).hexdigest()}
        case.turns = [{'id': 'output-turn', 'status': 'completed', 'items': [
            {'id': 'answer', 'type': 'agentMessage', 'phase': 'final_answer', 'text': '![image](image.png)'}]}]
        payload = {'message_ids': ['output-turn:answer'], 'shared_source_provider': 'codex', 'shared_scope': scope}
        with patch.object(desktop.bridge, 'project_roots', return_value=[project]):
            code, raw, _ = case.call('/threads/' + desktop.THREAD + '/forward', payload)
            self.assertEqual(code, 200, raw)
            self.assertEqual(json.loads(raw)['package']['issues'], [])
            self.assertEqual(len(json.loads(raw)['assets']), 1)
            with patch.object(desktop.bridge, 'rpc', side_effect=AssertionError('stale project must stop before IPC')):
                code, _, _ = case.call('/threads/' + desktop.THREAD + '/forward', {**payload, 'shared_scope': {**scope, 'name': 'another-guest'}})
                self.assertEqual(code, 409)


def browser_fixture():
    import base64
    import sys
    case = SharedSourceOutputTests()
    try:
        case.setUp()
        print(json.dumps({'port': case.fx.case.api.server_port, 'thread': case.tid, 'machine': case.share['machine_id'],
            'session': case.fx.case.api_module.Handler.session_store.create('bob', False),
            'recipient_session': case.fx.case.api_module.Handler.session_store.create('carol', False),
            'png': base64.b64encode(case.picture.read_bytes()).decode(), 'pdf': base64.b64encode(case.pdf.read_bytes()).decode()}), flush=True)
        for line in sys.stdin:
            command = json.loads(line)
            if command['op'] == 'stop': break
            if command['op'] == 'offline': case.fx.case.relays.items['device']['local_port'] = 1
            if command['op'] == 'online': case.fx.case.relays.items['device']['local_port'] = case.fx.case.bridge.server_port
            print(json.dumps({'ok': True}), flush=True)
    finally: case.doCleanups()


if __name__ == '__main__':
    import sys
    if '--browser-fixture' in sys.argv: browser_fixture()
    else: unittest.main()
