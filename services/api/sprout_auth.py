"""Use the Sprout owner's existing identity without copying password hashes."""
import http.client
import json
from http.cookies import SimpleCookie

import workanywhere_identity as identity
from web_sessions import BROWSER_COOKIE, cookie_token, session_cookie


def password_owner(payload):
    if str(payload.get('email', '')).strip().lower() != identity.OWNER_EMAIL:
        raise ValueError('账号或密码不正确')
    connection = http.client.HTTPConnection('127.0.0.1', 8766, timeout=15)
    headers = {'Content-Type': 'application/json', 'Host': 'research.oridock.com',
               'Origin': 'https://research.oridock.com'}
    temporary_cookie = ''
    try:
        connection.request('POST', '/api/account/login', json.dumps({
            'email': identity.OWNER_EMAIL, 'password': payload.get('password', '')}), headers)
        response = connection.getresponse()
        data = json.loads(response.read())
        jar = SimpleCookie(response.getheader('Set-Cookie', ''))
        if 'session' in jar:
            temporary_cookie = 'session=' + jar['session'].value
        if response.status != 200 or data.get('email') != identity.OWNER_EMAIL or not temporary_cookie:
            raise ValueError('账号或密码不正确')
    finally:
        # The browser receives its own handoff session later, not this temporary validation session.
        if temporary_cookie:
            try:
                connection.request('POST', '/api/account/logout', '{}', {**headers, 'Cookie': temporary_cookie})
                connection.getresponse().read()
            except OSError:
                pass
        connection.close()


def handle(h, path):
    if path not in ('/api/auth/sprout-session', '/api/auth/sprout-ticket', '/api/auth/sprout-password'):
        return False
    if (h.headers.get('Origin') != h.allowed_origin
            or h.headers.get('Content-Type', '').split(';')[0] != 'application/json'):
        h.send_json(403, {'error': 'Invalid origin'})
        return True
    try:
        length = int(h.headers.get('Content-Length', '0'))
        if not 1 <= length <= 4096:
            raise ValueError()
        payload = json.loads(h.rfile.read(length))
        if not isinstance(payload, dict):
            raise ValueError()
        user = h.session_user()
        if path.endswith('-ticket'):
            if user != identity.OWNER_WA:
                h.send_json(403, {'error': '仅 lipengwan 可连接 Sprout。'})
            else:
                h.send_json(200, {'ticket': identity.issue('sprout')})
            return True
        if user and user != identity.OWNER_WA:
            h.send_json(403, {'error': '请先退出当前非管理员账号。'})
            return True
        if h.lookup_workspace(identity.OWNER_WA) is None:
            raise ValueError()
        if path.endswith('-password'):
            password_owner(payload)
            remember = payload.get('remember') is True
        else:
            db = h.session_store.connect()
            try:
                with db:
                    identity.consume(payload.get('ticket'), 'workanywhere', db)
            finally:
                db.close()
            remember = True
        token = h.session_store.create(identity.OWNER_WA, remember)
        h.session_store.revoke(cookie_token(h.headers.get('Cookie')))
        h._write_body(200, 'application/json; charset=utf-8', b'{"ok":true}',
                      extra_headers=[('Set-Cookie', BROWSER_COOKIE), ('Set-Cookie', session_cookie(token, remember))])
    except (ValueError, TypeError, KeyError):
        h.send_json(400, {'error': '账号连接失败，请检查账号密码或刷新后重试。'})
    except (OSError, http.client.HTTPException):
        h.send_json(503, {'error': 'Sprout 登录服务暂时不可用。'})
    return True
