"""Signup, recovery and optional verified-email OAuth login for the self-service site."""
import asyncio
import base64
from collections import defaultdict, deque
from email.message import EmailMessage
import hashlib
import os
import re
import secrets
import smtplib
import ssl
import time
from urllib.parse import urlencode

import aiohttp
from aiohttp import web
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError

HOSTS = {
    'github': ('https://github.com/login/oauth/authorize', 'https://github.com/login/oauth/access_token',
               'https://api.github.com/user/emails', 'user:email'),
    'google': ('https://accounts.google.com/o/oauth2/v2/auth', 'https://oauth2.googleapis.com/token',
               'https://openidconnect.googleapis.com/v1/userinfo', 'openid email')
}


def address(value):
    email = value.strip().lower()
    if len(email) > 254 or not re.fullmatch(r"[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,63}", email):
        raise web.HTTPBadRequest(text='请填写有效的邮箱地址')
    return email


def send_mail(email, purpose, code):
    message = EmailMessage()
    message['From'] = os.environ['WA_MAIL_FROM']
    message['To'] = email
    message['Subject'] = 'Work Anywhere · ' + ('重置密码' if purpose == 'reset' else '验证邮箱')
    message.set_content(f'你的验证码为 {code}，10 分钟内有效。请勿转发。若非本人操作，请忽略此邮件。')
    context = ssl.create_default_context()
    port = int(os.getenv('WA_SMTP_PORT', '465'))
    cls = smtplib.SMTP_SSL if port == 465 else smtplib.SMTP
    with cls(os.environ['WA_SMTP_HOST'], port, timeout=12, **({'context': context} if port == 465 else {})) as smtp:
        if port != 465:
            smtp.starttls(context=context)
        if os.getenv('WA_SMTP_USER'):
            smtp.login(os.environ['WA_SMTP_USER'], os.environ['WA_SMTP_PASSWORD'])
        smtp.send_message(message)


