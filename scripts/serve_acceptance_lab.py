"""Interactive loopback acceptance lab: real API/bridge persistence, no model worker.

Launch with --data NEW_DIRECTORY. /lab/ documents the fixture boundary and stop action.
Each product component has a private home/config; no native discovery or worker starts.
"""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import html
import http.client
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit

REPO = Path(__file__).resolve().parents[1]
THREAD = '11111111-1111-1111-1111-111111111111'
OTHER = '22222222-2222-2222-2222-222222222222'
USERS = ('lab-a', 'lab-b')


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(temporary, path)


def private_environment(directory):
    home = directory / 'home'
    home.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update(HOME=str(home), USERPROFILE=str(home), PYTHONIOENCODING='utf-8', PYTHONUNBUFFERED='1')
    return env


def bridge_component(directory):
    os.environ['WORKANYWHERE_CONFIG'] = str(directory / 'config.json')
    sys.path.insert(0, str(REPO / 'services/bridge'))
    import claude_bridge as bridge
    # Importing handlers does not start __main__ workers, account polling or native discovery.
    # This fixture's catalog is seeded on disk. Production mutation methods are unchanged.
    class LabBridge(bridge.Handler):
        def do_POST(self):
            if self.path not in ('/lab/claim', '/lab/reset-queue'):
                return super().do_POST()
            if not self.authorized():
                return self.send_json(403, {'error': 'Forbidden'})
            with bridge.LOCK:
                if self.path == '/lab/claim':
                    job = bridge.claim_job()
                    return self.send_json(200, {'claimed': job['id'] if job else None, 'model_executed': False})
                for number in (1, 2):
                    key = str(number) * 32
                    bridge.STATE['jobs'][key] = {'id': key, 'thread_id': THREAD, 'status': 'waiting',
                        'input_text': '合成排队消息 ' + str(number), 'model': 'default', 'created_at': time.time() + number}
                bridge.save({'projects': True, 'history': True, 'jobs': True}, thread_ids={THREAD})
                return self.send_json(200, {'reset': True})
    server = bridge.BridgeHTTPServer(('127.0.0.1', 0), LabBridge)
    write(directory / 'ready.json', {'port': server.server_port, 'pid': os.getpid()})
    server.serve_forever()


def api_component(directory):
    os.environ.update(VOICEIDE_WORKSPACES=str(directory / 'workspaces.json'),
                      VOICEIDE_PREFERENCES=str(directory / 'preferences'),
                      VOICEIDE_SESSIONS=str(directory / 'sessions.sqlite3'),
                      VOICEIDE_RUNTIME=str(directory / 'runtime'),
                      VOICEIDE_REGISTRY=str(directory / 'registry.json'))
    sys.path.insert(0, str(REPO / 'services/api'))
    import app
    # The normal API handler, including preferences and machine routing; no push notifier.
    server = app.ApiHTTPServer(('127.0.0.1', 0), app.Handler)
    write(directory / 'ready.json', {'port': server.server_port, 'pid': os.getpid()})
    server.serve_forever()


def prepare_bridge(directory, label):
    project = directory / '合成项目 one'
    extra = directory / '授权项目 two'
    project.mkdir(parents=True)
    extra.mkdir()
    (project / '中文 notes.md').write_text('# ' + label + '\n\n项目内预览答案：' + label + '-3147\n', encoding='utf-8')
    (extra / 'shared file.txt').write_text('授权目录预览答案：' + label + '-8264\n', encoding='utf-8')
    token = directory / 'bridge-token'
    token.write_text(secrets.token_hex(24), encoding='ascii')
    env = private_environment(directory)
    write(Path(env['USERPROFILE']) / '.config/voice-ide/file-preview-roots.json', {'roots': [str(extra)]})
    write(directory / 'config.json', {'project_root': str(project), 'project_name': '隔离验收 ' + label,
          'project_id': 'acceptance-project', 'device_name': label, 'claude': '__acceptance_model_disabled__',
          'state_file': str(directory / 'state.json'), 'token_file': str(token)})
    links = ('**独立验收环境，模型执行已暂停。**\n\n'
             '[项目内 中文文件](中文%20notes.md)\n\n'
             '[已授权的其他项目](' + (extra / 'shared file.txt').as_posix().replace(' ', '%20') + ')\n\n'
             '[File URI](' + (project / '中文 notes.md').as_uri() + ')\n\n'
             '[不存在的文件](missing.md)\n\n[不支持预览的文件](unsupported.zip)')
    (project / 'unsupported.zip').write_bytes(b'fixture-only-not-an-archive')
    now = time.time()
    threads = {}
    for ident, title in [(THREAD, '验收会话 ' + label + ' · 可改名/取消队列'), (OTHER, '验收会话 ' + label + ' · 附件草稿隔离')]:
        threads[ident] = {'id': ident, 'title': title, 'model': 'default', 'provider': 'claude',
            'cwd': str(project), 'updated_at': now, 'resumable': False,
            'messages': [{'id': 'guide', 'role': 'assistant', 'text': links}]}
    jobs = {str(n) * 32: {'id': str(n) * 32, 'thread_id': THREAD, 'status': 'waiting',
            'input_text': '合成排队消息 ' + str(n), 'model': 'default', 'created_at': now + n} for n in (1, 2)}
    write(directory / 'state.json', {'threads': threads, 'jobs': jobs, 'revision': 1})
    return env


