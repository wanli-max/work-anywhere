"""Tests for coding-agent version checks, confirmed background upgrades, API routing, and packaging."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services/api'))
sys.path.insert(0, str(ROOT / 'services/bridge'))
sys.path.insert(0, str(ROOT / 'services/personal'))
sys.path.insert(0, str(ROOT / 'services/connect'))
sys.path.insert(0, str(ROOT / 'scripts'))

import agent_updates
from agent_updates import AgentUpdateManager, is_newer, parse_version
import workspace_routes
import wire
import build_installer


class VersionParsingTests(unittest.TestCase):
    def test_parses_all_cli_formats_and_compares_semver(self):
        self.assertEqual(parse_version('2.1.301 (Claude Code)'), '2.1.301')
        self.assertEqual(parse_version('codex-cli 0.177.3'), '0.177.3')
        self.assertEqual(parse_version('1.6.1\n'), '1.6.1')
        self.assertEqual(parse_version('v1.2.3-beta.1'), '1.2.3-beta.1')
        self.assertIsNone(parse_version('not-a-version'))
        self.assertIsNone(parse_version(None))
        self.assertTrue(is_newer('2.1.358', '2.1.301'))
        self.assertTrue(is_newer('0.180.0', '0.177.3'))
        self.assertTrue(is_newer('1.6.4', '1.6.1'))
        self.assertTrue(is_newer('1.2.3', '1.2.3-beta.1'))
        self.assertFalse(is_newer('1.2.3-beta.1', '1.2.3'))
        self.assertFalse(is_newer('2.1.301', '2.1.301'))
        self.assertFalse(is_newer('2.1.300', '2.1.301'))


class AgentUpdateManagerTests(unittest.TestCase):
    def wait_until(self, predicate, timeout=4.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        self.fail('Condition not met before timeout')

    def test_automatic_check_and_confirmed_upgrade_flow(self):
        installed = {'claude': '2.1.301', 'codex': '0.177.3', 'gemini': '1.6.1'}
        latest = {'claude': '2.1.358', 'codex': '0.177.3', 'gemini': '1.6.4'}
        upgraded = []
        commands = []

        def run_cmd(args, stop_event, timeout):
            commands.append(args)
            if 'claude' in args[0]:
                installed['claude'] = '2.1.358'
            return 0, False

        manager = AgentUpdateManager(
            {p: (lambda p=p: f'/fake/bin/{p}') for p in ('claude', 'codex', 'gemini')},
            on_upgraded=upgraded.append,
            check_interval=3600,
            manual_cooldown=0,
            version_reader=lambda p, _b: installed[p],
            latest_fetcher=lambda p: latest[p],
            command_runner=run_cmd,
        )

        # Snapshot triggers non-blocking background version check.
        manager.snapshot()
        self.wait_until(lambda: not any(v['checking'] for v in manager.snapshot(auto_refresh=False)['providers'].values())
                        and manager.snapshot(auto_refresh=False)['providers']['claude']['checkedAt'] is not None)
        snap = manager.snapshot(auto_refresh=False)
        self.assertTrue(snap['supported'])
        self.assertTrue(snap['canUpgrade'])
        self.assertTrue(snap['updateAvailable'])
        self.assertEqual(snap['availableProviders'], ['claude', 'gemini'])
        self.assertEqual(snap['providers']['claude']['currentVersion'], '2.1.301')
        self.assertEqual(snap['providers']['claude']['latestVersion'], '2.1.358')
        self.assertTrue(snap['providers']['claude']['updateAvailable'])
        self.assertFalse(snap['providers']['codex']['updateAvailable'])
        self.assertEqual(commands, [], 'Version checks must never auto-upgrade')

        # Unconfirmed upgrade requests are rejected.
        self.assertEqual(manager.request({'action': 'upgrade', 'provider': 'claude', 'confirmed': False})[0], 400)
        self.assertEqual(manager.request({'action': 'upgrade', 'provider': 'claude'})[0], 400)
        self.assertEqual(manager.request({'action': 'upgrade', 'provider': 'unknown', 'confirmed': True})[0], 404)
        self.assertEqual(commands, [])

        # Confirmed upgrade runs in background and updates state.
        code, body = manager.request({'action': 'upgrade', 'provider': 'claude', 'confirmed': True})
        self.assertEqual(code, 200)
        self.wait_until(lambda: manager.snapshot(auto_refresh=False)['providers']['claude']['upgrade']['state'] == 'succeeded')
        done = manager.snapshot(auto_refresh=False)
        self.assertEqual(done['providers']['claude']['currentVersion'], '2.1.358')
        self.assertFalse(done['providers']['claude']['updateAvailable'])
        self.assertEqual(done['availableProviders'], ['gemini'])
        self.assertEqual(upgraded, ['claude'])
        self.assertEqual(commands, [['/fake/bin/claude', 'update']])

    def test_waits_until_idle_and_blocks_duplicate_upgrade(self):
        busy = {'codex': True}
        installed = {'codex': '0.177.3'}
        release_cmd = threading.Event()

        def run_cmd(_args, _stop, _timeout):
            release_cmd.wait(3)
            installed['codex'] = '0.180.0'
            return 0, False

        manager = AgentUpdateManager(
            {'codex': lambda: '/fake/bin/codex'},
            is_busy=lambda p: busy[p],
            idle_poll_interval=0.02,
            version_reader=lambda p, _b: installed[p],
            latest_fetcher=lambda _p: '0.180.0',
            command_runner=run_cmd,
        )
        manager.snapshot()
        self.wait_until(lambda: manager.snapshot(auto_refresh=False)['providers']['codex']['checkedAt'] is not None)

        code, body = manager.request({'action': 'upgrade', 'provider': 'codex', 'confirmed': True})
        self.assertEqual(code, 200)
        self.assertEqual(body['providers']['codex']['upgrade']['state'], 'waiting_idle')
        # Second concurrent upgrade is rejected with 409.
        self.assertEqual(manager.request({'action': 'upgrade', 'provider': 'codex', 'confirmed': True})[0], 409)

        # Once the running task finishes, upgrade starts automatically.
        busy['codex'] = False
        self.wait_until(lambda: manager.snapshot(auto_refresh=False)['providers']['codex']['upgrade']['state'] == 'upgrading')
        release_cmd.set()
        self.wait_until(lambda: manager.snapshot(auto_refresh=False)['providers']['codex']['upgrade']['state'] == 'succeeded')
        self.assertEqual(manager.snapshot(auto_refresh=False)['providers']['codex']['currentVersion'], '0.180.0')

    def test_cancel_while_waiting_idle_and_while_running_real_subprocess(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        script = Path(tmp.name) / 'fake_cli'
        script.write_text('#!' + sys.executable + '\nimport sys, time\nif "--version" in sys.argv:\n    print("1.0.0")\n    sys.exit(0)\ntime.sleep(30)\n')
        script.chmod(0o700)

        manager = AgentUpdateManager(
            {'claude': lambda: str(script)},
            latest_fetcher=lambda _p: '1.1.0',
            npm_fallback=lambda _p, _b: None,
        )
        manager.snapshot()
        self.wait_until(lambda: manager.snapshot(auto_refresh=False)['providers']['claude']['checkedAt'] is not None)
        code, body = manager.request({'action': 'upgrade', 'provider': 'claude', 'confirmed': True})
        self.assertEqual(code, 200)
        upgrade_id = body['providers']['claude']['upgrade']['id']
        self.wait_until(lambda: manager.snapshot(auto_refresh=False)['providers']['claude']['upgrade']['state'] == 'upgrading')

        cancel_code, cancel_body = manager.request({'action': 'cancel', 'provider': 'claude', 'id': upgrade_id})
        self.assertEqual(cancel_code, 200)
        self.wait_until(lambda: manager.snapshot(auto_refresh=False)['providers']['claude']['upgrade']['state'] == 'cancelled')
        self.assertEqual(manager.snapshot(auto_refresh=False)['providers']['claude']['currentVersion'], '1.0.0')

    def test_npm_fallback_and_sanitized_failure(self):
        installed = {'codex': '0.177.3'}
        seen = []

        def run_cmd(args, _stop, _timeout):
            seen.append(args)
            if args[0] == 'npm':
                installed['codex'] = '0.180.0'
                return 0, False
            return 1, False

        manager = AgentUpdateManager(
            {'codex': lambda: '/fake/bin/codex'},
            version_reader=lambda p, _b: installed[p],
            latest_fetcher=lambda _p: '0.180.0',
            command_runner=run_cmd,
            npm_fallback=lambda _p, _b: ['npm', 'install', '-g', '@openai/codex@latest'],
        )
        manager.snapshot()
        self.wait_until(lambda: manager.snapshot(auto_refresh=False)['providers']['codex']['checkedAt'] is not None)
        manager.request({'action': 'upgrade', 'provider': 'codex', 'confirmed': True})
        self.wait_until(lambda: manager.snapshot(auto_refresh=False)['providers']['codex']['upgrade']['state'] == 'succeeded')
        self.assertEqual(seen, [['/fake/bin/codex', 'update'], ['npm', 'install', '-g', '@openai/codex@latest']])

        # Failure must never leak exception text or secrets.
        failing = AgentUpdateManager(
            {'gemini': lambda: '/fake/bin/agy'},
            version_reader=lambda _p, _b: '1.6.1',
            latest_fetcher=lambda _p: '1.6.4',
            command_runner=lambda _a, _s, _t: (_ for _ in ()).throw(RuntimeError('SECRET_TOKEN_XYZ')),
            npm_fallback=lambda _p, _b: None,
        )
        failing.request({'action': 'upgrade', 'provider': 'gemini', 'confirmed': True})
        self.wait_until(lambda: failing.snapshot(auto_refresh=False)['providers']['gemini']['upgrade']['state'] == 'failed')
        note = failing.snapshot(auto_refresh=False)['providers']['gemini']['upgrade']['note']
        self.assertNotIn('SECRET_TOKEN_XYZ', note)


class RouteAndPackagingTests(unittest.TestCase):
    def test_personal_and_connect_allow_agent_updates_routes(self):
        self.assertTrue(workspace_routes.allowed_route('GET', '/agent-updates'))
        self.assertTrue(workspace_routes.allowed_route('POST', '/agent-updates'))
        self.assertFalse(workspace_routes.allowed_route('DELETE', '/agent-updates'))
        self.assertTrue(wire.allowed('GET', '/api/codex/agent-updates?refresh=1'))
        self.assertTrue(wire.allowed('POST', '/api/codex/agent-updates?machine=local'))

    def test_installer_bundles_agent_updates_and_mobile_html(self):
        modules = dict(build_installer.bridge_modules())
        self.assertIn('agent_updates.py', modules)
        html = build_installer.mobile().decode('utf-8')
        self.assertIn('agentUpdatesDialog', html)
        self.assertIn('agentUpdateNotice', html)


class ApiRoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        token_file = root / 'token'
        token_file.write_text('tok-1\n')
        self.seen = []

        seen = self.seen

        class FakeBridgeHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def handle_any(self):
                body = None
                if self.command == 'POST':
                    body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', '0'))) or b'null')
                seen.append((self.command, self.path, body))
                if self.path.startswith('/usage'):
                    payload = {
                        'usageByProvider': {},
                        'agentUpdates': {
                            'supported': True, 'canUpgrade': True, 'updateAvailable': True,
                            'availableProviders': ['claude'], 'providers': {'claude': {'updateAvailable': True}},
                        },
                    }
                else:
                    payload = {'supported': True, 'canUpgrade': True, 'providers': {}, 'echo': body}
                raw = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = handle_any
            do_POST = handle_any

        self.bridge = ThreadingHTTPServer(('127.0.0.1', 0), FakeBridgeHandler)
        threading.Thread(target=self.bridge.serve_forever, daemon=True).start()
        self.addCleanup(self.bridge.server_close)
        self.addCleanup(self.bridge.shutdown)

        workspaces = root / 'workspaces.json'
        self.machine_217 = {
            'id': '217', 'label': 'Dev',
            'bridge_port': self.bridge.server_address[1],
            'bridge_token_file': str(token_file),
        }
        workspaces.write_text(json.dumps({
            'owner': {'machines': [self.machine_217]},
            'guest': {'machines': []},
        }))
        with patch.dict(os.environ, VOICEIDE_WORKSPACES=str(workspaces), VOICEIDE_PREFERENCES=str(root / 'prefs')):
            spec = importlib.util.spec_from_file_location('api_agent_updates_test', ROOT / 'services/api/app.py')
            self.app = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.app)
        self.api = self.app.ApiHTTPServer(('127.0.0.1', 0), self.app.Handler)
        threading.Thread(target=self.api.serve_forever, daemon=True).start()
        self.addCleanup(self.api.server_close)
        self.addCleanup(self.api.shutdown)

    def call(self, path, *, user='owner', method='GET', body=None, origin=None):
        url = f'http://127.0.0.1:{self.api.server_address[1]}{path}'
        headers = {'X-WorkAnywhere-User': user}
        data = None
        if origin is not None:
            headers['Origin'] = origin
        if body is not None:
            headers['Content-Type'] = 'application/json'
            data = json.dumps(body).encode()
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                return res.status, json.loads(res.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    def test_owner_and_guest_permissions_and_csrf(self):
        origin = self.app.ALLOWED_ORIGIN
        code, data = self.call('/api/codex/agent-updates?machine=217&refresh=1')
        self.assertEqual(code, 200)
        self.assertTrue(data['supported'])
        self.assertEqual(self.seen[-1], ('GET', '/agent-updates?refresh=1', None))

        # Missing/bad Origin rejected on POST.
        self.assertEqual(self.call('/api/codex/agent-updates?machine=217', method='POST',
                                   body={'action': 'upgrade', 'provider': 'claude', 'confirmed': True})[0], 403)
        # Missing machine rejected on POST.
        self.assertEqual(self.call('/api/codex/agent-updates', method='POST', origin=origin,
                                   body={'action': 'upgrade', 'provider': 'claude', 'confirmed': True})[0], 400)
        # Unexpected key rejected on POST.
        self.assertEqual(self.call('/api/codex/agent-updates?machine=217', method='POST', origin=origin,
                                   body={'action': 'upgrade', 'provider': 'claude', 'confirmed': True, 'cmd': 'bad'})[0], 400)
        # Valid owner POST forwarded cleanly.
        code, data = self.call('/api/codex/agent-updates?machine=217', method='POST', origin=origin,
                               body={'action': 'upgrade', 'provider': 'claude', 'confirmed': True})
        self.assertEqual(code, 200)
        self.assertEqual(self.seen[-1], ('POST', '/agent-updates',
                                         {'action': 'upgrade', 'provider': 'claude', 'confirmed': True}))

        # Shared machine guest cannot view upgrade capability or trigger upgrades.
        shared_machine = {
            'id': 'team-remote', 'label': 'Shared',
            'base': f'http://127.0.0.1:{self.bridge.server_address[1]}',
            'token_file': Path(self.machine_217['bridge_token_file']),
            'shared_share': {'id': 'remote', 'owner': 'owner', 'providers': ['codex']},
        }
        with patch.object(self.app.Handler, 'shared_machines', return_value=[shared_machine]):
            code, _ = self.call('/api/codex/usage?machine=team-remote', user='guest')
            self.assertEqual(code, 403)
            code, guest_get = self.call('/api/codex/agent-updates?machine=team-remote', user='guest')
            self.assertEqual(code, 200)
            self.assertFalse(guest_get['canUpgrade'])
            code, _ = self.call('/api/codex/agent-updates?machine=team-remote', user='guest', method='POST',
                                origin=origin, body={'action': 'upgrade', 'provider': 'codex', 'confirmed': True})
            self.assertEqual(code, 403)


if __name__ == '__main__':
    unittest.main()
