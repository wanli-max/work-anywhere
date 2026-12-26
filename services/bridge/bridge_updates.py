"""Local, generation-based updates for the standalone Linux bridge.

The HTTP listener, queue, process handles and locks have one lifetime. A worker
takes a reference to one version when it claims a turn. Never reload a module
in place: even a suspended Python function would see the new globals.
"""
import ast
import builtins
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import socket
import stat
import struct
import sys
import tempfile
import threading
import types


# In dependency order. Files outside this set require an idle restart.
MODULES = ('question_replies', 'codex_native', 'native_sessions', 'codex_plan')
FILES = tuple(name + '.py' for name in (*MODULES, 'claude_bridge'))
# Already running loops and the state/handle contract cannot be replaced.
RESIDENT = frozenset({
    'BridgeHTTPServer', '_Subscriber', 'start_workers', 'worker', 'native_monitor',
    'active_thread_monitor', 'account_monitor', 'codex_name_worker', 'preread_worker',
    'preread_next', 'save', 'fail_interrupted_jobs', 'claim_job', 'subscribe_events',
    'unsubscribe_events', 'publish_changes', 'account_signed_in', 'agent_busy', 'agent_upgraded',
    'trim_messages', 'prune_jobs',
})


# These functions are invoked by long-lived loops or existing HTTP clients.
ENTRY_POINTS = frozenset({
    'execute', 'poll_watched_threads', 'refresh_native', 'poll_codex_local_jobs',
    'queue_preread', 'sync_codex_names', 'snapshot', 'managed_project_paths', 'file_signature',
})


class RestartRequired(Exception):
    pass


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _parts(source):
    """Never run startup/migrations again. Only fresh definitions are evaluated."""
    tree = ast.parse(source, 'claude_bridge.py')
    definitions, resident = [], []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name not in RESIDENT:
            definitions.append(node)
        else:
            resident.append(node)
    functions = {node.name: ast.dump(node.args) for node in definitions if isinstance(node, ast.FunctionDef)}
    handlers = [node for node in definitions if isinstance(node, ast.ClassDef) and node.name == 'Handler']
    if not ENTRY_POINTS <= functions.keys() or len(handlers) != 1:
        raise ValueError('Missing bridge entry point')
    methods = {node.name for node in handlers[0].body if isinstance(node, ast.FunctionDef)}
    if not {'do_GET', 'do_POST', 'authorized'} <= methods:
        raise ValueError('Missing HTTP entry point')
    tree.body = definitions
    contract = (tuple(ast.dump(node) for node in resident), {name: functions[name] for name in ENTRY_POINTS})
    return contract, tree


def _generation(host, sources, contract, root):
    signature, definitions = _parts(sources['claude_bridge'])
    if signature != contract:
        raise RestartRequired('Bridge initialization, imports or resident code changed')
    modules = {}

    def version_import(name, globals=None, locals=None, fromlist=(), level=0):
        if not level and name in modules:
            return modules[name]
        return builtins.__import__(name, globals, locals, fromlist, level)

    # Private import bindings include lazy imports made midway through an old
    # turn. Do not mutate sys.modules, builtins or the process search path.
    scope = dict(vars(builtins), __import__=version_import)
    for name in MODULES:
        path = str(root / (name + '.py'))
        module = types.ModuleType(name)
        module.__file__ = path
        module.__builtins__ = scope
        exec(compile(sources[name], path, 'exec'), vars(module))
        modules[name] = module
    # The resident plan controller catches this exact exception type.
    modules['codex_plan'].ModeConflict = host['codex_plan'].ModeConflict
    # A removed helper must never fall through to a function with old globals.
    namespace = {name: value for name, value in host.items()
                 if name in RESIDENT or getattr(value, '__module__', None) != host['__name__']
                 or not isinstance(value, (types.FunctionType, type))}
    namespace.update(modules, __builtins__=scope)
    exec(compile(definitions, str(root / 'claude_bridge.py'), 'exec'), namespace)
    if not issubclass(namespace['Handler'], host['BaseHTTPRequestHandler']):
        raise ValueError('Invalid bridge handler')
    return namespace


def _line(stream):
    data = stream.readline(8193)
    if len(data) > 8192 or not data.endswith(b'\n'):
        raise ValueError('Missing update request')
    return json.loads(data)


def _send(stream, **data):
    stream.write(json.dumps(data).encode() + b'\n')


