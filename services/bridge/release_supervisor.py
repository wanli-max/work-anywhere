"""Own the worker across a release switch; never restart an active task."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import random
import shutil
import signal
import subprocess
import sys
import time
import uuid
import urllib.request

from release_updates import (Feed, Installation, UpdateError, digest, file_lock,
                             read_json, write_json)


class Supervisor:
    def __init__(self, target, kind, directory, feed, command, *, environ=None, probe=None, restart_command=None):
        self.directory = Path(directory)
        self.installation = Installation(target, kind, self.directory)
        self.feed = Feed(feed, kind, self.directory) if feed else None
        self.command, self.environ = command, dict(os.environ if environ is None else environ)
        self.probe = probe or (lambda: True)
        self.restart_command, self.reload = restart_command, False
        self.handoff_pending = False
        self.worker = None
        self.instance = ''
        self.stopping = False
        self.current = None
        self.phase = ''
        self.status = read_json(self.directory/'status.json', {})
        if not isinstance(self.status, dict): self.status = {}
        self.status.update(state='idle', message='')
        self.latest = None
        self.payload = None
        self.eligible = False
        self.handled_request = read_json(self.directory/'handled.json', {}).get('request_id', '')
        self.restore_instance = ''
        self.manual = False
        self.authorized_at = 0
        self.next_check = time.time() + 60 + random.uniform(0, 30)
        self.blocked = read_json(self.directory/'blocked.json', {}).get('version')

    def report(self, **values):
        self.status.update(values, heartbeat_at=time.time())
        write_json(self.directory/'status.json', self.status)

    def gate(self, phase):
        self.phase = phase
        write_json(self.directory/'gate.json', {'instance': self.instance, 'phase': phase, 'until': time.time()+15})

    def spawn(self, held=False):
        self.instance = uuid.uuid4().hex
        self.gate('hold' if held else '')
        pycache_root = self.directory/'pycache'
        if pycache_root.is_dir():
            for stale in pycache_root.iterdir():
                if stale.name != self.instance:
                    shutil.rmtree(stale, ignore_errors=True)
        environment = {**self.environ, 'WORKANYWHERE_UPDATE_DIR': str(self.directory),
                       'WORKANYWHERE_UPDATE_INSTANCE': self.instance,
                       'WORKANYWHERE_UPDATE_RESTORE_INSTANCE': self.restore_instance,
                       'PYTHONPYCACHEPREFIX': str(self.directory/'pycache'/self.instance)}
        self.worker = subprocess.Popen(self.command, env=environment)

    def readiness(self):
        value = read_json(self.directory/'worker.json', {})
        if (self.worker and self.worker.poll() is None and value.get('instance') == self.instance
                and value.get('pid') == self.worker.pid and value.get('ready') is True
                and time.time() - value.get('at', 0) < 3):
            return value
        return None

    def stop_worker(self):
        # Call only after the private hold handshake, or while the replacement
        # is held at startup. Never kill a worker that is running user jobs.
        if self.worker and self.worker.poll() is None:
            self.worker.terminate()
            try: self.worker.wait(timeout=12)
            except subprocess.TimeoutExpired:
                self.worker.kill(); self.worker.wait(timeout=5)

    def healthy(self, expected, before, timeout=45):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self.stopping:
            self.gate('hold')
            self.report(state='installing')
            if self.worker.poll() is not None: return False
            value = self.readiness()
            if value and value['version'] == expected and value['phase'] == 'hold' and not value['running']:
                preserved = (set(before.get('threads', [])) <= set(value['threads'])
                             and set(before.get('waiting', [])) <= set(value['waiting']))
                if not preserved: return False
                try:
                    if self.probe(): return True
                except (OSError, ValueError): pass
            time.sleep(.2)
        return False

    def install(self, before):
        # A worker reports hold only after admitting no new HTTP writers. The
        # queue remains durable and paused until the new process passes health.
        old_version = self.current['version']
        old_files = self.current['files']
        try: self.installation.current(verify=True)
        except (OSError, ValueError):
            self.report(state='error', message='本机程序有未发布的修改，已保留，请管理员先处理')
            self.gate(''); self.payload = None; self.manual = False
            return
        self.restore_instance = self.instance
        self.stop_worker()
        if self.stop_requested():
            self.stopping = True; self.gate('')
            return
        self.report(state='installing', message='正在安装新版本')
        committed = False
        try:
            with file_lock(self.directory/'worker.lock'):
                self.installation.apply(self.payload, self.latest)
                self.spawn(held=True)
            if not self.healthy(self.latest['version'], before):
                raise UpdateError('新版本启动检查未通过')
            self.installation.commit()
            committed = True
            self.current = self.installation.current()
            parent_modules = ('__main__.py','release_updates.py','release_supervisor.py','release_control.py',
                              'wa_link.py','wire.py','windows_launch.py','mac_launch.py')
            self.reload = bool(self.restart_command and any(old_files.get(n) != self.current['files'].get(n)
                                                           for n in parent_modules))
            if self.reload:
                write_json(self.directory/'supervisor-handoff.json',
                           {'version':self.current['version'],'instance':self.instance,'at':time.time()})
            self.blocked = None
            write_json(self.directory/'blocked.json', {})
            self.report(state='installing' if self.reload else 'up_to_date',
                        message='正在连接新版服务' if self.reload else '更新完成', updated_at=time.time())
        except Exception:
            if committed:
                # The verified release is already durable. A receipt or
                # updater-handoff failure must not stop the healthy worker.
                self.reload = False
                self.current = self.installation.current()
                self.report(state='up_to_date', message='设备已更新；更新服务将在下次启动时换用新版')
                return
            self.stop_worker()
            with file_lock(self.directory/'worker.lock'):
                self.installation.restore()
                self.current = self.installation.current()
                self.blocked = self.latest['version']
                write_json(self.directory/'blocked.json', {'version':self.blocked})
                self.spawn(held=True)
            if not self.healthy(old_version, before):
                self.report(state='error', message='旧版启动检查也未通过，需要管理员检查')
                self.stop_worker()
                raise UpdateError('无法恢复运行') from None
            self.report(state='rolled_back', message='新版本未通过检查，已恢复旧版；会话和配置已保留')
        finally:
            self.gate('hold' if self.reload else '')
            self.payload = None
            self.manual = False
            self.restore_instance = ''
            if not self.reload: self.clean_sessions()

    def check(self):
        self.payload = None
        self.authorized_at = 0
        self.report(state='checking', message='正在检查稳定版本')
        try:
            latest, eligible = self.feed.check(self.current)
            self.latest, self.eligible = latest, eligible
            self.report(latest_version=latest['version'], notes=latest['notes'], last_check=time.time(), message='')
            if latest['sequence'] == self.current['sequence']:
                self.report(state='up_to_date'); return
            if not eligible:
                self.report(state='rollout_wait', message='新版正在分批发布，开放后会自动更新'); return
            if latest['version'] == self.blocked and not self.manual:
                self.report(state='rolled_back', message='此版本更新失败后已回退，等待下一版本或手动重试'); return
            self.report(state='downloading', message='正在后台下载')
            self.payload = self.feed.download(latest)
            self.report(state='available', message='新版已准备好')
        except (OSError, ValueError) as error:
            self.latest = self.payload = None
            self.report(state='error', message=str(error) if isinstance(error, UpdateError) else '检查更新失败，稍后自动重试', last_check=time.time())
        finally:
            self.next_check = time.time() + 1800 + random.uniform(0, 180)

    def tick(self):
        if self.restore_instance and self.readiness():
            available = True
            if self.handoff_pending:
                try: available = self.probe()
                except (OSError, ValueError): available = False
            if available:
                self.clean_sessions(); self.restore_instance = ''
                if self.handoff_pending:
                    self.handoff_pending = False
                    (self.directory/'supervisor-handoff.json').unlink(missing_ok=True)
                    self.report(state='up_to_date', message='更新完成', updated_at=time.time())
        if self.stop_requested():
            self.stopping = True
            return
        prefs = read_json(self.directory/'preferences.json', {})
        if prefs.get('request_id') != self.handled_request:
            self.handled_request = prefs.get('request_id')
            write_json(self.directory/'handled.json', {'request_id':self.handled_request})
            if prefs.get('action') in ('check', 'install'):
                self.manual = prefs['action'] == 'install'
                self.next_check = 0
            elif prefs.get('automatic') is False:
                self.manual = False
        if not self.feed:
            self.report(state='setup_required', message='尚未配置稳定版本来源'); return
        if time.time() >= self.next_check and not self.phase:
            self.gate('')
            self.check()
        if not self.payload or not self.eligible:
            self.gate(''); self.report(); return
        if not prefs.get('automatic', True) and not self.manual:
            self.gate(''); self.report(state='available', message='新版已下载，自动安装已关闭'); return
        if self.worker.poll() is not None: return
        if not self.phase:
            self.gate('drain')
            self.report(state='waiting_idle', message='等待当前任务结束，排队消息会保留')
            return
        self.gate(self.phase)
        ready = self.readiness()
        if ready and not ready['running'] and not ready['writers'] and ready['phase'] == self.phase:
            if self.phase == 'drain':
                if time.time()-self.authorized_at > 60:
                    latest, eligible = self.feed.check(self.current)
                    self.gate('drain')
                    if not eligible or latest['sha256'] != self.latest['sha256']:
                        self.payload = None; self.gate(''); self.next_check = 0
                        return
                    self.authorized_at = time.time()
                    return  # get a fresh worker acknowledgement after network I/O
                self.gate('hold')
            elif self.phase == 'hold': self.install(ready)
        self.report()

    def stop_requested(self):
        return read_json(self.directory/'stop.json', {}).get('instance') == self.instance

    def clean_sessions(self):
        for path in self.directory.glob('sessions-*.json'):
            if not path.is_symlink(): path.unlink(missing_ok=True)

    def run(self):
        os.umask(0o077)
        with file_lock(self.directory/'supervisor.lock', blocking=False):
            with self.recover_worker():
                recovered = self.installation.restore()
                self.current = self.installation.current()
                handoff = read_json(self.directory/'supervisor-handoff.json', {})
                transferred = (handoff.get('version') == self.current['version']
                               and 0 <= time.time()-handoff.get('at',0) < 120)
                if recovered:
                    self.blocked = recovered['version']
                    write_json(self.directory/'blocked.json', {'version':self.blocked})
                    self.report(state='rolled_back', message='已恢复上次未完成的程序更新')
                elif transferred:
                    self.restore_instance = handoff['instance']
                    self.handoff_pending = True
                    self.report(state='installing', message='正在连接新版服务')
                else: self.report(state='idle')
                self.spawn()
                if not transferred: (self.directory/'supervisor-handoff.json').unlink(missing_ok=True)
            def stop(signum, frame):
                self.stopping = True
                if self.worker.poll() is None: self.worker.send_signal(signum)
            prior = {}
            for sig in (signal.SIGTERM, signal.SIGINT):
                prior[sig] = signal.signal(sig, stop)
            try:
                while not self.stopping and self.worker.poll() is None:
                    try: self.tick()
                    except (OSError, ValueError) as error:
                        self.gate('')
                        self.report(state='error', message=str(error) if isinstance(error, UpdateError) else '更新服务异常，已暂停安装')
                        self.payload = None
                    if self.reload:
                        try: os.execv(self.restart_command[0], self.restart_command)
                        except OSError:
                            self.reload = False
                            self.gate('')
                            self.clean_sessions()
                            (self.directory/'supervisor-handoff.json').unlink(missing_ok=True)
                            self.report(state='up_to_date', message='设备已更新；更新服务将在下次启动时换用新版')
                    time.sleep(.5)
                result = self.worker.wait()
                return 0 if self.stopping else result
            finally:
                self.gate('')
                for sig, handler in prior.items(): signal.signal(sig, handler)

    @contextmanager
    def recover_worker(self):
        """Recover an orphan without relying on a reusable PID or killing jobs."""
        while True:
            owner = file_lock(self.directory/'worker.lock', blocking=False)
            try:
                owner.__enter__()
            except (BlockingIOError, OSError):
                value = read_json(self.directory/'worker.json', {})
                if not value.get('instance') or time.time()-value.get('at',0)>5:
                    raise UpdateError('已有设备进程未响应，请先检查；未覆盖程序或会话')
                self.instance = value['instance']
                phase = value.get('phase')
                if not value.get('running') and not value.get('writers'):
                    self.gate('exit' if phase=='hold' else 'hold')
                else:
                    self.gate('drain')
                self.report(state='waiting_idle', message='正在恢复更新服务，等待当前任务结束')
                time.sleep(.5)
                continue
            try: yield
            finally: owner.__exit__(None, None, None)
            return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    args = parser.parse_args()
    config = read_json(args.config)
    if not isinstance(config, dict) or config.get('kind') != 'bridge': raise UpdateError('无效的更新服务配置')
    root = Path(config['program']).resolve()
    bridge_config = Path(config['bridge_config']).resolve()
    environment = dict(os.environ, WORKANYWHERE_CONFIG=str(bridge_config))
    settings = read_json(bridge_config)
    if not isinstance(settings, dict) or not settings.get('token_file'):
        raise UpdateError('无效的桥接配置')
    def probe():
        request = urllib.request.Request('http://127.0.0.1:%s/projects'%settings.get('port',18998),
            headers={'X-Voiceide-Bridge-Token':Path(settings['token_file']).read_text().strip()})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request,timeout=2) as response:
            return json.load(response).get('online') is True
    return Supervisor(root, 'bridge', Path(config['directory']), config['feed'],
                      [sys.executable, '-B', str(root/'claude_bridge.py')], environ=environment, probe=probe,
                      restart_command=[sys.executable,'-B',str(root/'release_supervisor.py'),'--config',str(args.config)]).run()


if __name__ == '__main__':
    sys.exit(main())