class Auth:
    def __init__(self, store, origin, outbox=None, *, base_path='', require_email_code=True):
        self.db = store
        self.base_path = base_path
        self.public_url = origin + base_path
        self.secure = origin.startswith('https://')
        self.cookie = '__Host-wa_session' if self.secure else 'wa_dev_session'
        if base_path:
            self.cookie = '__Secure-wa_connect' if self.secure else 'wa_dev_connect'
        self.outbox = outbox
        self.require_email_code = require_email_code
        self.hasher = PasswordHasher(time_cost=3, memory_cost=32768, parallelism=1)
        self.dummy = self.hasher.hash(secrets.token_hex(32))
        self.hash_slots = asyncio.Semaphore(3)
        self.attempts = defaultdict(deque)
        self.flows = {}
        self._revoked_tokens = {}  # token -> monotonic expiry for immediate SSE cutoff
        self._session_epoch = 0
        self.providers = {p: (os.getenv(f'WA_{p.upper()}_ID'), os.getenv(f'WA_{p.upper()}_SECRET'))
                          for p in HOSTS if os.getenv(f'WA_{p.upper()}_ID') and os.getenv(f'WA_{p.upper()}_SECRET')}

    def is_token_revoked(self, token):
        if not token:
            return True
        return token in self._revoked_tokens

    def _mark_token_revoked(self, token):
        if not token:
            return
        now = time.monotonic()
        if len(self._revoked_tokens) > 2048:
            self._revoked_tokens = {k: v for k, v in self._revoked_tokens.items() if v > now}
        self._revoked_tokens[token] = now + 60.0

    def token(self, req):
        return req.cookies.get(self.cookie, '')

    def set_cookie(self, response, name, value, age):
        response.set_cookie(name, value, max_age=age, path=self.base_path+'/',
                            httponly=True, secure=self.secure, samesite='Lax')

    def require(self, req):
        user = self.db.browser(self.token(req))
        if not user:
            raise web.HTTPUnauthorized(text='请先登录')
        return user

    def limit(self, key, count, seconds=600):
        now = time.monotonic()
        if len(self.attempts) > 5000:
            self.attempts = defaultdict(deque, {k: v for k, v in self.attempts.items() if v and v[-1] > now-3600})
            if len(self.attempts) > 10000:
                raise web.HTTPTooManyRequests(text='请求过于频繁')
        events = self.attempts[key]
        while events and events[0] <= now - seconds:
            events.popleft()
        if len(events) >= count:
            raise web.HTTPTooManyRequests(text='请求过于频繁，请稍后再试')
        events.append(now)

    def login(self, req, email, password=None, oauth=False):
        token = self.db.session(email, self.token(req), password=password, oauth=oauth)
        response = web.HTTPSeeOther(self.base_path+'/') if oauth else web.json_response({'ok': True})
        self.set_cookie(response, self.cookie, token, 604800)
        return response

    async def handle(self, req, op, data):
        if op in ('verification-code', 'verify-email'):
            return await self.verify_existing(req, op, data)
        if op == 'logout':
            tok = self.token(req)
            self.db.logout(tok)
            self._mark_token_revoked(tok)
            response = web.json_response({'ok': True})
            self.set_cookie(response, self.cookie, '', 0)
            # Clear-Site-Data affects every application sharing this origin.
            if not self.base_path:
                response.headers['Clear-Site-Data'] = '"cache", "storage"'
            return response
        email = address(data.get('email', ''))
        self.limit(('auth', req.remote), 60)
        self.limit(('email', email), 18)
        if not self.require_email_code:
            if op in ('reset', 'code'):
                raise web.HTTPForbidden(text='暂未开放邮件验证和密码找回')
            if op == 'register':
                self.limit(('signup', req.remote), 10, 3600)
        if op == 'code':
            purpose = data.get('purpose')
            if purpose not in ('register', 'reset'):
                raise web.HTTPBadRequest(text='验证请求无效')
            self.limit(('mail', email, purpose), 1, 60)
            self.limit(('mail', req.remote), 10)
            code = secrets.token_hex(5).upper()
            self.db.save_code(email, purpose, code)
            if self.outbox:
                # Local test mailbox. No real deliveries and never returned by an HTTP endpoint.
                with self.outbox.open('a') as file:
                    print(email, purpose, code, file=file)
            # Recovery mail is restricted to previously verified addresses.
            elif purpose == 'register' or self.db.verified(email):
                try:
                    await asyncio.to_thread(send_mail, email, purpose, code)
                except (OSError, smtplib.SMTPException, KeyError, ValueError):
                    raise web.HTTPServiceUnavailable(text='验证码邮件暂时无法发送，请稍后再试')
            return web.json_response({'ok': True})
        password = data.get('password', '')
        if not 10 <= len(password) <= 256:
            raise web.HTTPBadRequest(text='密码需为 10 到 256 个字符')
        async with self.hash_slots:
            if op in ('register', 'reset'):
                if op == 'reset' or self.require_email_code:
                    self.db.verify(email, op, data.get('code', '').strip().upper())
                hashed = await asyncio.to_thread(self.hasher.hash, password)
                self.db.password(email, hashed, reset=op == 'reset', verified=self.require_email_code)
                if op == 'reset':
                    self._session_epoch += 1
            elif op == 'login':
                row = self.db.user(email)
                hashed = row and row['password']
                try:
                    await asyncio.to_thread(self.hasher.verify, hashed or self.dummy, password)
                except VerificationError:
                    raise web.HTTPUnauthorized(text='邮箱或密码不正确')
            else:
                raise web.HTTPNotFound()
        return self.login(req, email, password=hashed)

    async def verify_existing(self, req, op, data):
        user = self.require(req)
        if not self.require_email_code:
            raise web.HTTPForbidden(text='暂未开放邮件验证和密码找回')
        self.limit(('verification', user['id']), 12)
        self.limit(('auth', req.remote), 60)
        if user['email_verified']:
            raise web.HTTPConflict(text='邮箱已验证')
        password = data.get('password', '')
        if not 10 <= len(password) <= 256:
            raise web.HTTPBadRequest(text='请填写原登录密码')
        row = self.db.user(user['email'])
        hashed = row['password']
        async with self.hash_slots:
            try:
                await asyncio.to_thread(self.hasher.verify, hashed or self.dummy, password)
            except VerificationError:
                raise web.HTTPForbidden(text='原密码不正确')
        if op == 'verify-email':
            self.db.confirm_email(self.token(req), user['id'], user['email'], hashed,
                                  data.get('code', '').strip().upper())
        else:
            current = self.require(req)
            row = self.db.user(user['email'])
            if current['id'] != user['id'] or row['password'] != hashed or row['email_verified']:
                raise web.HTTPConflict(text='账号状态已更改，请刷新重试')
            purpose = 'verify:'+user['id']
            self.limit(('mail', user['email'], purpose), 1, 60)
            self.limit(('mail', req.remote), 10)
            code = secrets.token_hex(5).upper()
            self.db.save_code(user['email'], purpose, code)
            if self.outbox:
                with self.outbox.open('a') as file:
                    print(user['email'], purpose, code, file=file)
            else:
                try:
                    await asyncio.to_thread(send_mail, user['email'], 'verify', code)
                except (OSError, smtplib.SMTPException, KeyError, ValueError):
                    raise web.HTTPServiceUnavailable(text='验证码邮件暂时无法发送，请稍后再试')
        return web.json_response({'ok': True})

    async def oauth(self, req):
        provider = req.match_info['provider']
        if provider not in self.providers:
            raise web.HTTPNotFound()
        self.limit(('oauth', req.remote), 40)
        client, key = self.providers[provider]
        authorize, token, profile, scope = HOSTS[provider]
        redirect = f'{self.public_url}/oauth/{provider}/callback'
        self.flows = {k: v for k, v in self.flows.items() if v[0] > time.time()}
        cookie = self.cookie + '_oauth'
        if not req.path.endswith('/callback'):
            state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(40)
            self.flows[state] = (time.time()+600, provider, verifier)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
            query = urlencode(dict(client_id=client, redirect_uri=redirect, scope=scope, state=state,
                                   response_type='code', code_challenge=challenge, code_challenge_method='S256'))
            response = web.HTTPFound(authorize+'?'+query)
            self.set_cookie(response, cookie, state, 600)
            raise response
        state = req.query.get('state', '')
        if not state or state != req.cookies.get(cookie) or self.flows.get(state, (0, None))[1] != provider:
            raise web.HTTPBadRequest(text='授权已过期，请重新登录')
        _, _, verifier = self.flows.pop(state)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as http:
                async with http.post(token, data=dict(client_id=client, client_secret=key, redirect_uri=redirect,
                        grant_type='authorization_code', code=req.query['code'], code_verifier=verifier),
                        headers={'Accept': 'application/json'}, allow_redirects=False) as r:
                    access = (await r.json())['access_token']
                async with http.get(profile, headers={'Authorization': 'Bearer '+access}, allow_redirects=False) as r:
                    data = await r.json()
                if provider == 'github':
                    raw = next((e['email'] for e in data if e.get('primary') and e.get('verified')), '')
                else:
                    raw = data['email'] if data.get('email_verified') is True else ''
        except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, ValueError, TypeError, AttributeError):
            raise web.HTTPSeeOther(self.base_path+'/login?error=oauth')
        if not raw:
            raise web.HTTPSeeOther(self.base_path+'/login?error=oauth')
        response = self.login(req, address(raw), oauth=True)
        self.set_cookie(response, cookie, '', 0)
        raise response
