"""Read-only account summaries. Never return or persist credential material."""
import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import time


def text(value, limit=160):
    return ''.join(c for c in value.strip() if c.isprintable())[:limit] if isinstance(value, str) else None


def codex_details(data):
    account = data.get('account')
    if account is None:
        return {'state': 'signed_out' if data.get('requiresOpenaiAuth') is True else 'unknown'}
    kind = account.get('type')
    if kind == 'apiKey':
        return {'state': 'ready', 'plan': 'API 按量计费', 'billing': 'api', 'note': 'API 登录不提供订阅账号邮箱'}
    if kind != 'chatgpt':
        return {'state': 'unknown', 'note': '当前登录方式未提供订阅信息'}
    plans = {'free': 'Free', 'go': 'Go', 'plus': 'Plus', 'pro': 'Pro', 'team': 'Team',
             'business': 'Business', 'enterprise': 'Enterprise', 'edu': 'Edu'}
    code = text(account.get('planType'), 80)
    plan = plans.get(code)
    reported = code if code and code.lower() not in ('unknown', 'none') else None
    return {'state': 'ready', 'identity': text(account.get('email')), 'billing': 'subscription',
            'plan': 'ChatGPT ' + plan if plan else reported, 'source': 'Codex 登录信息',
            **({'note': '工具返回的订阅级别标识'} if reported and not plan else {})}


def read_codex(binary_fn, timeout=8):
    """account/read only; no prompt, thread creation, token refresh or quota request."""
    process = subprocess.Popen([str(binary_fn()), 'app-server', '--stdio'], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding='utf-8', errors='replace',
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    output = queue.Queue()
    def read():
        try:
            for line in process.stdout:
                output.put(line)
        finally:
            output.put(None)
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    def send(message):
        process.stdin.write(json.dumps(message) + '\n')
        process.stdin.flush()
    try:
        send({'id': 1, 'method': 'initialize', 'params': {'clientInfo': {'name': 'workanywhere-accounts', 'version': '1'}}})
        deadline = time.monotonic() + timeout
        while True:
            line = output.get(timeout=max(0, deadline - time.monotonic()))
            if line is None:
                raise ValueError('Account reader exited')
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            if message.get('id') not in (1, 2):
                continue
            if 'error' in message:
                raise ValueError('Account information unavailable')
            if message['id'] == 1:
                send({'method': 'initialized'})
                send({'id': 2, 'method': 'account/read', 'params': {'refreshToken': False}})
            else:
                return codex_details(message['result'])
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=3)
        reader.join(timeout=1)
        process.stdin.close()
        process.stdout.close()


def claude_details(data):
    if data.get('loggedIn') is False:
        return {'state': 'signed_out'}
    if data.get('loggedIn') is not True:
        return {'state': 'unknown'}
    method = data.get('authMethod')
    if method in ('api_key', 'api_key_helper'):
        return {'state': 'ready', 'plan': 'API 按量计费', 'billing': 'api', 'note': 'API 登录不提供订阅账号邮箱'}
    if method == 'third_party':
        return {'state': 'ready', 'plan': '第三方服务计费', 'billing': 'external'}
    if method not in ('claude.ai', 'oauth_token'):
        return {'state': 'unknown', 'note': '当前登录方式未提供订阅信息'}
    plans = {'free': 'Free', 'pro': 'Pro', 'max': 'Max', 'team': 'Team', 'enterprise': 'Enterprise'}
    plan = plans.get(data.get('subscriptionType'))
    tier = str(data.get('planTier') or '').lower()
    if plan == 'Max' and tier in ('5', '5x', '20', '20x'):
        plan += ' ' + tier.rstrip('x') + 'x'
    return {'state': 'ready', 'identity': text(data.get('email')), 'billing': 'subscription',
            'plan': 'Claude ' + plan if plan else None, 'source': 'Claude Code 登录信息'}


def read_claude(binary, cwd):
    run = subprocess.run([str(binary), 'auth', 'status', '--json'], cwd=cwd, capture_output=True,
        text=True, encoding='utf-8', timeout=8, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    data = json.loads(run.stdout)
    if run.returncode not in (0, 1) or (run.returncode and data.get('loggedIn') is not False):
        raise ValueError('Account information unavailable')
    return claude_details(data)


def read_gemini(home=None, signed_out=False):
    # agy usage exposes quotas, not a subscription tier. Only the named email field is read;
    # the token object is never decoded, returned, copied or used to contact an internal API.
    if signed_out:
        return {'state': 'signed_out'}
    if os.environ.get('GEMINI_API_KEY') or os.environ.get('GOOGLE_API_KEY'):
        return {'state': 'unknown', 'note': '检测到 API 配置，请在 Antigravity 中确认当前登录方式'}
    path = Path(home or Path.home()) / '.gemini/antigravity-cli/antigravity-oauth-token'
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {'state': 'unknown', 'note': '未找到本机 Antigravity 登录记录'}
    identity = text(data.get('id_token_email'))
    if data.get('auth_method') not in ('consumer', 'enterprise') or not identity:
        return {'state': 'unknown', 'note': '当前登录方式未提供账号信息'}
    return {'state': 'ready', 'identity': identity, 'source': 'Antigravity 本机登录记录',
            'note': '订阅级别未知：当前 Antigravity 未提供此信息'}


class AccountDetails:
    """Bounded, independent reads; HTTP requests never wait for a CLI or hold a task lock."""
    def __init__(self, readers, ttl=60):
        self.readers, self.ttl = readers, ttl
        self.lock = threading.Lock()
        self.values, self.next_read, self.running = {}, {}, set()

    def _refresh(self, provider, read):
        try:
            value = read()
            state = value.get('state')
            if state not in ('ready', 'signed_out', 'unknown', 'unavailable'):
                raise ValueError('Unrecognized account state')
            result = {'state': state}
            if state == 'ready':
                for key in ('identity', 'plan', 'source', 'billing'):
                    if text(value.get(key)):
                        result[key] = text(value[key])
            if text(value.get('note')):
                result['note'] = text(value['note'])
        except Exception:
            # CLI stderr and arbitrary exception text can contain credentials or paths.
            result = {'state': 'unknown', 'note': '账号信息读取失败，请稍后重试'}
        result['checkedAt'] = time.time()
        with self.lock:
            self.values[provider] = result
            self.next_read[provider] = time.monotonic() + self.ttl
            self.running.discard(provider)

    def snapshot(self):
        with self.lock:
            for provider, read in self.readers.items():
                if provider not in self.running and time.monotonic() >= self.next_read.get(provider, 0):
                    self.running.add(provider)
                    self.values[provider] = {'state': 'loading'}
                    threading.Thread(target=self._refresh, args=(provider, read), daemon=True).start()
            return {'experimental': True, 'providers': {key: dict(value) for key, value in self.values.items()}}
