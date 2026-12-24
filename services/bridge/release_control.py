"""Private supervisor handshake and authenticated, device-local update settings."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import threading
import time
import uuid

from release_info import VERSION
from release_updates import read_json, write_json, file_lock, UpdateError

_process_lock = None


def acquire_process_lock():
    """Claim worker ownership before loading the application or session state."""
    global _process_lock
    instance = os.environ.get('WORKANYWHERE_UPDATE_INSTANCE')
    if not instance or _process_lock is not None: return
    directory = Path(os.environ['WORKANYWHERE_UPDATE_DIR'])
    _process_lock = file_lock(directory/'worker.lock')
    _process_lock.__enter__()
    if read_json(directory/'gate.json', {}).get('instance') != instance:
        raise SystemExit(0)  # an orphan from a supervisor that has been replaced


class Control:
    def __init__(self, directory, lock, state, running):
        self.directory = Path(os.environ.get('WORKANYWHERE_UPDATE_DIR', str(directory)))
        self.instance = os.environ.get('WORKANYWHERE_UPDATE_INSTANCE', '')
        self.lock, self.state, self.running = lock, state, running
        self.writers = 0
        self.started = False
        self.before_hold = None

    def gate(self):
        if not self.instance: return ''
        try: gate = read_json(self.directory/'gate.json', {})
        except (OSError, ValueError): gate = {}
        if not isinstance(gate, dict): gate = {}
        if (gate.get('instance') == self.instance and gate.get('phase') in ('drain', 'hold', 'exit')
                and type(gate.get('until')) in (int, float)
                and time.time() < gate.get('until', 0) <= time.time() + 30):
            return gate['phase']
        if (self.directory/'transaction.json').exists():
            # An untested replacement must not consume the queue if its
            # supervisor crashes. A new supervisor will recover the journal.
            return 'hold'
        return ''

    def paused(self):
        return bool(self.gate())

    @contextmanager
    def writer(self):
        with self.lock:
            if self.gate() in ('hold', 'exit'): raise UpdateError('设备正在切换版本，请稍后重试；输入内容仍保留在网页')
            self.writers += 1
        try: yield
        finally:
            with self.lock: self.writers -= 1

    def heartbeat(self):
        with self.lock:
            running = sum(j.get('status') == 'running' for j in self.state['jobs'].values())
            value = {'instance': self.instance, 'pid': os.getpid(), 'version': VERSION,
                     'at': time.time(), 'phase': self.gate(), 'ready': self.started,
                     'running': max(running, len(self.running)), 'writers': self.writers,
                     'threads': sorted(self.state['threads']),
                     'waiting': sorted(k for k,j in self.state['jobs'].items() if j.get('status') == 'waiting')}
        if value['phase'] == 'hold' and not value['running'] and not value['writers'] and self.before_hold:
            self.before_hold()
        write_json(self.directory/'worker.json', value, durable=False)
        if value['phase'] == 'exit' and not value['running'] and not value['writers']:
            # Only the same-user supervisor can request this, after draining.
            # Existing task state and all acknowledged requests are durable.
            os._exit(0)
        return value

    def start(self):
        if not self.instance or self.started: return
        acquire_process_lock()
        self.started = True
        def watch():
            while True:
                try: self.heartbeat()
                except (OSError, ValueError): pass
                time.sleep(.4)
        threading.Thread(target=watch, daemon=True, name='update-readiness').start()

    def status(self):
        try:
            prefs = read_json(self.directory/'preferences.json', {})
            status = read_json(self.directory/'status.json', {})
        except (OSError, ValueError):
            prefs, status = {}, {}
        if not isinstance(prefs, dict): prefs = {}
        if not isinstance(status, dict): status = {}
        if not self.instance:
            return {'supported': False, 'current_version': VERSION, 'state': 'setup_required',
                    'automatic': False, 'message': '此设备尚未接入版本更新，需要先安装支持更新的客户端'}
        result = {k: status[k] for k in ('state','latest_version','notes','last_check','message','updated_at') if k in status}
        result.update(supported=True, current_version=VERSION, automatic=prefs.get('automatic', True))
        if time.time() - status.get('heartbeat_at', 0) > 90:
            result.update(state='unavailable', message='更新服务暂时未响应，当前任务不受影响')
        return result

    def change(self, value):
        if not self.instance: raise UpdateError('此设备需要先安装支持更新的客户端')
        if (not isinstance(value, dict) or not value or set(value) - {'automatic', 'action'}
                or ('automatic' in value and type(value['automatic']) is not bool)
                or ('action' in value and value['action'] not in ('check', 'install'))):
            raise UpdateError('无效的更新设置')
        with file_lock(self.directory/'preferences.lock'):
            prefs = read_json(self.directory/'preferences.json', {})
            prefs.update(value, request_id=uuid.uuid4().hex)
            if 'action' not in value: prefs.pop('action', None)
            write_json(self.directory/'preferences.json', prefs)
        return self.status()

    def handle(self, handler, post=False):
        if not post: return handler.send_json(200, self.status())
        try:
            length = int(handler.headers.get('Content-Length', '0'))
            if (handler.headers.get('Content-Type', '').split(';')[0] != 'application/json'
                    or not 1 <= length <= 1024): raise UpdateError('无效的更新设置')
            result = self.change(json.loads(handler.rfile.read(length)))
        except (TypeError, ValueError) as error:
            return handler.send_json(400, {'error': str(error) if isinstance(error, UpdateError) else '无效的更新设置'})
        return handler.send_json(200, result)
