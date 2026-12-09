import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services' / 'bridge'))
import relays
from relays import RelayError, Relays, parse_address

TOKEN = 'device-token-123'


class Device(BaseHTTPRequestHandler):
    """A device's bridge: answers only with its own token, echoes what it got, streams events."""
    seen = []

    def log_message(self, *args):
        pass

    def reply(self, code, value):
        body = json.dumps(value).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        Device.seen.append(('GET', self.path, self.headers.get('X-Voiceide-Bridge-Token')))
        if self.headers.get('X-Voiceide-Bridge-Token') != TOKEN:
            return self.reply(403, {'error': 'Forbidden'})
        if self.path.startswith('/events'):
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            for n in range(3):
                self.wfile.write(b'event: stream\ndata: {"n": %d}\n\n' % n)
                self.wfile.flush()
            return
        self.reply(200, {'path': self.path, 'device': '130'})

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
        Device.seen.append(('POST', self.path, self.headers.get('X-Voiceide-Bridge-Token'), body, self.headers.get('Content-Type')))
        self.reply(202, {'got': json.loads(body)})


class Proc:
    """Stands in for the ssh forward; never a real process (no pid to signal)."""
    def __init__(self, command, **kwargs):
        self.command, self.done = command, threading.Event()

    def poll(self):
        return 0 if self.done.is_set() else None

    def wait(self):
        self.done.wait()
        return 0

    def terminate(self):
        self.done.set()


class Handler:
    """The parts of BaseHTTPRequestHandler that the proxy uses."""
    def __init__(self, path, headers=None, body=b''):
        self.path, self.headers, self.rfile, self.wfile = path, headers or {}, io.BytesIO(body), io.BytesIO()
        self.status, self.sent, self.json, self.close_connection = None, [], None, False

    def send_json(self, code, value):
        self.status, self.json = code, value

    def send_response(self, code):
        self.status = code

    def send_header(self, name, value):
        self.sent.append((name, value))

    def end_headers(self):
        pass


