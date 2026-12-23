"""Run one VPS process behind a TLS reverse proxy. See docs/CONNECT.md."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

from aiohttp import web

from auth import Auth
from store import Store
from relay import Relay, device_key, tools
from wire import MAX_ENVELOPE, encrypted_route
from release_files import release_file
from user_preferences import MAX_AVATAR_BODY, PreferenceStore

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / 'static'


def label(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 60 or not value.isprintable():
        raise web.HTTPBadRequest(text='设备名称需为 1 到 60 个可显示字符')
    return value.strip()


async def form(req):
    raw = await req.content.readexactly(req.content_length) if req.content_length and req.content_length <= 4096 else b''
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or any(not isinstance(v, str) and not (k == 'agents' and isinstance(v, list))
                                             for k, v in data.items()):
            raise ValueError()
        return data
    except (ValueError, RecursionError):
        raise web.HTTPBadRequest(text='请求格式错误')


def create(origin, state, demo=False, base_path=''):
    if base_path not in ('', '/connect'):
        raise ValueError('WA_BASE_PATH 只支持空值或 /connect')
    parsed = urlsplit(origin)
    if not re.fullmatch(r'https?://[a-z0-9][a-z0-9.-]*(?::[0-9]+)?', origin) or parsed.port in (0, 443, 80):
        raise ValueError('请使用完整站点地址，不含路径、尾斜杠或默认端口')
    if (demo or parsed.scheme != 'https') and parsed.hostname not in ('127.0.0.1', 'localhost'):
        raise ValueError('测试邮箱或 HTTP 模式仅限本机')
    mail_mode = os.getenv('WA_REQUIRE_EMAIL_CODE', '1')
    if mail_mode not in ('0', '1'):
        raise ValueError('WA_REQUIRE_EMAIL_CODE 应设为 1 或 0')
    require_email_code = mail_mode == '1'
    if require_email_code and not demo and not (os.getenv('WA_SMTP_HOST') and os.getenv('WA_MAIL_FROM')):
        raise ValueError('请配置 WA_SMTP_HOST 和 WA_MAIL_FROM。仅本机测试可使用 --demo')
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if state.is_symlink() or state.stat().st_uid != os.getuid() or state.stat().st_mode & 0o077:
        raise ValueError('请使用本人所有、权限为 700 的独立数据目录')
    db = Store(state/'connect.sqlite')
    public_url = origin + base_path
    auth = Auth(db, origin, state/'test-mail.txt' if demo else None, base_path=base_path,
                require_email_code=require_email_code)
    relay = Relay(auth)
    profiles = PreferenceStore(state/'profiles')
    # Releases replace these files atomically. Read them on demand so updating
    # the UI or client installer never requires dropping live device sockets.
    for name in ('workspace.html', 'index.html', 'install.sh', 'install.ps1'):
        (STATIC/name).stat()

    @web.middleware
    async def guard(req, handler):
        try:
            if req.headers.getall('Host', []) != [parsed.netloc]:
                raise web.HTTPForbidden(text='站点地址不匹配')
            if req.method not in ('GET', 'POST'):
                raise web.HTTPMethodNotAllowed(req.method, ['GET', 'POST'])
            if req.headers.get('Content-Encoding') or req.headers.get('Transfer-Encoding'):
                raise web.HTTPBadRequest(text='不支持这种请求编码')
            if req.method == 'POST':
                operation = req.match_info.get('operation', '')
                binary = encrypted_route(req.method, '/api/' + operation)
                if req.content_type != ('application/octet-stream' if binary else 'application/json'):
                    raise web.HTTPUnsupportedMediaType()
                if req.path != base_path+'/link/claim' and req.headers.getall('Origin', []) != [origin]:
                    raise web.HTTPForbidden(text='请求来源不匹配')
            # Only a loopback proxy that overwrites this header is used in production.
            if not demo and req.headers.get('X-Real-IP'):
                req = req.clone(remote=req.headers['X-Real-IP'])
            response = await handler(req)
        except web.HTTPException as error:
            if error.status < 400:
                response = error
            else:
                response = web.json_response({'error': error.text or '请求失败'}, status=error.status)
        return response

    async def headers(req, response):
        response.headers.update({'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
            'X-Content-Type-Options': 'nosniff'})
        response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
        scripts = "'self' 'unsafe-inline'" if req.path.startswith(base_path+'/d/') and '/api/' not in req.path else "'self'"
        response.headers.setdefault('Content-Security-Policy', (
            f"default-src 'self'; script-src {scripts}; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
            "frame-src 'self' blob:; base-uri 'none'; form-action 'self'; frame-ancestors 'self'"))

    auth_pages = tuple(base_path+p for p in ('/login', '/register', '/reset-password'))

    async def page(req):
        user = db.browser(auth.token(req))
        if not user and not require_email_code and req.path == base_path+'/reset-password':
            raise web.HTTPSeeOther(base_path+'/login')
        if not user and req.path not in auth_pages:
            raise web.HTTPSeeOther(base_path+'/login')
        if user and req.path in auth_pages:
            raise web.HTTPSeeOther(base_path+'/')
        if req.match_info.get('device'):
            device = req.match_info['device']
            db.owned(user['id'], device)
            workspace = await asyncio.to_thread((STATIC/'workspace.html').read_text, encoding='utf-8')
            mode = 'required' if db.encrypted(device) else 'legacy'
            if mode == 'required' and '__WA_E2EE__' not in workspace:
                raise web.HTTPServiceUnavailable(text='加密工作台资源尚未就绪')
            return web.Response(text=workspace.replace('__WA_E2EE__', mode).replace('__WA_BASE__', base_path).replace(
                '__WA_DEVICE_ID__', device), content_type='text/html')
        index = await asyncio.to_thread((STATIC/'index.html').read_text, encoding='utf-8')
        return web.Response(text=index.replace('href="/', f'href="{base_path}/').replace(
            'src="/', f'src="{base_path}/'), content_type='text/html')

    async def session(req):
        user = db.browser(auth.token(req))
        return web.json_response(dict(username=user['email'] if user else None, remembered=bool(user),
                                      email_verified=bool(user and user['email_verified']),
                                      providers=list(auth.providers), demo=demo, require_email_code=require_email_code))

    async def avatar(req):
        # A Connect profile belongs to the portal account, across all of its paired devices.
        user = auth.require(req)['id']
        raw = None
        if req.method == 'POST':
            if not req.content_length or req.content_length > MAX_AVATAR_BODY:
                raise web.HTTPBadRequest(text='头像大小无效')
            raw = await req.read()
            if auth.require(req)['id'] != user:
                raise web.HTTPForbidden(text='账号已更改')
        status, result = await asyncio.to_thread(profiles.avatar_response, user, raw,
                                                 req.headers.get('X-Avatar-Revision'))
        return web.json_response(result, status=status)

    async def accounts(req):
        return await auth.handle(req, req.match_info['op'], await form(req))

    async def listing(req):
        user = auth.require(req)
        rows, pending = db.state(user['id'])
        for row in rows:
            peer = relay.peers.get(row['id'])
            row['online'] = peer is not None
            if peer:
                row.update(platform=peer.platform, version=peer.version)
        if pending:
            pending['command'] = (f"curl -fsS {public_url}/install.sh | bash -s -- --server {public_url} "
                                  f"--pair={pending['ticket']} --autostart")
            pending['windows_command'] = (
                f"& ([scriptblock]::Create((Invoke-RestMethod -UseBasicParsing -Uri '{public_url}/install.ps1'))) "
                f"-Server '{public_url}' -Pair '{pending['ticket']}' -Autostart")
        return web.json_response(dict(devices=rows, pending=pending, now=int(time.time()), email=user['email'],
                                      email_verified=bool(user['email_verified']), require_email_code=require_email_code))

    async def devices(req):
        data = await form(req)
        uid = auth.require(req)['id']
        op = req.match_info['op']
        auth.limit(('manage', uid), 80)
        if op == 'invite':
            db.invite(uid)
        elif op == 'cancel':
            db.cancel(uid, data.get('ticket', ''))
        elif op == 'confirm':
            device = db.confirm(uid, data.get('ticket', ''), data.get('code', ''))
            return web.json_response({'device': device})
        else:
            device = data.get('device', '')
            db.change(uid, device, label(data.get('label')) if op == 'rename' else None)
            if op == 'revoke':
                await relay.revoke(device)
        return web.json_response({'ok': True})

    async def claim(req):
        if 'Origin' in req.headers:
            raise web.HTTPForbidden()
        auth.limit(('pair', req.remote), 40)
        data = await form(req)
        return web.json_response(db.claim(data.get('ticket', ''), label(data.get('label')), tools(data.get('agents'))))

    async def approval(req):
        auth.limit(('approval', req.remote), 1200)
        current = db.authorize(device_key(req))
        return web.json_response({'approved': bool(current)})

    async def release_download(req):
        try:
            path = release_file(os.environ.get('WA_UPDATE_RELEASES', str(STATIC/'releases')),
                                req.match_info['kind'], req.match_info['name'])
        except (OSError, ValueError):
            raise web.HTTPNotFound(text='尚未发布此版本')
        return web.FileResponse(path)

    async def download(req):
        auth.limit(('download', req.remote), 60)
        name = 'install.ps1' if req.path.endswith('/install.ps1') else 'install.sh'
        installer = await asyncio.to_thread((STATIC/name).read_bytes)
        return web.Response(body=installer, content_type='text/plain', charset='utf-8')

    async def asset(req):
        return web.FileResponse(STATIC/req.match_info['name'])

    async def manifest(req):
        return web.json_response(dict(name='Work Anywhere', start_url=base_path+'/', scope=base_path+'/', display='standalone'))

    app = web.Application(client_max_size=MAX_ENVELOPE, middlewares=[guard])
    app.on_response_prepare.append(headers)
    app.on_shutdown.append(relay.close)
    app.add_routes([
        web.get(base_path+'/', page), *(web.get(path, page) for path in auth_pages),
        web.get(base_path+'/d/{device:[a-f0-9]{24}}', page),
        web.get(base_path+'/updates/{kind}/{name}', release_download),
        web.get(base_path+'/install.sh', download), web.get(base_path+'/install.ps1', download),
        web.get(base_path+'/manifest.webmanifest', manifest),
        web.get(base_path+'/{name:connect\\.(js|css)}', asset),
        web.get(base_path+'/{name:storage\\.js}', asset),
        web.get(base_path+'/api/auth/session', session),
        web.post(base_path+'/api/auth/{op:login|register|reset|code|logout|verification-code|verify-email}', accounts),
        web.get(base_path+'/oauth/{provider:github|google}', auth.oauth),
        web.get(base_path+'/oauth/{provider:github|google}/callback', auth.oauth),
        web.get(base_path+'/api/preferences/avatar', avatar),
        web.post(base_path+'/api/preferences/avatar', avatar),
        web.get(base_path+'/api/devices', listing),
        web.post(base_path+'/api/devices/{op:invite|confirm|cancel|revoke|rename}', devices),
        web.post(base_path+'/link/claim', claim), web.get(base_path+'/link/approval', approval),
        web.get(base_path+'/link/socket', relay.link),
        web.route('*', base_path+'/d/{device:[a-f0-9]{24}}/api/{operation:.*}', relay.proxy),
        web.static(base_path+'/assets/', STATIC/'assets')
    ])
    return app


if __name__ == '__main__':
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument('--origin', default=os.getenv('WA_ORIGIN', ''))
    parser.add_argument('--base-path', default=os.getenv('WA_BASE_PATH', ''))
    parser.add_argument('--port', type=int, default=int(os.getenv('WA_PORT', '19770')))
    parser.add_argument('--state', type=Path, default=Path(os.getenv('WA_STATE', '~/.local/share/wa-vps')).expanduser())
    parser.add_argument('--demo', action='store_true', help='only on loopback, write local verification mail to test-mail.txt')
    args = parser.parse_args()
    origin = args.origin or (f'http://127.0.0.1:{args.port}' if args.demo else '')
    if args.demo:
        print('本机测试邮箱文件', args.state/'test-mail.txt', flush=True)
    web.run_app(create(origin, args.state, args.demo, args.base_path), host='127.0.0.1', port=args.port, access_log=None,
                shutdown_timeout=4)
