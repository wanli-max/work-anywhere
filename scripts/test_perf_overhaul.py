"""Regression tests for bridge gzip, capabilities SWR, API static cache, and circuit breaker."""
import gzip
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services' / 'bridge'))
sys.path.insert(0, str(ROOT / 'services' / 'api'))

import claude_account
import codex_native
import app as api_app


class PerfOverhaulTests(unittest.TestCase):
    def test_capabilities_stale_while_revalidate_returns_immediately(self):
        key = '/fake/codex-swr'
        stale_payload = {'codex': {'available': True, 'version': 'old', 'features': {}}}
        fresh_payload = {'codex': {'available': True, 'version': 'new', 'features': {}}}
        started = threading.Event()
        release = threading.Event()

        def slow_compute(_bin):
            started.set()
            release.wait(timeout=2)
            return fresh_payload

        with codex_native._CAP_LOCK:
            codex_native._CAP_CACHE[key] = (time.monotonic() - codex_native._CAP_TTL - 10, stale_payload)
            codex_native._CAP_REFRESHING.discard(key)
        try:
            with patch.object(codex_native, '_compute_capabilities', side_effect=slow_compute):
                t0 = time.monotonic()
                got = codex_native.probe_capabilities(key)
                elapsed = time.monotonic() - t0
                self.assertEqual(got, stale_payload)
                self.assertLess(elapsed, 0.25, 'stale capabilities must return immediately without blocking')
                self.assertTrue(started.wait(timeout=1), 'background refresh should start')
                release.set()
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    if codex_native.probe_capabilities(key) == fresh_payload:
                        break
                    time.sleep(0.02)
                self.assertEqual(codex_native.probe_capabilities(key), fresh_payload)
        finally:
            with codex_native._CAP_LOCK:
                codex_native._CAP_CACHE.pop(key, None)
                codex_native._CAP_REFRESHING.discard(key)

    def test_api_static_file_cache_precompresses_and_invalidates_on_change(self):
        with tempfile.TemporaryDirectory() as td:
            sample = Path(td) / 'sample.html'
            sample.write_text('<html>' + ('hello work anywhere ' * 80) + '</html>', encoding='utf-8')
            body1, gz1, etag1 = api_app.Handler._load_static_cached(sample, 'text/html; charset=utf-8')
            self.assertIsNotNone(gz1)
            self.assertEqual(gzip.decompress(gz1), body1)
            self.assertLess(len(gz1), len(body1) // 2)
            # Second call hits memory cache without reading file
            with patch.object(Path, 'read_bytes', side_effect=AssertionError('should serve from cache')):
                body2, gz2, etag2 = api_app.Handler._load_static_cached(sample, 'text/html; charset=utf-8')
            self.assertEqual((body1, gz1, etag1), (body2, gz2, etag2))
            # Mutating file invalidates cache entry
            sample.write_text('<html>' + ('updated content ' * 90) + '</html>', encoding='utf-8')
            body3, gz3, etag3 = api_app.Handler._load_static_cached(sample, 'text/html; charset=utf-8')
            self.assertNotEqual(etag1, etag3)
            self.assertEqual(gzip.decompress(gz3), body3)

    def test_api_bridge_request_circuit_breaker_fast_fails_get_after_timeout(self):
        with tempfile.TemporaryDirectory() as td:
            tok = Path(td) / 'token'
            tok.write_text('secret-token', encoding='ascii')
            base = 'http://127.0.0.1:59991'
            with api_app._BRIDGE_CIRCUIT_LOCK:
                api_app._BRIDGE_CIRCUIT.pop(base, None)
            calls = []

            def timeout_urlopen(req, timeout=None):
                calls.append((req.get_method(), timeout))
                raise TimeoutError('simulated tunnel stall')

            try:
                with patch.object(api_app.urllib.request, 'urlopen', side_effect=timeout_urlopen):
                    code1, data1 = api_app.bridge_request('/projects', base=base, token_file=tok)
                    self.assertEqual(code1, 503)
                    self.assertFalse(data1['online'])
                    self.assertEqual(len(calls), 1, 'timed-out GET must not retry and double the hang')
                    # Second GET should fast-fail via circuit breaker without calling urlopen
                    code2, _ = api_app.bridge_request('/usage', base=base, token_file=tok)
                    self.assertEqual(code2, 503)
                    self.assertEqual(len(calls), 1, 'circuit breaker must short-circuit subsequent GETs')
                    # POST must still bypass the GET circuit breaker
                    code3, _ = api_app.bridge_request('/threads/1/stop', {}, base=base, token_file=tok)
                    self.assertEqual(code3, 503)
                    self.assertEqual(len(calls), 2, 'POST must bypass the GET circuit breaker')
            finally:
                with api_app._BRIDGE_CIRCUIT_LOCK:
                    api_app._BRIDGE_CIRCUIT.pop(base, None)

    def test_bridge_send_json_supports_gzip_compression(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tok = root / 'token'
            tok.write_text('tok123', encoding='ascii')
            cfg = root / 'config.json'
            cfg.write_text(json.dumps({
                'project_root': str(root),
                'project_name': 'demo',
                'device_name': 'test',
                'claude': '/bin/true',
                'state_file': str(root / 'state.json'),
                'token_file': str(tok),
                'port': 0,
            }), encoding='utf-8')
            with patch.dict(os.environ, {'WORKANYWHERE_CONFIG': str(cfg)}):
                spec = importlib.util.spec_from_file_location('claude_bridge_gzip_test', ROOT / 'services' / 'bridge' / 'claude_bridge.py')
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
            # Populate enough threads so /projects exceeds 1024 bytes
            for i in range(15):
                tid = f'00000000-0000-4000-8000-{i:012d}'
                mod.STATE['threads'][tid] = {
                    'id': tid, 'title': f'Long thread title number {i} for gzip test',
                    'provider': 'claude', 'cwd': str(root), 'model': 'default',
                    'resumable': False, 'messages': [], 'updated_at': time.time(),
                }
            server = mod.BridgeHTTPServer(('127.0.0.1', 0), mod.Handler)
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                url = f'http://127.0.0.1:{server.server_port}/projects'
                req_gz = urllib.request.Request(url, headers={'X-Voiceide-Bridge-Token': 'tok123', 'Accept-Encoding': 'gzip'})
                with urllib.request.urlopen(req_gz, timeout=5) as r:
                    self.assertEqual(r.headers.get('Content-Encoding'), 'gzip')
                    raw_gz = r.read()
                    parsed = json.loads(gzip.decompress(raw_gz))
                req_plain = urllib.request.Request(url, headers={'X-Voiceide-Bridge-Token': 'tok123'})
                with urllib.request.urlopen(req_plain, timeout=5) as r2:
                    self.assertIsNone(r2.headers.get('Content-Encoding'))
                    raw_plain = r2.read()
                self.assertLess(len(raw_gz), len(raw_plain))
                self.assertEqual(len(parsed['projects']), 1)
            finally:
                server.shutdown()
                server.server_close()

    def test_gemini_and_codex_account_persist_and_restore_usage(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / 'home'
            token_dir = home / '.gemini' / 'antigravity-cli'
            token_dir.mkdir(parents=True)
            tok_file = token_dir / 'antigravity-oauth-token'
            tok_file.write_text('v1', encoding='utf-8')
            g_state = root / 'gemini-usage.json'
            g1 = claude_account.GeminiAccount('/bin/true', str(root), home=home, state_file=g_state)
            g1.usage = {'rateLimitsByLimitId': {'g': {'primary': {'usedPercent': 12, 'windowDurationMins': 300}}}, 'stale': False}
            g1.usage_at = time.time()
            g1._save_usage()
            self.assertTrue(g_state.exists())
            # Same auth signature restores immediately without "读取中"
            g2 = claude_account.GeminiAccount('/bin/true', str(root), home=home, state_file=g_state)
            self.assertEqual(g2.usage['rateLimitsByLimitId']['g']['primary']['usedPercent'], 12)
            # Changing auth token file invalidates restored usage
            tok_file.write_text('v2-changed-size', encoding='utf-8')
            g3 = claude_account.GeminiAccount('/bin/true', str(root), home=home, state_file=g_state)
            self.assertEqual(g3.usage['rateLimitsByLimitId'], {})

            c_state = root / 'codex-usage.json'
            c1 = claude_account.CodexAccount(lambda: '/bin/true', state_file=c_state)
            c1.usage = {'rateLimitsByLimitId': {'codex': {'primary': {'usedPercent': 45, 'windowDurationMins': 10080}}}, 'stale': False}
            c1.usage_at = time.time()
            c1._save_usage()
            c2 = claude_account.CodexAccount(lambda: '/bin/true', state_file=c_state)
            self.assertEqual(c2.usage['rateLimitsByLimitId']['codex']['primary']['usedPercent'], 45)


if __name__ == '__main__':
    unittest.main()