class RelaysTest(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Device)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        Device.seen = []
        self.dir = tempfile.TemporaryDirectory()
        self.runs, self.procs = [], []
        self.answer = subprocess.CompletedProcess([], 0, TOKEN + '\n' + json.dumps({'port': 18998, 'device_name': '130'}), '')

        def run(command, **kwargs):
            self.runs.append(command)
            return self.answer

        def popen(command, **kwargs):
            proc = Proc(command)
            self.procs.append(proc)
            return proc

        self.relays = Relays(Path(self.dir.name) / 'relays.json', run=run, popen=popen, sleep=lambda s: None,
                             port=lambda: self.server.server_address[1])

    def tearDown(self):
        for proc in self.procs:
            proc.terminate()
        self.server.shutdown()
        self.server.server_close()
        self.dir.cleanup()

    def test_addresses_never_reach_ssh_as_options(self):
        self.assertEqual(parse_address('jianguo@10.96.184.130'), ('jianguo', '10.96.184.130', 22))
        self.assertEqual(parse_address(' wei@gpu-2.lab:2222 '), ('wei', 'gpu-2.lab', 2222))
        for bad in ['-oProxyCommand=x@h', 'u@-oProxyCommand=x', 'a b@h', '@h', 'u@', 'u@h:0', 'u@h:70000', 'u@h;rm', 'u@h u2@h2']:
            with self.assertRaises(RelayError, msg=bad):
                parse_address(bad)

    def test_adding_a_device_logs_in_once_and_keeps_a_forward(self):
        entry = self.relays.add('130', 'jianguo@10.96.184.130')
        self.assertEqual(entry, {'id': '130', 'label': '130', 'online': True, 'address': 'jianguo@10.96.184.130'})
        probe = self.runs[0]
        self.assertEqual(probe[0], 'ssh')
        self.assertIn('BatchMode=yes', probe)
        self.assertEqual(probe[-2:], ['jianguo@10.96.184.130', relays.PROBE])
        forward = self.procs[0].command
        self.assertIn('ExitOnForwardFailure=yes', forward)
        self.assertEqual(forward[-3:], ['-L', '127.0.0.1:%d:127.0.0.1:18998' % self.server.server_address[1], 'jianguo@10.96.184.130'])
        # The token is kept on this machine only: in the 0600 file, never in a listing.
        stored = Path(self.dir.name) / 'relays.json'
        self.assertEqual(oct(stored.stat().st_mode & 0o777), '0o600')
        self.assertEqual(json.loads(stored.read_text())[0]['token'], TOKEN)
        self.assertNotIn(TOKEN, json.dumps(self.relays.listing(detail=True)))
        self.assertEqual(self.relays.listing(), [{'id': '130', 'label': '130', 'online': True}])
        # A restarted bridge reads the list back.
        self.assertEqual(list(Relays(stored, run=None, popen=None).items), ['130'])

    def test_refusals_say_what_to_do(self):
        self.answer = subprocess.CompletedProcess([], 255, '', 'jianguo@10.96.184.130: Permission denied (publickey,password).')
        with self.assertRaisesRegex(RelayError, '免密登录被拒绝.*authorized_keys'):
            self.relays.add('130', 'jianguo@10.96.184.130')
        self.answer = subprocess.CompletedProcess([], 255, '', 'ssh: connect to host 10.1.1.1 port 22: No route to host')
        with self.assertRaisesRegex(RelayError, '连不上 10.1.1.1：.*No route to host'):
            self.relays.add('x', 'u@10.1.1.1')
        self.answer = subprocess.CompletedProcess([], 1, '', 'cat: .config/workanywhere/token: No such file or directory')
        with self.assertRaisesRegex(RelayError, '还没有安装 Work Anywhere 桥接'):
            self.relays.add('x', 'u@10.1.1.1')
        with self.assertRaisesRegex(RelayError, '名称'):
            self.relays.add('', 'u@10.1.1.1')
        self.assertEqual(self.relays.listing(), [])
        self.answer = subprocess.CompletedProcess([], 0, TOKEN + '\n{}', '')
        self.relays.add('130', 'jianguo@10.96.184.130')
        with self.assertRaisesRegex(RelayError, '已经有一台叫「130」'):
            self.relays.add('130', 'u@10.1.1.1')
        with self.assertRaisesRegex(RelayError, '已经添加过了'):
            self.relays.add('另一台', 'jianguo@10.96.184.130')

    def test_a_device_whose_bridge_does_not_answer_is_not_kept(self):
        self.answer = subprocess.CompletedProcess([], 0, 'wrong-token\n{}', '')
        with self.assertRaisesRegex(RelayError, '桥接没有响应'):
            self.relays.add('130', 'jianguo@10.96.184.130', wait=0.5)
        self.assertEqual(self.relays.listing(), [])
        self.assertTrue(all(proc.poll() is not None for proc in self.procs), 'its forward is closed')

    def test_requests_pass_through_with_the_device_token(self):
        self.relays.add('130', 'jianguo@10.96.184.130')
        Device.seen = []
        handler = Handler('/relay/130/projects?limit=5')
        self.relays.proxy(handler, 'GET')
        self.assertEqual(handler.status, 200)
        self.assertEqual(json.loads(handler.wfile.getvalue()), {'path': '/projects?limit=5', 'device': '130'})
        self.assertEqual(Device.seen, [('GET', '/projects?limit=5', TOKEN)])
        self.assertIn(('Content-Type', 'application/json; charset=utf-8'), handler.sent)

        body = json.dumps({'text': '你好', 'confirmed': True}).encode()
        handler = Handler('/relay/130/threads/' + '1' * 8 + '-1111-1111-1111-' + '1' * 12 + '/turns',
                          {'Content-Type': 'application/json', 'Content-Length': str(len(body))}, body)
        self.relays.proxy(handler, 'POST')
        self.assertEqual(handler.status, 202)
        self.assertEqual(json.loads(handler.wfile.getvalue()), {'got': {'text': '你好', 'confirmed': True}})
        self.assertEqual(Device.seen[-1][2:], (TOKEN, body, 'application/json'))

        handler = Handler('/relay/130/events?thread=x')
        self.relays.proxy(handler, 'GET')
        self.assertEqual(handler.wfile.getvalue().count(b'event: stream'), 3, 'live events stream through')
        self.assertTrue(handler.close_connection)

    def test_unknown_or_offline_devices_answer_plainly(self):
        handler = Handler('/relay/nope/projects')
        self.relays.proxy(handler, 'GET')
        self.assertEqual((handler.status, handler.json), (404, {'error': '没有这台内网设备'}))
        self.relays.add('130', 'jianguo@10.96.184.130')
        self.server.shutdown()
        self.server.server_close()
        handler = Handler('/relay/130/projects')
        self.relays.proxy(handler, 'GET')
        self.assertEqual((handler.status, handler.json), (503, {'error': '130 未连接', 'online': False}))
        # tearDown shuts a serving server down; start a fresh one for it.
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Device)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def test_a_device_added_again_during_the_back_off_keeps_one_forward(self):
        backoff = threading.Event()
        def sleep(seconds):
            if seconds >= 5:
                backoff.wait(5)  # keep()'s wait after a forward ended
        self.relays.sleep = sleep
        self.relays.add('130', 'jianguo@10.96.184.130')
        self.relays.remove('130')  # say it was reinstalled: its keeper now waits out the back-off
        self.relays.add('130', 'jianguo@10.96.184.130')  # same name, same id
        backoff.set()  # the first keeper wakes while the device is listed again
        time.sleep(0.3)
        self.assertEqual(sum(proc.poll() is None for proc in self.procs), 1, 'one forward for one device')
        self.relays.remove('130')
        self.assertEqual(sum(proc.poll() is None for proc in self.procs), 0, 'removing it closes every forward')

    def test_a_device_that_no_longer_takes_the_token_says_to_add_it_again(self):
        self.relays.add('130', 'jianguo@10.96.184.130')
        self.relays.items['130']['token'] = 'before-reinstall'  # the device's bridge has a new token now
        handler = Handler('/relay/130/projects')
        self.relays.proxy(handler, 'GET')
        self.assertEqual(handler.status, 502)
        self.assertRegex(handler.json['error'], '130.*令牌.*删除.*重新添加')
        self.assertTrue(handler.close_connection)

    def test_removing_closes_the_forward_and_forgets_the_token(self):
        self.relays.add('130', 'jianguo@10.96.184.130')
        self.assertTrue(self.relays.remove('130'))
        self.assertFalse(self.relays.remove('130'))
        self.assertEqual(self.relays.listing(), [])
        self.assertIsNotNone(self.procs[0].poll())
        self.assertEqual(json.loads((Path(self.dir.name) / 'relays.json').read_text()), [])


if __name__ == '__main__':
    unittest.main()
