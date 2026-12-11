"""Owner-only, short-lived, single-use handoffs between Sprout and WorkAnywhere."""
import base64
import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from pathlib import Path

OWNER_EMAIL = 'lipengwan267@gmail.com'
OWNER_WA = 'lipengwan267'
KEY_PATH = Path('/etc/sprout-workanywhere.key')


def issue(audience):
    data = {'purpose': 'owner-session-v1', 'aud': audience, 'email': OWNER_EMAIL,
            'wa_user': OWNER_WA, 'expires': int(time.time()) + 60,
            'nonce': secrets.token_urlsafe(24)}
    encoded = base64.urlsafe_b64encode(json.dumps(data).encode()).decode()
    return encoded + '.' + hmac.new(KEY_PATH.read_bytes(), encoded.encode(), hashlib.sha256).hexdigest()


def consume(ticket, audience, db):
    try:
        if not isinstance(ticket, str) or len(ticket) > 2048:
            raise ValueError()
        encoded, signature = ticket.rsplit('.', 1)
        expected = hmac.new(KEY_PATH.read_bytes(), encoded.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError()
        data = json.loads(base64.urlsafe_b64decode(encoded))
        if (not isinstance(data,dict) or data.get('purpose') != 'owner-session-v1' or data.get('aud') != audience
                or data.get('email') != OWNER_EMAIL or data.get('wa_user') != OWNER_WA
                or not time.time() < data['expires'] <= time.time() + 65
                or not isinstance(data.get('nonce'), str)):
            raise ValueError()
        db.execute('CREATE TABLE IF NOT EXISTS identity_handoffs(nonce TEXT PRIMARY KEY, expires REAL NOT NULL)')
        db.execute('DELETE FROM identity_handoffs WHERE expires < ?', (time.time(),))
        db.execute('INSERT INTO identity_handoffs VALUES (?, ?)', (data['nonce'], data['expires']))
    except (ValueError, TypeError, KeyError, sqlite3.IntegrityError):
        raise ValueError('账号连接已失效，请刷新后重试。') from None
    return data


def sprout_post(h, g, path):
    if path not in ('/api/account/workanywhere-ticket', '/api/account/workanywhere-session'):
        return False
    if not h._same_origin_post() or h.headers.get('Content-Type', '').split(';')[0] != 'application/json':
        h.send_json({'error': 'Invalid origin'}, 403)
        return True
    who = h.reader()
    if path.endswith('-ticket'):
        if not g.can_control(who):
            h.send_json({'error': '仅 lipengwan 可连接验证资源。'}, 403)
        else:
            h.send_json({'ticket': issue('workanywhere')})
        return True
    # Never silently replace another signed-in account.
    if who is not None and not g.can_control(who):
        h.send_json({'error': '请先退出当前非管理员账号。'}, 403)
        return True
    try:
        payload = h.asked(4096)
        db = g.opened()
        try:
            with db:
                owner = db.execute('SELECT * FROM users WHERE id=? AND email=? AND state=?',
                                   (g.CONSOLE_USER_ID, OWNER_EMAIL, g.APPROVED)).fetchone()
                if not owner:
                    raise ValueError('管理员账号不可用。')
                consume(payload.get('ticket'), 'sprout', db)
                token = secrets.token_urlsafe(32)
                db.execute('INSERT INTO sessions(token,user_id,made_at) VALUES(?,?,?)',
                           (token, owner['id'], g.now()))
        finally:
            db.close()
        body = b'{"ok":true}'
        h.send_response(200)
        h.send_header('Content-Type', 'application/json')
        h.send_header('Content-Length', str(len(body)))
        h.send_header('Cache-Control', 'no-store')
        h.send_header('Set-Cookie', g.cookie(token))
        h.end_headers()
        h.wfile.write(body)
    except (ValueError, TypeError):
        h.send_json({'error': '账号连接失败，请刷新或重新登录。'}, 400)
    return True
