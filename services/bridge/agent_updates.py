"""Automatic coding-agent version checks and user-confirmed background upgrades.

Never auto-upgrades a CLI without explicit user confirmation (`confirmed=True`).
Never returns raw CLI stdout/stderr, environment variables, or local paths.
"""
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import signal
import subprocess
import threading
import time
import urllib.request


PROVIDERS = ('claude', 'codex', 'gemini')
NPM_PACKAGES = {
    'claude': '@anthropic-ai/claude-code',
    'codex': '@openai/codex',
}
AGY_MANIFEST_BASE = 'https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests'
MAX_REMOTE_BYTES = 262144
VERSION_RE = re.compile(r'\bv?(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)\b')
ACTIVE_UPGRADE_STATES = ('waiting_idle', 'upgrading')


def parse_version(value):
    """Extract a normalized semver string (e.g. '2.1.301') from CLI output or JSON."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 256:
        return None
    match = VERSION_RE.search(cleaned)
    if not match:
        return None
    version = match.group(1)
    return version if len(version) <= 64 and version.isascii() else None


def version_key(version):
    """Comparable sort key for normalized semver strings. Final releases sort after prereleases."""
    parsed = parse_version(version)
    if not parsed:
        return None
    core, _, pre = parsed.partition('-')
    parts = tuple(int(part) for part in core.split('.'))
    if not pre:
        return (parts, 1, ())
    pre_parts = tuple((0, int(tok)) if tok.isdigit() else (1, tok) for tok in pre.split('.'))
    return (parts, 0, pre_parts)


def is_newer(latest, current):
    """True when both versions parse and `latest` is strictly newer than `current`."""
    latest_key = version_key(latest)
    current_key = version_key(current)
    return bool(latest_key and current_key and latest_key > current_key)


def agy_platform():
    system = platform.system().lower()
    os_name = {'linux': 'linux', 'darwin': 'darwin', 'windows': 'windows'}.get(system)
    if not os_name:
        return None
    machine = platform.machine().lower()
    if machine in ('x86_64', 'amd64'):
        arch = 'amd64'
    elif machine in ('arm64', 'aarch64'):
        arch = 'arm64'
    else:
        return None
    return f'{os_name}_{arch}'


def latest_url(provider):
    if provider in NPM_PACKAGES:
        return f'https://registry.npmjs.org/{NPM_PACKAGES[provider]}/latest'
    if provider == 'gemini':
        plat = agy_platform()
        return f'{AGY_MANIFEST_BASE}/{plat}.json' if plat else None
    return None


def read_installed_version(provider, binary, timeout=8):
    args = [str(binary), '--log-file', os.devnull, '--version'] if provider == 'gemini' else [str(binary), '--version']
    run = subprocess.run(
        args,
        cwd=os.path.expanduser('~'),
        env={**os.environ, 'NO_COLOR': '1'},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=timeout,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    if run.returncode != 0:
        return None
    return parse_version(run.stdout) or parse_version(run.stderr)


def fetch_latest_version(provider, timeout=8):
    url = latest_url(provider)
    if not url:
        return None
    req = urllib.request.Request(url, headers={'User-Agent': 'workanywhere', 'Accept': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        raw = response.read(MAX_REMOTE_BYTES + 1)
    if len(raw) > MAX_REMOTE_BYTES:
        raise ValueError('Version metadata too large')
    payload = json.loads(raw.decode('utf-8'))
    if not isinstance(payload, dict):
        return None
    return parse_version(payload.get('version'))


def npm_fallback_command(provider, binary):
    """If Claude/Codex is installed via npm, return the matching global npm update command."""
    package = NPM_PACKAGES.get(provider)
    if not package:
        return None
    try:
        resolved = Path(str(binary)).resolve().as_posix()
    except OSError:
        return None
    if f'node_modules/{package}' not in resolved:
        return None
    npm_bin = shutil.which('npm')
    return [npm_bin, 'install', '-g', f'{package}@latest'] if npm_bin else None


def primary_upgrade_command(provider, binary):
    if provider == 'gemini':
        return [str(binary), '--log-file', os.devnull, 'update']
    return [str(binary), 'update']


def run_cancellable_command(args, stop_event, timeout):
    """Run a background upgrade command cleanly with timeout and cancellation support."""
    kwargs = {
        'cwd': os.path.expanduser('~'),
        'env': {**os.environ, 'NO_COLOR': '1', 'CI': '1'},
        'stdin': subprocess.DEVNULL,
        'stdout': subprocess.DEVNULL,
        'stderr': subprocess.DEVNULL,
    }
    if os.name == 'posix':
        kwargs['start_new_session'] = True
    else:
        kwargs['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    process = subprocess.Popen(args, **kwargs)
    deadline = time.monotonic() + timeout
    try:
        while True:
            code = process.poll()
            if code is not None:
                return code, False
            if stop_event.is_set():
                return None, True
            if time.monotonic() >= deadline:
                raise TimeoutError('Upgrade timed out')
            stop_event.wait(0.25)
    finally:
        if process.poll() is None:
            if os.name == 'posix':
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                process.kill()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass


class AgentUpdateManager:
    """Tracks installed/latest coding-agent versions and runs confirmed background upgrades."""

    def __init__(
        self,
        binaries,
        *,
        is_busy=None,
        on_upgraded=None,
        check_interval=21600,
        manual_cooldown=15,
        upgrade_timeout=300,
        idle_wait_timeout=1800,
        idle_poll_interval=1.0,
        version_reader=None,
        latest_fetcher=None,
        command_runner=None,
        npm_fallback=None,
    ):
        self.binaries = dict(binaries)
        self.is_busy = is_busy or (lambda _provider: False)
        self.on_upgraded = on_upgraded or (lambda _provider: None)
        self.check_interval = check_interval
        self.manual_cooldown = manual_cooldown
        self.upgrade_timeout = upgrade_timeout
        self.idle_wait_timeout = idle_wait_timeout
        self.idle_poll_interval = idle_poll_interval
        self.version_reader = version_reader or read_installed_version
        self.latest_fetcher = latest_fetcher or fetch_latest_version
        self.command_runner = command_runner or run_cancellable_command
        self.npm_fallback = npm_fallback or npm_fallback_command
        self.lock = threading.Lock()
        self.states = {}
        self.checking = set()
        self.next_check = {}
        self.last_manual_check = {}
        self.active_upgrades = {}

    def _entry(self, provider):
        return self.states.setdefault(provider, {
            'provider': provider,
            'currentVersion': None,
            'latestVersion': None,
            'updateAvailable': False,
            'checkedAt': None,
            'checkError': None,
            'upgrade': {'state': 'idle'},
        })

    def _public_entry(self, provider):
        entry = self._entry(provider)
        result = {
            'provider': provider,
            'currentVersion': entry['currentVersion'],
            'latestVersion': entry['latestVersion'],
            'updateAvailable': bool(entry['updateAvailable']),
            'checking': provider in self.checking,
            'checkedAt': entry['checkedAt'],
            'upgrade': dict(entry['upgrade']),
        }
        if entry['checkError']:
            result['checkError'] = entry['checkError']
        return result

    def _check_provider(self, provider):
        current = None
        latest = None
        error = None
        try:
            binary = self.binaries[provider]()
            if binary:
                current = parse_version(self.version_reader(provider, binary) or '')
        except Exception:
            current = None
        if os.environ.get('WORKANYWHERE_DISABLE_AGENT_UPDATE_CHECK') != '1':
            try:
                latest = parse_version(self.latest_fetcher(provider) or '')
                if not latest:
                    error = '暂时无法获取最新版本'
            except Exception:
                error = '暂时无法获取最新版本'
        checked_at = time.time()
        with self.lock:
            entry = self._entry(provider)
            if current:
                entry['currentVersion'] = current
            if latest:
                entry['latestVersion'] = latest
            entry['updateAvailable'] = is_newer(entry['latestVersion'], entry['currentVersion'])
            entry['checkedAt'] = checked_at
            entry['checkError'] = None if latest else error
            self.next_check[provider] = time.monotonic() + (self.check_interval if latest else min(900, self.check_interval))
            self.checking.discard(provider)

    def refresh(self, force=False, providers=None):
        """Schedule non-blocking version checks for enabled providers."""
        if not self.binaries:
            return
        targets = [p for p in (providers or self.binaries.keys()) if p in self.binaries]
        now = time.monotonic()
        to_start = []
        with self.lock:
            for provider in targets:
                if provider in self.checking:
                    continue
                if force:
                    if now - self.last_manual_check.get(provider, -1e9) < self.manual_cooldown and self._entry(provider)['checkedAt']:
                        continue
                    self.last_manual_check[provider] = now
                elif now < self.next_check.get(provider, 0):
                    continue
                self.checking.add(provider)
                to_start.append(provider)
        for provider in to_start:
            threading.Thread(target=self._check_provider, args=(provider,), daemon=True,
                             name=f'agent-version-{provider}').start()

    def snapshot(self, auto_refresh=True):
        if auto_refresh:
            self.refresh(force=False)
        with self.lock:
            providers = {
                provider: self._public_entry(provider)
                for provider in PROVIDERS
                if provider in self.binaries
            }
            available = [p for p, info in providers.items() if info['updateAvailable']]
            return {
                'supported': bool(self.binaries),
                'canUpgrade': bool(self.binaries),
                'updateAvailable': bool(available),
                'availableProviders': available,
                'providers': providers,
            }

    def _run_upgrade(self, provider, upgrade_id, stop_event):
        binary = None
        from_version = None
        latest_version = None
        with self.lock:
            entry = self._entry(provider)
            from_version = entry['currentVersion']
            latest_version = entry['latestVersion']
        try:
            binary = self.binaries[provider]()
            if not binary:
                raise RuntimeError('Missing binary')
            if not from_version:
                from_version = parse_version(self.version_reader(provider, binary) or '')
                if from_version:
                    with self.lock:
                        entry = self._entry(provider)
                        entry['currentVersion'] = from_version
                        entry['upgrade']['fromVersion'] = from_version
            # If the provider is currently running a task, wait in the background until idle.
            wait_deadline = time.monotonic() + self.idle_wait_timeout
            while self.is_busy(provider):
                if stop_event.is_set():
                    self._finish_upgrade(provider, upgrade_id, 'cancelled', from_version, None, '已取消后台升级')
                    return
                if time.monotonic() >= wait_deadline:
                    self._finish_upgrade(provider, upgrade_id, 'failed', from_version, None, '等待当前任务结束超时，请空闲后再试')
                    return
                with self.lock:
                    upgrade = self._entry(provider)['upgrade']
                    if upgrade.get('id') == upgrade_id and upgrade.get('state') != 'waiting_idle':
                        upgrade['state'] = 'waiting_idle'
                        upgrade['note'] = '等待当前任务完成后自动开始后台升级…'
                stop_event.wait(self.idle_poll_interval)
            if stop_event.is_set():
                self._finish_upgrade(provider, upgrade_id, 'cancelled', from_version, None, '已取消后台升级')
                return
            with self.lock:
                upgrade = self._entry(provider)['upgrade']
                if upgrade.get('id') == upgrade_id:
                    upgrade['state'] = 'upgrading'
                    upgrade['note'] = '正在后台升级，新任务完成后生效…'
            started = time.monotonic()
            code, cancelled = self.command_runner(
                primary_upgrade_command(provider, binary), stop_event, self.upgrade_timeout
            )
            if cancelled or stop_event.is_set():
                self._finish_upgrade(provider, upgrade_id, 'cancelled', from_version, None, '已取消后台升级')
                return
            new_version = parse_version(self.version_reader(provider, binary) or '')
            need_fallback = (
                code != 0
                or (latest_version and new_version and is_newer(latest_version, new_version))
                or (from_version and new_version == from_version and latest_version and is_newer(latest_version, from_version))
            )
            if need_fallback:
                fallback = self.npm_fallback(provider, binary)
                remaining = max(10, self.upgrade_timeout - (time.monotonic() - started))
                if fallback:
                    code, cancelled = self.command_runner(fallback, stop_event, remaining)
                    if cancelled or stop_event.is_set():
                        self._finish_upgrade(provider, upgrade_id, 'cancelled', from_version, None, '已取消后台升级')
                        return
                    new_version = parse_version(self.version_reader(provider, binary) or '')
            if code == 0 and new_version:
                advanced = (not from_version) or is_newer(new_version, from_version)
                up_to_date = (not latest_version) or (not is_newer(latest_version, new_version))
                if advanced or up_to_date:
                    note = (f'已升级到 {new_version}，新任务将使用新版本' if advanced and from_version
                            else f'当前已是最新版本 {new_version}')
                    self._finish_upgrade(provider, upgrade_id, 'succeeded', from_version, new_version, note)
                    try:
                        self.on_upgraded(provider)
                    except Exception:
                        pass
                    return
            self._finish_upgrade(provider, upgrade_id, 'failed', from_version, new_version, '后台升级未能完成，请检查设备网络或权限后重试')
        except TimeoutError:
            self._finish_upgrade(provider, upgrade_id, 'failed', from_version, None, '后台升级超时，请稍后重试')
        except Exception:
            self._finish_upgrade(provider, upgrade_id, 'failed', from_version, None, '后台升级未能完成，请检查设备网络或权限后重试')

    def _finish_upgrade(self, provider, upgrade_id, state, from_version, to_version, note):
        now = time.time()
        with self.lock:
            entry = self._entry(provider)
            if to_version:
                entry['currentVersion'] = to_version
            entry['updateAvailable'] = is_newer(entry['latestVersion'], entry['currentVersion'])
            entry['checkedAt'] = now
            upgrade = entry['upgrade']
            if upgrade.get('id') == upgrade_id:
                upgrade.update({
                    'state': state,
                    'finishedAt': now,
                    'fromVersion': from_version,
                    'toVersion': to_version or entry['currentVersion'],
                    'note': note,
                })
            current = self.active_upgrades.get(provider)
            if current and current[0] == upgrade_id:
                self.active_upgrades.pop(provider, None)

    def request(self, payload):
        if not isinstance(payload, dict):
            return 400, {'error': '升级请求无效'}
        action = payload.get('action')
        if action == 'status':
            if set(payload) != {'action'}:
                return 400, {'error': '升级请求无效'}
            return 200, self.snapshot(auto_refresh=True)
        if action == 'check':
            if not set(payload) <= {'action', 'provider'}:
                return 400, {'error': '升级请求无效'}
            provider = payload.get('provider')
            if provider is not None:
                if not isinstance(provider, str) or provider not in self.binaries:
                    return 404, {'error': '当前设备未启用此工具'}
                self.refresh(force=True, providers=[provider])
            else:
                self.refresh(force=True)
            return 200, self.snapshot(auto_refresh=False)
        if action == 'upgrade':
            if set(payload) != {'action', 'provider', 'confirmed'}:
                return 400, {'error': '升级请求无效'}
            provider = payload.get('provider')
            if not isinstance(provider, str) or provider not in self.binaries:
                return 404, {'error': '当前设备未启用此工具的后台升级'}
            if payload.get('confirmed') is not True:
                return 400, {'error': '请先确认后再执行后台升级'}
            with self.lock:
                entry = self._entry(provider)
                if entry['upgrade'].get('state') in ACTIVE_UPGRADE_STATES:
                    return 409, {'error': '该工具正在后台升级中，请稍候'}
                upgrade_id = secrets.token_hex(16)
                stop_event = threading.Event()
                busy = False
                try:
                    busy = bool(self.is_busy(provider))
                except Exception:
                    busy = False
                entry['upgrade'] = {
                    'state': 'waiting_idle' if busy else 'upgrading',
                    'id': upgrade_id,
                    'startedAt': time.time(),
                    'finishedAt': None,
                    'fromVersion': entry['currentVersion'],
                    'toVersion': None,
                    'note': '等待当前任务完成后自动开始后台升级…' if busy else '正在后台升级，新任务完成后生效…',
                }
                worker = threading.Thread(
                    target=self._run_upgrade,
                    args=(provider, upgrade_id, stop_event),
                    daemon=True,
                    name=f'agent-upgrade-{provider}',
                )
                self.active_upgrades[provider] = (upgrade_id, stop_event, worker)
                worker.start()
            return 200, self.snapshot(auto_refresh=False)
        if action == 'cancel':
            if not set(payload) <= {'action', 'provider', 'id'}:
                return 400, {'error': '升级请求无效'}
            provider = payload.get('provider')
            if not isinstance(provider, str) or provider not in self.binaries:
                return 404, {'error': '当前设备未启用此工具'}
            worker = None
            with self.lock:
                active = self.active_upgrades.get(provider)
                if not active:
                    return 409, {'error': '当前没有进行中的后台升级'}
                upgrade_id, stop_event, worker = active
                if payload.get('id') is not None and payload.get('id') != upgrade_id:
                    return 404, {'error': '升级任务已失效'}
                stop_event.set()
            worker.join(timeout=1.5)
            return 200, self.snapshot(auto_refresh=False)
        return 400, {'error': '升级请求无效'}

    def handle_get(self, handler, refresh=False):
        if refresh:
            self.refresh(force=True)
        return handler.send_json(200, self.snapshot(auto_refresh=not refresh))

    def handle_post(self, handler):
        try:
            length = int(handler.headers.get('Content-Length', '0'))
            if handler.headers.get_content_type() != 'application/json' or not 0 < length <= 1024:
                raise ValueError()
            data = json.loads(handler.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError()
        except (TypeError, ValueError, RecursionError):
            return handler.send_json(400, {'error': '升级请求无效'})
        return handler.send_json(*self.request(data))
