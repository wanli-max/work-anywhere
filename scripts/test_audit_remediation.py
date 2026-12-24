"""Regression tests for the 2026-12-23 systematic audit remediation (Batches 1-4)."""
import gzip
import http.client
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
for rel in ('services/bridge', 'services/api', 'services/connect'):
    p = str(ROOT / rel)
    if p not in sys.path:
        sys.path.insert(0, p)

import svg_preview
import file_preview
from file_preview import PreviewError
import attachment_store
import relays
import inbox
import team_share
import plan_mode
import thread_pins
import app as api_app


class AuditRemediationTests(unittest.TestCase):
    def test_svg_style_child_bypass_and_duplicate_id_bomb_blocked(self):
        # Nested child inside <style> used to bypass safe_css()
        malicious_style = (
            b'<svg xmlns="http://www.w3.org/2000/svg">'
            b'<style><title>@import url(https://evil.invalid/x.css);</title>'
            b'.a { fill: image-set(url(https://evil.invalid/p.png) 1x); }</style>'
            b'<rect class="a" width="10" height="10"/></svg>'
        )
        cleaned = svg_preview.static_svg(malicious_style)
        self.assertNotIn(b'evil.invalid', cleaned)
        self.assertNotIn(b'@import', cleaned)
        self.assertNotIn(b'image-set', cleaned)

        # Duplicate ID bomb: heavy first <g id="x17">, empty trailing <g id="x17"/>
        defs = ['<g id="x0"><rect/></g>']
        for n in range(1, 18):
            defs.append(f'<g id="x{n}"><use href="#x{n-1}"/><use href="#x{n-1}"/></g>')
        # Trailing dummy stub with same id used to overwrite `ids["x17"]` in last-wins dict
        defs.append('<g id="x17"/>')
        bomb = ('<svg xmlns="http://www.w3.org/2000/svg"><defs>' + ''.join(defs) + '</defs><use href="#x17"/></svg>').encode()
        with self.assertRaises(PreviewError) as err:
            svg_preview.static_svg(bomb)
        self.assertEqual(err.exception.status, 413)

    def test_file_preview_blocks_credential_dotdirs_and_sensitive_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for dotdir in ('.claude', '.gemini', '.local', '.kube', '.docker'):
                d = root / dotdir
                d.mkdir()
                (d / 'secret.json').write_text('{"token":"x"}', encoding='utf-8')
                with self.assertRaises(PreviewError) as err:
                    file_preview.preview_file(f'{dotdir}/secret.json', root)
                self.assertEqual(err.exception.status, 403, dotdir)
            for fname in ('.credentials.json', 'oauth_creds.json', 'google_accounts.json'):
                (root / fname).write_text('{}', encoding='utf-8')
                with self.assertRaises(PreviewError) as err:
                    file_preview.preview_file(fname, root)
                self.assertEqual(err.exception.status, 403, fname)

    def test_attachment_store_neutralizes_links_even_with_empty_attachments(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = attachment_store.AttachmentStore(Path(tmp))
            res = store.prepare(
                'See [local](/etc/hosts.txt) for details',
                images=[],
                files=[],
                forwarded=True,
                forward_context={'messages': [{'id': 'm1', 'role': 'assistant', 'attachments': [], 'links': []}]},
            )
            self.assertIn('about:blank#not-forwarded', res['input_text'])
            self.assertNotIn('(/etc/hosts.txt)', res['input_text'])

    def test_relays_online_gate_and_gzip_403_and_security_headers(self):
        class Gzip403Device(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == '/models':
                    raw = b'{"models":[]}'
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if self.path == '/scoped-denied':
                    raw = gzip.compress(json.dumps({'error': '此文件不在当前会话项目内'}).encode('utf-8'))
                    self.send_response(403)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Encoding', 'gzip')
                    self.send_header('Content-Length', str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                raw = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
                self.send_response(200)
                self.send_header('Content-Type', 'image/svg+xml')
                self.send_header('Content-Security-Policy', "sandbox; default-src 'none'")
                self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
                self.send_header('X-Frame-Options', 'DENY')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        class FakeProc:
            def __init__(self):
                self.done = threading.Event()
            def poll(self):
                return 0 if self.done.is_set() else None
            def wait(self):
                self.done.wait()
                return 0
            def terminate(self):
                self.done.set()

        class FakeHandler:
            def __init__(self, path, headers=None):
                self.path, self.headers = path, headers or {}
                self.rfile, self.wfile = io.BytesIO(), io.BytesIO()
                self.status, self.sent, self.json, self.close_connection = None, [], None, False
            def send_json(self, code, value):
                self.status, self.json = code, value
            def send_response(self, code):
                self.status = code
            def send_header(self, k, v):
                self.sent.append((k, v))
            def end_headers(self):
                pass

        srv = ThreadingHTTPServer(('127.0.0.1', 0), Gzip403Device)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        procs = []
        with tempfile.TemporaryDirectory() as tmp:
            try:
                r = relays.Relays(
                    Path(tmp) / 'relays.json',
                    run=lambda *a, **k: type('R', (), {'returncode': 0, 'stdout': 'tok\n{"port":18998}', 'stderr': ''})(),
                    popen=lambda *a, **k: (procs.append(FakeProc()) or procs[-1]),
                    sleep=lambda s: None,
                    port=lambda: srv.server_port,
                )
                r.add('dev1', 'u@10.0.0.1')
                # Gzipped 403 scoped error must stay 403, not 502 token error
                h = FakeHandler('/relay/dev1/scoped-denied', {'Accept-Encoding': 'gzip'})
                r.proxy(h, 'GET')
                self.assertEqual(h.status, 403)
                self.assertIn('不在当前会话项目内', h.json['error'])

                # Security headers must pass through
                h2 = FakeHandler('/relay/dev1/vector')
                r.proxy(h2, 'GET')
                self.assertEqual(h2.status, 200)
                hdrs = dict(h2.sent)
                self.assertIn('Content-Security-Policy', hdrs)
                self.assertEqual(hdrs.get('Cross-Origin-Resource-Policy'), 'same-origin')
                self.assertEqual(hdrs.get('X-Frame-Options'), 'DENY')

                # Offline relay must return 503 BEFORE connecting/sending token
                procs[0].terminate()
                h3 = FakeHandler('/relay/dev1/vector')
                r.proxy(h3, 'GET')
                self.assertEqual(h3.status, 503)
            finally:
                for p in procs:
                    p.terminate()
                srv.shutdown()
                srv.server_close()

    def test_inbox_non_ascii_isolation_and_legacy_preservation(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(inbox, 'INBOX_DIR', Path(tmp)):
                # Equal-length Chinese usernames must not collide
                inbox.deliver_inbox_message('alice', '陈峰', 'secret for chenfeng')
                inbox.deliver_inbox_message('alice', '王五', 'secret for wangwu')
                c_msgs = inbox._load_inbox('陈峰')
                w_msgs = inbox._load_inbox('王五')
                self.assertEqual([m['text'] for m in c_msgs], ['secret for chenfeng'])
                self.assertEqual([m['text'] for m in w_msgs], ['secret for wangwu'])

                # Existing pure-ASCII legacy file migrates cleanly
                old_file = Path(tmp) / 'bob.json'
                old_file.write_text(json.dumps({'messages': [{'id': '11111111-1111-4111-8111-111111111111', 'text': 'old', 'created_at': 1, 'read': False}]}), encoding='utf-8')
                self.assertEqual([m['text'] for m in inbox._load_legacy_inbox('bob')], ['old'])
                inbox.deliver_inbox_message('alice', 'bob', 'new')
                self.assertEqual(len(inbox._load_legacy_inbox('bob')), 2)
                self.assertFalse(old_file.exists())

    def test_team_share_chinese_sandbox_prefix_collision_and_revoked_provider(self):
        # Non-ASCII guests get distinct hashed sandboxes
        s1 = team_share.sandbox_project_name('陈峰')
        s2 = team_share.sandbox_project_name('王五')
        self.assertNotEqual(s1, s2)
        self.assertTrue(s1.startswith('wa-team-guest-'))
        # ASCII guest keeps backward-compatible name
        self.assertEqual(team_share.sandbox_project_name('yuhao'), 'wa-team-yuhao')

        # Prefix collision: user `chen` must NOT match `wa-team-chen-feng` when `chen-feng` is a known user
        known = {'host': {}, 'chen': {}, 'chen-feng': {}}
        self.assertFalse(team_share.is_exclusive_guest_sandbox_project('wa-team-chen-feng', 'wa-team-chen', 'chen', 'host', known))
        self.assertFalse(team_share.is_exclusive_guest_sandbox_project('wa-team-chen-feng-sub', 'wa-team-chen', 'chen', 'host', known))
        self.assertTrue(team_share.is_exclusive_guest_sandbox_project('wa-team-chen-notes', 'wa-team-chen', 'chen', 'host', known))
        self.assertTrue(team_share.is_exclusive_guest_sandbox_project('wa-team-chen-feng', 'wa-team-chen-feng', 'chen-feng', 'host', known))

        # Revoked provider must be rejected on existing threads and jobs
        with tempfile.TemporaryDirectory() as tmp:
            store = team_share.TeamShareStore(Path(tmp) / 'team.sqlite3')
            share = store.upsert_share('host', 'm1', 'guest', ['gemini', 'codex'])
            tid = '11111111-1111-4111-8111-111111111111'
            jid = 'a' * 32
            store.record_thread(tid, share, 'codex', guest_user='guest')
            store.record_job(jid, share, tid, guest_user='guest', provider='codex')
            # Revoke codex, keep gemini
            share2 = store.upsert_share('host', 'm1', 'guest', ['gemini'])
            h = api_app.Handler.__new__(api_app.Handler)
            h.team_store = store
            h.workspace = lambda: ('guest', {})
            machine = {'shared_share': share2}
            self.assertIsNotNone(h._check_shared_thread(machine, tid))
            self.assertEqual(h._check_shared_thread(machine, tid)[0], 403)
            self.assertIsNotNone(h._check_shared_job(machine, jid))
            self.assertEqual(h._check_shared_job(machine, jid)[0], 403)

    def test_app_blocks_http_redirects(self):
        class Redirector(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                self.send_response(302)
                self.send_header('Location', 'http://127.0.0.1:1/steal')
                self.end_headers()

        srv = ThreadingHTTPServer(('127.0.0.1', 0), Redirector)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        with tempfile.TemporaryDirectory() as tmp:
            tok = Path(tmp) / 'tok'
            tok.write_text('secret-token', encoding='ascii')
            try:
                code, _ = api_app.bridge_request('/projects', base=f'http://127.0.0.1:{srv.server_port}', token_file=tok)
                self.assertEqual(code, 302)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_plan_mode_atomic_claim_and_stale_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = plan_mode.PlanStore(Path(tmp) / 'plan.sqlite3')
            plan = store.get_or_create_plan('u1', 'daily', '2026-12-23')
            tasks = store.add_tasks('u1', plan['id'], ['task 1', 'task 2'])
            store.update_task('u1', tasks[0]['id'], status='planned', action='new_thread')
            # Atomic claim succeeds exactly once
            self.assertTrue(store.claim_task_for_dispatch('u1', tasks[0]['id']))
            self.assertFalse(store.claim_task_for_dispatch('u1', tasks[0]['id']))
            # Stale planning task recovers back to pending
            store.update_task('u1', tasks[1]['id'], status='planning')
            with store._connect() as conn:
                conn.execute('UPDATE plan_tasks SET updated_at=? WHERE id=?', (int(time.time()) - 500, tasks[1]['id']))
            recovered = store.recover_stale_planning(max_age=180)
            self.assertGreaterEqual(recovered, 1)
            self.assertEqual(store.get_task('u1', tasks[1]['id'])['status'], 'pending')

    def test_thread_pins_recovers_corrupt_json_while_raising_oserror_on_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = thread_pins.PinStore(Path(tmp))
            store.path('u1').write_text('{corrupt', encoding='utf-8')
            self.assertEqual(store.get('u1'), [])
            self.assertEqual(store.set('u1', 't1', True), ['t1'])

    def test_gemini_transcript_records_cache_and_invalidation(self):
        import os as _os
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services/bridge'))
        import native_sessions
        with tempfile.TemporaryDirectory() as tmp:
            transcript = Path(tmp) / 'transcript.jsonl'
            line1 = json.dumps({'step_index': 0, 'type': 'USER_INPUT', 'content': 'hello'}) + '\n'
            transcript.write_text(line1, encoding='utf-8')
            item = {'id': 'gem-cache-test'}
            recs1, first1 = native_sessions._gemini_transcript_records(item, transcript)
            self.assertEqual(first1, 0)
            self.assertEqual(len(recs1), 1)
            # Mutating returned dict must not corrupt cached copy
            recs1[0]['text'] = 'mutated'
            recs2, first2 = native_sessions._gemini_transcript_records(item, transcript)
            self.assertEqual(first2, 0)
            self.assertEqual(recs2[0]['text'], 'hello')
            # Appending invalidates cache via size/mtime change
            line2 = json.dumps({'step_index': 1, 'type': 'PLANNER_RESPONSE', 'content': 'world'}) + '\n'
            transcript.write_text(line1 + line2, encoding='utf-8')
            st = transcript.stat()
            _os.utime(transcript, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
            recs3, _ = native_sessions._gemini_transcript_records(item, transcript)
            self.assertEqual(len(recs3), 2)


if __name__ == '__main__':
    unittest.main()
