"""Devices on an internal network, reached through this bridge.

The cloud only reaches the machines it was set up with. A device behind one of them, one this machine can SSH to
without a password and that runs its own bridge, is added here: this bridge keeps an SSH forward to the device's
bridge and passes on what the cloud sends under /relay/<id>/. The device's token stays on this machine; the cloud
and the page only ever see the id, the name and whether it is online.
"""
import ctypes
import http.client
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import zlib
from pathlib import Path

ID = re.compile(r'[a-z0-9][a-z0-9-]{0,23}')
LABEL = re.compile(r'[^\x00-\x1f/\\]{1,20}')
USER = re.compile(r'[a-z_][a-z0-9_.-]{0,31}')
HOST = re.compile(r'(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?)*')
ROUTE = re.compile(r'/relay/([a-z0-9][a-z0-9-]{0,23})(/[^?#]*)(\?[^#]*)?')
SSH_OPTIONS = ['-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '-o', 'StrictHostKeyChecking=accept-new',
               '-o', 'ServerAliveInterval=30', '-o', 'ServerAliveCountMax=3']
# Read the device's token and bridge port in one login; the token is never written to a log or an answer.
PROBE = 'cat .config/workanywhere/token && echo && cat .config/workanywhere/config.json'
PASSED_HEADERS = ('Content-Type', 'Content-Encoding', 'Vary', 'Cache-Control', 'X-Accel-Buffering',
                  'Content-Length', 'Content-Disposition', 'X-Content-Type-Options',
                  'Content-Security-Policy', 'Cross-Origin-Resource-Policy', 'X-Frame-Options')


def _pdeathsig_term():
    try:
        ctypes.CDLL('libc.so.6').prctl(1, signal.SIGTERM)
    except Exception:
        pass


class RelayError(ValueError):
    """A message for the page, in Chinese."""


def parse_address(text):
    """'user@host' or 'user@host:port' -> (user, host, port). Nothing that ssh could read as an option."""
    match = re.fullmatch(r'([^@\s]+)@([^:\s]+)(?::(\d{1,5}))?', (text or '').strip())
    if not match or not USER.fullmatch(match[1]) or not HOST.fullmatch(match[2]) or not 0 < int(match[3] or 22) < 65536:
        raise RelayError('地址格式应为 用户名@地址，例如 jianguo@10.96.184.130')
    return match[1], match[2], int(match[3] or 22)


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


