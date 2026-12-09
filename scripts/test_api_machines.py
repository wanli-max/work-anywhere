import importlib.util
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
THREAD = '0f6c7d9e-1a2b-4c3d-8e9f-0a1b2c3d4e5f'
JOB = 'a' * 32


class FakeBridge:
    """A bridge that answers every request with its own name and records what it was asked."""

    def __init__(self, name, token_file):
        self.name, self.token = name, Path(token_file).read_text().strip()
        self.seen, self.bodies, self.relays = [], [], None
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self):
                status = None
                bridge.seen.append((self.command, self.path, self.headers.get('X-Voiceide-Bridge-Token')))
                if self.command == 'POST':
                    bridge.bodies.append(json.loads(self.rfile.read(int(self.headers.get('Content-Length', '0'))) or b'null'))
                device = self.path.split('/')[2] if self.path.startswith('/relay/') else None
                if device is not None and device not in [r.get('id') for r in bridge.relays or []]:
                    body, kind, status = json.dumps({'error': '没有这台内网设备'}).encode(), 'application/json', 404
                elif '/events' in self.path:
                    body, kind = ('event: ready\ndata: {"bridge": "%s"}\n\n' % bridge.name).encode(), 'text/event-stream'
                else:
                    # A relay machine lists its internal-network devices with its own projects (not a device's own list).
                    relays = {'relays': bridge.relays} if bridge.relays is not None and not self.path.startswith('/relay/') else {}
                    body, kind = json.dumps({'bridge': bridge.name, 'device': bridge.name, 'projects': [], **relays}).encode(), 'application/json'
                self.send_response(status if device is not None and status else 200)
                self.send_header('Content-Type', kind)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = reply
            do_POST = reply

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def closed_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


class MachineRoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.token217, self.token218 = root / 'token-217', root / 'token-218'
        self.token217.write_text('secret-217\n')
        self.token218.write_text('secret-218\n')
        self.b217, self.b218 = FakeBridge('217', self.token217), FakeBridge('218', self.token218)
        self.workspaces = root / 'workspaces.json'
        self.use({'jontyhuang': {'machines': [self.machine('217'), self.machine('218')]}})
        with patch.dict(os.environ, VOICEIDE_WORKSPACES=str(self.workspaces), VOICEIDE_PREFERENCES=str(root / 'preferences')):
            spec = importlib.util.spec_from_file_location('api_machines_test', ROOT / 'services/api/app.py')
            self.app = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.app)
        self.api = self.app.ApiHTTPServer(('127.0.0.1', 0), self.app.Handler)
        threading.Thread(target=self.api.serve_forever, daemon=True).start()

    def tearDown(self):
        self.api.shutdown()
        self.api.server_close()
        self.b217.close()
        self.b218.close()
        self.tmp.cleanup()

    def machine(self, name, **changes):
        bridge, token = (self.b217, self.token217) if name == '217' else (self.b218, self.token218)
        return {'id': name, 'label': name, 'bridge_port': bridge.port, 'bridge_token_file': str(token), **changes}

    def use(self, workspaces):
        self.workspaces.write_text(json.dumps(workspaces), encoding='utf-8')

    def call(self, path, payload=None, user='jontyhuang'):
        """Return (status, raw body text) the way nginx would forward the request."""
        headers = {'X-WorkAnywhere-User': user}
        body = None
        if payload is not None:
            body = json.dumps(payload).encode()
            headers['Content-Type'] = 'application/json'
        request = urllib.request.Request(f'http://127.0.0.1:{self.api.server_address[1]}{path}', data=body, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, response.read().decode('utf-8')
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode('utf-8')

    def call_json(self, path, payload=None, user='jontyhuang'):
        status, text = self.call(path, payload, user)
        return status, json.loads(text)

    def test_a_body_that_is_not_an_object_is_400(self):
        project = '0f6c7d9e-1a2b-4c3d-8e9f-0a1b2c3d4e5f'
        for path in (f'/api/codex/threads/{THREAD}/turns', f'/api/codex/projects/{project}/threads', '/api/codex/quick-chat',
                     f'/api/codex/threads/{THREAD}/approvals/a1', '/api/codex/relays', '/api/codex/archive'):
            for body in ([1], 'text', 3):
                self.assertEqual(self.call(path, body)[0], 400, (path, body))
        self.assertEqual(self.b217.bodies, [], 'nothing reached the machine')

    def test_old_format_is_one_machine_called_default(self):
        self.use({'solo': {'bridge_port': self.b217.port, 'bridge_token_file': str(self.token217)}})
        status, data = self.call_json('/api/codex/projects', user='solo')
        self.assertEqual(status, 200)
        self.assertEqual(data['bridge'], '217')
        self.assertEqual(data['machines'], [{'id': 'default', 'label': 'default'}])
        self.assertEqual(data['machine'], 'default')

    def test_without_machine_the_first_machine_answers(self):
        status, data = self.call_json('/api/codex/projects')
        self.assertEqual(status, 200)
        self.assertEqual(data['bridge'], '217')
        self.assertEqual(data['machines'], [{'id': '217', 'label': '217'}, {'id': '218', 'label': '218'}])
        self.assertEqual(data['machine'], '217')
        self.assertEqual(self.b218.seen, [])

    def test_machine_parameter_routes_every_read(self):
        for path in ('/api/codex/projects', '/api/codex/usage', '/api/codex/models',
                     f'/api/codex/threads/{THREAD}?limit=5', f'/api/codex/threads/{THREAD}?limit=3&cursor=8&queue=separate',
                     f'/api/codex/jobs/{JOB}?after=0'):
            status, data = self.call_json(path + ('&' if '?' in path else '?') + 'machine=218')
            self.assertEqual((status, data['bridge']), (200, '218'), path)
        self.assertEqual(self.b217.seen, [])
        self.assertEqual([seen[1] for seen in self.b218.seen],
                         ['/projects', '/usage', '/models', f'/threads/{THREAD}?limit=5',
                          f'/threads/{THREAD}?limit=3&cursor=8&queue=separate', f'/jobs/{JOB}?after=0'])
        self.assertTrue(all(seen[2] == 'secret-218' for seen in self.b218.seen), 'each bridge gets its own token')

    def test_machine_names_persist_per_login_without_changing_routes(self):
        self.b217.relays = [{'id': '130', 'label': '130'}]
        self.call_json('/api/codex/projects')
        machines = [self.machine('217'), self.machine('218')]
        self.use({'jontyhuang': {'machines': machines}, 'other': {'machines': machines}})
        before = list(self.b217.seen)
        for machine, label in [('218', '训练服务器'), ('217/130', '实验室工作站')]:
            code, listing = self.call_json('/api/codex/machine-name?machine=' + machine, {'label': label})
            self.assertEqual(code, 200)
            row = next(m for m in listing['machines'] if m['id'] == machine)
            self.assertEqual(row['label'], label)
            self.assertEqual(row['default_label'], machine.split('/')[-1])
        self.assertEqual(self.b217.seen, before)
        self.assertEqual(self.b218.seen, [])
        self.assertEqual(self.call_json('/api/codex/projects?machine=217%2F130')[1]['machine'], '217/130')
        self.assertEqual(self.b217.seen[-1][1], '/relay/130/projects')
        self.assertEqual(self.call_json('/api/codex/projects', user='other')[1]['machines'][1]['label'], '218')
        self.assertEqual(self.call_json('/api/codex/projects?machine=218')[1]['machines'][1]['label'], '训练服务器')
        self.assertEqual(self.call_json('/api/codex/machine-name?machine=217%2F130', {'label': ''})[1]['machines'][-1],
                         {'id': '217/130', 'label': '130'})
        from machine_names import MachineNames
        self.assertEqual(MachineNames(self.app.PREFERENCES).get('jontyhuang'), {'218': '训练服务器'})

    def test_machine_names_only_accept_a_known_device_and_single_line_label(self):
        for machine in ('missing', '217/unlisted'):
            self.assertEqual(self.call_json('/api/codex/machine-name?machine=' + machine, {'label': 'x'})[0], 404)
        for label in (None, 42, 'A\nB', '字' * 33):
            self.assertEqual(self.call_json('/api/codex/machine-name?machine=218', {'label': label})[0], 400)
        self.assertEqual(self.call_json('/api/codex/machine-name?machine=218', {'label': 'x'}, user='unbound')[0], 401)
        self.use({'solo': {'bridge_port': self.b217.port, 'bridge_token_file': str(self.token217)}})
        status, data = self.call_json('/api/codex/machine-name?machine=default', {'label': '工作站'}, user='solo')
        self.assertEqual(status, 200)
        self.assertEqual(data['machines'], [{'id': 'default', 'label': '工作站', 'default_label': 'default'}])

    def test_project_browser_and_creation_follow_selected_machine(self):
        code, _ = self.call_json('/api/codex/project-directories?machine=218&path=workspace%2Fnew+folder')
        self.assertEqual(code, 200)
        self.assertEqual(self.b218.seen[-1][:2], ('GET', '/project-directories?path=workspace%2Fnew+folder'))
        for body in ({'action': 'create', 'name': 'new folder'}, {'action': 'add', 'path': 'research/folder'}):
            status, data = self.call_json('/api/codex/projects?machine=218', body)
            self.assertEqual((status, data['bridge']), (200, '218'))
            self.assertEqual(self.b218.bodies[-1], body)
        self.assertEqual(self.b217.seen, [])
        self.assertEqual(self.call_json('/api/codex/projects?machine=218', {'action': 'other'})[0], 400)

    def test_machine_parameter_routes_both_submissions(self):
        task = {'confirmed': True, 'text': 'hello'}
        for path in (f'/api/codex/projects/{THREAD}/threads?machine=218', f'/api/codex/threads/{THREAD}/turns?machine=218'):
            status, data = self.call_json(path, task)
            self.assertEqual((status, data['bridge']), (200, '218'), path)
        self.assertEqual([seen[:2] for seen in self.b218.seen],
                         [('POST', f'/projects/{THREAD}/threads'), ('POST', f'/threads/{THREAD}/turns')])
        self.assertEqual(self.b217.seen, [])

    def test_stop_goes_to_the_machine_that_runs_the_task(self):
        status, data = self.call_json(f'/api/codex/threads/{THREAD}/stop?machine=218', {})
        self.assertEqual((status, data['bridge']), (200, '218'))
        self.assertEqual([seen[:2] for seen in self.b218.seen], [('POST', f'/threads/{THREAD}/stop')])
        self.assertEqual(self.b217.seen, [])
        # Same guards as sending a message: JSON only, and only from the page's own origin.
        request = urllib.request.Request(f'http://127.0.0.1:{self.api.server_address[1]}/api/codex/threads/{THREAD}/stop',
                                         data=b'{}', headers={'X-WorkAnywhere-User': 'jontyhuang', 'Content-Type': 'text/plain'})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=10)
        self.assertEqual(caught.exception.code, 415)
        request.add_header('Content-Type', 'application/json')
        request.add_header('Origin', 'https://evil.example')
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=10)
        self.assertEqual(caught.exception.code, 403)
        self.assertEqual(len(self.b218.seen) + len(self.b217.seen), 1, 'refused stops never reach a bridge')

    def test_machine_parameter_routes_live_events(self):
        status, text = self.call(f'/api/codex/events?thread={THREAD}&machine=218')
        self.assertEqual(status, 200)
        self.assertIn('"bridge": "218"', text)
        self.assertEqual(self.b218.seen[0][1], f'/events?thread={THREAD}')
        self.assertEqual(self.b217.seen, [])

    def test_devices_a_machine_relays_join_the_machine_list(self):
        self.b217.relays = [{'id': '130', 'label': '130', 'online': True}, {'id': 'Bad/../x', 'label': 'x'}]
        status, data = self.call_json('/api/codex/projects')
        self.assertEqual(status, 200)
        listing = [{'id': '217', 'label': '217'}, {'id': '218', 'label': '218'}, {'id': '217/130', 'label': '130'}]
        self.assertEqual(data['machines'], listing, 'after the configured machines; malformed ids are left out')
        # Another machine's answer lists them too, and a device dropped on its machine goes with the next list.
        self.assertEqual(self.call_json('/api/codex/projects?machine=218')[1]['machines'], listing)
        self.b217.relays = []
        self.assertEqual(self.call_json('/api/codex/projects')[1]['machines'], listing[:2])

    def test_a_relayed_device_stays_listed_after_a_cloud_restart(self):
        self.b217.relays = [{'id': '130', 'label': '130', 'online': True}]
        # A fresh app knows no devices yet; the page asks for the device it was on before its machine listed.
        status, data = self.call_json('/api/codex/projects?machine=217/130')
        self.assertEqual((status, data['machine']), (200, '217/130'))
        self.assertIn({'id': '217/130', 'label': '130'}, data['machines'])
        status, data = self.call_json('/api/codex/projects?machine=217/999')
        self.assertNotIn('217/999', [m['id'] for m in data.get('machines', [])], 'a device its machine does not have is not added')

    def test_a_relayed_device_is_reached_through_its_machine(self):
        self.b217.relays = [{'id': '130', 'label': '130', 'online': True}]
        self.call_json('/api/codex/projects')
        self.b217.seen = []
        status, data = self.call_json('/api/codex/projects?machine=217/130')
        self.assertEqual((status, data['machine']), (200, '217/130'))
        for path in ('/api/codex/usage', '/api/codex/models', f'/api/codex/threads/{THREAD}?limit=5', f'/api/codex/jobs/{JOB}?after=0'):
            self.assertEqual(self.call_json(path + ('&' if '?' in path else '?') + 'machine=217%2F130')[0], 200, path)
        self.call_json(f'/api/codex/threads/{THREAD}/turns?machine=217/130', {'confirmed': True, 'text': 'hi'})
        self.call_json(f'/api/codex/threads/{THREAD}/stop?machine=217/130', {})
        status, text = self.call(f'/api/codex/events?thread={THREAD}&machine=217/130')
        self.assertIn('"bridge": "217"', text)
        self.assertEqual([seen[1] for seen in self.b217.seen],
                         ['/relay/130/projects', '/relay/130/usage', '/relay/130/models', f'/relay/130/threads/{THREAD}?limit=5',
                          f'/relay/130/jobs/{JOB}?after=0', f'/relay/130/threads/{THREAD}/turns', f'/relay/130/threads/{THREAD}/stop',
                          f'/relay/130/events?thread={THREAD}'])
        self.assertTrue(all(seen[2] == 'secret-217' for seen in self.b217.seen), "with the relay machine's own token")
        self.assertEqual(self.b218.seen, [])

    def test_malformed_relayed_ids_are_404(self):
        for wanted in ('217/', '217/..', '217/130/x', '219/130', '217/A', '/130'):
            status, data = self.call_json('/api/codex/projects?machine=' + urllib.parse.quote(wanted, safe=''))
            self.assertEqual((status, data['error']), (404, '没有这台机器'), wanted)
        self.assertEqual(self.b217.seen + self.b218.seen, [])

    def test_settings_manage_the_devices_of_a_machine(self):
        self.assertEqual(self.call_json('/api/codex/relays?machine=218')[0], 200)
        self.assertEqual(self.call_json('/api/codex/relays?machine=217', {'label': '130', 'address': 'jianguo@10.96.184.130'})[0], 200)
        self.assertEqual(self.call_json('/api/codex/relays/130/remove?machine=217', {})[0], 200)
        self.assertEqual([seen[:2] for seen in self.b218.seen], [('GET', '/relays')])
        self.assertEqual([seen[:2] for seen in self.b217.seen], [('POST', '/relays'), ('POST', '/relays/130/remove')])
        self.assertEqual(self.b217.bodies, [{'label': '130', 'address': 'jianguo@10.96.184.130'}, {}])
        # A device cannot relay further, ids are checked, and the page's origin is required.
        self.assertEqual(self.call_json('/api/codex/relays?machine=217/130', {'label': 'x', 'address': 'u@h'}),
                         (400, {'error': '内网设备不能再做中转'}))
        self.assertEqual(self.call_json('/api/codex/relays/..%2F/remove?machine=217', {})[0], 404)
        request = urllib.request.Request(f'http://127.0.0.1:{self.api.server_address[1]}/api/codex/relays?machine=217',
                                         data=b'{}', headers={'X-WorkAnywhere-User': 'jontyhuang', 'Content-Type': 'application/json',
                                                              'Origin': 'https://evil.example'})
        with self.assertRaises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(request, timeout=10)
        self.assertEqual(refused.exception.code, 403)
        self.assertEqual(len(self.b217.seen), 2)

    def test_an_approval_goes_to_the_machine_running_the_turn(self):
        self.b217.relays = [{'id': '130', 'label': '130', 'online': True}]
        self.call_json('/api/codex/projects')
        self.b217.seen, self.b217.bodies = [], []
        for machine in ('218', '217/130'):
            status, _ = self.call_json(f'/api/codex/threads/{THREAD}/approvals/req-1?machine={machine}', {'decision': 'allow_session'})
            self.assertEqual(status, 200, machine)
        self.assertEqual([s[1] for s in self.b218.seen], [f'/threads/{THREAD}/approvals/req-1'])
        self.assertEqual([s[1] for s in self.b217.seen], [f'/relay/130/threads/{THREAD}/approvals/req-1'])
        self.assertEqual(self.b217.bodies, [{'decision': 'allow_session'}])
        self.assertEqual(self.call_json(f'/api/codex/threads/{THREAD}/approvals/req-1?machine=218', {'decision': 'yes'}), (400, {'error': '无效的批准结果'}))
        self.assertEqual(self.call(f'/api/codex/threads/{THREAD}/approvals/a%2Fb?machine=218', {'decision': 'allow'})[0], 404)
        self.assertEqual(len(self.b218.seen), 1, 'nothing invalid reaches the bridge')

    def test_phone_notifications_routes(self):
        api = f'http://127.0.0.1:{self.api.server_address[1]}'
        def get(path):
            request = urllib.request.Request(api + path, headers={'X-WorkAnywhere-User': 'jontyhuang'})
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, dict(response.headers), response.read().decode()
        status, headers, body = get('/sw.js')
        self.assertEqual((status, headers['Content-Type'], headers['Service-Worker-Allowed']), (200, 'application/javascript; charset=utf-8', '/'))
        self.assertIn("addEventListener('push'", body)
        status, headers, body = get('/manifest.webmanifest')
        self.assertEqual((json.loads(body)['display'], json.loads(body)['start_url']), ('standalone', '/'))
        key = self.call_json('/api/push/key')[1]['publicKey']
        self.assertEqual(len(key), 87, 'an uncompressed P-256 point, base64url')
        self.assertEqual(self.call_json('/api/push/key')[1]['publicKey'], key, 'the same key every time')
        sub = {'endpoint': 'https://fcm.googleapis.com/fcm/send/abc', 'keys': {'p256dh': 'BPk', 'auth': 'xyz'}}
        self.assertEqual(self.call_json('/api/push/subscribe', {'subscription': {'endpoint': 'http://x'}})[0], 400)
        self.assertEqual(self.call_json('/api/push/subscribe', {'subscription': sub}), (200, {'ok': True}))
        self.assertEqual(self.app.Handler.push_store.subscriptions('jontyhuang')[0]['endpoint'], sub['endpoint'])
        self.app.Handler.push_store.queue('jontyhuang', sub['endpoint'], {'id': 'n1', 'title': '需要你批准'})
        notices = '/api/push/notices?endpoint=' + urllib.parse.quote(sub['endpoint'], safe='')
        self.assertEqual(self.call_json(notices, user='someone-else')[0], 401)
        self.assertEqual(self.call_json(notices)[1], {'notices': [{'id': 'n1', 'title': '需要你批准'}]})
        self.assertEqual(self.call_json(notices)[1], {'notices': [{'id': 'n1', 'title': '需要你批准'}]},
                         'a late push gets the last notice again (same id: the phone replaces it)')
        self.assertEqual(self.call_json('/api/push/unsubscribe', {'endpoint': sub['endpoint']}), (200, {'ok': True}))
        self.assertEqual(self.app.Handler.push_store.subscriptions('jontyhuang'), [])

    def test_unknown_or_malformed_machine_is_404_with_the_list(self):
        listing = [{'id': '217', 'label': '217'}, {'id': '218', 'label': '218'}]
        for path in ('/api/codex/projects?machine=219', '/api/codex/projects?machine=..%2F217',
                     f'/api/codex/events?thread={THREAD}&machine=219'):
            status, data = self.call_json(path)
            self.assertEqual(status, 404, path)
            self.assertEqual(data, {'error': '没有这台机器', 'machines': listing}, path)
        status, data = self.call_json(f'/api/codex/threads/{THREAD}/turns?machine=219', {'confirmed': True, 'text': 'hi'})
        self.assertEqual((status, data['machines']), (404, listing))
        self.assertEqual(self.b217.seen + self.b218.seen, [])

    def test_offline_machine_is_503_with_the_list(self):
        self.use({'jontyhuang': {'machines': [self.machine('217'), self.machine('218', bridge_port=closed_port())]}})
        status, data = self.call_json('/api/codex/projects?machine=218')
        self.assertEqual(status, 503)
        self.assertEqual(data['machine'], '218')
        self.assertEqual([m['id'] for m in data['machines']], ['217', '218'])

    def test_answers_never_show_ports_or_token_paths(self):
        for path in ('/api/codex/projects', '/api/codex/projects?machine=218', '/api/codex/projects?machine=219'):
            status, text = self.call(path)
            for secret in (str(self.b217.port), str(self.b218.port), str(self.token217), str(self.token218), 'bridge_port', 'secret-'):
                self.assertNotIn(secret, text, path)

    def test_bad_entries_are_skipped_and_the_first_duplicate_wins(self):
        self.use({'jontyhuang': {'machines': [
            self.machine('217', id='bad id!'),
            self.machine('217', bridge_port=80),
            self.machine('217', bridge_token_file=None),
            'not a machine',
            self.machine('218', label=None),
            self.machine('217', id='218'),
        ]}})
        status, data = self.call_json('/api/codex/projects')
        self.assertEqual(status, 200)
        self.assertEqual(data['machines'], [{'id': '218', 'label': '218'}], 'label falls back to id')
        self.assertEqual(data['bridge'], '218')

    def test_no_valid_machine_waits_for_a_computer(self):
        self.use({'jontyhuang': {'machines': [self.machine('217', bridge_port='18998')]}})
        status, data = self.call_json('/api/codex/projects')
        self.assertEqual((status, data['error']), (503, '此工作区尚未绑定电脑'))
        status, text = self.call('/')
        self.assertEqual(status, 200)
        self.assertIn('等待绑定你的电脑', text)


if __name__ == '__main__':
    unittest.main()
