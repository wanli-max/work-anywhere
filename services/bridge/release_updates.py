"""Stable release transport and recoverable code-only installation.

The configured HTTPS origin is the publisher trust boundary. No URL or program
command supplied by the browser is accepted. Session data is never restored.
"""
from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile

from release_info import UPDATE_PROTOCOL, DATA_SCHEMA

MAX_PACKAGE = 48 * 1024 * 1024
MAX_EXPANDED = 128 * 1024 * 1024
VERSION_RE = r'[0-9]{4}\.[0-9]{1,2}\.[0-9]{1,2}\.[0-9]{1,4}'
ARTIFACT_RE = r'v' + VERSION_RE + r'-[a-f0-9]{12}\.(?:pyz|zip)'


class UpdateError(ValueError):
    pass


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_bytes())
    except FileNotFoundError:
        return default


def private_directory(path):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if (path.is_symlink() or (os.name != 'nt' and
            (path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077))):
        raise UpdateError('更新目录必须由当前用户独占，未修改现有程序')


def write(path, data, mode=0o600, durable=True):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        stream.write(data)
        stream.flush()
        if durable:
            os.fsync(stream.fileno())
    try:
        tmp.chmod(mode)
        os.replace(tmp, path)
        if durable and os.name != 'nt':
            fd = os.open(path.parent, os.O_RDONLY)
            try: os.fsync(fd)
            finally: os.close(fd)
    finally:
        tmp.unlink(missing_ok=True)


def write_json(path, data, durable=True):
    write(path, json.dumps(data, ensure_ascii=False, sort_keys=True).encode(), durable=durable)