class Runtime:
    def __init__(self, host):
        self.host = self.current = host
        self.checking = False

    def handle(self, *args):
        # An existing event stream keeps its subscriber and continues normally.
        self.current['Handler'](*args)

    def _sources(self, changed=()):
        result = {}
        for name in FILES:
            path = self.root / (name + '.hot-next' if name in changed else name)
            meta = path.lstat()
            if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o022:
                raise ValueError('Unsafe bridge module: ' + name)
            result[name[:-3]] = path.read_bytes()
        return result

    @staticmethod
    def _hashes(sources):
        return {name + '.py': _digest(data) for name, data in sources.items()}

    def _replace(self, name, data):
        # Write the exact bytes compiled above, not a path that could have
        # changed between validation and activation.
        with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as f:
            temp = Path(f.name)
            try:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
                # Avoid a stale timestamp-based pyc after a same-size, same-second update.
                Path(importlib.util.cache_from_source(str(self.root / name))).unlink(missing_ok=True)
                os.replace(temp, self.root / name)
            finally:
                temp.unlink(missing_ok=True)

    def _exchange(self, stream):
        _send(stream, protocol=1, pid=os.getpid(), files=self.hashes, root=str(self.root))
        request = _line(stream)
        if request == 'status':
            return
        if not isinstance(request, dict) or not request or not request.keys() <= set(FILES):
            raise ValueError('Unsupported module set')
        original = self._sources()
        if self._hashes(original) != self.hashes:
            raise ValueError('Live files differ from active version')
        target = {**self.hashes, **request}
        staged = self._sources(request)
        if self._hashes(staged) != target:
            raise ValueError('Staged digest mismatch')
        candidate = _generation(self.host, staged, self.contract, self.root)
        lock = self.host['LOCK']
        with lock:
            catalog = candidate['snapshot']()
            if not catalog.get('online') or 'projects' not in catalog:
                raise RuntimeError('Candidate is not ready')
            json.dumps(catalog)
        _send(stream, state='ready')
        if _line(stream) != 'activate':
            return
        if self._hashes(self._sources()) != self.hashes:
            raise ValueError('Live files changed while preparing')
        previous = self.current
        installed = []
        try:
            for name in request:
                self._replace(name, staged[name[:-3]])
                installed.append(name)
            with lock:
                self.checking = True
                self.current = candidate
            # Existing turns keep running. New work stays in the shared queue
            # until the installer has checked the normal HTTP listener.
            _send(stream, state='active')
            if _line(stream) != 'commit':
                raise ValueError('Update cancelled')
            self.hashes = target
            try:
                old_ns = previous.get('native_sessions')
                new_ns = self.current.get('native_sessions')
                if old_ns is not None and old_ns is not new_ns:
                    cache = getattr(old_ns, 'HISTORY_CACHE', None)
                    if cache is not None and hasattr(cache, 'clear'):
                        cache.clear()
            except Exception:
                pass
        except BaseException:
            with lock:
                self.current = previous
            for name in installed:
                self._replace(name, original[name[:-3]])
            raise
        finally:
            with lock:
                self.checking = False
                lock.notify_all()
        _send(stream, state='committed', pid=os.getpid(), files=target)

    def _serve(self, listener):
        with listener:
            while True:
                conn, _ = listener.accept()
                with conn:
                    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i'))
                    if struct.unpack('3i', creds)[1] != os.getuid():
                        continue
                    conn.settimeout(90)
                    with conn.makefile('rwb', buffering=0) as stream:
                        try:
                            self._exchange(stream)
                        except (Exception, SystemExit) as exc:
                            print('Bridge update rejected:', type(exc).__name__, flush=True)
                            try:
                                _send(stream, state='restart' if isinstance(exc, RestartRequired) else 'rejected',
                                      error=type(exc).__name__)
                            except OSError:
                                pass

    def start(self):
        if not sys.platform.startswith('linux'):
            return
        self.root = Path(self.host['__file__']).resolve().parent
        meta = self.root.stat()
        if meta.st_uid != os.getuid() or meta.st_mode & 0o022:
            raise ValueError('Unsafe bridge directory')
        sources = self._sources()
        self.hashes = self._hashes(sources)
        self.contract, _ = _parts(sources['claude_bridge'])
        # Use the original (possibly symlinked) home path for the AF_UNIX path limit.
        path = Path(self.host['__file__']).absolute().with_name('.bridge-update.sock')
        if path.is_socket():
            path.unlink()  # The HTTP port is already exclusively bound by this process.
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(path))
            path.chmod(0o600)
            sock.listen(1)
            threading.Thread(target=self._serve, args=(sock,), daemon=True, name='bridge-update').start()
        except BaseException:
            sock.close()
            raise