class Relays:
    def __init__(self, path, *, ssh='ssh', run=subprocess.run, popen=subprocess.Popen,
                 connect=http.client.HTTPConnection, sleep=time.sleep, port=free_port):
        self.path = Path(path)
        self.ssh, self.run, self.popen, self.connect, self.sleep, self.port = ssh, run, popen, connect, sleep, port
        self.lock = threading.Lock()
        self.procs = {}
        try:
            items = json.loads(self.path.read_text())
        except (OSError, ValueError):
            items = []
        self.items = {item['id']: item for item in items if isinstance(item, dict) and ID.fullmatch(str(item.get('id')))}
        if self.port is free_port:
            for item in self.items.values():
                item['local_port'] = self.port()

    def save(self):
        temporary = self.path.with_suffix('.tmp')
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as stream:
            json.dump(list(self.items.values()), stream, ensure_ascii=False, indent=2)
        temporary.replace(self.path)

    def start(self):
        with self.lock:
            items = list(self.items.values())
        for item in items:
            threading.Thread(target=self.keep, args=(item,), daemon=True).start()

    def forward_command(self, item):
        return [self.ssh, *SSH_OPTIONS, '-o', 'ExitOnForwardFailure=yes', '-N', '-p', str(item['port']),
                '-L', '127.0.0.1:%d:127.0.0.1:%d' % (item['local_port'], item['remote_port']),
                '%s@%s' % (item['user'], item['host'])]

    def keep(self, item, started_event=None):
        """Keep the device's forward open while it is listed; wait longer after each quick failure, up to a minute.
        A keeper serves the entry it was started for: once that is removed it ends, even if the device was added
        again meanwhile under the same id (that entry has a keeper of its own)."""
        relay_id = item['id']
        delay = 5
        attempt = 0
        while True:
            with self.lock:
                if self.items.get(relay_id) is not item:
                    if started_event is not None:
                        started_event.set()
                    return
                if attempt > 0 and self.port is free_port:
                    item['local_port'] = self.port()
                popen_kwargs = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if self.popen is subprocess.Popen and sys.platform.startswith('linux'):
                    popen_kwargs['preexec_fn'] = _pdeathsig_term
                proc = self.popen(self.forward_command(item), **popen_kwargs)
                self.procs[relay_id] = proc
            if started_event is not None:
                started_event.set()
                started_event = None
            attempt += 1
            started = time.monotonic()
            proc.wait()
            delay = 5 if time.monotonic() - started > 60 else min(delay * 2, 60)
            self.sleep(delay)

    def close(self):
        with self.lock:
            procs = list(self.procs.values())
            self.procs.clear()
        for proc in procs:
            try:
                if proc is not None and proc.poll() is None:
                    proc.terminate()
            except OSError:
                pass

    def online(self, relay_id):
        proc = self.procs.get(relay_id)
        return proc is not None and proc.poll() is None

    def listing(self, detail=False):
        with self.lock:
            items = list(self.items.values())
        return [{'id': item['id'], 'label': item['label'], 'online': self.online(item['id']),
                 **({'address': '%s@%s' % (item['user'], item['host']) + (':%d' % item['port'] if item['port'] != 22 else '')}
                    if detail else {})} for item in items]

    def probe(self, user, host, port):
        """Log in once: (token, the device bridge's port), or a RelayError that says what to do."""
        try:
            done = self.run([self.ssh, *SSH_OPTIONS, '-p', str(port), '%s@%s' % (user, host), PROBE],
                            capture_output=True, text=True, timeout=15)
        except subprocess.TimeoutExpired:
            raise RelayError('连接 %s 超时，请确认本机能访问这个地址' % host)
        error = done.stderr or ''
        if done.returncode == 255 or 'Permission denied' in error:
            if 'Permission denied' in error:
                raise RelayError('免密登录被拒绝：请先把本机的公钥（~/.ssh/id_ed25519.pub）加入 %s@%s 的 ~/.ssh/authorized_keys' % (user, host))
            raise RelayError('连不上 %s：%s' % (host, error.strip().splitlines()[-1][:120] if error.strip() else '网络不通'))
        lines = done.stdout.split('\n', 1)
        if done.returncode != 0 or len(lines) < 2 or not lines[0].strip():
            raise RelayError('%s 上还没有安装 Work Anywhere 桥接（找不到 ~/.config/workanywhere/token）' % host)
        try:
            remote_port = int(json.loads(lines[1]).get('port', 18998))
        except (ValueError, AttributeError, TypeError):
            remote_port = 18998
        return lines[0].strip(), remote_port

    def add(self, label, address, wait=6):
        label = (label or '').strip()
        if not LABEL.fullmatch(label):
            raise RelayError('名称不能为空，最多 20 个字，不能含 /')
        user, host, port = parse_address(address)
        with self.lock:
            if any(item['label'] == label for item in self.items.values()):
                raise RelayError('已经有一台叫「%s」的内网设备' % label)
            if any((item['user'], item['host'], item['port']) == (user, host, port) for item in self.items.values()):
                raise RelayError('这台设备已经添加过了')
        token, remote_port = self.probe(user, host, port)
        slug = re.sub(r'[^a-z0-9-]+', '-', label.lower()).strip('-')[:24]
        with self.lock:
            if any(item['label'] == label for item in self.items.values()):
                raise RelayError('已经有一台叫「%s」的内网设备' % label)
            if any((item['user'], item['host'], item['port']) == (user, host, port) for item in self.items.values()):
                raise RelayError('这台设备已经添加过了')
            relay_id = slug if ID.fullmatch(slug) and slug not in self.items else next(
                'd%d' % n for n in range(1, 1000) if 'd%d' % n not in self.items)
            item = {'id': relay_id, 'label': label, 'user': user, 'host': host, 'port': port,
                    'remote_port': remote_port, 'local_port': self.port(), 'token': token, 'added_at': time.time()}
            self.items[relay_id] = item
            self.save()
        started_event = threading.Event()
        threading.Thread(target=self.keep, args=(item, started_event), daemon=True).start()
        started_event.wait(timeout=2)
        # The forward takes a moment; the device counts as added once its bridge answers through it.
        for _ in range(int(wait * 4)):
            if self.ping(item):
                return self.listing_of(relay_id)
            self.sleep(0.25)
        self.remove(relay_id)
        raise RelayError('已登录 %s，但它的桥接没有响应，请确认桥接正在运行' % host)

    def listing_of(self, relay_id):
        return next(entry for entry in self.listing(detail=True) if entry['id'] == relay_id)

    def ping(self, item):
        if not self.online(item['id']):
            return False
        conn = None
        try:
            conn = self.connect('127.0.0.1', item['local_port'], timeout=5)
            conn.request('GET', '/models', headers={'X-Voiceide-Bridge-Token': item['token']})
            return conn.getresponse().status == 200
        except (OSError, http.client.HTTPException):
            return False
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass

    def remove(self, relay_id):
        with self.lock:
            item = self.items.pop(relay_id, None)
            proc = self.procs.pop(relay_id, None)
            if item is not None:
                self.save()
        if proc is not None and proc.poll() is None:
            proc.terminate()
        return item is not None

    def proxy(self, handler, method):
        """Pass a request under /relay/<id>/ to the device's bridge and stream its answer back (live events too)."""
        route = ROUTE.fullmatch(handler.path)
        with self.lock:
            item = dict(self.items[route[1]]) if route and route[1] in self.items else None
            is_online = self.online(route[1]) if route and item is not None else False
        if item is None:
            return handler.send_json(404, {'error': '没有这台内网设备'})
        # Every SSH-managed relay carries a remote 'host'; require an active forward before sending its token.
        if 'host' in item and not is_online:
            return handler.send_json(503, {'error': item['label'] + ' 未连接', 'online': False})
        body = None
        if method == 'POST':
            if handler.headers.get('Transfer-Encoding'):
                return handler.send_json(400, {'error': '不支持分块传输请求'})
            try:
                length = int(handler.headers.get('Content-Length', '0') or 0)
            except (ValueError, TypeError):
                return handler.send_json(400, {'error': '无效的请求长度'})
            if not 0 <= length <= 32 * 1024 * 1024:
                return handler.send_json(413, {'error': '请求过大'})
            body = handler.rfile.read(length)
            if len(body) != length:
                return handler.send_json(400, {'error': '请求体不完整'})
        headers = {'X-Voiceide-Bridge-Token': item['token']}
        if handler.headers.get('Content-Type'):
            headers['Content-Type'] = handler.headers['Content-Type']
        if route[2] != '/events' and 'gzip' in (handler.headers.get('Accept-Encoding') or '').lower():
            headers['Accept-Encoding'] = 'gzip'
        conn = None
        try:
            # The device's live events send a keepalive every few seconds, so a minute of silence means it is gone.
            conn = self.connect('127.0.0.1', item['local_port'], timeout=60 if route[2] == '/events' else 20)
            conn.request(method, route[2] + (route[3] or ''), body=body, headers=headers)
            response = conn.getresponse()
        except (OSError, http.client.HTTPException):
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass
            return handler.send_json(503, {'error': item['label'] + ' 未连接', 'online': False})
        if response.status == 403:
            # File/asset scope denials are not rejected bridge credentials.
            try:
                denied = response.read(65537)
                if len(denied) <= 65536 and (response.getheader('Content-Encoding') or '').lower() == 'gzip':
                    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
                    denied = dec.decompress(denied, 65537)
                data = json.loads(denied) if len(denied) <= 65536 else None
                scoped = isinstance(data, dict) and isinstance(data.get('error'), str) and data['error'] != 'Forbidden'
            except (ValueError, OSError, http.client.HTTPException, zlib.error):
                scoped = False
            finally:
                conn.close()
                handler.close_connection = True
            if scoped:
                return handler.send_json(403, data)
            # Its bridge turns down the token kept here: the device was set up again and has a new one.
            return handler.send_json(502, {'error': item['label'] + ' 的桥接不再接受本机保存的令牌（那台设备可能重装过），'
                                                    '请在设置「内网设备」里删除它，再重新添加'})
        try:
            handler.send_response(response.status)
            for name in PASSED_HEADERS:
                if response.getheader(name):
                    handler.send_header(name, response.getheader(name))
            handler.end_headers()
            while True:
                chunk = response.read1(65536)
                if not chunk:
                    break
                handler.wfile.write(chunk)
                handler.wfile.flush()
        except (OSError, http.client.HTTPException):
            pass
        finally:
            conn.close()
            handler.close_connection = True