@contextmanager
def file_lock(path, blocking=True):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open('a+b') as stream:
        if os.name == 'nt':
            import msvcrt
            if stream.tell() == 0:
                stream.write(b'0'); stream.flush()
            stream.seek(0)
            deadline = time.monotonic() + 30
            while True:
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if not blocking or time.monotonic() >= deadline: raise
                    time.sleep(.1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        try: yield
        finally:
            if os.name == 'nt':
                stream.seek(0); msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def feed_url(value):
    if not isinstance(value, str) or len(value) > 2048:
        raise UpdateError('更新来源配置无效')
    p = urllib.parse.urlsplit(value)
    if (p.username or p.password or p.query or p.fragment or not p.hostname
            or not re.fullmatch(r'/((?:connect/)?updates)/(?:bridge|connect|personal)/stable\.json', p.path)
            or (p.scheme != 'https' and not (p.scheme == 'http' and p.hostname in ('127.0.0.1', 'localhost')))):
        raise UpdateError('更新来源必须是安装时配置的 HTTPS 发布站点')
    return p


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise UpdateError('更新来源发生跳转，已停止下载')


def fetch(url, limit, expected_size=None):
    opener = urllib.request.build_opener(NoRedirect())
    try:
        with opener.open(urllib.request.Request(url, headers={'Accept-Encoding': 'identity'}), timeout=15) as response:
            if response.status != 200 or response.headers.get('Content-Encoding', 'identity') != 'identity':
                raise UpdateError('更新服务返回了无效响应')
            size = response.headers.get('Content-Length')
            if size is not None and (not size.isdecimal() or int(size) > limit):
                raise UpdateError('更新下载超过大小限制')
            data = response.read(limit + 1)
    except urllib.error.HTTPError as error:
        if error.code == 404: raise UpdateError('暂未发布可用的稳定版本') from None
        raise UpdateError('更新服务暂不可用，稍后自动重试') from None
    except (OSError, urllib.error.URLError):
        raise UpdateError('无法连接更新服务，稍后自动重试') from None
    if len(data) > limit or (expected_size is not None and len(data) != expected_size):
        raise UpdateError('更新下载不完整')
    return data


def metadata(value, kind):
    if (not isinstance(value, dict) or value.get('schema') != 1 or value.get('kind') != kind
            or not re.fullmatch(VERSION_RE, str(value.get('version', '')))
            or type(value.get('sequence')) is not int or value['sequence'] <= 0
            or value.get('channel') != 'stable' or value.get('data_schema') != DATA_SCHEMA
            or type(value.get('min_updater')) is not int or not 1 <= value['min_updater'] <= UPDATE_PROTOCOL):
        raise UpdateError('此版本需要手动升级，当前更新器或数据格式不兼容')
    return value


def manifest(raw, kind, platform, current, highest=0):
    try: m = metadata(json.loads(raw), kind)
    except (TypeError, json.JSONDecodeError, RecursionError): raise UpdateError('版本清单无效') from None
    if (type(m.get('rollout')) is not int or not 0 <= m['rollout'] <= 100
            or not isinstance(m.get('platforms'), list) or platform not in m['platforms']
            or not isinstance(m.get('notes'), str) or len(m['notes']) > 4000
            or type(m.get('size')) is not int or not 1 <= m['size'] <= MAX_PACKAGE
            or not re.fullmatch('[a-f0-9]{64}', str(m.get('sha256', '')))
            or not re.fullmatch(ARTIFACT_RE, str(m.get('artifact', '')))):
        raise UpdateError('版本清单不完整，或不支持当前系统')
    if m['sequence'] < max(highest, current['sequence']):
        raise UpdateError('已拒绝过期的版本清单')
    if tuple(map(int,m['version'].split('.'))) < tuple(map(int,current['version'].split('.'))):
        raise UpdateError('已拒绝降低版本号的清单')
    if (m['sequence'] == current['sequence']) != (m['version'] == current['version']):
        raise UpdateError('版本编号与发布顺序不一致')
    return m


def selected(m, identity):
    bucket = int(digest((identity + ':' + str(m['sequence'])).encode())[:8], 16) % 100
    return bucket < m['rollout']


def safe_name(name, kind):
    path = PurePosixPath(name)
    if (not name or '\\' in name or ':' in name or path.is_absolute() or '..' in path.parts
            or str(path) != name or any(part.startswith('.') for part in path.parts)):
        raise UpdateError('安装包文件路径无效')
    if kind == 'bridge' and not (re.fullmatch(r'[a-z_][a-z_0-9]*\.py', name) or name == 'release.json'):
        raise UpdateError('设备更新包只能包含程序模块')


def package(data, kind, expected=None):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as bundle:
            entries = bundle.infolist()
            if len(entries) > 1500 or sum(i.file_size for i in entries) > MAX_EXPANDED:
                raise UpdateError('安装包解压大小超过限制')
            files = {}
            for entry in entries:
                safe_name(entry.filename, kind)
                if (entry.filename in files or entry.is_dir() or entry.flag_bits & 1
                        or stat.S_ISLNK(entry.external_attr >> 16)):
                    raise UpdateError('安装包包含重复或不支持的文件')
                files[entry.filename] = bundle.read(entry)
    except (zipfile.BadZipFile, KeyError, RuntimeError, OSError):
        raise UpdateError('安装包损坏') from None
    try: info = metadata(json.loads(files['release.json']), kind)
    except (KeyError, TypeError, json.JSONDecodeError, RecursionError): raise UpdateError('安装包缺少版本信息') from None
    if expected and any(info.get(k) != expected.get(k) for k in ('version', 'sequence', 'kind', 'data_schema', 'min_updater')):
        raise UpdateError('安装包与版本清单不一致')
    hashes = {n: digest(b) for n, b in files.items() if n != 'release.json'}
    if hashes != info.get('files') or 'release_info.py' not in files:
        raise UpdateError('安装包文件校验失败')
    if kind == 'bridge':
        if not {'claude_bridge.py', 'release_supervisor.py', 'release_updates.py', 'release_control.py'} <= files.keys():
            raise UpdateError('设备更新包缺少启动模块')
    elif files.get('WORKANYWHERE_' + kind.upper()) != b'1' or '__main__.py' not in files:
        raise UpdateError('安装包类型不匹配')
    for name, data in files.items():
        if name.endswith('.py'):
            try: compile(data, name, 'exec')
            except (SyntaxError, ValueError): raise UpdateError('当前 Python 无法运行此版本') from None
    return info, files


class Installation:
    def __init__(self, target, kind, directory):
        self.target, self.kind, self.directory = Path(target), kind, Path(directory)
        private_directory(self.directory)
        self.journal = self.directory/'transaction.json'

    def current(self, verify=False):
        if self.kind != 'bridge':
            info, _ = package(self.target.read_bytes(), self.kind)
            return info
        info = metadata(read_json(self.target/'release.json'), self.kind)
        if not isinstance(info.get('files'), dict): raise UpdateError('本机版本信息不完整')
        for name, wanted in info['files'].items():
            safe_name(name, self.kind)
            path = self.target/name
            if verify and (path.is_symlink() or not path.is_file() or digest(path.read_bytes()) != wanted):
                raise UpdateError('本机程序有未发布的修改，已保留，请管理员先处理')
        return info

    def prepare(self, payload, expected):
        info, files = package(payload, self.kind, expected)
        current = self.current(verify=True)
        if info['sequence'] <= current['sequence']: raise UpdateError('仅允许升级到更新的稳定版本')
        if self.journal.exists(): raise UpdateError('上次更新尚未恢复')
        old_size = (sum((self.target/n).stat().st_size for n in current['files'])
                    if self.kind == 'bridge' else self.target.stat().st_size)
        new_size = sum(len(b) for b in files.values()) if self.kind == 'bridge' else len(payload)
        if shutil.disk_usage(self.directory).free < old_size + new_size + 1024*1024:
            raise UpdateError('磁盘空间不足，未修改当前版本')
        folder = self.directory/('backup-' + uuid.uuid4().hex)
        folder.mkdir(mode=0o700)
        if self.kind == 'bridge':
            names = sorted(set(current['files']) | set(files) | {'release.json'})
            existing = {}
            for name in names:
                safe_name(name, self.kind)
                path = self.target/name
                if path.is_symlink(): raise UpdateError('安装目录存在链接，已停止更新')
                if name not in current['files'] and name != 'release.json' and path.exists():
                    raise UpdateError('新版本与本机其他文件冲突，已保留原文件')
                existing[name] = digest(path.read_bytes()) if path.exists() else None
                if path.exists(): shutil.copy2(path, folder/name)
        else:
            if self.target.is_symlink(): raise UpdateError('安装路径不能是链接')
            existing = {'program': digest(self.target.read_bytes())}
            shutil.copy2(self.target, folder/'program')
        prefix = b'' if os.name == 'nt' else ('#!' + sys.executable + ' -I\n').encode()
        replacements = ({name:digest(files[name]) if name in files else None for name in existing}
                        if self.kind == 'bridge' else {'program':digest(prefix+payload)})
        transaction = {'phase': 'prepared', 'backup': folder.name, 'existing': existing, 'replacement':replacements,
                       'version': info['version'], 'sequence': info['sequence'], 'kind': self.kind}
        write_json(self.journal, transaction)
        return info, files

    def apply(self, payload, expected):
        info, files = self.prepare(payload, expected)
        transaction = read_json(self.journal)
        try:
            for name, wanted in transaction['existing'].items():
                path = self.target/name if self.kind == 'bridge' else self.target
                actual = digest(path.read_bytes()) if path.exists() else None
                if actual != wanted: raise UpdateError('程序在更新期间发生变化，已停止安装')
            transaction['phase'] = 'applying'; write_json(self.journal, transaction)
            if self.kind == 'bridge':
                for name in transaction['existing']:
                    if name in files: write(self.target/name, files[name])
                    else: (self.target/name).unlink(missing_ok=True)
            else:
                prefix = b'' if os.name == 'nt' else ('#!' + sys.executable + ' -I\n').encode()
                write(self.target, prefix + payload, 0o700)
            transaction['phase'] = 'testing'; write_json(self.journal, transaction)
        except BaseException:
            self.restore()
            raise
        return info

    def restore(self):
        transaction = read_json(self.journal)
        if not transaction: return None
        folder_name = transaction.get('backup', '')
        if not re.fullmatch('backup-[a-f0-9]{32}', folder_name) or transaction.get('kind') != self.kind:
            raise UpdateError('更新恢复记录无效，请管理员检查')
        folder = self.directory/folder_name
        if transaction.get('phase') == 'prepared':
            self.journal.unlink()  # nothing was installed; retain any intervening local edit
            return transaction
        for name, wanted in transaction['existing'].items():
            if self.kind == 'bridge': safe_name(name, self.kind)
            elif name != 'program': raise UpdateError('更新恢复记录无效')
            source = folder/name
            if wanted is not None and (source.is_symlink() or digest(source.read_bytes()) != wanted):
                raise UpdateError('备份校验失败，未覆盖程序')
            target = self.target/name if self.kind == 'bridge' else self.target
            actual = digest(target.read_bytes()) if target.exists() else None
            if actual not in (wanted, transaction.get('replacement', {}).get(name)):
                raise UpdateError('更新期间程序被其他操作修改，已停止恢复，请管理员检查')
        for name, wanted in transaction['existing'].items():
            target = self.target/name if self.kind == 'bridge' else self.target
            if wanted is None: target.unlink(missing_ok=True)
            else: write(target, (folder/name).read_bytes(), 0o700 if self.kind != 'bridge' else 0o600)
        self.journal.unlink()
        return transaction

    def commit(self):
        transaction = read_json(self.journal)
        if transaction:
            write_json(self.directory/'last-success.json', {**transaction, 'finished_at': time.time()})
            self.journal.unlink()
        try:
            backups = sorted(self.directory.glob('backup-*'), key=lambda p:p.stat().st_mtime, reverse=True)
            for folder in backups[2:]:
                if folder.is_dir() and not folder.is_symlink() and re.fullmatch('backup-[a-f0-9]{32}', folder.name):
                    shutil.rmtree(folder)
        except OSError:
            pass  # retention cleanup cannot undo a successfully committed release


class Feed:
    def __init__(self, url, kind, directory, platform=sys.platform):
        feed_url(url)
        self.url, self.kind, self.directory, self.platform = url, kind, Path(directory), platform
        private_directory(self.directory)
        self.record = read_json(self.directory/'feed.json', {})
        self.record.setdefault('identity', uuid.uuid4().hex)

    def check(self, current):
        value = manifest(fetch(self.url, 64 * 1024), self.kind, self.platform, current, self.record.get('highest', 0))
        if (value['sequence'] == self.record.get('highest') and self.record.get('digest') not in (None, value['sha256'])):
            raise UpdateError('同一发布编号的安装包发生变化，已停止更新')
        self.record.update(highest=value['sequence'], digest=value['sha256'])
        write_json(self.directory/'feed.json', self.record)
        return value, selected(value, self.record['identity'])

    def download(self, value):
        url = urllib.parse.urljoin(self.url, value['artifact'])
        data = fetch(url, MAX_PACKAGE, value['size'])
        if digest(data) != value['sha256']: raise UpdateError('安装包校验失败，未修改当前程序')
        package(data, self.kind, value)
        write(self.directory/'pending.package', data)
        write_json(self.directory/'pending.json', value)
        return data