def launch_component(directory, component, children):
    env = private_environment(directory)
    log = (directory / 'service.log').open('w', encoding='utf-8')
    child = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--component', component, '--data', str(directory)],
        cwd=REPO, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    children.append((child, log))
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if child.poll() is not None:
            raise RuntimeError(component + ' failed; inspect ' + str(directory / 'service.log'))
        if (directory / 'ready.json').exists():
            return json.loads((directory / 'ready.json').read_text())
        time.sleep(.1)
    raise RuntimeError(component + ' startup timed out')


def main(args):
    directory = Path(args.data).resolve()
    if args.component:
        return bridge_component(directory) if args.component == 'bridge' else api_component(directory)
    directory.mkdir(parents=True, exist_ok=False)
    stop = threading.Event()
    children = []
    server = None
    nonce = secrets.token_urlsafe(24)
    started = datetime.now(timezone.utc)
    expires = started + timedelta(hours=args.hours)
    bridges = []
    try:
        for label in ('lab-machine-a', 'lab-machine-b'):
            child_dir = directory / label
            prepare_bridge(child_dir, label)
            ready = launch_component(child_dir, 'bridge', children)
            bridges.append({'id': label[-1], 'label': label, 'bridge_port': ready['port'],
                            'bridge_token_file': str(child_dir / 'bridge-token'), 'directory': child_dir})
        api_dir = directory / 'api'
        api_dir.mkdir()
        write(api_dir / 'workspaces.json', {user: {'machines': [{k: v for k, v in machine.items() if k != 'directory'} for machine in bridges]} for user in USERS})
        api = launch_component(api_dir, 'api', children)
        materials = directory / 'materials'
        materials.mkdir()
        source = REPO / 'artifacts/real-attachments-20261209-01/source'
        for name in ('image.png', 'note.txt', 'report.pdf'):
            if (source / name).is_file():
                shutil.copyfile(source / name, materials / name)
        (materials / 'arbitrary.bin').write_bytes(b'\x00\xffsynthetic binary upload\x80')

        class Gateway(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.0'

            def user(self):
                try:
                    cookies = SimpleCookie(self.headers.get('Cookie', ''))
                    user = cookies['wa-lab-user'].value if 'wa-lab-user' in cookies else ''
                    return user if user in USERS else None
                except Exception:
                    return None

            def reply(self, code, body, kind='text/html; charset=utf-8', headers=()):
                raw = body.encode('utf-8') if isinstance(body, str) else body
                self.send_response(code)
                self.send_header('Content-Type', kind)
                self.send_header('Content-Length', str(len(raw)))
                self.send_header('Cache-Control', 'no-store')
                for name, value in headers:
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(raw)

            def json(self, code, value):
                self.reply(code, json.dumps(value, ensure_ascii=False), 'application/json; charset=utf-8')

            def panel(self):
                files = ''.join('<li><a href="/lab/materials/' + f.name + '">' + html.escape(f.name) + '</a></li>' for f in materials.iterdir())
                def form(action, label):
                    return '<form method="post" action="/lab/' + action + '"><input type="hidden" name="nonce" value="' + nonce + '"><button>' + label + '</button></form>'
                return ('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
                    '<title>Work Anywhere 独立验收控制页</title><style>body{font:16px system-ui;max-width:850px;margin:25px auto;padding:16px}a,button{display:inline-block;margin:8px;padding:10px}code{overflow-wrap:anywhere}</style>'
                    '<h1>独立验收环境 · 模型不执行</h1><p>仅127.0.0.1可访问。有效期至 ' + expires.astimezone(timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S +08:00') + '，电脑需保持开机。</p>'
                    '<p><a href="/lab/login?user=lab-a">以测试账号 A 打开页面</a><a href="/lab/login?user=lab-b">以测试账号 B 打开页面</a></p>'
                    '<p>两个独立浏览器/无痕窗口都选择 A 可测设置同步；选择 B 可测账号偏好隔离。两个测试身份共享合成项目，仅偏好分别保存。</p>'
                    '<h2>真实部分</h2><p>当前源码页面、API转发、两套真实CLI桥接处理器、重命名和队列磁盘保存、附件校验与原始字节保存、文件预览及账号偏好服务端保存。</p>'
                    '<h2>模拟边界</h2><p>登录是此回环测试代理的合成身份选择，不是生产认证；会话及模型列表为合成目录；不启动执行器、不连接真实模型、不扫描真实会话。发送只入队，不能验证模型读图/PDF。桌面原生Codex改名工具管道不在此环境验证。</p>'
                    '<h2>操作</h2><ol><li>进入A，打开“可改名/取消队列”会话，改名刷新。</li><li>点击项目内/授权目录文件链接及错误链接；切换顶部机器a/b，比较内容标记。</li><li>取消两条消息中的一条，刷新核对；上传测试材料并发送后，会真实保存并进入等待队列。</li><li>在两个独立窗口用A改配色/发送模式，另一端约10秒更新；用B核对不串设置。</li><li>用户主动点＋可测系统文件选择/截图选源，Ctrl+V可测真实剪贴板；这里不自动授予或模拟系统权限。</li></ol>'
                    '<p>以下领取仅使用真实队列领取函数改变状态，不执行消息；领取后可尝试取消同任务，预期冲突。重置只恢复机器a的两条初始合成队列记录。</p>'
                    + form('claim', '机器 a 领取一条（不执行模型）') + form('reset-queue', '恢复机器 a 两条初始测试队列')
                    + '<h2>合成材料下载</h2><ul>' + files + '</ul><p>临时数据：<code>' + html.escape(str(directory)) + '</code></p>'
                    + '<p>手机真机不能直接打开这台电脑的127.0.0.1地址。当前请用两独立窗口或开发者工具手机视口，未准备局域网/公网访问。</p>'
                    + form('stop', '结束验收并停止临时服务') + '<p>停止后数据保留供核验；启动日志和environment.json记录PID。也可在数据目录创建STOP文件停止。不会删除或重启日常服务。</p></html>')

            def do_GET(self):
                path = urlsplit(self.path).path
                if path == '/lab/login':
                    user = parse_qs(urlsplit(self.path).query).get('user', [''])[0]
                    if user not in USERS:
                        return self.json(400, {'error': 'Unknown synthetic identity'})
                    return self.reply(303, b'', headers=[('Location', '/'), ('Set-Cookie', 'wa-lab-user=' + user + '; Path=/; HttpOnly; SameSite=Lax')])
                if path in ('/lab/', '/lab', '/login'):
                    return self.reply(200, self.panel())
                user = self.user()
                if not user:
                    if path.startswith('/api/'):
                        return self.json(401, {'error': 'Choose a synthetic identity at /lab/'})
                    return self.reply(303, b'', headers=[('Location', '/lab/')])
                if path.startswith('/lab/materials/'):
                    name = path.removeprefix('/lab/materials/')
                    file = materials / name
                    if '/' in name or '\\' in name or not file.is_file():
                        return self.json(404, {'error': 'Not found'})
                    return self.reply(200, file.read_bytes(), 'application/octet-stream', [('Content-Disposition', 'attachment; filename="' + file.name + '"')])
                if path == '/api/auth/session':
                    return self.json(200, {'remembered': True, 'username': user})
                if path.startswith('/api/push/'):
                    return self.json(200, {'configured': False, 'notices': []})
                return self.proxy(user)

            def do_POST(self):
                path = urlsplit(self.path).path
                user = self.user()
                if not user:
                    return self.json(401, {'error': 'Choose a synthetic identity'})
                if path.startswith('/lab/'):
                    size = int(self.headers.get('Content-Length', '0'))
                    if size > 2048:
                        return self.json(413, {'error': 'Too large'})
                    payload = parse_qs(self.rfile.read(size).decode())
                    if payload.get('nonce') != [nonce]:
                        return self.json(403, {'error': 'Open /lab/ to use controls'})
                    if path == '/lab/stop':
                        self.reply(200, '<h1>临时验收环境已停止</h1><p>日常服务保持不变。测试数据保留供核验。</p>')
                        stop.set()
                        return
                    if path in ('/lab/claim', '/lab/reset-queue'):
                        connection = http.client.HTTPConnection('127.0.0.1', bridges[0]['bridge_port'], timeout=10)
                        try:
                            connection.request('POST', path, body=b'{}', headers={'X-Voiceide-Bridge-Token': Path(bridges[0]['bridge_token_file']).read_text(), 'Content-Type': 'application/json'})
                            response = connection.getresponse()
                            data = response.read()
                            return self.reply(response.status, '<pre>' + html.escape(data.decode()) + '</pre><a href="/lab/">返回控制页</a>')
                        finally:
                            connection.close()
                    return self.json(404, {'error': 'Unknown lab action'})
                if path == '/api/auth/logout':
                    return self.reply(200, '{}', 'application/json', [('Set-Cookie', 'wa-lab-user=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0')])
                # External tools and native execution endpoints are deliberately unavailable.
                if not (path == '/api/preferences' or (path.startswith('/api/codex/') and
                        (path.endswith(('/turns', '/threads', '/rename', '/cancel', '/stop')) or path == '/api/codex/quick-chat'))):
                    return self.json(403, {'error': '该操作不在隔离验收范围内'})
                return self.proxy(user)

            def proxy(self, user):
                path = urlsplit(self.path).path
                if path not in ('/', '/assets/markdown-it.min.js', '/manifest.webmanifest', '/sw.js', '/api/preferences') and not path.startswith('/api/codex/'):
                    return self.json(404, {'error': 'Not available in acceptance lab'})
                length = int(self.headers.get('Content-Length', '0'))
                if length < 0 or length > 32 * 1024 * 1024:
                    return self.json(413, {'error': '请求过大'})
                body = self.rfile.read(length) if length else None
                headers = {'X-WorkAnywhere-User': user, 'Accept-Encoding': 'identity'}
                if self.headers.get('Content-Type'):
                    headers['Content-Type'] = self.headers['Content-Type']
                connection = http.client.HTTPConnection('127.0.0.1', api['port'], timeout=35)
                try:
                    connection.request(self.command, self.path, body=body, headers=headers)
                    response = connection.getresponse()
                    kind = response.getheader('Content-Type', 'application/json')
                    if kind.startswith('text/event-stream'):
                        self.send_response(response.status)
                        self.send_header('Content-Type', kind)
                        self.send_header('Cache-Control', 'no-store')
                        self.end_headers()
                        while not stop.is_set():
                            line = response.readline()
                            if not line:
                                break
                            self.wfile.write(line)
                            self.wfile.flush()
                        return
                    raw = response.read()
                    if path == '/' and response.status == 200:
                        banner = ('<style>body{padding-top:30px}.shell{height:calc(100dvh - 30px)!important;min-height:0!important}#labBanner{position:fixed;top:0;left:0;right:0;height:30px;z-index:2147483647;background:#ffe6a0;color:#352600;font:12px system-ui;display:flex;align-items:center;justify-content:center;gap:10px}#labBanner a{color:#352600}</style>'
                            '<div id="labBanner">隔离验收 · ' + user + ' · 发送仅入队，不调用模型 <a href="/lab/" target="_blank">控制页/材料/停止</a></div>')
                        raw = raw.replace(b'<body>', ('<body>' + banner).encode(), 1)
                    return self.reply(response.status, raw, kind)
                except (OSError, http.client.HTTPException):
                    if not self.wfile.closed:
                        try:
                            self.json(502, {'error': '临时测试组件未响应，请查看控制页/日志'})
                        except OSError:
                            pass
                finally:
                    connection.close()

        server = ThreadingHTTPServer(('127.0.0.1', 0), Gateway)
        server.daemon_threads = True
        base = 'http://127.0.0.1:' + str(server.server_port)
        info = {'status': 'ready', 'pid': os.getpid(), 'url': base + '/lab/', 'appUrl': base + '/lab/login?user=lab-a',
                'data': str(directory), 'startedUtc': started.isoformat(), 'expiresUtc': expires.isoformat(),
                'ports': {'gateway': server.server_port, 'api': api['port'], **{machine['id']: machine['bridge_port'] for machine in bridges}},
                'componentPids': [child.pid for child, _ in children], 'modelWorker': 'disabled',
                'syntheticUsers': list(USERS), 'source': str(REPO), 'thread': THREAD}
        write(directory / 'environment.json', info)
        print(json.dumps(info), flush=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        deadline = time.monotonic() + args.hours * 3600
        while not stop.wait(1):
            if (directory / 'STOP').exists() or time.monotonic() >= deadline:
                break
            if any(child.poll() is not None for child, _ in children):
                raise RuntimeError('An isolated component exited; inspect service.log')
    finally:
        stop.set()
        if server:
            server.shutdown()
            server.server_close()
        for child, log in reversed(children):
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
            log.close()
        if (directory / 'environment.json').exists():
            info = json.loads((directory / 'environment.json').read_text())
            info['status'] = 'stopped'
            write(directory / 'environment.json', info)
        (directory / 'STOPPED').write_text('Only the acceptance lab components have stopped.', encoding='utf-8')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data', required=True)
    parser.add_argument('--component', choices=('bridge', 'api'))
    parser.add_argument('--hours', type=float, default=8)
    main(parser.parse_args())
