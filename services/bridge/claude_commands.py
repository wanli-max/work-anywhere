"""Discover the installed Claude command surface without sending a model prompt."""
import json
import re
import subprocess
import threading
import time

NAME = re.compile(r'[A-Za-z][A-Za-z0-9_.:-]{0,159}\Z')
BLOCKED = {
    'clear': '请使用「新建会话」清空上下文；原会话会保留。',
    'reset': '请使用「新建会话」清空上下文；原会话会保留。',
    'new': '请使用「新建会话」清空上下文；原会话会保留。',
    'resume': '请从侧栏打开要续接的会话。',
    'fork': '此指令会切换会话，请在本机 Claude 中执行。',
    'branch': '此指令会切换会话，请在本机 Claude 中执行。',
    'exit': '请关闭当前聊天页面。', 'quit': '请关闭当前聊天页面。',
}
LABELS = {
    'compact': ('压缩上下文', '将早期对话整理为摘要，继续当前会话；会使用额度'),
    'context': ('查看上下文', '查看当前上下文大小及组成'),
    'usage': ('查看用量', '查看原生会话用量和订阅额度'),
    'effort': ('调整推理强度', '例如 /effort medium'),
    'model': ('切换模型', '例如 /model sonnet'),
    'rename': ('重命名会话', '例如 /rename 产品优化'),
    'autocompact': ('自动压缩阈值', '例如 /autocompact 200k；沿用 Claude 设置范围'),
    'config': ('原生设置', '使用 key=value 参数；沿用 Claude 设置范围'),
    'fast': ('原生 Fast 模式', '沿用 Claude 的可用性和额外用量规则'),
    'clear': ('清空上下文', BLOCKED['clear']),
}


def parse(text):
    # A filesystem path such as /home/user/file is ordinary text, not a command.
    match = re.match(r'^/([A-Za-z][A-Za-z0-9_.:-]*)(?:\s+([\s\S]*))?$', text.strip())
    return (match[1], (match[2] or '').strip()) if match else None


def normalize(data):
    if not isinstance(data, dict) or not isinstance(data.get('commands'), list):
        raise RuntimeError('当前 Claude 未返回指令列表，请升级本机 Claude 后重试。')
    rows, seen = [], set()
    for row in data['commands'][:500]:
        if not isinstance(row, dict) or not isinstance(row.get('name'), str) or not NAME.fullmatch(row['name']):
            continue
        name = row['name']
        if name in seen:
            continue
        seen.add(name)
        aliases = [x for x in row.get('aliases', []) if isinstance(x, str) and NAME.fullmatch(x)] if isinstance(row.get('aliases', []), list) else []
        title, description = LABELS.get(name, (name, str(row.get('description') or 'Claude 原生指令')[:300]))
        reason = BLOCKED.get(name)
        rows.append({'name': name, 'title': title, 'description': description,
                     'argumentHint': str(row.get('argumentHint') or '')[:160],
                     'aliases': aliases, 'builtin': row.get('builtin') is True,
                     **({'disabled': True, 'reason': reason} if reason else {})})
    priority = list(LABELS)
    rows.sort(key=lambda r: (priority.index(r['name']) if r['name'] in priority else len(priority), r['name']))
    return {'state': 'ready', 'commands': rows, 'version': str(data.get('claude_code_version') or '')[:60]}


def validate(text, data):
    parsed = parse(text)
    if not parsed:
        return None
    name, args = parsed
    if name in BLOCKED:
        raise RuntimeError(BLOCKED[name])
    row = next((r for r in normalize(data)['commands'] if name == r['name'] or name in r['aliases']), None)
    if not row:
        raise RuntimeError('当前 Claude 不支持 /%s；输入 / 查看可用指令，或在本机终端执行。' % name)
    if row.get('disabled'):
        raise RuntimeError(row['reason'])
    return row['name'], args


class Catalog:
    def __init__(self):
        self.lock = threading.Lock()
        self.entries = {}
        self.slots = threading.BoundedSemaphore(2)

    def snapshot(self, binary, cwd):
        key = (binary, cwd)
        with self.lock:
            entry = self.entries.get(key)
            if entry and (entry.get('loading') or time.monotonic() < entry['expires']):
                return entry['value']
            if not self.slots.acquire(blocking=False):
                return {'state': 'loading', 'commands': []}
            if len(self.entries) >= 32:
                old = next((k for k, v in self.entries.items() if not v.get('loading')), None)
                if old is not None:
                    self.entries.pop(old)
            self.entries[key] = {'loading': True, 'expires': 0, 'value': {'state': 'loading', 'commands': []}}
            threading.Thread(target=self._read, args=(key,), daemon=True).start()
            return self.entries[key]['value']

    def remember(self, binary, cwd, data):
        value = normalize(data)
        with self.lock:
            self.entries[(binary, cwd)] = {'expires': time.monotonic() + 300, 'value': value}
        return value

    def _read(self, key):
        binary, cwd = key
        try:
            request = {'type': 'control_request', 'request_id': 'commands', 'request': {'subtype': 'initialize'}}
            run = subprocess.run([binary, '-p', '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose',
                                  '--no-session-persistence'], cwd=cwd, input=json.dumps(request) + '\n',
                                 capture_output=True, text=True, encoding='utf-8', timeout=15)
            for line in run.stdout.splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                response = event.get('response') or {}
                if event.get('type') == 'control_response' and response.get('request_id') == 'commands' and response.get('subtype') == 'success':
                    self.remember(binary, cwd, response.get('response'))
                    return
            raise ValueError('missing command surface')
        except Exception:
            with self.lock:
                self.entries[key] = {'expires': time.monotonic() + 30, 'value': {
                    'state': 'error', 'commands': [], 'error': '无法读取本机 Claude 指令，请稍后重试。'}}
        finally:
            self.slots.release()
