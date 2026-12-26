"""Single-project Claude Code bridge. Private loopback API, per-device token."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import atexit
import copy
import gzip
import hmac
import json
import atexit
import os
from pathlib import Path
import queue
import re
import signal
import shlex
import sqlite3
import stat
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_control
if __name__ == "__main__":
    release_control.acquire_process_lock()

import queue_recovery
import bridge_updates
import queue_edit
import current_turn
import goal_control
import plan_control
import codex_shared
import codex_plan
import forward_export
from image_http import serve_image
from file_http import serve_file
import forward_delivery
from image_attachments import MAX_REQUEST_BYTES, attachment_client_id, attachment_message_id
from attachment_store import AttachmentStore, AttachmentError
from attachment_http import serve_asset
from file_preview import PreviewError, preview_file, normalize_message_links, gemini_artifact_roots
import native_sessions
import codex_native
import claude_plugins
import claude_commands
import gemini_commands
import gemini_acp
import gemini_links
import session_policy
from claude_account import ClaudeAccount, CodexAccount, GeminiAccount, gemini_signed_out, gemini_subprocess_env
import relays
from cli_login import LoginManager
from agent_updates import AgentUpdateManager
from account_details import AccountDetails, read_codex, read_claude, read_gemini
import subprocess
_REAL_POPEN = subprocess.Popen
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs

CONFIG = json.loads(Path(os.environ['WORKANYWHERE_CONFIG']).read_text(encoding='utf-8'))
ROOT = Path(CONFIG['project_root']).resolve()
native_sessions.CONFIGURED_PROJECT_ROOTS = tuple(dict.fromkeys(
    p for p in [CONFIG['project_root'], *(e.get('root') for e in CONFIG.get('projects', []) if isinstance(e, dict))]
    if isinstance(p, str) and p and Path(p).is_absolute()
))
STATE_FILE = Path(CONFIG['state_file'])
TOKEN = Path(CONFIG['token_file']).read_text().strip()
PROJECT_ID = str(uuid.uuid5(uuid.NAMESPACE_URL, str(ROOT)))
MULTI = CONFIG.get('multi_provider', False)
GEMINI = CONFIG.get('gemini_enabled', False)
# Personal installs use the multi-provider workspace even with just one CLI.
ENABLED = set(CONFIG.get('enabled_providers', ['claude', 'codex', 'gemini']))
LOCK = threading.Condition(threading.RLock())
STATE = json.loads(STATE_FILE.read_text(encoding='utf-8')) if STATE_FILE.exists() else {'threads': {}, 'jobs': {}, 'revision': 0}
_SOURCE_MIGRATION_PENDING = not STATE.get('source_retention_version')
session_policy.select_native(STATE)
for _item in STATE['threads'].values():
    _item.setdefault('provider', 'claude')
    _item.setdefault('cwd', str(ROOT))
    # Never reuse a previous process's determination of who holds the native lock.
    _item.pop('codex_terminal', None)
    # A web-created Codex thread has no native id until thread/start succeeds.
    if _item['provider'] != 'codex' or _item.get('imported'):
        _item.setdefault('native_id', _item['id'])
MODELS = [{'id': 'default', 'name': 'Claude Code 默认'}, {'id': 'sonnet', 'name': 'Claude Sonnet'}, {'id': 'opus', 'name': 'Claude Opus'}, {'id': 'haiku', 'name': 'Claude Haiku'}]
ACCOUNT = ClaudeAccount(CONFIG['claude'], str(ROOT), state_file=STATE_FILE.with_name('claude-usage.json'))
GEMINI_ACCOUNT = GeminiAccount(CONFIG['gemini'], str(ROOT), state_file=STATE_FILE.with_name('gemini-usage.json')) if GEMINI and CONFIG.get('gemini') else None
# Internal-network devices this machine passes requests on to (settings 「内网设备」).
RELAYS = relays.Relays(STATE_FILE.with_name('relays.json'))
CODEX_ACCOUNT = CodexAccount(native_sessions.codex_binary, state_file=STATE_FILE.with_name('codex-usage.json')) if MULTI and 'codex' in ENABLED else None
ACCOUNT_DETAILS = AccountDetails({
    **({'claude': lambda: read_claude(CONFIG['claude'], str(ROOT))} if 'claude' in ENABLED else {}),
    **({'codex': lambda: read_codex(native_sessions.codex_binary)} if CODEX_ACCOUNT else {}),
    **({'gemini': lambda: read_gemini(binary=CONFIG['gemini'], signed_out=bool(GEMINI_ACCOUNT.usage.get('signedOut')))} if GEMINI_ACCOUNT is not None else {}),
})


def account_signed_in(provider):
    account = CODEX_ACCOUNT if provider == 'codex' else GEMINI_ACCOUNT
    account.usage = {'rateLimitsByLimitId': {}, 'error': '额度正在读取'}
    account.usage_at = 0
    if provider == 'gemini':
        account.models_at = 0
        if GEMINI_ACP is not None:
            threading.Thread(target=GEMINI_ACP.reset, daemon=True).start()
    ACCOUNT_DETAILS.invalidate(provider)


CLI_LOGIN = LoginManager({
    **({'codex': native_sessions.codex_binary} if CODEX_ACCOUNT else {}),
    **({'gemini': lambda: CONFIG['gemini']} if GEMINI_ACCOUNT and 'gemini' in ENABLED else {}),
} if os.name == 'posix' else {}, account_signed_in)


def agent_busy(provider):
    with LOCK:
        return any(
            j['status'] == 'running' and STATE['threads'].get(j['thread_id'], {}).get('provider', 'claude') == provider
            for j in STATE['jobs'].values()
        )


def agent_upgraded(provider):
    if provider == 'claude':
        ACCOUNT.models_at = 0
    elif provider == 'gemini' and GEMINI_ACCOUNT is not None:
        GEMINI_ACCOUNT.models_at = 0
        if GEMINI_ACP is not None:
            threading.Thread(target=GEMINI_ACP.reset, daemon=True).start()
    elif provider == 'codex' and CODEX_ACCOUNT is not None:
        try:
            LIVE.current['native_sessions'].refresh_codex_models()
        except Exception:
            pass


AGENT_UPDATES = AgentUpdateManager({
    **({'claude': lambda: CONFIG['claude']} if 'claude' in ENABLED and CONFIG.get('claude') else {}),
    **({'codex': native_sessions.codex_binary} if CODEX_ACCOUNT else {}),
    **({'gemini': lambda: CONFIG['gemini']} if GEMINI_ACCOUNT and 'gemini' in ENABLED and CONFIG.get('gemini') else {}),
} if os.name == 'posix' else {}, is_busy=agent_busy, on_upgraded=agent_upgraded)
CLAUDE_COMMANDS = claude_commands.Catalog()
MAX_WORKERS = max(1, min(8, int(CONFIG.get('max_workers', 4))))
CODEX_OPEN_ELSEWHERE = '其他程序正在使用这条 Codex 会话。请等任务结束并退出原会话，再从网页继续。'
GEMINI_SIGN_IN = 'Gemini 未登录，请在「账号与订阅」中登录 Antigravity 后重试'
GEMINI_LOGIN_HINT = re.compile(r"run 'agy' to log in|please sign in", re.I)
STOP_GRACE = 10  # seconds a stopped task gets to exit before it is killed
STEER_CONFIRM_WAIT = 5  # seconds a message sent into a running Codex turn waits for Codex to take it
STEER_ANSWER_WAIT = 3  # seconds a Codex task whose turn is over still waits for answers to turn/steer
GOAL_INTERRUPTED_CONTINUATION_GRACE = 15.0  # seconds to wait after an interrupted turn before releasing an idle Goal runner
GOAL_COMPLETED_CONTINUATION_GRACE = 90.0  # bounded wait between completed Goal turns before releasing an idle app-server
GOAL_OWNER_EXIT_GRACE = 0.5  # brief readback window after owner-RPC Goal pause/clear before closing stdin
# job id -> {'process': Popen, 'interrupt': callable or None, 'steer': callable or None}, for stopping a task and
# for putting a message into its turn
RUNNING = {}
UPDATES = release_control.Control(STATE_FILE.parent/'updates', LOCK, STATE, RUNNING)
GEMINI_POOL_MAX_IDLE = max(0, int(CONFIG.get('gemini_max_idle', 4)))
GEMINI_POOL_IDLE_SECONDS = max(0, int(CONFIG.get('gemini_idle_seconds', 3600)))
GEMINI_WARM_FIRST_EVENT_TIMEOUT = 25.0
GEMINI_COLD_FIRST_EVENT_TIMEOUT = 45.0
GEMINI_POOL = {}  # thread_id -> warm idle agy worker entry
GEMINI_POOL_LOCK = threading.RLock()
GEMINI_ACP_ENABLED = bool(CONFIG.get('gemini_acp', True)) and GEMINI and bool(CONFIG.get('gemini'))
GEMINI_ACP = (
    gemini_acp.GeminiAcpClient(
        CONFIG['gemini'],
        cwd=str(ROOT),
        env_fn=lambda: gemini_subprocess_env(native_sessions.HOME),
        log_file=STATE_FILE.with_name('agy-acp.log'),
    )
    if GEMINI_ACP_ENABLED
    else None
)
if GEMINI_ACP is not None:
    atexit.register(GEMINI_ACP.close)
LIVE = bridge_updates.Runtime(globals())
MAX_FINISHED_JOBS = 200
NATIVE_MESSAGE_TAIL = 200  # a Claude or Codex session whose history is read from its file
MAX_THREAD_MESSAGES = 2000  # one whose history is (or merges) the bridge's own copy
# 权限 (the model menu): how freely a web turn's CLI may act. full 完全放权, auto 自动审核, edits 自动接受改文件,
# ask 每步需批准. Gemini (agy) has no way to ask the web, so its turns always run with full access.
PERMISSIONS = ('full', 'auto', 'edits', 'ask')
CLAUDE_PERMISSION_MODES = {'auto': 'auto', 'edits': 'acceptEdits', 'ask': 'manual'}
# approvalPolicy, thread sandbox, turn sandboxPolicy, approvalsReviewer for each mode.
CODEX_PERMISSIONS = {
    'full': ('never', 'danger-full-access', {'type': 'dangerFullAccess'}, None),
    'auto': ('on-request', 'workspace-write', {'type': 'workspaceWrite'}, 'auto_review'),
    'edits': ('on-request', 'workspace-write', {'type': 'workspaceWrite'}, 'user'),
    'ask': ('untrusted', 'read-only', {'type': 'readOnly'}, 'user'),
}
CLAUDE_ALWAYS_ALLOWED = {'AskUserQuestion', 'TodoWrite'}  # asking the user and keeping a list change nothing
APPROVAL_DECISIONS = ('allow', 'allow_session', 'deny')
ANSI_ESCAPE = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
STREAM_LOCK = threading.Lock()
STREAM_WAKE = threading.Event()
LIVE_STREAMS = {}
EVENT_SUBSCRIBERS = set()
ACTIVE_POLL_INTERVAL = 0.2


class _Subscriber:
    def __init__(self, thread_id):
        self.thread_id = thread_id
        self.cond = threading.Condition()
        self.queue = deque()

    def push(self, kind, payload):
        with self.cond:
            if kind == 'changes' and self.queue and self.queue[-1][0] == 'changes':
                self.queue[-1][1].update(payload)
            elif (kind == 'stream' and payload.get('op') == 'delta' and self.queue
                  and self.queue[-1][0] == 'stream' and self.queue[-1][1].get('op') == 'delta'
                  and self.queue[-1][1].get('thread_id') == payload.get('thread_id')
                  and self.queue[-1][1].get('id') == payload.get('id')):
                self.queue[-1][1]['delta'] += payload['delta']
            else:
                if len(self.queue) >= 256:
                    self.queue.popleft()
                self.queue.append((kind, dict(payload)))
            self.cond.notify()

    def drain(self, timeout):
        with self.cond:
            if not self.queue:
                self.cond.wait(timeout)
            items = list(self.queue)
            self.queue.clear()
            return items


def subscribe_events(thread_id, with_snapshot=False):
    subscriber = _Subscriber(thread_id)
    with STREAM_LOCK:
        EVENT_SUBSCRIBERS.add(subscriber)
        snap = [dict(m) for m in LIVE_STREAMS.get(thread_id, {}).values() if m.get('text')] if (with_snapshot and thread_id) else []
    if thread_id:
        STREAM_WAKE.set()
    return (subscriber, snap) if with_snapshot else subscriber


def unsubscribe_events(subscriber):
    with STREAM_LOCK:
        EVENT_SUBSCRIBERS.discard(subscriber)


def publish_changes(changes=None, thread_ids=None):
    base = {'projects': True, 'history': True, 'jobs': True} if changes is None else changes
    if not base:
        return
    with STREAM_LOCK:
        subscribers = list(EVENT_SUBSCRIBERS)
    for subscriber in subscribers:
        if thread_ids is not None and subscriber.thread_id not in thread_ids:
            filtered = {k: v for k, v in base.items() if k != 'history'}
            if filtered:
                subscriber.push('changes', filtered)
        else:
            subscriber.push('changes', base)


def emit_stream_delta(thread_id, message_id, delta, phase='', role='assistant'):
    if not delta:
        return
    with STREAM_LOCK:
        bucket = LIVE_STREAMS.setdefault(thread_id, {})
        entry = bucket.get(message_id)
        if entry is None:
            entry = {'id': message_id, 'role': role, 'phase': phase, 'text': '', 'streaming': True, 'timestamp': time.time()}
            bucket[message_id] = entry
        cap = 8000 if role == 'command' else 30000
        remaining = cap - len(entry['text'])
        if remaining <= 0:
            return
        allowed = delta[:remaining]
        entry['text'] += allowed
        subscribers = [s for s in EVENT_SUBSCRIBERS if s.thread_id == thread_id]
    payload = {'op': 'delta', 'thread_id': thread_id, 'id': message_id, 'role': entry['role'], 'phase': entry['phase'], 'delta': allowed, 'timestamp': entry['timestamp']}
    for subscriber in subscribers:
        subscriber.push('stream', payload)


def emit_stream_done(thread_id, message_id, final_text=None, phase='final_answer', final_id=None, role='assistant'):
    existing = None
    with STREAM_LOCK:
        bucket = LIVE_STREAMS.get(thread_id)
        if bucket:
            existing = bucket.pop(message_id, None)
            if existing and role == 'assistant' and existing.get('role'):
                role = existing['role']
            if not bucket:
                LIVE_STREAMS.pop(thread_id, None)
        subscribers = [s for s in EVENT_SUBSCRIBERS if s.thread_id == thread_id]
    payload = {'op': 'done', 'thread_id': thread_id, 'id': message_id, 'final_id': final_id or message_id, 'role': role, 'phase': phase,
               'timestamp': (existing or {}).get('timestamp') or time.time()}
    if final_text is not None:
        cap = 8000 if role == 'command' else 30000
        payload['text'] = final_text[:cap]
    for subscriber in subscribers:
        subscriber.push('stream', payload)


def emit_stream_message(thread_id, message):
    """Push a completed message (e.g. tailed from a live local session) directly over SSE."""
    message = asset_store().enrich(thread_id, [message])[0]
    text = (message.get('text') or '')[:30000]
    if not text and not message.get('attachments'):
        return
    role = message.get('role') or 'assistant'
    msg_id = message.get('id') or str(uuid.uuid4())
    phase = message.get('phase') or ('final_answer' if role == 'assistant' else '')
    with STREAM_LOCK:
        subscribers = [s for s in EVENT_SUBSCRIBERS if s.thread_id == thread_id]
    if not subscribers:
        return
    if role == 'assistant':
        # op='done' is also understood by older web clients without requiring a history GET.
        payload = {'op': 'done', 'thread_id': thread_id, 'id': msg_id, 'final_id': msg_id,
                   'role': 'assistant', 'phase': phase, 'text': text}
    else:
        payload = {'op': 'message', 'thread_id': thread_id, 'id': msg_id,
                   'role': role, 'phase': phase, 'text': text}
    payload.update(native_sessions.message_time(message.get('timestamp')))
    if message.get('message_source'):
        payload['message_source'] = message['message_source']
    if message.get('attachments'):
        payload['attachments'] = message['attachments']
    for subscriber in subscribers:
        subscriber.push('stream', payload)


def emit_stream_status(thread_id, message_id, text):
    """Push a transient stage status (e.g. startup/thinking) into LIVE_STREAMS without saving to history."""
    with STREAM_LOCK:
        if text:
            bucket = LIVE_STREAMS.setdefault(thread_id, {})
            bucket[message_id] = {'id': message_id, 'role': 'system', 'phase': 'live_status', 'text': text[:200], 'streaming': True}
        else:
            bucket = LIVE_STREAMS.get(thread_id)
            if bucket:
                bucket.pop(message_id, None)
                if not bucket:
                    LIVE_STREAMS.pop(thread_id, None)
        subscribers = [s for s in EVENT_SUBSCRIBERS if s.thread_id == thread_id]
    payload = {'op': 'status', 'thread_id': thread_id, 'id': message_id, 'role': 'system', 'phase': 'live_status', 'text': (text or '')[:200]}
    for subscriber in subscribers:
        subscriber.push('stream', payload)


def clear_thread_streams(thread_id):
    with STREAM_LOCK:
        had_streams = LIVE_STREAMS.pop(thread_id, None) is not None
        subscribers = [s for s in EVENT_SUBSCRIBERS if s.thread_id == thread_id]
    if had_streams:
        for subscriber in subscribers:
            subscriber.push('stream', {'op': 'clear', 'thread_id': thread_id})


def live_stream_snapshot(thread_id):
    if not thread_id:
        return []
    with STREAM_LOCK:
        return [dict(m) for m in LIVE_STREAMS.get(thread_id, {}).values() if m.get('text')]


def prune_jobs():
    finished = [j for j in STATE['jobs'].values() if j.get('status') in ('completed', 'failed', 'cancelled')]
    if len(finished) <= MAX_FINISHED_JOBS:
        return
    finished.sort(key=lambda j: j.get('created_at', 0))
    for stale in finished[:-MAX_FINISHED_JOBS]:
        STATE['jobs'].pop(stale['id'], None)


def trim_messages():
    """The state file is rewritten on every save, so each thread's own copy of its messages is kept bounded. A Claude or
    Codex session read from its file needs only a recent tail (its running turn, its last reply); the others keep much
    more, cut where a prompt starts: Gemini pairs the bridge's turns with its transcript by their prompts."""
    # Dead read_goals_sqlite() call removed to avoid SQLite I/O under LOCK on every save().
    for item in STATE['threads'].values():
        messages = item.get('messages')
        if item.get('history_recovery') or not messages or len(messages) <= NATIVE_MESSAGE_TAIL:
            continue
        if item.get('native_path') and item.get('provider', 'claude') in ('claude', 'codex'):
            del messages[:-NATIVE_MESSAGE_TAIL]
        elif len(messages) > MAX_THREAD_MESSAGES:
            start = len(messages) - MAX_THREAD_MESSAGES
            del messages[:next((i for i in range(start, -1, -1) if messages[i].get('role') == 'user'), start)]


def append_message(item, message):
    """Keep the receipt time when a new bridge-owned message first arrives."""
    message.setdefault('timestamp', time.time())
    item['messages'].append(message)


def save(changes=None, thread_ids=None, *, preserve_history=False):
    global _SOURCE_MIGRATION_PENDING
    if _SOURCE_MIGRATION_PENDING:
        queue_recovery.backup_file(STATE_FILE)
        preserve_history = True
    prune_jobs()
    trim_messages()
    STATE['revision'] += 1
    temporary = STATE_FILE.with_suffix('.tmp')
    raw_state = json.dumps(STATE, ensure_ascii=False).encode('utf-8')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw_state)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(STATE_FILE)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    _SOURCE_MIGRATION_PENDING = False
    LOCK.notify_all()
    publish_changes(changes, thread_ids=thread_ids)


def recovery_controller(thread_id, *, provider=None):
    if thread_id is not None and thread_id not in STATE['threads']:
        return None
    if thread_id is not None and provider and STATE['threads'][thread_id].get('provider', 'claude') != provider:
        return None
    def wake(tid):
        with LOCK:
            LOCK.notify_all()
        publish_changes({'projects': True, 'history': True, 'jobs': True}, thread_ids={tid})
    return queue_recovery.state_controller(STATE, LOCK,
        lambda tid: STATE['threads'].get(tid), STATE_FILE, asset_store, wake=wake)


def asset_store():
    return AttachmentStore(STATE_FILE.parent / 'attachments')


def user_text(job):
    return job['draft_text'] if job.get('draft_text') is not None else job.get('input_text', job.get('text', ''))


def project_id(provider, cwd):
    return PROJECT_ID if provider == 'claude' and cwd == str(ROOT) else str(uuid.uuid5(uuid.NAMESPACE_URL, provider + ':' + cwd))


def project_component(name):
    if os.name == 'nt' and isinstance(name, str):
        import windows_cli
        if not windows_cli.valid_component(name):
            return False
    return (isinstance(name, str) and name and not name.startswith('.') and '/' not in name
            and name.isprintable() and len(os.fsencode(name)) <= 255)


@contextmanager
def project_directory(path, ensure_workspace=False):
    parts = path.split('/') if isinstance(path, str) and path else []
    if not isinstance(path, str) or len(path) > 4096 or not all(map(project_component, parts)):
        raise ValueError('请选择主目录下的有效文件夹')
    if os.name == 'nt':
        import windows_cli
        yield windows_cli.directory(native_sessions.HOME, parts, ensure_workspace)
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(native_sessions.HOME, flags)
    try:
        if ensure_workspace:
            try:
                os.mkdir('workspace', mode=0o700, dir_fd=fd)
            except FileExistsError:
                pass
        for name in parts:
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def project_children(path):
    with project_directory(path) as fd, os.scandir(fd) as entries:
        names = [entry.name for entry in entries
                 if project_component(entry.name) and entry.is_dir(follow_symlinks=False)]
    return sorted(names, key=lambda name: (name.casefold(), name))


def managed_project_paths():
    try:
        paths = {'workspace/' + name for name in project_children('workspace')}
    except OSError:
        paths = set()
    # Per-device exclusions apply only to automatic workspace discovery.
    paths.difference_update(CONFIG.get('workspace_auto_exclude', ()))
    for path in STATE.get('project_paths', []):
        try:
            with project_directory(path):
                paths.add(path)
        except (OSError, ValueError):
            continue
    return paths


def manage_project(payload):
    action = payload.get('action')
    with LOCK:
        if action == 'create':
            name = payload.get('name')
            if not project_component(name) or name != name.strip():
                raise ValueError('请输入有效的文件夹名称，首尾不能有空格')
            with project_directory('workspace', ensure_workspace=True) as parent:
                if os.name == 'nt':
                    (parent/name).mkdir()
                else:
                    os.mkdir(name, mode=0o700, dir_fd=parent)
            path = 'workspace/' + name
            publish_changes({'projects': True})
        elif action == 'add':
            path = payload.get('path')
            if not path:
                raise ValueError('请选择要添加的文件夹')
            with project_directory(path):
                registered = STATE.get('project_paths', [])
                if path not in registered and (path in CONFIG.get('workspace_auto_exclude', ()) or
                        not (path.startswith('workspace/') and path.count('/') == 1)):
                    STATE['project_paths'] = [*registered, path]
                    try:
                        save({'projects': True})
                    except OSError:
                        STATE['project_paths'] = registered
                        raise
        else:
            raise ValueError('未知的项目操作')
        root = str(native_sessions.HOME / path)
        projects, aliases = project_index()
        root = aliases.get(root, root)
        return {'root': root, 'projects': [p for p in projects.values()
                                           if p['root'] == root and p['provider'] in ENABLED]}


def project_aliases(paths):
    """Pick one spelling per directory for all tools on this device, without rewriting session cwd."""
    configured = os.path.abspath(CONFIG['project_root'])
    directories = {}
    for path in paths | {configured}:
        try:
            info = os.stat(path)
        except OSError:
            continue
        if info.st_ino and stat.S_ISDIR(info.st_mode):
            directories.setdefault((info.st_dev, info.st_ino), []).append(path)

    aliases = {}
    for group in directories.values():
        if len(group) < 2:
            continue
        # A configured symlink may have been redirected since startup.
        if configured in group and str(ROOT) in group:
            preferred = configured
        else:
            candidates = [path for path in group if path in paths]
            if len(candidates) < 2:
                continue
            preferred = min(candidates, key=lambda p: (not Path(p).is_relative_to(native_sessions.HOME), len(p), p))
        aliases.update((path, preferred) for path in group if path != preferred)
    return aliases


def existing_project_path(path):
    try:
        return Path(path).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None


def codex_project_registrations(roots):
    if not roots:
        return {}
    db = Path(os.environ.get('CODEX_HOME') or native_sessions.HOME / '.codex') / 'state_5.sqlite'
    registrations = {}
    ambiguous = set()
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True, timeout=0.2)) as connection:
            rows = connection.execute(
                'SELECT p.id, p.name, r.path FROM projects p JOIN project_roots r ON r.project_id=p.id '
                'ORDER BY p.position, r.position, p.id'
            )
            for project_id, name, path in rows:
                if not isinstance(project_id, str) or not project_id or not isinstance(path, str):
                    continue
                root = existing_project_path(path)
                if root not in roots:
                    continue
                if root in registrations and registrations[root][0] != project_id:
                    ambiguous.add(root)
                registrations.setdefault(root, (project_id, name if isinstance(name, str) else ''))
    except (OSError, sqlite3.Error):
        return {}
    return {root: entry for root, entry in registrations.items() if root not in ambiguous}


def catalog():
    roots = {('claude', str(ROOT))}
    if MULTI:
        roots.add(('codex', str(ROOT)))
    if GEMINI:
        roots.add(('gemini', str(ROOT)))
    if MULTI:
        providers = [provider for provider, _ in roots]
        for path in managed_project_paths():
            roots.update((provider, str(native_sessions.HOME / path)) for provider in providers)
    for entry in CONFIG.get('projects', []):
        root = native_sessions.allowed_root(entry.get('root'))
        if root and Path(root).is_dir():
            for provider in entry.get('providers', ['claude']):
                if provider == 'claude' or (provider == 'codex' and MULTI) or (provider == 'gemini' and GEMINI):
                    roots.add((provider, root))
    for item in STATE['threads'].values():
        roots.add((item.get('provider', 'claude'), item.get('cwd', str(ROOT))))
    aliases = project_aliases({cwd for _, cwd in roots})
    codex_paths = {cwd: existing_project_path(cwd) for provider, cwd in roots if provider == 'codex'}
    registrations = codex_project_registrations(set(codex_paths.values()) - {None})
    projects = {}
    for provider, cwd in sorted(roots):
        root = aliases.get(cwd, cwd)
        key = project_id(provider, root)
        if key not in projects:
            native_id, native_name = registrations.get(codex_paths.get(cwd), (None, '')) if provider == 'codex' else (None, '')
            projects[key] = {'id': key, 'provider': provider, 'root': root,
                             'name': native_name if native_name.strip() else Path(root).name, 'threads': []}
            if native_id:
                projects[key]['native_project_id'] = native_id
        if cwd != root:
            projects[key].setdefault('_aliases', []).append(cwd)
    return projects


def project_index():
    # Keep alternate paths private to the bridge, including when listing a newly added folder.
    projects = catalog()
    aliases = {path: p['root'] for p in projects.values() for path in p.pop('_aliases', ())}
    return projects, aliases


def gemini_models():
    # What `agy models` lists (Claude models included), in its order; the configured list until agy has answered.
    listed = (GEMINI_ACCOUNT.models if GEMINI_ACCOUNT is not None else None) or CONFIG.get('gemini_models', [])
    label = GEMINI_ACCOUNT.default_model if GEMINI_ACCOUNT is not None and GEMINI_ACCOUNT.models else None
    return [{'id': 'default', 'name': 'Gemini 默认' + (' · ' + label if label else ''), 'provider': 'gemini'}] + listed


def model_catalog():
    result = ACCOUNT.models or [{**m, 'provider': 'claude'} for m in MODELS]
    return ((result if 'claude' in ENABLED else []) +
            (native_sessions.models() if MULTI and 'codex' in ENABLED else []) +
            (gemini_models() if GEMINI else []))


def codex_session_id(item):
    native_id = item.get('native_id')
    if (item.get('provider') == 'codex' and item.get('resumable') and isinstance(native_id, str)
            and re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', native_id)):
        return native_id


def codex_cli_resume(item):
    native_id = codex_session_id(item)
    path, cwd = item.get('native_path'), item.get('cwd')
    if not native_id or item.get('archived') or not cwd or not path or not Path(path).is_file():
        return None
    if os.name == 'nt':
        import windows_cli
        return {'session_id': native_id, 'command': windows_cli.resume_command(cwd, 'codex', 'resume', native_id)}
    prefix = 'cd -- ' + shlex.quote(cwd) + ' && '
    info = {'session_id': native_id, 'command': prefix + 'codex resume ' + native_id}
    launcher = Path(__file__).resolve().with_name('wa_codex.py')
    if item.get('codex_queue_available', True) and codex_shared.unix_connect and os.name == 'posix' and launcher.is_file():
        shortcut = Path.home() / '.local/bin/wa-codex'
        command = ([str(shortcut)] if launcher.parent == Path.home() / '.local/share/workanywhere'
                   and shortcut.is_file() and os.access(shortcut, os.X_OK) else [sys.executable, str(launcher)])
        info['shared_command'] = prefix + shlex.join([*command, 'resume', native_id])
    return info


def gemini_cli_resume(item):
    """Use the actual agy id, not the web thread id; quote the machine's paths for a shell."""
    native_id = item.get('native_id')
    binary = CONFIG.get('gemini')
    if (item.get('provider') != 'gemini' or item.get('desktop_only') or not item.get('resumable')
            or not binary or not isinstance(native_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', native_id)):
        return None
    if not (native_sessions.HOME / '.gemini' / native_sessions.GEMINI_CLI_STORE / 'conversations' / (native_id + '.db')).is_file():
        return None
    cwd = item.get('cwd', str(ROOT))
    if os.name == 'nt':
        import windows_cli
        return {'session_id': native_id, 'command': windows_cli.resume_command(cwd, binary, '--conversation', native_id)}
    return {'session_id': native_id,
            'command': 'cd -- ' + shlex.quote(cwd) + ' && ' + shlex.quote(binary) + ' --conversation ' + shlex.quote(native_id)}


def codex_terminal_open(native_id):
    return (native_sessions.codex_thread_open(native_id)
            and native_id in native_sessions.codex_terminal_writers([native_id], codex_shared.socket_path()))


def can_queue_codex(item, jobs):
    return bool(item.get('local_open') and item.get('codex_terminal')
                and item.get('codex_queue_available') and not item.get('archived')
                and codex_session_id(item) and item.get('native_path') and all(j.get('codex_local') for j in jobs))


def task_details(item, jobs, pending, latest, last_message):
    """Read existing receipts only. Never start/resume a turn or scan transcript files here."""
    result = {}
    if pending:
        first = min(pending, key=lambda a: a.get('created_at', 0))
        result['approval_since'] = first.get('created_at')
        result['approval_title'] = (first.get('title') or '')[:140]
    for job in jobs:
        if job.get('codex_local_state') in ('checking', 'sending', 'queued'):
            result['delivery'] = job['codex_local_state']
        if job['status'] == 'waiting' or job.get('codex_local_state') == 'queued':
            stamp = job.get('created_at')
            if stamp:
                result['queued_at'] = min(stamp, result.get('queued_at', stamp))
        elif job.get('started_at') and not job.get('codex_local'):
            result['started_at'] = job['started_at']
    if jobs or item.get('external_active'):
        return result

    # An external terminal can add another turn to this thread after the web job.
    # Match the actual receipt, never borrow its answer for a later message.
    tail = (item.get('messages') or [None])[-1] or {}
    phase = {'turn_completed': 'completed', 'turn_failed': 'failed', 'turn_interrupted': 'cancelled'}
    ended = tail.get('completed_at') or 0
    if (tail.get('role') == 'system' and tail.get('phase') in phase and ended
            and ended >= last_message and (not latest or tail.get('id') == latest['id'] + ':end')):
        result.update(outcome=phase[tail['phase']], ended_at=ended)
        if latest and latest.get('started_at'):
            result['started_at'] = latest['started_at']
        reply = (latest or {}).get('reply_snapshot') or {}
        if result['outcome'] == 'completed' and reply.get('role') == 'assistant' and ended >= time.time() - 86400:
            result['reply'] = ' '.join((reply.get('text') or '')[:360].split())[:180]
    elif latest and latest.get('codex_local') and latest.get('ended_at', 0) >= last_message > 0:
        if latest.get('status') in ('completed', 'failed', 'cancelled') and latest.get('error') != CODEX_RECEIPT_UNKNOWN:
            result.update(outcome=latest['status'], ended_at=latest['ended_at'])
    return result


def snapshot(*, tasks=False):
    projects, aliases = project_index()
    jobs_by_thread = {}
    latest_by_thread = {}
    for j in STATE['jobs'].values():
        if tasks and j.get('created_at', 0) >= latest_by_thread.get(j['thread_id'], {}).get('created_at', 0):
            latest_by_thread[j['thread_id']] = j
        if j['status'] in ('running', 'waiting'):
            jobs_by_thread.setdefault(j['thread_id'], []).append(j)
    shared_settings = MULTI and codex_shared.available()
    goals_by_thread = codex_native.read_goals_sqlite() if MULTI else {}
    for item in STATE['threads'].values():
        provider = item.get('provider', 'claude')
        cwd = item.get('cwd', str(ROOT))
        jobs = jobs_by_thread.get(item['id'], ())
        running = item.get('external_active', False) or any(j['status'] == 'running' for j in jobs)
        waiting = any(j['status'] == 'waiting' for j in jobs)
        active = running or waiting
        thread = {k: item[k] for k in ('id', 'title', 'updated_at', 'model')}
        thread['session_origin'] = ((item.get('gemini_origin') or item.get('session_origin') or 'unknown')
                                    if item.get('imported') else 'cli')
        thread.update(can_rename=True, can_delete=True, can_cancel_queued=True, can_edit_queued=True)
        if item.get('history_recovery'):
            thread['history_read_only'] = True
            thread['title'] += ' · 备份恢复'
        thread.update(interrupt_status(item['id'], jobs))
        last_message = max(item.get('last_message_at', 0), item.get('native_last_message_at', 0))
        if last_message:
            thread['last_message_at'] = last_message
        if item.get('archived'):
            thread['title'] += ' · 已归档'
            thread['archived'] = True
        if item.get('continued_from'):
            thread['continued_from'] = item['continued_from']
        thread['history_rev'] = native_sessions.MESSAGE_HISTORY_REV + (native_sessions.GEMINI_HISTORY_REV if provider == 'gemini' else 0)
        resume_info = None
        if provider == 'gemini':
            resume_info = gemini_cli_resume(item)
        elif provider == 'codex':
            thread['can_compact_codex'] = bool(codex_session_id(item) and not item.get('archived'))
            if any(j.get('codex_compact') for j in jobs):
                thread['compacting'] = True
            if item.get('codex_name_pending') and item.get('resumable'):
                thread['codex_name_pending'] = True
            local_job = next((j for j in jobs if j.get('codex_local') and j['status'] == 'running'), None)
            if local_job:
                thread['codex_local_state'] = local_job.get('codex_local_state', 'sending')
            if can_queue_codex(item, jobs):
                thread['can_queue_codex'] = True
                thread['codex_terminal'] = True
                if shared_settings:
                    thread['can_check_codex_settings'] = True
            if not active or (local_job and not item.get('local_open')):
                resume_info = codex_cli_resume(item)
        if resume_info:
            thread['cli_resume'] = resume_info
        if item.get('external_active'):
            thread['external_active'] = True
        if item.get('local_open'):
            thread['local_open'] = True
            if provider == 'codex' and item.get('resumable') and item.get('native_path') and not active:
                thread['can_fork_codex'] = True
        thread.update(provider=provider, status={'type': 'active' if active else 'idle'},
                      runtime_phase='running' if running else 'waiting' if waiting else 'idle',
                      queued_count=sum(j['status'] == 'waiting' for j in jobs), cwd=cwd)
        if provider == 'codex':
            goal = goals_by_thread.get(item.get('native_id') or item['id']) or item.get('goal')
            if goal:
                thread['goal'] = goal
        if item.get('permission', 'full') != 'full':
            thread['permission'] = item['permission']
        pending = [a for j in jobs for a in j.get('approvals', ()) if a['status'] == 'pending']
        if pending:
            thread['approvals_pending'] = len(pending)  # the turn waits for the user to allow or deny something
            thread['approval_at'] = max(a.get('created_at', 0) for a in pending)  # the newest, for phone notifications
        if tasks:
            details = task_details(item, jobs, pending, latest_by_thread.get(item['id']), last_message)
            if details:
                thread['task'] = details
        projects[project_id(provider, aliases.get(cwd, cwd))]['threads'].append(thread)
    for project in projects.values():
        project['threads'].sort(key=lambda t: t['updated_at'], reverse=True)
    # agy's usage read is what tells a signed-out Gemini; its tasks would only fail until someone signs in.
    signed_out = bool(GEMINI and GEMINI_ACCOUNT is not None and GEMINI_ACCOUNT.usage.get('signedOut'))
    gemini = {'id': 'gemini', 'name': 'Gemini · 待登录', 'ready': False, 'status': 'signed_out'} if signed_out else \
        {'id': 'gemini', 'name': 'Gemini', 'ready': GEMINI}
    providers = [{'id': 'claude', 'name': 'Claude Code', 'ready': True},
                 {'id': 'codex', 'name': 'Codex', 'ready': MULTI}, gemini]
    return {'image_paste': True, 'file_attachments': True, 'attachment_schema': 1, 'shared_project_exports': 1, 'message_image_exports': 1, 'provider': 'multi' if MULTI else 'claude', 'device': CONFIG['device_name'], 'online': True, 'can_manage_projects': MULTI,
            'providers': [p for p in providers if p['id'] in ENABLED],
            'projects': [p for p in projects.values() if p['provider'] in ENABLED],
            **({'relays': RELAYS.listing()} if RELAYS.items else {})}


def thread_gone(item):
    # Gone: its project folder was deleted, or it was imported and its session file was
    # deleted. Chats the bridge started keep their own messages, so they outlive the file.
    native_path = item.get('native_path')
    return (not Path(item.get('cwd', str(ROOT))).is_dir()
            or bool(item.get('imported') and not item.get('history_recovery') and native_path and not Path(native_path).exists()))


def refresh_native():
    if not MULTI:
        return
    scanned_at = time.time()  # a web turn that ends after this was still running in what the scan saw
    found = native_sessions.discover()
    # Probing the installed app-server can spawn a process. Never do it under LOCK.
    local_codex = [r for r in found if r['provider'] == 'codex' and r.get('local_open')]
    terminals = native_sessions.codex_terminal_writers(
        (row['native_id'] for row in local_codex), codex_shared.socket_path())
    supported = bool(terminals) and native_sessions.codex_queue_available()
    for row in found:
        if row['provider'] == 'codex':
            row['codex_terminal'] = row['native_id'] in terminals
            if row['codex_terminal']:
                row['codex_queue_available'] = supported
    if GEMINI:
        found += native_sessions.gemini_discover()
    found = [row for row in found if row['provider'] in ENABLED]
    with LOCK:
        def _persist_restored(value):
            queue_recovery.backup_file(STATE_FILE)
            queue_recovery.atomic_json(STATE_FILE, value)
        found, changed_threads = session_policy.select_native(STATE, found, persist=_persist_restored)
        by_native = {session_policy.identity_key(item): item for item in STATE['threads'].values()}
        for source in found:
            key = session_policy.identity_key(source)
            item = by_native.get(key)
            if item is None:
                item = {**source, 'id': session_policy.catalog_id(STATE['threads'], source, reserved=STATE.get('deleted_sessions', {})), 'messages': [], 'imported': True}
                STATE['threads'][item['id']] = item
                by_native[key] = item
                changed_threads.add(item['id'])
            else:
                active = any(j['thread_id'] == item['id'] and j['status'] == 'running' and not j.get('codex_local')
                             for j in STATE['jobs'].values())
                waiting = any(j['thread_id'] == item['id'] and j['status'] == 'waiting'
                              for j in STATE['jobs'].values())
                # Ignore scans started before the write. A later CLI rename may already
                # have replaced our name by the first scan after a successful write.
                if source.get('codex_named') and not item.get('codex_name_pending'):
                    synced_at = item.get('codex_name_synced_at')
                    if item.get('title_override') == source['title'] or (synced_at and synced_at <= scanned_at):
                        item.pop('title_override', None)
                        item.pop('codex_name_synced_at', None)
                        changed_threads.add(item['id'])
                    if not item.get('title_override') and item['title'] != source['title']:
                        item['title'] = source['title']
                        changed_threads.add(item['id'])
                for field in (['native_path', 'cwd', 'archived', 'external_active'] + (['desktop_only'] if source['provider'] == 'gemini' else [])
                              + (['gemini_origin'] if source.get('gemini_origin') else [])
                              + (['session_origin'] if source.get('session_origin') and item.get('imported')
                                 and not item.get('continued_from') else [])
                              + (['local_open'] if 'local_open' in source else [])
                              + (['codex_queue_available'] if 'codex_queue_available' in source else [])
                              + (['codex_terminal'] if 'codex_terminal' in source else [])
                              + (['native_last_message_at'] if source.get('native_last_message_at') else [])
                              + (['updated_at', 'title'] if item.get('imported') and not active else [])
                              + (['model'] if item.get('imported') and not active and not waiting
                                 and source['provider'] == 'codex' and source.get('model') and source['model'] != 'default' else [])):
                    if field == 'title' and item.get('title_override'):
                        continue  # web names survive native discovery and bridge restarts
                    value = source[field]
                    # Claude activity is inferred from a recent session-file write, and the
                    # bridge's own turn writes that file. Only a write after the turn ended
                    # means another local process. Codex and Gemini report explicit status.
                    if field == 'external_active' and value and (active or item.get('bridge_finished_at', 0) >= scanned_at or (
                            source['provider'] == 'claude'
                            and source['updated_at'] <= item.get('bridge_finished_at', 0) + 1)):
                        value = False
                    if field == 'local_open' and value and active:
                        value = False  # this bridge's own task holds the session
                    if item.get(field) != value:
                        item[field] = value
                        changed_threads.add(item['id'])
                # A later native turn can change a web-created thread's model too.
                if not active and not item.get('imported') and source['updated_at'] > item.get('updated_at', 0):
                    if source['provider'] == 'codex' and source.get('model') and source['model'] != 'default' and not waiting:
                        item['model'] = source['model']
                    item['updated_at'] = source['updated_at']
                    changed_threads.add(item['id'])
        # Discovery can come back short (a locked store, a read error), so a thread is
        # dropped only on positive evidence that it is gone, and never while a job is
        # running or waiting for it.
        busy = {j['thread_id'] for j in STATE['jobs'].values() if j['status'] in ('running', 'waiting')}
        dropped_paths = []
        for thread_id, item in list(STATE['threads'].items()):
            if thread_id not in busy and thread_gone(item):
                del STATE['threads'][thread_id]
                changed_threads.add(thread_id)
                if item.get('native_path'):
                    dropped_paths.append(item['native_path'])
        if changed_threads:
            save({'projects': True, 'history': True}, thread_ids=changed_threads, preserve_history=True)
    # Outside LOCK: closing waits for any read of that session in progress.
    for path in dropped_paths:
        native_sessions.forget(path)


def poll_watched_threads(watch_states):
    """Tail only threads currently watched via SSE and push new local output directly."""
    with STREAM_LOCK:
        watched = {s.thread_id for s in EVENT_SUBSCRIBERS if s.thread_id}
    for stale in [tid for tid in watch_states if tid not in watched]:
        watch_states.pop(stale, None)
    if not watched:
        return
    targets = []
    with LOCK:
        running_threads = {j['thread_id'] for j in STATE['jobs'].values()
                           if j['status'] == 'running' and not j.get('codex_local')}
        for tid in watched:
            if tid in running_threads:
                watch_states.pop(tid, None)
                continue
            src = STATE['threads'].get(tid)
            if src is not None:
                targets.append({k: src.get(k) for k in ('id', 'provider', 'native_id', 'native_path', 'cwd')})
    for item in targets:
        tid = item['id']
        state = watch_states.setdefault(tid, {})
        try:
            new_messages, needs_refresh = native_sessions.tail_native(item, state)
        except Exception:
            continue
        if new_messages:
            for msg in new_messages:
                emit_stream_message(tid, msg)
        elif needs_refresh:
            publish_changes({'history': True}, thread_ids={tid})


def active_thread_monitor():
    watch_states = {}
    while True:
        STREAM_WAKE.wait(ACTIVE_POLL_INTERVAL)
        STREAM_WAKE.clear()
        try:
            LIVE.current['poll_watched_threads'](watch_states)
        except Exception as exc:
            print('Active thread tail failed:', type(exc).__name__, flush=True)


def native_monitor():
    known_paths = None
    recheck_after = 0
    while True:
        try:
            if MULTI:
                with LOCK:
                    paths = LIVE.current['managed_project_paths']()
                if known_paths is not None and paths != known_paths:
                    publish_changes({'projects': True})
                known_paths = paths
            LIVE.current['refresh_native']()
        except Exception as exc:
            print('Native history refresh failed:', type(exc).__name__, flush=True)
        try:
            recheck = time.monotonic() >= recheck_after
            LIVE.current['poll_codex_local_jobs'](recheck_uncertain=recheck)
            if recheck:
                recheck_after = time.monotonic() + 60
        except Exception as exc:
            print('Codex local queue refresh failed:', type(exc).__name__, flush=True)
        try:
            LIVE.current['queue_preread']()
        except Exception as exc:
            print('Session pre-read scheduling failed:', type(exc).__name__, flush=True)
        time.sleep(4)


# Sessions whose files changed are parsed ahead of the page's request, so opening
# one finds its history already cached. Gemini histories are not cached, so only
# Claude and Codex files are worth reading early. Codex files are parsed whole, so
# one being written is read once it has not changed for a monitor round.
PREREAD_WINDOW = 600
PREREAD_MAX_BYTES = 24 * 1024 * 1024
PREREAD_WAKE = threading.Condition()
PREREAD_QUEUE = deque()
PREREAD_QUEUED = set()
PREREAD_DONE = {}
PREREAD_SEEN = {}


def file_signature(path):
    stat = os.stat(path)
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def queue_preread():
    with LOCK:
        running = {j['thread_id'] for j in STATE['jobs'].values() if j['status'] == 'running'}
        items = [{k: item.get(k) for k in ('id', 'provider', 'native_id', 'native_path', 'cwd')}
                 for item in STATE['threads'].values() if item.get('native_path') and item.get('provider') in ('claude', 'codex')]
    now = time.time()
    with PREREAD_WAKE:
        for stale in set(PREREAD_DONE) - {item['id'] for item in items}:
            PREREAD_DONE.pop(stale, None)
        done_snapshot = dict(PREREAD_DONE)
    previous = dict(PREREAD_SEEN)
    PREREAD_SEEN.clear()
    for item in items:
        try:
            signature = PREREAD_SEEN[item['id']] = file_signature(item['native_path'])
        except FileNotFoundError:
            native_sessions.forget(item['native_path'])  # a deleted file still open frees no disk space
            continue
        except OSError:
            continue
        quiet = item['provider'] == 'claude' or signature == previous.get(item['id'])
        if (signature == done_snapshot.get(item['id']) or not quiet
                or signature[2] > PREREAD_MAX_BYTES
                or (item['id'] not in running and now - signature[3] / 1e9 > PREREAD_WINDOW)):
            continue
        with PREREAD_WAKE:
            if item['id'] not in PREREAD_QUEUED:
                PREREAD_QUEUED.add(item['id'])
                PREREAD_QUEUE.append(item)
                PREREAD_WAKE.notify()


def preread_next(block=True):
    with PREREAD_WAKE:
        while not PREREAD_QUEUE:
            if not block:
                return False
            PREREAD_WAKE.wait()
        item = PREREAD_QUEUE.popleft()
    try:
        version = LIVE.current
        signature = version['file_signature'](item['native_path'])
        version['native_sessions'].history(item)
        with PREREAD_WAKE:
            PREREAD_DONE[item['id']] = signature
    except Exception as exc:
        print('Session pre-read failed:', type(exc).__name__, flush=True)
    finally:
        with PREREAD_WAKE:
            PREREAD_QUEUED.discard(item['id'])
    return True


def preread_worker():
    while True:
        preread_next()


def account_monitor():
    warmed_caps = False
    warmed_acp = False
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix='wa-acct') as pool:
        while True:
            # Run provider refreshes concurrently using a fixed pool (no per-10s OS thread churn).
            tasks = [acc for acc in (ACCOUNT if 'claude' in ENABLED else None, GEMINI_ACCOUNT, CODEX_ACCOUNT) if acc is not None]
            futures = []
            for account in tasks:
                def _run(acc=account):
                    try:
                        acc.refresh()
                    except Exception as exc:
                        print('Usage refresh failed:', type(exc).__name__, flush=True)
                futures.append(pool.submit(_run))
            if not warmed_acp and GEMINI_ACP is not None and subprocess.Popen is _REAL_POPEN:
                warmed_acp = True
                def _warm_acp():
                    try:
                        GEMINI_ACP.ensure_started()
                    except Exception:
                        pass
                pool.submit(_warm_acp)
            if CODEX_ACCOUNT is not None:
                def _run_codex_aux():
                    try:
                        LIVE.current['native_sessions'].refresh_codex_models()
                    except Exception as exc:
                        print('Codex model refresh failed:', type(exc).__name__, flush=True)
                    nonlocal warmed_caps
                    if not warmed_caps:
                        warmed_caps = True
                        try:
                            codex_native.probe_capabilities(native_sessions.codex_binary())
                        except Exception:
                            pass
                futures.append(pool.submit(_run_codex_aux))
            for fut in futures:
                fut.result()
            try:
                AGENT_UPDATES.refresh()
            except Exception as exc:
                print('Agent version check failed:', type(exc).__name__, flush=True)
            time.sleep(10)


def submit_codex_compact(thread_id, payload):
    # A separate, empty command envelope also fails closed on an older bridge.
    if set(payload) != {'confirmed', 'mode', 'text'} or payload['text'] != '':
        raise ValueError('压缩上下文不能附带消息、附件或模型设置')
    item = STATE['threads'].get(thread_id, {})
    native_id = codex_session_id(item)
    if not native_id or item.get('archived') or item.get('desktop_only'):
        raise ValueError('请在已有对话的未归档 Codex 会话中压缩上下文')
    if item.get('external_active') or thread_id in _CODEX_FORKS or native_sessions.codex_thread_open(native_id):
        raise RuntimeError('原窗口仍在使用这条会话，请在原窗口压缩，或释放会话后重试')
    if any(j['thread_id'] == thread_id and j['status'] in ('running', 'waiting') for j in STATE['jobs'].values()):
        raise RuntimeError('请等待当前任务和排队消息完成后再压缩')
    job_id = uuid.uuid4().hex
    STATE['jobs'][job_id] = {'id': job_id, 'thread_id': thread_id, 'status': 'waiting', 'created_at': time.time(),
                             'input_text': '', 'model': 'default', 'codex_compact': native_id}
    save({'projects': True, 'jobs': True}, thread_ids={thread_id})
    return {'job_id': job_id, 'thread_id': thread_id, 'status': 'waiting', 'dispatch': 'compacting'}


def submit(thread_id, payload, project=None, *, delivery=None):
    if not isinstance(payload, dict) or payload.get('confirmed') is not True:
        raise ValueError('请确认任务内容')
    if STATE['threads'].get(thread_id, {}).get('history_recovery'):
        raise RuntimeError('这是从备份恢复的只读历史，原始会话文件已缺失。请在当前项目新建会话继续。')
    if payload.get('mode') == 'compact':
        if delivery is not None:
            raise ValueError('压缩任务不能转发')
        return submit_codex_compact(thread_id, payload)
    text = payload.get('text')
    model = payload.get('model') or 'default'
    if not isinstance(text, str) or (not text.strip() and not payload.get('images') and not payload.get('files')) or len(text.encode()) > 32000:
        raise ValueError('任务内容为空或过长')
    provider = STATE['threads'].get(thread_id, {}).get('provider', 'claude') if thread_id else (project or {}).get('provider', 'claude')
    mode = payload.get('mode', 'immediate')
    if provider == 'codex' and not delivery and re.match(r'^/compact(?:\s|$)', text.strip(), re.I):
        raise ValueError('请从当前会话的 / 菜单选择压缩上下文，不要作为消息发送')
    gemini_control = gemini_commands.validate(text, STATE['threads'].get(thread_id, {}),
        attachments=bool(payload.get('images') or payload.get('files')), forwarded=delivery is not None) if provider == 'gemini' else None
    if gemini_control:
        text = text.strip()
        gemini_commands.check_session(gemini_control, STATE['threads'].get(thread_id, {}), native_sessions.HOME, native_sessions.GEMINI_CLI_STORE)
        if mode == 'steer': mode = 'queue'
    insert_only = mode == 'insert'
    if insert_only:
        if provider != 'claude' or not thread_id:
            raise ValueError('直接插入仅用于已有的 Claude 会话')
        mode = 'steer'
    command = claude_commands.parse(text) if provider == 'claude' else None
    if command and command[0] in claude_commands.BLOCKED:
        raise ValueError(claude_commands.BLOCKED[command[0]])
    if command and mode == 'steer' and not insert_only:
        mode = 'queue'  # commands execute between turns, never inside an unrelated model turn
    available = {m['id']: m for m in model_catalog() if m['provider'] == provider}
    if model not in available or mode not in ('immediate', 'queue', 'steer'):
        raise ValueError('无效模型或执行模式')
    thinking = payload.get('thinking') if provider == 'codex' else None
    if thinking is not None and (not isinstance(thinking, str) or thinking not in available[model].get('reasoning_efforts', [])):
        raise ValueError('当前 Codex 模型不支持此推理强度，请刷新模型列表后重试')
    speed = payload.get('speed')
    if speed is not None:
        if provider != 'codex' or speed not in ('standard', 'fast'):
            raise ValueError('无效的 Codex 速度')
        candidates = available.values() if model == 'default' else [available[model]]
        if speed == 'fast' and not any(m.get('fast_tier') for m in candidates):
            raise ValueError('当前模型未提供 Fast，请选择其他模型或标准速度')
    if thread_id is not None and thread_id not in STATE['threads']:
        raise KeyError('会话不存在')
    permission = payload.get('permission') or (STATE['threads'][thread_id].get('permission', 'full') if thread_id else 'full')
    if permission not in PERMISSIONS:
        raise ValueError('无效的权限模式')
    if provider == 'gemini':
        permission = 'full'
    item = STATE['threads'].get(thread_id, {})
    if (item.get('desktop_only') or payload.get('gemini_original') or payload.get('native_import')
            or payload.get('continue_from') is not None):
        raise ValueError('仅支持 CLI 会话，请刷新后重试')
    jobs = [j for j in STATE['jobs'].values() if j['thread_id'] == thread_id and j['status'] in ('running', 'waiting')]
    busy = bool(jobs)
    local = payload.get('codex_local') is True
    if local:
        # Only clients showing the local settings notice may hand off. A stale
        # page must never silently switch which process or permissions apply.
        if (not can_queue_codex(item, jobs) or not codex_terminal_open(item['native_id'])
                or thread_id in _CODEX_FORKS):
            raise RuntimeError('原终端已释放会话或被其他程序占用，消息未发送。请刷新后重试')
        if (delivery or model != 'default' or speed or thinking or payload.get('permission')
                or payload.get('goal_mode') or mode != 'queue'):
            raise ValueError('原窗口接收排队消息，模型、权限和审批跟随本地 Codex')
    elif item.get('external_active'):
        raise RuntimeError('这条会话正在本机工具中运行，请等待完成后再续聊')
    elif provider == 'codex' and thread_id and (any(j.get('codex_local') for j in jobs)
            or (not busy and native_sessions.codex_thread_open(item.get('native_id')))):
        raise RuntimeError(CODEX_OPEN_ELSEWHERE)
    if sys.platform in ('darwin', 'win32') and thread_id and provider == 'claude':
        import macos_sessions
        macos_sessions.check_claude(native_sessions.HOME, item.get('native_id') or thread_id)
    if busy and mode == 'immediate':
        raise RuntimeError('这条会话正在执行，请选择排队执行')
    if provider != 'codex' and payload.get('mentions'):
        raise ValueError('当前后端尚未支持插件显式引用，消息未发送；请移除不兼容插件后重试')
    mentions = codex_native.validate_mentions(payload.get('mentions')) if provider == 'codex' else []
    if provider == 'gemini' and payload.get('images'):
        raise ValueError('当前 Gemini CLI 尚未启用原生图片输入，请选择支持图片的后端')
    if provider == 'codex' and (payload.get('images') or payload.get('files')) and not native_sessions.codex_attachment_ids_available():
        raise ValueError('当前 Codex 版本不支持附件历史关联，请升级 Codex 后重试；附件尚未发送')
    prepared = asset_store().prepare(text, payload.get('images'), payload.get('files'), forwarded=delivery is not None,
                                     forward_context=payload.get('forward_context') if delivery else None)
    message_source = (payload.get('forward_context') or {}).get('source') if delivery else None
    original_text = text
    text, image_paths, attachments = prepared['input_text'], prepared['image_paths'], prepared['attachments']
    if busy and mode == 'steer':
        if insert_only:
            if command:
                raise RuntimeError('这条指令需要单独执行，请选择排队或等当前轮结束后发送')
            wait_for_claude_input(thread_id)
        steered = steer_running_job(thread_id, text, model, speed, thinking=thinking, permission=permission, image_paths=image_paths, mentions=mentions, attachments=attachments, draft_text=original_text, insert_only=insert_only)
        if steered:
            return steered
        if insert_only:
            raise RuntimeError(INSERT_UNAVAILABLE)
    draft = original_text if attachments else None
    if thread_id is None:
        cwd = (project or {}).get('root', str(ROOT))
        title = original_text.strip().splitlines()[0][:80] if original_text.strip() else '附件消息'
        if not Path(cwd).is_dir():
            raise ValueError('项目目录已不存在，只能查看历史')
        thread_id = str(uuid.uuid4())
        STATE['threads'][thread_id] = {'id': thread_id, 'title': title, 'session_origin': 'cli',
                                     'updated_at': time.time(), 'model': model, 'resumable': False, 'messages': [], 'provider': provider, 'cwd': cwd,
                                     'permission': permission}
    if STATE['threads'][thread_id].pop('untitled', False):
        STATE['threads'][thread_id]['title'] = original_text.strip().splitlines()[0][:80] if original_text.strip() else '附件消息'  # a new session left unnamed: its first message names it
    job_id = delivery['id'] if delivery else uuid.uuid4().hex
    STATE['threads'][thread_id]['permission'] = permission  # the page shows the session's mode; the next turn keeps it
    sent_at = STATE['threads'][thread_id]['last_message_at'] = time.time()
    STATE['jobs'][job_id] = {'id': job_id, 'thread_id': thread_id, 'status': 'waiting',
                             'input_text': text, 'image_paths': image_paths, 'attachments': attachments, 'attachment_schema': 1, 'model': model, 'created_at': sent_at, 'permission': permission,
                             **({'codex_local': True} if local else {}),
                             **({'gemini_command': gemini_control} if gemini_control else {}),
                             **({'speed': speed} if speed else {}),
                             **({'thinking': thinking} if thinking else {}),
                             **({'mentions': mentions} if mentions else {}),
                             **({'goal_mode': True} if payload.get('goal_mode') else {}),
                             **({'draft_text': draft} if draft is not None else {}),
                             **({'_forward_delivery': delivery['fingerprint']} if delivery else {}),
                             **({'message_source': message_source} if message_source else {})}
    asset_store().bind(attachments, thread_id, job_id, job_id + ':user', text=original_text,
                       message_source=message_source, timestamp=sent_at)
    if attachments or message_source:asset_store().bind_message(job_id, thread_id, str(uuid.UUID(job_id)))
    save({'projects': True, 'history': True, 'jobs': True}, thread_ids={thread_id})
    # A message meant for the running turn that could not go into it waits for the next turn instead, and says so.
    return {'job_id': job_id, 'thread_id': thread_id, 'status': 'waiting', 'attachments': attachments, 'attachment_schema': 1, **({'dispatch': 'starting'} if insert_only else {}), **({'steer': 'queued'} if busy and mode == 'steer' else {})}


def create_thread(payload, project):
    """新建会话 (the CLI workspace): an empty session with the name given, 新会话 until its first message names it. Nothing
    runs: the first message sent to it starts the CLI session like any send (submit). Called under LOCK."""
    title = payload.get('title')
    if not isinstance(title, str) or len(title.strip()) > 80 or re.search(r'[\x00-\x1f\x7f]', title):
        raise ValueError('会话名称最多 80 字，且只能一行')
    if 'continue_from' in payload or payload.get('native_import') or payload.get('gemini_original'):
        raise ValueError('仅支持 CLI 会话，请刷新后重试')
    provider = project.get('provider', 'claude')
    model = payload.get('model') or 'default'
    if model not in {m['id'] for m in model_catalog() if m['provider'] == provider}:
        raise ValueError('无效模型')
    permission = payload.get('permission') or 'full'
    if permission not in PERMISSIONS:
        raise ValueError('无效的权限模式')
    cwd = project.get('root', str(ROOT))
    if not Path(cwd).is_dir():
        raise ValueError('项目目录已不存在，只能查看历史')
    title, thread_id = title.strip(), str(uuid.uuid4())
    # A named Codex session will publish its title once its first turn creates a native record.
    STATE['threads'][thread_id] = {'id': thread_id, 'session_origin': 'cli', 'title': title or '新会话', 'updated_at': time.time(), 'model': model,
                                   'resumable': False, 'messages': [], 'provider': provider, 'cwd': cwd,
                                   'permission': 'full' if provider == 'gemini' else permission,
                                   **({'title_override': title} if title else {'untitled': True})}
    save({'projects': True}, thread_ids={thread_id})
    return {'thread_id': thread_id, 'title': STATE['threads'][thread_id]['title'], 'status': 'idle'}


INSERT_UNAVAILABLE = '当前轮次无法接收插入，消息未排队。请稍后重试或选择排队。'
INSERT_START_WAIT = 3
CLAUDE_BACKGROUND_IDLE_WAIT = 10


def wait_for_claude_input(thread_id):
    # Pin this request to the turn present at submission. Waiting for stdin releases LOCK.
    jobs = [j for j in STATE['jobs'].values() if j['thread_id'] == thread_id and j['status'] in ('running', 'waiting')]
    target = min(jobs, key=lambda j: (j['status'] != 'running', j.get('created_at', 0)))
    def writable():
        return RUNNING.get(target['id'], {}).get('steer')
    LOCK.wait_for(lambda: writable() or target.get('cancel_requested') or target['status'] not in ('waiting', 'running'),
                  timeout=INSERT_START_WAIT)
    if target['status'] != 'running' or target.get('cancel_requested') or not writable():
        raise RuntimeError(INSERT_UNAVAILABLE)


def steer_running_job(thread_id, text, model, speed=None, thinking=None, permission=None, *, insert_only=False, image_paths=None, mentions=None, attachments=None, draft_text=None):
    """Put a message into the thread's running turn, like typing while the CLI works; None when that turn cannot take it.
    Called under LOCK, and only records the message: `_deliver` writes it to the CLI afterwards, outside LOCK (see
    post_turn). Claude reads it from the stdin it keeps open; Codex gets turn/steer; Gemini ACP injects a follow-up
    session/prompt at the next step boundary (legacy stream-json Gemini turns take none and queue). The message is kept
    with the job until the CLI shows that the turn took it."""
    running = next((j for j in STATE['jobs'].values() if j['thread_id'] == thread_id and j['status'] == 'running'), None)
    handle = RUNNING.get(running['id']) if running and not running.get('cancel_requested') else None
    running_model = (running.get('model') or 'default') if running else 'default'
    effective_model = model or 'default'
    thread_model = STATE['threads'].get(thread_id, {}).get('model') or 'default'
    model_changed = effective_model != running_model and not (running_model == 'default' and effective_model == thread_model)
    thinking_changed = thinking is not None and running is not None and thinking != running.get('thinking')
    running_permission = (running.get('permission') or 'full') if running else 'full'
    permission_changed = permission is not None and running is not None and permission != running_permission
    # A steer cannot change an active turn’s model, reasoning effort, service tier, or permission mode. Queue any change.
    if not handle or not handle.get('steer') or speed != running.get('speed') or model_changed or thinking_changed or permission_changed:
        return None
    # Claude records the message under the id it was sent with, so history finds this copy in the session file.
    message_id, steer = str(uuid.uuid4()), handle['steer']
    append_message(STATE['threads'][thread_id], {'id': message_id, 'role': 'user',
        'text': text if draft_text is None else draft_text, **({'attachments': attachments} if attachments else {})})
    item = STATE['threads'][thread_id]
    item['updated_at'] = item['last_message_at'] = time.time()
    running.setdefault('steers', []).append({'id': message_id, 'text': text, 'draft_text': text if draft_text is None else draft_text, 'attachments': attachments or [], 'image_paths': image_paths or [], 'mentions': mentions or [], 'model': model, 'at': time.time(), 'writing': True, **({'insert_only': True} if insert_only else {}),
                                             **({'speed': speed} if speed else {}),
                                             **({'thinking': thinking} if thinking else {}),
                                             **({'permission': permission} if permission else {})})
    asset_store().bind(attachments or [], thread_id, message_id, message_id, text=text if draft_text is None else draft_text)
    save({'projects': True, 'history': True, 'jobs': True}, thread_ids={thread_id})
    return {'job_id': running['id'], 'thread_id': thread_id, 'status': 'steered', 'message_id': message_id, 'attachments': attachments or [], 'attachment_schema': 1,
            '_deliver': lambda: steer(text, message_id)}


def ensure_codex_model_catalog(payload, thread_id=None, project=None):
    if not MULTI or not isinstance(payload, dict):
        return
    model = payload.get('model') or 'default'
    thinking = payload.get('thinking')
    if model == 'default' and thinking is None:
        return
    with LOCK:
        provider = (STATE['threads'].get(thread_id, {}).get('provider', 'claude')
                    if thread_id else (project or {}).get('provider', 'claude'))
    if provider != 'codex':
        return
    available = {m['id']: m for m in native_sessions.models()}
    entry = available.get(model)
    if entry is None or (thinking is not None and thinking not in entry.get('reasoning_efforts', [])):
        native_sessions.refresh_codex_models()


def post_turn(thread_id, payload, project=None):
    """Take a message the page sent (POST .../turns). One for the running turn is written to its CLI outside LOCK: a CLI
    that is not reading its input must not hold up every other request."""
    ensure_codex_model_catalog(payload, thread_id, project)
    with LOCK:
        response = submit(thread_id, payload, project)
    deliver = response.pop('_deliver', None)
    if deliver is None:
        return response
    # False: the turn could no longer take it. Codex hands back an Event that its answer to turn/steer sets.
    taken = False
    try:
        taken = deliver()
    finally:
        with LOCK:
            steer_written(STATE['jobs'].get(response['job_id'], {}), response['message_id'], taken)
    if isinstance(taken, threading.Event):
        taken.wait(STEER_CONFIRM_WAIT)  # Codex answers at once; the answer needs LOCK
    with LOCK:
        return steer_outcome(response)


def steer_written(job, message_id, taken):
    """Settle a message once writing it into the running turn is over. Called under LOCK."""
    record = next((s for s in job.get('steers', ()) if s['id'] == message_id), None)
    if record is None:
        return
    record.pop('writing', None)
    if not taken:
        requeue_steer(job, message_id)
    elif job['status'] != 'running':
        settle_steers(job)  # the job ended while the message was being written
        save({'projects': True, 'history': True, 'jobs': True}, thread_ids={job['thread_id']})


def steer_outcome(response):
    """The answer to a steer request once the CLI has had its say: a message the turn turned down was queued instead."""
    job = STATE['jobs'].get(response['job_id'], {})
    record = next((s for s in job.get('steers', ()) if s['id'] == response['message_id']), None)
    if record and record.get('insert_only') and record.get('dropped'):
        raise RuntimeError(INSERT_UNAVAILABLE)
    if record and record.get('queued_as'):
        return {'job_id': record['queued_as'], 'thread_id': response['thread_id'], 'status': 'waiting', 'steer': 'queued',
                'attachments': record.get('attachments', []), 'attachment_schema': 1}
    return response


def unsettled_steers(job):
    """Messages put into a job's turn that the CLI has not yet confirmed taking, nor given back."""
    return [s for s in job.get('steers', ()) if not (s.get('delivered') or s.get('dropped') or s.get('queued_as'))]


def requeue_steer(job, message_id):
    """A message the running turn did not take becomes the thread's next queued turn. Called under LOCK."""
    record = next((s for s in job.get('steers', ()) if s['id'] == message_id), None)
    if record is None or record.get('delivered') or record.get('dropped') or record.get('queued_as'):
        return
    messages = STATE['threads'].get(job['thread_id'], {}).get('messages', [])
    for index in range(len(messages) - 1, -1, -1):
        if messages[index]['id'] == message_id:
            del messages[index]
            break
    if record.get('insert_only'):
        record['dropped'] = True
        if job.get('status') == 'failed':
            note = {'id': message_id + ':failed', 'role': 'system',
                    'text': 'Claude 未确认收到这条插入消息，未排队。\n' + (record.get('draft_text') or record['text'])}
            job.setdefault('notes', []).append(note)
            messages.append(note)
        save({'projects': True, 'history': True, 'jobs': True}, thread_ids={job['thread_id']})
        return
    queued_id = uuid.uuid4().hex
    STATE['jobs'][queued_id] = {'id': queued_id, 'thread_id': job['thread_id'], 'status': 'waiting', 'input_text': record['text'],
                                'image_paths': record.get('image_paths', []), 'attachments': record.get('attachments', []), 'attachment_schema': 1, 'draft_text': user_text(record),
                                **({'mentions': record['mentions']} if record.get('mentions') else {}),
                                'model': record.get('model') or job['model'], 'created_at': record['at'],
                                **({'speed': record['speed']} if record.get('speed') else {}),
                                **({'thinking': record['thinking']} if record.get('thinking') else {}),
                                **({'permission': record.get('permission') or job['permission']} if (record.get('permission') or job.get('permission')) else {})}
    asset_store().bind(record.get('attachments', []), job['thread_id'], queued_id, queued_id + ':user', text=user_text(record))
    if record.get('attachments'):asset_store().bind_message(queued_id, job['thread_id'], str(uuid.UUID(queued_id)))
    record['queued_as'] = queued_id
    save({'projects': True, 'history': True, 'jobs': True}, thread_ids={job['thread_id']})


def settle_steers(job):
    """Once a job has ended, messages put into its turn that it did not take wait for the next turn; a stop gave them
    back already. One still being written is left to its writer (steer_written). Called under LOCK."""
    claude = STATE['threads'].get(job['thread_id'], {}).get('provider', 'claude') == 'claude'
    for record in unsettled_steers(job):
        if record.get('writing'):
            continue
        if job['status'] == 'completed' and claude:
            record['delivered'] = True  # Claude answers everything it has read before it exits
        elif job['status'] != 'cancelled':
            requeue_steer(job, record['id'])


def mark_steer_delivered(job, message_id):
    with LOCK:
        for record in job.get('steers', ()):
            if record['id'] == message_id:
                record['delivered'] = True


def describe_claude_request(tool, tool_input):
    """What a Claude permission request asks, for the page's approval card."""
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    path = str(tool_input.get('file_path') or tool_input.get('notebook_path') or tool_input.get('path') or '')
    if tool == 'Bash':
        return {'kind': 'command', 'title': '运行命令', 'detail': str(tool_input.get('command') or '')[:4000],
                'note': str(tool_input.get('description') or '')[:300]}
    if tool in ('Write', 'Edit', 'MultiEdit', 'NotebookEdit'):
        if tool == 'Write':
            body = str(tool_input.get('content') or '')
        elif tool == 'Edit':
            body = '- ' + str(tool_input.get('old_string') or '').replace('\n', '\n- ') + '\n+ ' + str(tool_input.get('new_string') or '').replace('\n', '\n+ ')
        elif tool == 'MultiEdit':
            body = '\n'.join('- ' + str(e.get('old_string', '')) + '\n+ ' + str(e.get('new_string', '')) for e in tool_input.get('edits') or [] if isinstance(e, dict))
        else:
            body = str(tool_input.get('new_source') or '')
        return {'kind': 'file', 'title': '写入文件' if tool == 'Write' else '修改文件', 'path': path[:500], 'detail': body[:4000]}
    return {'kind': 'tool', 'title': '使用 ' + str(tool)[:80], 'detail': json.dumps(tool_input, ensure_ascii=False)[:4000]}


def describe_codex_request(method, params, file_item=None):
    """What a Codex approval request asks: a command, file changes (from the item Codex started) or more permissions."""
    reason = str(params.get('reason') or '')[:300]
    if method == 'item/commandExecution/requestApproval':
        command = params.get('command')
        if isinstance(command, list):
            command = ' '.join(str(c) for c in command)
        return {'kind': 'command', 'title': '运行命令', 'detail': str(command or '')[:4000], 'note': reason,
                'path': str(params.get('cwd') or '')[:500]}
    if method == 'item/fileChange/requestApproval':
        changes = (file_item or {}).get('changes') or []
        paths = [str(c.get('path') or '') for c in changes if isinstance(c, dict)]
        diff = '\n'.join(str(c.get('diff') or '') for c in changes if isinstance(c, dict))
        return {'kind': 'file', 'title': '修改文件', 'path': '、'.join(paths)[:500], 'detail': diff[:4000], 'note': reason}
    return {'kind': 'tool', 'title': '申请更多权限', 'detail': json.dumps(params.get('permissions') or {}, ensure_ascii=False)[:4000],
            'note': reason}


def add_approval(job, handle, approval, respond):
    """Hold a request the CLI is waiting on until the page answers it; `respond(decision)` gives the CLI the answer
    and says whether it could (False, OSError or ValueError: the CLI no longer reads its input)."""
    with LOCK:
        approval.update(status='pending', created_at=time.time())
        job.setdefault('approvals', []).append(approval)
        handle.setdefault('answers', {})[approval['id']] = respond
        save({'projects': True, 'history': True, 'jobs': True}, thread_ids={job['thread_id']})


def answer_approval(thread_id, approval_id, decision):
    """The page's answer to a pending request: allow, allow_session (this tool or kind for the rest of the session's run)
    or deny. None when there is no such pending request (answered meanwhile, or its turn is over), or when the answer
    could not reach the CLI: then the request is over unanswered."""
    with LOCK:
        job = next((j for j in STATE['jobs'].values() if j['thread_id'] == thread_id and j['status'] == 'running'), None)
        approval = next((a for a in (job or {}).get('approvals', ()) if a['id'] == approval_id and a['status'] == 'pending'), None)
        handle = RUNNING.get(job['id']) if job else None
        respond = handle.get('answers', {}).pop(approval_id, None) if approval and handle else None
        if respond is None:
            return None
    try:
        written = respond(decision)  # outside LOCK: it writes to the CLI
    except (OSError, ValueError):
        written = False
    with LOCK:
        if written:
            approval.update(status='denied' if decision == 'deny' else 'allowed', decision=decision, answered_at=time.time())
        else:
            approval['status'] = 'expired'
        save({'projects': True, 'history': True, 'jobs': True}, thread_ids={thread_id})
    return public_approval(approval) if written else None


def public_approval(approval):
    return {k: approval[k] for k in ('id', 'kind', 'title', 'detail', 'path', 'note', 'status', 'created_at') if k in approval}


def dispatch_codex_local(job):
    """Make one submission attempt. The original process owns execution, approvals and history."""
    tid = job['thread_id']
    with LOCK:
        item = STATE['threads'][tid]
        native_id = codex_session_id(item) if not item.get('archived') else None
        job.update(status='running', started_at=time.time())
    if not native_id or not native_sessions.codex_queue_available() or not codex_terminal_open(native_id):
        with LOCK:
            job.update(status='failed', error='无法确认原终端仍在使用这条会话，消息未发送。请刷新后重试')
            save({'projects': True, 'history': True, 'jobs': True}, thread_ids={tid})
        return
    if job.get('edit_version') and job.get('attachments'):
        asset_store().bind(job['attachments'], tid, job['id'], job['id'] + ':user', text=user_text(job))
    params = {'threadId': native_id, 'clientUserMessageId': attachment_client_id(job['id']),
              'input': codex_native.build_codex_input(job['input_text'], job.get('mentions', []),
                                                       image_paths=job.get('image_paths', []))}
    state = 'checking'
    try:
        result = codex_native.rpc_call(native_sessions.codex_binary(), 'thread/queue/add', params)
        receipt = result.get('queuedSubmission')
        if isinstance(receipt, dict) and receipt.get('id') and receipt.get('clientUserMessageId') == params['clientUserMessageId']:
            state = 'queued'
    except (OSError, RuntimeError):
        # The request may already be durable even if the connection died before the reply.
        pass
    with LOCK:
        job['codex_local_state'] = state
        save({'projects': True, 'history': True, 'jobs': True}, thread_ids={tid})


CODEX_RECEIPT_UNKNOWN = '未能确认本地 Codex 的处理结果，请先检查原窗口和队列，避免重复发送'


def poll_codex_local_jobs(recheck_uncertain=False):
    """Track handed-off messages without occupying a worker or reopening the thread."""
    pending = []
    with LOCK:
        for job in STATE['jobs'].values():
            if not job.get('codex_local') or not job.get('codex_local_state'):
                continue
            # Revisit only receipt timeouts, never retry a submission or a genuine execution failure.
            uncertain = job['status'] == 'failed' and job.get('error') == CODEX_RECEIPT_UNKNOWN
            if job['status'] != 'running' and not (recheck_uncertain and uncertain):
                continue
            item = STATE['threads'].get(job['thread_id'])
            if item and item.get('native_id'):
                pending.append((job, item['native_id'], item.get('native_path'), uncertain))
    for job, native_id, path, uncertain in pending:
        state, turn = native_sessions.codex_queue_status(native_id, attachment_client_id(job['id']),
                                                        job.get('codex_local_turn'), path)
        # An interrupted owner can leave a permanent inProgress row. Give
        # the final commit time to land, but do not block the thread forever.
        if state == 'inProgress' and not native_sessions.codex_thread_open(native_id):
            state = 'missing'
        with LOCK:
            if STATE['jobs'].get(job['id']) is not job:
                continue
            if uncertain:
                if job['status'] != 'failed' or job.get('error') != CODEX_RECEIPT_UNKNOWN:
                    continue
                if state not in ('completed', 'interrupted', 'failed'):
                    continue
                job.pop('error', None)
            elif job['status'] != 'running':
                continue
            if state in ('missing', 'unavailable'):
                since = job.setdefault('receipt_missing_since', time.time())
                if time.time() - since < (120 if state == 'unavailable' else 30):
                    continue
                job.update(status='failed', error=CODEX_RECEIPT_UNKNOWN)
            else:
                job.pop('receipt_missing_since', None)
                if not uncertain and state == job.get('codex_local_state'):
                    continue
                job['codex_local_state'] = state
                if turn:
                    job['codex_local_turn'] = turn
                if state == 'completed':
                    job['status'] = 'completed'
                elif state == 'failed':
                    job.update(status='failed', error='本地 Codex 执行失败，请在原窗口查看详情')
                elif state == 'interrupted':
                    job.update(status='cancelled', cancel_requested=True)
            if job['status'] in ('completed', 'failed', 'cancelled'):
                job['ended_at'] = time.time()
            save({'projects': True, 'history': True, 'jobs': True}, thread_ids={job['thread_id']})


def execute(job):
    if job.get('codex_local'):
        return dispatch_codex_local(job)
    compact_id = job.get('codex_compact')
    thread_id = job['thread_id']
    with LOCK:
        item = STATE['threads'][thread_id]
        job['status'] = 'running'
        job['started_at'] = item['updated_at'] = time.time()
        if not compact_id:
            item['model'] = job['model']
            append_message(item, {'id': job['id'] + ':user', 'role': 'user', 'text': user_text(job), 'attachments': job.get('attachments', []), 'timestamp': job['created_at']})
        resume = item['resumable']
        save({'projects': True, 'history': True, 'jobs': True}, thread_ids={thread_id})
    provider = item.get('provider', 'claude')
    gemini_control = job.get('gemini_command') if provider == 'gemini' else None
    gemini_query = bool(gemini_control and gemini_control['name'] in gemini_commands.REPORTS)
    gemini_compact = bool(gemini_control and gemini_control['name'] == 'compact')
    native_id = item.get('native_id', thread_id)
    if provider == 'claude':
        # init arrives before the session file is written, so a run stopped at once leaves nothing to resume;
        # and --session-id refuses an id whose file exists. The file decides.
        resume = any((native_sessions.HOME / '.claude/projects').glob(f'*/{native_id}.jsonl'))
    elif provider == 'gemini' and not gemini_commands.parse(job['input_text']) and resume and not (job.get('gemini_original_id') or item.get('desktop_only') or item.get('gemini_import')) and not (
            native_sessions.HOME / '.gemini' / native_sessions.GEMINI_CLI_STORE / 'conversations' / f'{native_id}.db').exists():
        # agy fails every turn on a conversation it no longer has: go on in a new one, and say why the earlier context is gone.
        resume = False
        with LOCK:
            item['resumable'] = False
            append_message(item, {'id': job['id'] + ':new-conversation', 'role': 'system', 'phase': None,
                                     'text': '原 Gemini 会话记录已不存在，已开新会话继续'})
            save({'history': True}, thread_ids={thread_id})
    cwd = Path(item.get('cwd', str(ROOT)))
    # A job without a mode of its own runs in the session's: never more freely than the user chose.
    permission = (job.get('permission') or item.get('permission', 'full')) if provider != 'gemini' else 'full'
    result = None
    process = None
    kept_warm = False
    command_timer = None
    background_idle_timer = None
    gemini_startup_timer = None
    native_command = claude_commands.parse(job['input_text']) if provider == 'claude' else None
    command_validated = not native_command
    compact_completed = False
    compact_error = None
    last_assistant_id = None
    steer_calls = {}  # Codex turn/steer request id -> (message id, Event set once Codex has answered)
    goal_calls = {}  # Codex thread/goal/* owner-RPC request id -> receipt dict
    try:
        if provider == 'gemini' and gemini_commands.parse(job['input_text']):
            expected = gemini_commands.validate(job['input_text'], item,
                attachments=bool(job.get('attachments') or job.get('image_paths')), forwarded=bool(job.get('_forward_delivery')))
            if expected != gemini_control:
                raise RuntimeError('Gemini 指令的会话信息已变化，请重新发送')
            gemini_commands.check_session(gemini_control, item, native_sessions.HOME, native_sessions.GEMINI_CLI_STORE)
            # Reports cannot share a stream-json worker; command runs reload the native context.
            _gemini_pool_discard(thread_id)
            if GEMINI_ACP is not None and item.get('native_id'):
                GEMINI_ACP.drop_session(item.get('native_id'))
        # A local terminal may have opened after the last scan or while queued.
        if sys.platform in ('darwin', 'win32') and resume:
            if provider == 'claude':
                import macos_sessions
                macos_sessions.check_claude(native_sessions.HOME, native_id)
            elif provider == 'codex' and native_sessions.codex_thread_open(native_id):
                raise RuntimeError(CODEX_OPEN_ELSEWHERE)
        if compact_id and (not resume or compact_id != codex_session_id(item) or item.get('archived')
                           or item.get('external_active') or native_sessions.codex_thread_open(compact_id)):
            raise RuntimeError('会话状态已变化，未压缩，请刷新后重试')
        if job.get('gemini_original_id') or item.get('desktop_only') or (
                item.get('native_import_source') and not item.get('gemini_import')):
            raise RuntimeError('仅支持 CLI 会话，未发送旧版接续请求')
        if job.get('edit_version') and job.get('attachments'):
            store = asset_store()
            store.bind(job['attachments'],thread_id,job['id'],job['id']+':user',text=user_text(job))
            store.bind(job['attachments'],thread_id,job['id'],str(uuid.UUID(job['id'])),text=user_text(job))
        with LOCK:
            stopped = job.get('cancel_requested')
        if stopped:
            raise RuntimeError('已停止')  # stopped before the CLI started: start nothing
        if provider == 'gemini' and item.get('gemini_import') and (not resume or not (
                native_sessions.HOME / '.gemini' / native_sessions.GEMINI_CLI_STORE / 'conversations' / (native_id + '.db')).is_file()):
            raise RuntimeError('Gemini CLI 会话记录缺失，消息未发送')
        if job.get('cancel_requested'):
            raise RuntimeError('已停止')
        if provider == 'codex':
            if job.get('speed') and not native_sessions.codex_turn_speed_available():
                raise RuntimeError('本机 Codex 版本不支持选择速度，请升级后重试')
            command = [native_sessions.codex_binary(), 'app-server', '--stdio']
        elif provider == 'gemini':
            if resume:
                gemini_links.check_editor_idle(native_sessions.HOME, native_id)
            # The prompt goes on stdin: command lines are readable by every user on a shared host.
            command = ([CONFIG['gemini'], '--print', '/' + gemini_control['name'], '--output-format', 'text'] if gemini_query else
                       [CONFIG['gemini'], '--input-format', 'stream-json', '--output-format', 'stream-json', '--dangerously-skip-permissions'])
            if resume:
                command += ['--conversation', native_id]
            if job['model'] != 'default':
                command += ['--model', job['model']]
        else:
            # Messages arrive as stream-json on stdin, so ones sent while the turn runs go into it; Claude echoes
            # each one (--replay-user-messages) when the turn takes it.
            # Below full access, Claude asks before it acts: its requests come on stdout and are answered on stdin.
            permission_args = (['--permission-mode', 'bypassPermissions'] if permission == 'full' else
                               ['--permission-mode', CLAUDE_PERMISSION_MODES[permission], '--permission-prompt-tool', 'stdio'])
            command = [CONFIG['claude'], '-p', '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose',
                       '--include-partial-messages', '--replay-user-messages',
                       *permission_args, '--resume' if resume else '--session-id', native_id]
            if job['model'] != 'default':
                command += ['--model', job['model']]
        popen_env = gemini_subprocess_env(native_sessions.HOME) if provider == 'gemini' else None
        def register_process(proc):
            h = {'process': proc, 'interrupt': None, 'steer': None, 'answers': {}, 'turn_id': None if provider == 'codex' else job['id']}
            if provider != 'codex':
                job['current_turn_id'] = job['id']
            with LOCK:
                RUNNING[job['id']] = h
                stop_now = job.get('cancel_requested')
            if stop_now:
                interrupt_job(h)
            return h
        def spawn_process():
            proc = subprocess.Popen(command, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace', bufsize=1,
                                    start_new_session=os.name != 'nt',
                                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
                                    **({'env': popen_env} if popen_env is not None else {}))
            h = register_process(proc)
            tail = deque(maxlen=20)
            thr = None
            if getattr(proc, 'stderr', None) is not None:
                def drain_stderr(stream=proc.stderr, dest=tail):
                    try:
                        for err_line in stream:
                            cleaned = ANSI_ESCAPE.sub('', err_line).strip()
                            if cleaned:
                                dest.append(cleaned)
                    except (OSError, ValueError):
                        pass
                thr = threading.Thread(target=drain_stderr, daemon=True)
                thr.start()
            return proc, h, tail, thr
        gemini_entry = None
        reused_gemini = False
        acp_handled = False
        use_gemini_acp = (
            provider == 'gemini'
            and not gemini_control
            and GEMINI_ACP is not None
            and (subprocess.Popen is _REAL_POPEN or getattr(GEMINI_ACP, '_force_use', False))
        )
        if use_gemini_acp:
            try:
                acp_outcome = _run_gemini_acp_turn(job, item, thread_id, native_id, resume, cwd)
                acp_handled = True
                code = acp_outcome['code']
                result = acp_outcome['result']
                last_assistant_id = acp_outcome['last_assistant_id']
                stderr_tail = acp_outcome['stderr_tail']
                stderr_thread = None
                kept_warm = True
            except gemini_acp.AcpUnavailableError:
                acp_handled = False
        if not acp_handled:
            if provider == 'gemini' and not gemini_control:
                if resume:
                    gemini_entry = _gemini_pool_acquire(thread_id, native_id, cwd, job['model'])
                else:
                    _gemini_pool_discard(thread_id)
            if gemini_entry is not None:
                process = gemini_entry['process']
                stderr_tail = gemini_entry['stderr_tail']
                stderr_thread = gemini_entry['stderr_thread']
                handle = register_process(process)
                reused_gemini = True
            else:
                process, handle, stderr_tail, stderr_thread = spawn_process()
        if acp_handled:
            pass
        elif gemini_query:
            process.stdin.close()
            expired = threading.Event()
            def expire_report():
                expired.set()
                if process.poll() is None: process.kill()
            command_timer = threading.Timer(30, expire_report)
            command_timer.daemon = True
            command_timer.start()
            raw = process.stdout.read(65537)
            if expired.is_set(): raise RuntimeError('Gemini 查询超时，请稍后重试')
            if len(raw) > 65536: raise RuntimeError('Gemini 查询结果过长，请在设备终端查看')
            code = process.wait(timeout=5)
            result = gemini_commands.report(raw) if not code else {'is_error': True}
        elif provider == 'codex':
            rpc_lock = threading.Lock()
            def send_rpc(message):
                # The stop request writes from another thread.
                with rpc_lock:
                    process.stdin.write(json.dumps(message, ensure_ascii=False) + '\n')
                    process.stdin.flush()
            send_rpc({'id': 1, 'method': 'initialize', 'params': {
                'clientInfo': {'name': 'workanywhere', 'title': 'Work Anywhere', 'version': '0.1.0'},
                'capabilities': {'experimentalApi': True}}})
            send_rpc({'method': 'initialized'})
            codex_thread_id, turn_id = native_id, None
            goal_state = {
                'goal': item.get('goal'),
                'awaiting_continuation': False,
                'check_due': None,
                'continuation_deadline': None,
                'last_turn_status': None,
                'rpc_open': False,
                'exit_due': None,
                'used_owner_rpc': False,
            }
            steer_lock = threading.Lock()  # held while a steer is written, so none goes to the stdin closed below
            calls_lock = threading.Lock()  # for steer_state, steer_calls, interrupt_calls, and goal_calls; never held while writing
            steer_state = {'open': False, 'next': 100}  # turn/steer request ids start above the fixed ones
            interrupt_calls = {}
            def goal_rpc(method, params, timeout=12.0):
                receipt = {'event': threading.Event(), 'reply': None, 'error': None}
                with calls_lock:
                    if not goal_state['rpc_open']:
                        raise codex_native.CodexRpcError('Owned connection unavailable; readback required, no competing writer started')
                    call = steer_state['next']
                    steer_state['next'] += 1
                    goal_state['used_owner_rpc'] = True
                    goal_calls[call] = receipt
                try:
                    send_rpc({'id': call, 'method': method, 'params': params})
                except (OSError, ValueError) as exc:
                    with calls_lock:
                        goal_calls.pop(call, None)
                        goal_state['rpc_open'] = False
                    raise codex_native.CodexRpcError('Native send failed; operation result may be unknown') from exc
                if not receipt['event'].wait(timeout):
                    with calls_lock:
                        goal_calls.pop(call, None)
                    raise codex_native.CodexRpcError('Native response timed out; read back before retrying')
                if receipt['error'] is not None:
                    raise receipt['error']
                return receipt['reply']
            def request_current_interrupt(target):
                receipt = {'event': threading.Event()}
                with calls_lock:
                    call = steer_state['next']; steer_state['next'] += 1
                    interrupt_calls[call] = (target, receipt)
                try:
                    send_rpc({'id': call, 'method': 'turn/interrupt', 'params': {'threadId': codex_thread_id, 'turnId': target}})
                except (OSError, ValueError):
                    with calls_lock: interrupt_calls.pop(call, None)
                    raise
                return receipt
            answers_due = None  # once the turn is over: until when Codex's answers to turn/steer are waited for
            def steer(text, message_id):
                # The same turn/steer the official clients send for a message typed while Codex works. Codex answers
                # at once (in the loop below), and the steer request waits for that answer.
                with steer_lock:
                    with calls_lock:
                        if not steer_state['open']:
                            return False
                        call = steer_state['next']
                        steer_state['next'] += 1
                        confirmed = threading.Event()
                        steer_calls[call] = (message_id, confirmed)
                    try:
                        send_rpc({'id': call, 'method': 'turn/steer', 'params': {
                            'threadId': codex_thread_id, 'expectedTurnId': turn_id, 'clientUserMessageId': attachment_client_id(message_id) if any(r['id'] == message_id and r.get('attachments') for r in job.get('steers', [])) else message_id,
                            'input': codex_native.build_codex_input(text, next((record.get('mentions', []) for record in job.get('steers', []) if record['id'] == message_id), []), image_paths=next((record.get('image_paths', []) for record in job.get('steers', []) if record['id'] == message_id), []))}})
                    except (OSError, ValueError):
                        with calls_lock:
                            steer_calls.pop(call, None)
                        return False
                    return confirmed
            approval_policy, sandbox_mode, sandbox_policy, reviewer = CODEX_PERMISSIONS[permission]
            codex_files = {}  # fileChange items by id, for what an approval request is about
            compact_deadline = time.monotonic() + 300 if compact_id else None
            compact_sent = False

            def open_thread():
                if compact_id:
                    send_rpc({'id': 2, 'method': 'thread/resume',
                              'params': {'threadId': compact_id, 'deferGoalContinuation': True}})
                    return
                params = {'cwd': str(cwd), 'approvalPolicy': approval_policy, 'sandbox': sandbox_mode,
                          **({'approvalsReviewer': reviewer} if reviewer else {})}
                if job['model'] != 'default':
                    params['model'] = job['model']
                if resume:
                    params['threadId'] = native_id
                    send_rpc({'id': 2, 'method': 'thread/resume', 'params': params})
                else:
                    send_rpc({'id': 2, 'method': 'thread/start', 'params': params})
            # Codex's output is read on a thread of its own, so the wait for answers to turn/steer can end: the
            # app-server stays up for more requests once the turn is over.
            codex_out = queue.Queue()
            _WAKE = object()
            def wake_codex():
                try:
                    codex_out.put_nowait(_WAKE)
                except Exception:
                    pass
            with LOCK:
                handle['wake'] = wake_codex
            def read_codex():
                try:
                    for out_line in process.stdout:
                        codex_out.put(out_line)
                except (OSError, ValueError):
                    pass
                codex_out.put(None)
            threading.Thread(target=read_codex, daemon=True).start()
            def codex_lines():
                while True:
                    now_m = time.monotonic()
                    if compact_deadline and now_m >= compact_deadline:
                        raise RuntimeError('未能确认压缩结果，请刷新会话核对后再试')
                    if goal_state['exit_due'] is not None and now_m >= goal_state['exit_due']:
                        with calls_lock:
                            pending_goal = bool(goal_calls)
                            steers_left = bool(steer_calls)
                        if not pending_goal and not steers_left:
                            return
                    if goal_state['awaiting_continuation'] and (
                            job.get('cancel_requested')
                            or (goal_state['continuation_deadline'] is not None and now_m >= goal_state['continuation_deadline'])):
                        with calls_lock:
                            pending_goal = bool(goal_calls)
                        if not pending_goal:
                            return
                    deadlines = [t for t in (answers_due, goal_state['check_due'], goal_state['continuation_deadline'], goal_state['exit_due'], compact_deadline) if t is not None]
                    timeout = max(0.01, min(deadlines) - now_m) if deadlines else None
                    try:
                        line = codex_out.get(timeout=timeout)
                    except queue.Empty:
                        now_m = time.monotonic()
                        if answers_due is not None and now_m >= answers_due:
                            return  # unanswered in time: the task ends, and those messages wait for the next turn
                        if goal_state['exit_due'] is not None and now_m >= goal_state['exit_due']:
                            with calls_lock:
                                pending_goal = bool(goal_calls)
                                steers_left = bool(steer_calls)
                            if not pending_goal and not steers_left:
                                return
                        if goal_state['awaiting_continuation'] and (
                                job.get('cancel_requested')
                                or (goal_state['continuation_deadline'] is not None and now_m >= goal_state['continuation_deadline'])):
                            with calls_lock:
                                pending_goal = bool(goal_calls)
                            if not pending_goal:
                                return
                        if goal_state['check_due'] is not None and now_m >= goal_state['check_due']:
                            goal_state['check_due'] = None
                            if job.get('cancel_requested'):
                                with calls_lock:
                                    pending_goal = bool(goal_calls)
                                if not pending_goal:
                                    return
                            # Re-check authoritative goal status on the persistent app-server connection.
                            try:
                                send_rpc({'id': 8, 'method': 'thread/goal/get', 'params': {'threadId': codex_thread_id}})
                            except OSError:
                                return
                        continue
                    if line is _WAKE:
                        continue
                    if line is None:
                        return
                    yield line
            for line in codex_lines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if 'id' in event and 'method' in event:
                    rpc_method, rpc_params = event['method'], event.get('params') or {}
                    if rpc_method in ('item/commandExecution/requestApproval', 'item/fileChange/requestApproval',
                                      'item/permissions/requestApproval'):
                        # Codex waits for the web to answer, as its own clients wait for a click.
                        def respond(decision, rid=event['id'], rpc_method=rpc_method, rpc_params=rpc_params):
                            if rpc_method == 'item/permissions/requestApproval':
                                answer = ({'permissions': {}} if decision == 'deny' else
                                          {'permissions': rpc_params.get('permissions') or {}, 'scope': 'session' if decision == 'allow_session' else 'turn'})
                            else:
                                answer = {'decision': {'allow': 'accept', 'allow_session': 'acceptForSession', 'deny': 'decline'}[decision]}
                            send_rpc({'id': rid, 'result': answer})
                            return True
                        approval = describe_codex_request(rpc_method, rpc_params, codex_files.get(rpc_params.get('itemId')))
                        approval['id'] = f"{job['id'][:12]}-{event['id']}"
                        add_approval(job, handle, approval, respond)
                        continue
                    # Never deadlock waiting on other interactive server-to-client requests in headless mode.
                    try:
                        send_rpc({'id': event['id'], 'error': {'code': -32601, 'message': 'Interactive requests unsupported'}})
                    except OSError:
                        pass
                    continue
                with calls_lock:
                    interrupted = interrupt_calls.pop(event.get('id'), None) if 'method' not in event else None
                if interrupted:
                    target, receipt = interrupted
                    receipt['rejected'] = 'error' in event
                    with LOCK:
                        request = job.get('interrupt_request') or {}
                        if request.get('turn_id') == target:
                            request['native_ack'] = not receipt['rejected']
                            if receipt['rejected'] and request.get('status') != 'completed': request['status'] = 'failed'
                            save({'jobs': True}, thread_ids={thread_id})
                    receipt['event'].set()
                    continue
                with calls_lock:
                    answered = steer_calls.pop(event.get('id'), None) if 'method' not in event else None
                    steers_left = bool(steer_calls)
                if answered:
                    # Accepted, or turned down (the turn has just ended): then it waits for the next turn. Accepted is
                    # not yet taken: the turn has the message once its userMessage item comes (below).
                    message_id, confirmed = answered
                    if 'error' in event:
                        with LOCK:
                            requeue_steer(job, message_id)
                    confirmed.set()
                    if answers_due is not None and not steers_left:
                        break
                    continue
                with calls_lock:
                    goal_call = goal_calls.pop(event.get('id'), None) if 'method' not in event else None
                if goal_call is not None:
                    if 'error' in event:
                        err = event['error']
                        msg = str(err.get('message') or err) if isinstance(err, dict) else str(err)
                        code_err = err.get('code') if isinstance(err, dict) else None
                        goal_call['error'] = codex_native.CodexRpcError(msg, code_err)
                    else:
                        res = event.get('result')
                        goal_call['reply'] = res if isinstance(res, dict) else {}
                        if goal_state['awaiting_continuation']:
                            if 'cleared' in goal_call['reply']:
                                goal_state['goal'] = None
                                goal_state['awaiting_continuation'] = False
                                goal_state['check_due'] = None
                                goal_state['continuation_deadline'] = None
                                goal_state['exit_due'] = time.monotonic() + GOAL_OWNER_EXIT_GRACE
                            elif 'goal' in goal_call['reply']:
                                updated_goal = codex_native.normalize_goal(goal_call['reply'].get('goal'))
                                goal_state['goal'] = updated_goal
                                if not updated_goal or updated_goal.get('status') != 'active':
                                    goal_state['awaiting_continuation'] = False
                                    goal_state['check_due'] = None
                                    goal_state['continuation_deadline'] = None
                                    goal_state['exit_due'] = time.monotonic() + GOAL_OWNER_EXIT_GRACE
                    goal_call['event'].set()
                    continue
                if event.get('id') == 1:
                    if 'error' in event:
                        result = {'is_error': True, 'error': str(event['error'].get('message') or event['error'])}
                        break
                    if resume and not compact_id and item.get('archived'):
                        # Codex refuses to resume an archived thread; continuing it from the web unarchives it.
                        send_rpc({'id': 7, 'method': 'thread/unarchive', 'params': {'threadId': native_id}})
                    else:
                        open_thread()
                    continue
                if event.get('id') == 7:
                    if 'error' in event:
                        result = {'is_error': True, 'error': str(event['error'].get('message') or event['error'])}
                        break
                    with LOCK:
                        item['archived'] = False
                    open_thread()
                    continue
                if event.get('id') == 2:
                    if 'error' in event:
                        message = str(event['error'].get('message') or event['error'])
                        if resume and not compact_id and 'no rollout found' in message.lower():
                            # Its first turn never started, so there is nothing to resume: start the thread over.
                            resume = False
                            open_thread()
                            continue
                        result = {'is_error': True, 'error': message}
                        break
                    returned_id = event.get('result', {}).get('thread', {}).get('id')
                    if compact_id:
                        if returned_id != compact_id or compact_sent or job.get('cancel_requested'):
                            result = {'is_error': True, 'error': '无法确认原会话，未启动压缩'}
                            break
                        compact_sent = True
                        send_rpc({'id': 3, 'method': 'thread/compact/start', 'params': {'threadId': compact_id}})
                        continue
                    if not returned_id and not resume:
                        result = {'is_error': True, 'error': 'Codex 未返回新会话 ID，消息未发送'}
                        break
                    codex_thread_id = returned_id or codex_thread_id
                    with calls_lock:
                        goal_state['rpc_open'] = True
                    with LOCK:
                        item['native_id'] = codex_thread_id
                        handle['goal_rpc'] = goal_rpc
                        handle['goal_ready'] = True
                        handle['codex_thread_id'] = codex_thread_id
                        if job['model'] == 'default' and event['result'].get('model'):
                            item['model'] = event['result']['model']
                        save({})
                    turn_params = {
                        'threadId': codex_thread_id,
                        'input': codex_native.build_codex_input(job['input_text'], job.get('mentions') or [], image_paths=job.get('image_paths') or []),
                        'cwd': str(cwd),
                        'approvalPolicy': approval_policy,
                        'sandboxPolicy': sandbox_policy,
                        **({'approvalsReviewer': reviewer} if reviewer else {}),
                    }
                    # Use the same receipt as local Codex queue delivery. Otherwise the first
                    # history read has job:user and the native rollout has a different line ID.
                    if job.get('attachments') or native_sessions.codex_attachment_ids_available():
                        turn_params['clientUserMessageId'] = attachment_client_id(job['id'])
                    if job['model'] != 'default':
                        turn_params['model'] = job['model']
                    if job.get('thinking'):
                        turn_params['effort'] = job['thinking']
                    if job.get('speed') == 'standard':
                        turn_params['serviceTierForTurn'] = 'default'
                    elif job.get('speed') == 'fast':
                        # The native default and a resumed thread can resolve to different models.
                        selected = event['result'].get('model') or job['model']
                        tier = next((m.get('fast_tier') for m in native_sessions.models() if m['id'] == selected), None)
                        if not tier:
                            result = {'is_error': True, 'error': '当前模型未提供 Fast，请选择其他模型或标准速度'}
                            break
                        turn_params['serviceTierForTurn'] = tier
                    send_rpc({'id': 3, 'method': 'turn/start', 'params': turn_params})
                    continue
                if event.get('id') == 3:
                    if 'error' in event:
                        error = str(event['error'].get('message') or event['error'])
                        if compact_id and (event['error'].get('code') == -32601 or 'unknown method' in error.lower()):
                            error = '当前 Codex 版本不支持原生压缩，请更新 Codex 后重试'
                        result = {'is_error': True, 'error': error}
                        break
                    if compact_id:
                        continue  # empty RPC acknowledgement, not proof that compaction completed
                    turn_id = (event.get('result') or {}).get('turn', {}).get('id')
                    with LOCK:
                        item['resumable'] = True  # Codex writes the thread's rollout once its first turn starts
                        if not resume and item.get('title_override'):
                            queue_codex_name(item)
                        save({})
                    if turn_id:
                        interrupt = {'id': 4, 'method': 'turn/interrupt', 'params': {'threadId': codex_thread_id, 'turnId': turn_id}}
                        with calls_lock:
                            steer_state['open'] = True
                        with LOCK:
                            handle['interrupt'] = lambda intr=interrupt: send_rpc(intr)
                            handle['current_interrupt'] = lambda target=turn_id: request_current_interrupt(target)
                            handle['turn_id'] = job['current_turn_id'] = turn_id
                            publish_changes({'projects': True}, thread_ids={thread_id})
                            handle['steer'] = steer
                            stop_now = job.get('cancel_requested')
                        if stop_now:
                            handle['interrupt']()
                    continue
                if event.get('id') == 8:
                    g = codex_native.normalize_goal((event.get('result') or {}).get('goal')) if 'result' in event else None
                    goal_state['goal'] = g
                    with LOCK:
                        item['goal'] = g
                        save({'projects': True, 'history': True}, thread_ids={thread_id})
                    if g and g.get('status') == 'active' and not job.get('cancel_requested'):
                        # Keep persistent app-server alive for a bounded window while native Goal awaits continuation.
                        goal_state['awaiting_continuation'] = True
                        now_m = time.monotonic()
                        goal_state['check_due'] = now_m + 12.0
                        if goal_state['continuation_deadline'] is None:
                            grace = (GOAL_INTERRUPTED_CONTINUATION_GRACE
                                     if goal_state['last_turn_status'] == 'interrupted'
                                     else GOAL_COMPLETED_CONTINUATION_GRACE)
                            goal_state['continuation_deadline'] = now_m + grace
                        continue
                    goal_state['awaiting_continuation'] = False
                    goal_state['check_due'] = None
                    goal_state['continuation_deadline'] = None
                    with calls_lock:
                        steers_left = bool(steer_calls)
                        pending_goal = bool(goal_calls)
                    if pending_goal:
                        goal_state['exit_due'] = time.monotonic() + GOAL_OWNER_EXIT_GRACE
                        continue
                    if not steers_left:
                        break
                    answers_due = time.monotonic() + STEER_ANSWER_WAIT
                    continue
                method = event.get('method')
                params = event.get('params') or {}
                if compact_id:
                    if not compact_sent or params.get('threadId') != compact_id:
                        continue
                    if method == 'turn/started' and turn_id:
                        continue
                    if method == 'item/completed' and turn_id and params.get('turnId') == turn_id:
                        if (params.get('item') or {}).get('type') == 'contextCompaction':
                            compact_completed = True
                    if method == 'turn/completed' and (not turn_id or (params.get('turn') or {}).get('id') != turn_id):
                        continue
                    if method == 'error' and not params.get('willRetry') and params.get('turnId') in (None, turn_id):
                        result = {'is_error': True, 'error': (params.get('error') or {}).get('message') or '压缩失败'}
                        break
                    if method not in ('turn/started', 'turn/completed'):
                        continue
                if method == 'thread/goal/updated' and params.get('threadId') in (None, codex_thread_id):
                    g = codex_native.normalize_goal(params.get('goal'))
                    goal_state['goal'] = g
                    with LOCK:
                        item['goal'] = g
                        item['updated_at'] = time.time()
                        save({'projects': True, 'history': True}, thread_ids={thread_id})
                    if goal_state['awaiting_continuation'] and (not g or g.get('status') != 'active'):
                        goal_state['awaiting_continuation'] = False
                        goal_state['check_due'] = None
                        goal_state['continuation_deadline'] = None
                        with calls_lock:
                            keep_open = bool(goal_calls) or goal_state['used_owner_rpc']
                        if keep_open:
                            goal_state['exit_due'] = time.monotonic() + GOAL_OWNER_EXIT_GRACE
                        else:
                            break
                    continue
                if method == 'thread/goal/cleared' and params.get('threadId') in (None, codex_thread_id):
                    goal_state['goal'] = None
                    with LOCK:
                        item.pop('goal', None)
                        item['updated_at'] = time.time()
                        save({'projects': True, 'history': True}, thread_ids={thread_id})
                    if goal_state['awaiting_continuation']:
                        goal_state['awaiting_continuation'] = False
                        goal_state['check_due'] = None
                        goal_state['continuation_deadline'] = None
                        with calls_lock:
                            keep_open = bool(goal_calls) or goal_state['used_owner_rpc']
                        if keep_open:
                            goal_state['exit_due'] = time.monotonic() + GOAL_OWNER_EXIT_GRACE
                        else:
                            break
                    continue
                if method == 'turn/started' and params.get('threadId') in (None, codex_thread_id):
                    new_turn_id = (params.get('turn') or {}).get('id')
                    if new_turn_id:
                        turn_id = new_turn_id
                        goal_state['awaiting_continuation'] = False
                        goal_state['check_due'] = None
                        goal_state['continuation_deadline'] = None
                        goal_state['exit_due'] = None
                        goal_state['last_turn_status'] = None
                        interrupt = {'id': 4, 'method': 'turn/interrupt', 'params': {'threadId': codex_thread_id, 'turnId': turn_id}}
                        with calls_lock:
                            steer_state['open'] = True
                        with LOCK:
                            handle['interrupt'] = lambda intr=interrupt: send_rpc(intr)
                            handle['current_interrupt'] = lambda target=new_turn_id: request_current_interrupt(target)
                            handle['turn_id'] = job['current_turn_id'] = new_turn_id
                            publish_changes({'projects': True}, thread_ids={thread_id})
                    continue
                if method == 'serverRequest/resolved':
                    rid = params.get('requestId')
                    aid = f"{job['id'][:12]}-{rid}" if rid is not None else None
                    if aid:
                        with LOCK:
                            handle['answers'].pop(aid, None)
                            expired = [a for a in job.get('approvals', ()) if a['id'] == aid and a['status'] == 'pending']
                            for approval in expired:
                                approval['status'] = 'expired'
                            if expired:
                                save({'projects': True, 'history': True, 'jobs': True}, thread_ids={thread_id})
                    continue
                if method == 'item/started' and (params.get('item') or {}).get('type') == 'fileChange':
                    codex_files[params['item'].get('id') or 'file'] = params['item']  # subagents ask about theirs too
                if params.get('threadId') not in (None, codex_thread_id):
                    continue  # a subagent's events come on the same connection under its own thread id
                if method in ('item/started', 'item/completed') and (params.get('item') or {}).get('type') == 'userMessage':
                    if params['item'].get('clientId'):
                        client_id = params['item']['clientId']
                        receipt = attachment_message_id(client_id)
                        mark_steer_delivered(job, receipt or client_id)  # the turn took a message sent while it ran
                        if receipt and ((job.get('attachments') and receipt == job['id'] + ':user') or
                                        any(r['id'] == receipt for r in job.get('steers', []))):
                            emit_stream_message(thread_id, {'id': receipt, 'role': 'user', 'text': ''})
                elif method == 'item/started':
                    sitem = params.get('item') or {}
                    stype = sitem.get('type')
                    if stype == 'commandExecution':
                        item_id = sitem.get('id') or 'cmd'
                        msg_id = 'cmd:' + item_id  # the id its history row has
                        cmd = sitem.get('command') or ''
                        if isinstance(cmd, list):
                            cmd = ' '.join(str(x) for x in cmd)
                        if cmd:
                            emit_stream_delta(thread_id, msg_id, '$ ' + str(cmd).strip()[:1000] + '\n', phase='command', role='command')
                    elif stype == 'fileChange':
                        item_id = sitem.get('id') or 'file'
                        msg_id = 'cmd:' + item_id  # the id its history row has
                        emit_stream_delta(thread_id, msg_id, native_sessions.format_tool_summary('fileChange', sitem), phase='command', role='command')
                elif method == 'item/commandExecution/outputDelta':
                    item_id = params.get('itemId') or 'cmd'
                    msg_id = 'cmd:' + item_id
                    chunk = ANSI_ESCAPE.sub('', params.get('delta') or '')
                    if chunk:
                        emit_stream_delta(thread_id, msg_id, chunk, phase='command', role='command')
                elif method == 'item/agentMessage/delta':
                    item_id = params.get('itemId') or 'agent'
                    msg_id = job['id'] + ':' + item_id
                    emit_stream_delta(thread_id, msg_id, params.get('delta') or '', phase='')
                elif method == 'item/completed':
                    citem = params.get('item') or {}
                    ctype = citem.get('type')
                    if ctype == 'agentMessage':
                        item_id = citem.get('id') or 'agent'
                        msg_id = job['id'] + ':' + item_id
                        text = citem.get('text') or ''
                        phase = citem.get('phase') or 'final_answer'
                        if text:
                            with LOCK:
                                append_message(item, {'id': msg_id, 'role': 'assistant',
                                                         'phase': phase, 'text': text[:30000]})
                                item['last_message_at'] = item['updated_at'] = time.time()
                                save({'projects': True, 'history': True}, thread_ids={thread_id})
                            last_assistant_id = msg_id
                        emit_stream_done(thread_id, msg_id, final_text=text, phase=phase)
                    elif ctype == 'commandExecution':
                        item_id = citem.get('id') or 'cmd'
                        msg_id = 'cmd:' + item_id  # the id its history row has
                        summary = native_sessions.codex_command(citem) or ''
                        if summary:
                            with LOCK:
                                append_message(item, {'id': msg_id, 'role': 'command',
                                                         'phase': 'command', 'text': summary})
                                item['updated_at'] = time.time()
                        emit_stream_done(thread_id, msg_id, final_text=summary, phase='command', role='command')
                    elif ctype == 'fileChange':
                        item_id = citem.get('id') or 'file'
                        msg_id = 'cmd:' + item_id  # the id its history row has
                        summary = native_sessions.codex_command(citem)
                        emit_stream_done(thread_id, msg_id, final_text=summary, phase='command', role='command')
                elif method == 'turn/completed':
                    ended_id = (params.get('turn') or {}).get('id')
                    with LOCK:
                        if handle.get('turn_id') == ended_id:
                            handle['turn_id'] = None
                        request = job.get('interrupt_request') or {}
                        if ended_id and request.get('turn_id') == ended_id:
                            request['status'] = 'completed'
                            request['outcome'] = (params.get('turn') or {}).get('status')
                        publish_changes({'projects': True, 'jobs': True}, thread_ids={thread_id})
                    turn_info = params.get('turn') or {}
                    if turn_id and turn_info.get('id') not in (None, turn_id):
                        continue  # another turn than the one this task started
                    status = turn_info.get('status')
                    err_obj = turn_info.get('error') or {}
                    result = {'is_error': status != 'completed',
                              **({'error': str(err_obj.get('message') or err_obj)} if err_obj else {})}
                    with calls_lock:
                        steer_state['open'] = False
                        steers_left = bool(steer_calls)
                        pending_goal = bool(goal_calls)
                    if compact_id:
                        if not result['is_error'] and not compact_completed:
                            result = {'is_error': True, 'error': '未收到 Codex 的压缩完成记录，请刷新会话核对'}
                        break
                    goal_state['last_turn_status'] = status
                    has_active_goal = (
                        (status == 'completed' or (status == 'interrupted' and ended_id and request.get('turn_id') == ended_id))
                        and not job.get('cancel_requested')
                        and (job.get('goal_mode') or (goal_state['goal'] and goal_state['goal'].get('status') == 'active')
                             or (ended_id and request.get('turn_id') == ended_id)
                             or codex_native.read_goals_sqlite().get(codex_thread_id, {}).get('status') == 'active')
                    )
                    if has_active_goal:
                        # Do not mistake a single completed turn for Goal completion: verify via thread/goal/get.
                        send_rpc({'id': 8, 'method': 'thread/goal/get', 'params': {'threadId': codex_thread_id}})
                        continue
                    if pending_goal:
                        goal_state['exit_due'] = time.monotonic() + GOAL_OWNER_EXIT_GRACE
                        continue
                    if not steers_left:
                        break
                    answers_due = time.monotonic() + STEER_ANSWER_WAIT  # read on until Codex has answered the steer requests still out
                    continue
                elif method == 'error' and not params.get('willRetry'):
                    err_obj = params.get('error') or params
                    result = {'is_error': True, 'error': str(err_obj.get('message') if isinstance(err_obj, dict) else err_obj)}
            with steer_lock, calls_lock:  # waits for a steer being written
                steer_state['open'] = False
                goal_state['rpc_open'] = False
                pending_goals = list(goal_calls.values())
                goal_calls.clear()
            with LOCK:
                handle['goal_ready'] = False
                handle['goal_rpc'] = None
                handle['wake'] = None
            for receipt in pending_goals:
                receipt['error'] = codex_native.CodexRpcError('Native connection closed; operation result may be unknown')
                receipt['event'].set()
            try:
                process.stdin.close()
            except OSError:
                pass
            try:
                code = process.wait(timeout=5)
            except TypeError:
                code = process.wait()
            except subprocess.TimeoutExpired:
                if hasattr(process, 'terminate'):
                    process.terminate()
                code = 0 if result and not result.get('is_error') else 1
        elif provider == 'gemini':
            gemini_status_id = job['id'] + ':status'
            gemini_status_active = True
            def clear_gemini_status():
                nonlocal gemini_status_active
                if gemini_status_active:
                    gemini_status_active = False
                    emit_stream_status(thread_id, gemini_status_id, '')
            gemini_steps = {}
            gemini_cmd_steps = {}
            gemini_cmd_streamed = set()
            gemini_saved = set()
            gemini_poolable = False
            for _attempt in range(2):
                gemini_poolable = (not gemini_control and GEMINI_POOL_MAX_IDLE > 0 and GEMINI_POOL_IDLE_SECONDS > 0
                                   and callable(getattr(process, 'poll', None)))
                emit_stream_status(thread_id, gemini_status_id, 'Gemini 思考中…' if reused_gemini else '正在启动 Gemini…')
                payload = json.dumps({'event': 'user', 'message': {'role': 'user', 'content': job['input_text']}}, ensure_ascii=False) + '\n'
                try:
                    process.stdin.write(payload)
                    process.stdin.flush()
                    if not gemini_poolable:
                        process.stdin.close()
                except (OSError, ValueError):
                    if reused_gemini and not job.get('cancel_requested') and _attempt == 0:
                        _close_gemini_entry(gemini_entry)
                        gemini_entry = None
                        reused_gemini = False
                        process, handle, stderr_tail, stderr_thread = spawn_process()
                        continue
                    raise
                gemini_got_event = False
                startup_timed_out = False
                first_event_timeout = GEMINI_WARM_FIRST_EVENT_TIMEOUT if reused_gemini else GEMINI_COLD_FIRST_EVENT_TIMEOUT
                if first_event_timeout > 0 and callable(getattr(process, 'poll', None)):
                    def _on_gemini_startup_timeout(proc=process):
                        nonlocal startup_timed_out
                        if gemini_got_event:
                            return
                        startup_timed_out = True
                        try:
                            if getattr(proc, 'stdin', None):
                                proc.stdin.close()
                        except (OSError, ValueError):
                            pass
                        try:
                            if os.name != 'nt' and isinstance(getattr(proc, 'pid', None), int) and proc.pid > 1:
                                os.killpg(proc.pid, signal.SIGTERM)
                            elif hasattr(proc, 'terminate'):
                                proc.terminate()
                        except (OSError, ProcessLookupError):
                            pass
                    gemini_startup_timer = threading.Timer(first_event_timeout, _on_gemini_startup_timeout)
                    gemini_startup_timer.daemon = True
                    gemini_startup_timer.start()
                stdout_readline = getattr(process.stdout, 'readline', None)
                stdout_iter = None if stdout_readline is not None else iter(process.stdout)
                while True:
                    line = stdout_readline() if stdout_readline is not None else next(stdout_iter, '')
                    if not line:
                        break
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if not gemini_got_event:
                        gemini_got_event = True
                        if gemini_startup_timer is not None:
                            gemini_startup_timer.cancel()
                            gemini_startup_timer = None
                    if event.get('event') == 'init':
                        if gemini_compact and event.get('conversation_id') != gemini_control['native_id']:
                            raise RuntimeError('Gemini 返回了另一条会话，未确认压缩')
                        with LOCK:
                            item['native_id'] = event['conversation_id']
                            item['native_store'] = 'cli'
                            item['resumable'] = True
                            save({})
                        if gemini_status_active:
                            emit_stream_status(thread_id, gemini_status_id, 'Gemini 思考中…')
                    elif event.get('event') == 'step_update':
                        su = event.get('step_update') or {}
                        step_type = su.get('step_type') or ''
                        step_index = su.get('step_index', 0)
                        if gemini_compact and step_type == 'checkpoint':
                            if su.get('conversation_id') != gemini_control['native_id']:
                                raise RuntimeError('Gemini 压缩记录不属于当前会话')
                            compact_completed = su.get('state') == 'DONE' or compact_completed
                            with LOCK:
                                job['compaction'] = {'state': 'checkpoint_created' if compact_completed else 'running'}
                            emit_stream_status(thread_id, gemini_status_id,
                                '已生成压缩检查点，等待确认…' if compact_completed else '正在压缩上下文…')
                            continue
                        if step_type == 'user_input' and su.get('state') == 'DONE' and gemini_status_active:
                            emit_stream_status(thread_id, gemini_status_id, 'Gemini 思考中…')
                        if step_type == 'agent_response':
                            clear_gemini_status()
                            msg_id = f"{job['id']}:step:{step_index}"
                            delta = su.get('text_delta') or ''
                            if delta:
                                gemini_steps[step_index] = gemini_steps.get(step_index, '') + delta
                                emit_stream_delta(thread_id, msg_id, delta, phase='')
                            if su.get('state') == 'DONE':
                                text = gemini_steps.pop(step_index, '').strip()
                                if text:
                                    with LOCK:
                                        append_message(item, {'id': msg_id, 'role': 'assistant',
                                                                 'phase': 'commentary', 'text': text[:30000]})
                                        item['last_message_at'] = item['updated_at'] = time.time()
                                        save({'history': True}, thread_ids={thread_id})
                                    last_assistant_id = msg_id
                                    emit_stream_done(thread_id, msg_id, final_text=text, phase='commentary')
                                else:
                                    emit_stream_done(thread_id, msg_id, phase='commentary')
                        # agy streams ask_question with neither name nor arguments; the transcript has the question.
                        elif step_type == 'unknown' and not su.get('tool_name') and not su.get('tool_info'):
                            msg_id = f"{job['id']}:ask:{step_index}"
                            found = None
                            if su.get('state') == 'DONE' and msg_id not in gemini_saved:
                                try:
                                    found = native_sessions.gemini_pending_question(item.get('native_id') or native_id)
                                except Exception:  # showing the question must never fail the turn
                                    found = None
                            if found:
                                clear_gemini_status()
                                gemini_saved.add(msg_id)
                                with LOCK:
                                    append_message(item, {**found, 'id': msg_id})
                                    item['last_message_at'] = item['updated_at'] = time.time()
                                    publish_changes({'projects': True}, thread_ids={thread_id})
                                emit_stream_done(thread_id, msg_id, final_text=found['text'], phase=found['phase'], role=found['role'])
                        # A notice agy hands Gemini (a background task ended, a timer fired): the saved turn replaces
                        # the transcript's, so it keeps a slot here that gemini_history fills with the notice's text.
                        elif step_type == 'system_message':
                            msg_id = f"{job['id']}:note:{step_index}"
                            if su.get('state') == 'DONE' and msg_id not in gemini_saved:
                                gemini_saved.add(msg_id)
                                with LOCK:
                                    append_message(item, {'id': msg_id, 'role': 'command', 'phase': 'command', 'text': '▶ system_message'})
                        # The prompt and the notes agy adds for the model are steps too; only actions are commands,
                        # and Gemini's own progress bookkeeping is hidden as it is in the history.
                        elif (step_type and step_type not in ('user_input', 'system_message')
                              and su.get('tool_name') not in native_sessions.GEMINI_HIDDEN_TOOLS):
                            clear_gemini_status()
                            msg_id = f"{job['id']}:cmd:{step_index}"
                            chunk = ANSI_ESCAPE.sub('', su.get('output_delta') or su.get('text_delta') or '')
                            tool_info = su.get('tool_info') or {}
                            if step_index not in gemini_cmd_steps:
                                header = native_sessions.gemini_tool_summary(su.get('tool_name') or step_type, tool_info.get('parameters') or su)
                                gemini_cmd_steps[step_index] = header
                                emit_stream_delta(thread_id, msg_id, header + ('\n' if chunk else ''), phase='command', role='command')
                            if chunk:
                                gemini_cmd_streamed.add(step_index)
                                gemini_cmd_steps[step_index] = (gemini_cmd_steps[step_index] + '\n' + chunk)[-4000:]
                                emit_stream_delta(thread_id, msg_id, chunk, phase='command', role='command')
                            # agy hands over a shell command's output whole, in tool_info, when it finishes.
                            output = ANSI_ESCAPE.sub('', str(tool_info.get('output') or '')).replace('\r\n', '\n').strip()
                            if (su.get('state') == 'DONE' and output and step_index not in gemini_cmd_streamed
                                    and gemini_cmd_steps[step_index].startswith('$ ')):
                                gemini_cmd_steps[step_index] += '\n' + output[-2000:]
                                emit_stream_delta(thread_id, msg_id, '\n' + output[-2000:], phase='command', role='command')
                            if su.get('state') == 'DONE':
                                final_cmd = gemini_cmd_steps.pop(step_index, '').strip()
                                if final_cmd and msg_id not in gemini_saved:
                                    gemini_saved.add(msg_id)
                                    with LOCK:
                                        append_message(item, {'id': msg_id, 'role': 'command',
                                                                 'phase': 'command', 'text': final_cmd[:4000]})
                                        item['updated_at'] = time.time()
                                emit_stream_done(thread_id, msg_id, final_text=final_cmd, phase='command', role='command')
                    elif event.get('event') == 'result':
                        clear_gemini_status()
                        value = event.get('result', {})
                        if gemini_compact and value.get('conversation_id') != gemini_control['native_id']:
                            raise RuntimeError('Gemini 执行结果不属于当前会话')
                        result = {'is_error': value.get('status') != 'SUCCESS',
                                  'result': value.get('response', '').strip(),
                                  **({'error': str(value['error'])} if value.get('error') else {})}
                        if (gemini_poolable and not result.get('is_error') and not job.get('cancel_requested')
                                and process.poll() is None and getattr(process, 'stdin', None) is not None
                                and not getattr(process.stdin, 'closed', True) and bool(item.get('native_id') or native_id)):
                            break
                        try:
                            process.stdin.close()
                        except (OSError, ValueError):
                            pass
                if gemini_startup_timer is not None:
                    gemini_startup_timer.cancel()
                    gemini_startup_timer = None
                if reused_gemini and not gemini_got_event and result is None and not job.get('cancel_requested') and _attempt == 0:
                    _close_gemini_entry(gemini_entry)
                    gemini_entry = None
                    reused_gemini = False
                    process, handle, stderr_tail, stderr_thread = spawn_process()
                    continue
                if startup_timed_out and not gemini_got_event and result is None and not job.get('cancel_requested'):
                    result = {'is_error': True, 'error': 'Gemini 启动超时，请重试'}
                break
            keep_gemini_warm = (
                gemini_poolable and result is not None and not result.get('is_error')
                and not job.get('cancel_requested') and process is not None and process.poll() is None
                and getattr(process, 'stdin', None) is not None and not getattr(process.stdin, 'closed', True)
                and bool(item.get('native_id') or native_id)
            )
            if keep_gemini_warm:
                kept_warm = _gemini_pool_release(thread_id, {
                    'process': process,
                    'native_id': item.get('native_id') or native_id,
                    'cwd': cwd,
                    'model': job['model'],
                    'stderr_tail': stderr_tail,
                    'stderr_thread': stderr_thread,
                    'last_used': time.monotonic(),
                    'timer': None,
                })
            if kept_warm:
                code = 0
            else:
                try:
                    if getattr(process, 'stdin', None):
                        process.stdin.close()
                except (OSError, ValueError):
                    pass
                if job.get('cancel_requested') or not result or result.get('is_error'):
                    # A stopped or broken run ends mid-step: keep what was already streamed of that step.
                    unfinished = sorted([(index, 'assistant', text) for index, text in gemini_steps.items()]
                                        + [(index, 'command', text) for index, text in gemini_cmd_steps.items()])
                    with LOCK:
                        for index, role, text in unfinished:
                            if text.strip():
                                if role == 'assistant':
                                    item['last_message_at'] = time.time()
                                append_message(item, {'id': f"{job['id']}:{'step' if role == 'assistant' else 'cmd'}:{index}", 'role': role,
                                                         'phase': 'commentary' if role == 'assistant' else 'command', 'text': text.strip()[:30000]})
                code = process.wait()
        else:
            steer_lock = threading.Lock()
            input_open = [True]
            def end_input():
                with steer_lock:
                    input_open[0] = False
                    try:
                        process.stdin.close()
                    except (OSError, ValueError):
                        pass
            if provider == 'claude':
                def claude_input(text, message_id=None):
                    record=next((entry for entry in job.get('steers', []) if entry['id']==message_id), None) if message_id else job
                    content=asset_store().claude_content(text, thread_id, record.get('attachments', [])) if record and record.get('attachments') else text
                    message_id=message_id or (str(uuid.UUID(job['id'])) if job.get('attachments') else None)
                    return json.dumps({'type': 'user', 'message': {'role': 'user', 'content': content},
                                       **({'uuid': message_id} if message_id else {})}, ensure_ascii=False) + '\n'
                def write_control(message):
                    # Answers to Claude's permission requests go in on stdin, like the messages sent into its turn.
                    with steer_lock:
                        if not input_open[0]:
                            return False
                        try:
                            process.stdin.write(json.dumps(message, ensure_ascii=False) + '\n')
                            process.stdin.flush()
                        except (OSError, ValueError):
                            return False
                        return True
                def steer(text, message_id):
                    # Until its first result Claude takes a message in at its next step (or, when the turn has just
                    # ended, as one more turn before it exits). Then stdin is closed, and the message gets queued.
                    with steer_lock:
                        if not input_open[0]:
                            return False
                        try:
                            process.stdin.write(claude_input(text, message_id))
                            process.stdin.flush()
                        except (OSError, ValueError):
                            return False
                        return True
                if native_command:
                    def command_timeout():
                        try:
                            if process.poll() is None and isinstance(process.pid, int) and process.pid > 1:
                                if os.name == 'nt':
                                    process.terminate()
                                else:
                                    os.killpg(process.pid, signal.SIGTERM)
                        except (OSError, ProcessLookupError):
                            pass
                    command_timer = threading.Timer(20, command_timeout)
                    command_timer.daemon = True
                    command_timer.start()
                    write_control({'type': 'control_request', 'request_id': 'native-command',
                                   'request': {'subtype': 'initialize'}})
                else:
                    process.stdin.write(claude_input(job['input_text']))
                    process.stdin.flush()
                    with LOCK:
                        handle['steer'] = steer
                        LOCK.notify_all()
            claude_allowed = set()  # tools answered 本会话都允许 in this run
            claude_stream_seq = 0
            claude_stream_id = None
            claude_has_text = False
            claude_background = set()
            between_claude_turns = False
            claude_blocks = {}
            claude_tool_msgs = {}
            for line in process.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get('type') == 'control_request':
                    # Claude asks before acting (permission below full access). Its subagents ask here too.
                    request, request_id = event.get('request') or {}, event.get('request_id')
                    if not request_id:
                        continue
                    if request.get('subtype') != 'can_use_tool':
                        write_control({'type': 'control_response', 'response': {'subtype': 'error', 'request_id': request_id,
                                                                                 'error': 'Work Anywhere 不支持这个请求'}})
                        continue
                    tool, tool_input = request.get('tool_name') or 'tool', request.get('input') or {}
                    def reply(decision, request_id=request_id, tool_input=tool_input):
                        body = ({'behavior': 'deny', 'message': '用户在网页上拒绝了这个操作'} if decision == 'deny' else
                                {'behavior': 'allow', 'updatedInput': tool_input})
                        return write_control({'type': 'control_response', 'response': {'subtype': 'success', 'request_id': request_id, 'response': body}})
                    if tool in CLAUDE_ALWAYS_ALLOWED or tool in claude_allowed:
                        reply('allow')
                        continue
                    asked = describe_claude_request(tool, tool_input)
                    if not input_open[0]:
                        # Asked after the first result (in the extra turn for a message taken meanwhile): its input is
                        # closed, so no answer can reach Claude. A note says so instead of a card nobody can answer.
                        what = (asked['title'] + ' ' + (asked.get('path') or asked['detail']).split('\n')[0]).strip()[:160]
                        note = {'id': f"{job['id']}:unanswered:{request_id}", 'role': 'system', 'phase': None,
                                'text': '这一步需要批准，但这一轮已经结束，没有执行：' + what}
                        with LOCK:
                            job.setdefault('notes', []).append(note)
                            append_message(item, dict(note))
                            save({'history': True, 'jobs': True}, thread_ids={thread_id})
                        continue
                    def respond(decision, request_id=request_id, tool=tool, reply=reply):
                        if decision == 'allow_session':
                            claude_allowed.add(tool)  # this tool runs without asking for the rest of the turn
                        written = reply(decision)
                        if written and decision == 'allow_session':
                            # Its requests already waiting (calls made side by side, subagents) are allowed as well.
                            with LOCK:
                                others = [a['id'] for a in job.get('approvals', ())
                                          if a['status'] == 'pending' and a.get('tool') == tool and a['id'] != request_id]
                            for other in others:
                                answer_approval(thread_id, other, 'allow')
                        return written
                    add_approval(job, handle, {'id': request_id, 'tool': tool, **asked}, respond)
                    continue
                if event.get('type') == 'control_cancel_request':
                    # Claude no longer waits for that answer (its call was cancelled): the card goes.
                    with LOCK:
                        handle['answers'].pop(event.get('request_id'), None)
                        cancelled = [a for a in job.get('approvals', ()) if a['id'] == event.get('request_id') and a['status'] == 'pending']
                        for approval in cancelled:
                            approval['status'] = 'expired'
                        if cancelled:
                            save({'projects': True, 'history': True, 'jobs': True}, thread_ids={thread_id})
                    continue
                # A result can be provisional: Claude stays alive to process background tool notifications.
                if event.get('type') == 'system' and not event.get('parent_tool_use_id'):
                    subtype = event.get('subtype')
                    had_background = bool(claude_background)
                    if subtype == 'background_tasks_changed' and isinstance(event.get('tasks'), list):
                        claude_background = {t['task_id'] for t in event['tasks'] if isinstance(t, dict) and t.get('task_id')}
                    elif subtype == 'task_started' and event.get('is_backgrounded') and event.get('task_id'):
                        claude_background.add(event['task_id'])
                    elif subtype == 'task_notification':
                        claude_background.discard(event.get('task_id'))
                    if between_claude_turns and had_background and not claude_background:
                        # A silent background task can end without another model turn. Give its notification time to start one.
                        background_idle_timer = threading.Timer(CLAUDE_BACKGROUND_IDLE_WAIT, end_input)
                        background_idle_timer.daemon = True
                        background_idle_timer.start()
                if claude_background or event.get('type') in ('user', 'assistant', 'stream_event', 'result') or event.get('status') == 'requesting':
                    if background_idle_timer:
                        background_idle_timer.cancel()
                        background_idle_timer = None
                if event.get('type') in ('assistant', 'stream_event') or event.get('status') == 'requesting':
                    between_claude_turns = False
                if event.get('parent_tool_use_id'):
                    continue  # a subagent's own messages and tool calls, not this conversation's
                if event.get('type') == 'control_response' and native_command and not command_validated:
                    response = event.get('response') or {}
                    if response.get('request_id') != 'native-command':
                        continue
                    command_timer.cancel()
                    if response.get('subtype') != 'success':
                        raise RuntimeError('无法读取原生指令列表，本次没有发送给模型。')
                    native_command = claude_commands.validate(job['input_text'], response.get('response'))
                    CLAUDE_COMMANDS.remember(CONFIG['claude'], str(cwd), response['response'])
                    command_validated = True
                    with LOCK:
                        job['native_command'] = native_command[0]
                        save({'jobs': True}, thread_ids={thread_id})
                    process.stdin.write(claude_input(job['input_text']))
                    process.stdin.flush()
                    continue
                if event.get('type') == 'system' and event.get('subtype') in ('status', 'compact_boundary'):
                    if event.get('subtype') == 'compact_boundary':
                        compact_completed = True
                        metadata = event.get('compact_metadata') or {}
                        pre = metadata.get('pre_tokens')
                        note = '上下文压缩完成' + ('（压缩前 %s tokens）' % format(pre, ',') if isinstance(pre, int) and pre >= 0 else '')
                        note += '，可继续当前会话。'
                        with LOCK:
                            record = {'id': job['id'] + ':compact', 'role': 'system', 'text': note}
                            job.setdefault('notes', []).append(record)
                            job['compaction'] = {'state': 'completed', **({'pre_tokens': pre} if isinstance(pre, int) and pre >= 0 else {})}
                            save({'history': True, 'jobs': True}, thread_ids={thread_id})
                        emit_stream_done(thread_id, job['id'] + ':compact', final_text=note, role='system')
                    elif event.get('status') == 'compacting':
                        emit_stream_delta(thread_id, job['id'] + ':compact', '正在压缩上下文…', role='system')
                    elif event.get('compact_result') == 'failed':
                        compact_error = str(event.get('compact_error') or '压缩未完成')[:180]
                    continue
                if event.get('type') == 'system' and event.get('subtype') == 'init':
                    with LOCK:
                        item['resumable'] = True
                        save({})
                elif event.get('type') == 'stream_event':
                    inner = event.get('event') or {}
                    itype = inner.get('type')
                    if itype == 'message_start':
                        claude_stream_seq += 1
                        claude_stream_id = f"{job['id']}:msg:{claude_stream_seq}"
                        claude_has_text = False
                        claude_blocks.clear()
                    elif itype == 'content_block_start':
                        cb = inner.get('content_block') or {}
                        cidx = inner.get('index', 0)
                        if cb.get('type') == 'text' and claude_has_text and claude_stream_id:
                            emit_stream_delta(thread_id, claude_stream_id, '\n', phase='')
                        elif cb.get('type') == 'tool_use':
                            tool_id = cb.get('id') or f'{claude_stream_seq}:{cidx}'
                            msg_id = 'tool:' + tool_id  # the same id the session's history gives this call
                            info = {'tool_id': tool_id, 'msg_id': msg_id, 'name': cb.get('name') or 'tool', 'input_buf': ''}
                            claude_blocks[cidx] = info
                            claude_tool_msgs[tool_id] = info
                            emit_stream_delta(thread_id, msg_id, f"▶ {info['name']}", phase='command', role='command')
                    elif itype == 'content_block_delta':
                        delta_obj = inner.get('delta') or {}
                        dtype = delta_obj.get('type')
                        if dtype == 'text_delta':
                            chunk = delta_obj.get('text') or ''
                            if chunk:
                                if claude_stream_id is None:
                                    claude_stream_seq += 1
                                    claude_stream_id = f"{job['id']}:msg:{claude_stream_seq}"
                                claude_has_text = True
                                emit_stream_delta(thread_id, claude_stream_id, chunk, phase='')
                        elif dtype == 'input_json_delta':
                            info = claude_blocks.get(inner.get('index', 0))
                            if info is not None:
                                info['input_buf'] += delta_obj.get('partial_json') or ''
                    elif itype == 'content_block_stop':
                        info = claude_blocks.pop(inner.get('index', 0), None)
                        if info is not None:
                            summary = native_sessions.format_tool_summary(info['name'], info['input_buf'])
                            info['summary'] = summary
                            emit_stream_done(thread_id, info['msg_id'], final_text=summary, phase='command', role='command')
                elif event.get('type') == 'user':
                    if event.get('isReplay') and event.get('uuid'):
                        mark_steer_delivered(job, event['uuid'])  # the turn took a message sent while it ran
                    content = (event.get('message') or {}).get('content')
                    if isinstance(content, list):
                        for part in content:
                            if not isinstance(part, dict) or part.get('type') != 'tool_result':
                                continue
                            tool_id = part.get('tool_use_id')
                            info = claude_tool_msgs.pop(tool_id, None)
                            if info is None:
                                continue
                            summary = native_sessions.command_text(info.get('summary') or f"▶ {info['name']}", info['name'],
                                                                   native_sessions.tool_output(part))
                            with LOCK:
                                append_message(item, {'id': info['msg_id'], 'role': 'command',
                                                         'phase': 'command', 'text': summary})
                                item['updated_at'] = time.time()
                            emit_stream_done(thread_id, info['msg_id'], final_text=summary, phase='command', role='command')
                elif event.get('type') == 'assistant':
                    text = '\n'.join(part.get('text', '') for part in event.get('message', {}).get('content', []) if part.get('type') == 'text')
                    phase = 'final_answer' if event.get('message', {}).get('stop_reason') == 'end_turn' else 'commentary'
                    final_id = event.get('uuid') or claude_stream_id or (job['id'] + ':' + str(uuid.uuid4()))
                    if text:
                        with LOCK:
                            append_message(item, {'id': final_id, 'role': 'assistant',
                                                     'phase': phase, 'text': text[:30000]})
                            item['last_message_at'] = item['updated_at'] = time.time()
                            save({'projects': True, 'history': True}, thread_ids={thread_id})
                        last_assistant_id = final_id
                        if claude_stream_id:
                            emit_stream_done(thread_id, claude_stream_id, final_text=text, phase=phase, final_id=final_id)
                    elif claude_stream_id:
                        emit_stream_done(thread_id, claude_stream_id, phase=phase)
                    claude_stream_id = None
                    claude_has_text = False
                elif event.get('type') == 'result':
                    # Keep the same process writable until its background work has settled.
                    result = event
                    between_claude_turns = bool(claude_background) and not event.get('is_error')
                    if not between_claude_turns:
                        end_input()
            end_input()
            code = process.wait()
        if stderr_thread is not None and not kept_warm:
            stderr_thread.join(timeout=1)
        if native_command and not command_validated:
            raise RuntimeError('原生指令初始化未完成，本次没有发送给模型。')
        if native_command and native_command[0] == 'compact' and not compact_completed:
            raise RuntimeError('未完成压缩：' + (compact_error or str((result or {}).get('result') or '未收到原生压缩完成记录'))[:180])
        if code or not result or result.get('is_error'):
            detail = ''
            if isinstance(result, dict):
                # Claude puts the reason in `result` (is_error) or `errors`, not in `error`.
                errors = result.get('errors')
                detail = (result.get('error') or ('; '.join(map(str, errors)) if isinstance(errors, list) else '')
                          or (result.get('result') if result.get('is_error') and isinstance(result.get('result'), str) else ''))
            detail = codex_error(detail or (stderr_tail[-1] if stderr_tail else ''))
            detail = detail.strip()[:180] if isinstance(detail, str) else ''
            # agy reports a missing sign-in in English ("authentication failed or timed out"); say what to do instead.
            # Only agy's own error and its sign-in hint count, never a reply or a command's output.
            agy_error = result.get('error') if isinstance(result, dict) else ''
            if provider == 'gemini' and (gemini_signed_out(agy_error) or any(GEMINI_LOGIN_HINT.search(line) for line in stderr_tail)):
                raise RuntimeError(GEMINI_SIGN_IN)
            if detail:
                raise RuntimeError(f'AI 执行未成功：{detail}')
            raise RuntimeError('AI 执行未成功，请检查设备上的登录、额度或任务权限后重试')
        if gemini_compact:
            if not compact_completed:
                raise RuntimeError('未完成压缩：Gemini 未返回原生压缩完成记录')
            with LOCK:
                job['compaction'] = {'state': 'completed'}
                note = {'id': job['id'] + ':compact', 'role': 'system', 'text': '已压缩上下文，继续使用原 Gemini 会话', 'timestamp': time.time()}
                job.setdefault('notes', []).append(note)
                append_message(item, note)
            emit_stream_done(thread_id, note['id'], final_text=note['text'], role='system')
        if compact_id:
            with LOCK:
                job['status'] = 'completed'
                job['compaction'] = {'state': 'completed'}
            return
        with LOCK:
            final = result.get('result', '')
            last = next((m for m in reversed(item['messages']) if m['id'] == last_assistant_id), None) if last_assistant_id else None
            if last is None:
                last = next((m for m in reversed(item['messages']) if m['id'].startswith(job['id']) and m['role'] == 'assistant'), None)
            # agy's response joins every reply of the turn: when it ends with the last stored reply, that is the answer.
            if last and (not final or last['text'].strip() == final.strip()
                         or (provider == 'gemini' and final.strip().endswith(last['text'].strip()))):
                last['phase'] = 'final_answer'
                if len(last.get('text', '')) >= 30000 and len(final) > len(last.get('text', '')):
                    job['reply_export_error'] = {'status': 409, 'error': '无法确认原生最终回复是否完整，未转发截断内容'}
                else:
                    job['reply_message_id'] = last['id']
                    job['reply_snapshot'] = {key: last[key] for key in ('id', 'role', 'phase', 'text', 'attachments') if key in last}
            elif final:
                item['last_message_at'] = time.time()
                append_message(item, {'id': job['id'] + ':final', 'role': 'assistant', 'phase': 'final_answer', 'text': final[:30000]})
                if len(final) > forward_export.MAX_TEXT:
                    job['reply_export_error'] = {'status': 413, 'error': '最终回复超过转发正文预算，未转发截断内容'}
                else:
                    job['reply_message_id'] = job['id'] + ':final'
                    job['reply_snapshot'] = {'id': job['reply_message_id'], 'role': 'assistant', 'phase': 'final_answer', 'text': final}
            if native_command or gemini_query:
                # Native commands can return text without persisting an assistant in the transcript.
                # Keep the result in bridge notes so a history refresh cannot hide it.
                if final:
                    job.setdefault('notes', []).append({'id': last['id'] if last else job['id'] + ':final',
                                                        'role': 'assistant', 'phase': 'final_answer', 'text': final[:30000]})
                name, args = native_command or ('', '')
                if name == 'model' and args in {m['id'] for m in model_catalog() if m['provider'] == 'claude'} and not re.search(r'not found|invalid|unavailable|error', final, re.I):
                    item['model'] = args
                if name == 'rename' and args and not re.search(r'error|invalid', final, re.I):
                    item['title'] = args[:80]
            job['status'] = 'completed'
            if not gemini_query: item['resumable'] = True
    except Exception as exc:
        with LOCK:
            job['status'] = 'cancelled' if job.get('cancel_requested') else 'failed'
            job['error'] = str(exc)[:250] if isinstance(exc, RuntimeError) else 'AI 进程启动失败，请检查桥接服务'
            if job['status'] == 'failed' and provider in CLI_LOGIN.binaries and (
                    (provider == 'gemini' and job['error'] == GEMINI_SIGN_IN) or
                    (provider == 'codex' and re.search(
                        r'not logged in|please (?:log|sign) in(?: again)?|refresh[_ ]token[_ ](?:expired|reused|invalidated)|'
                        r'(?:authentication|login) required|run .?codex login\b', job['error'], re.I))):
                job['login_required'] = provider
                ACCOUNT_DETAILS.invalidate(provider)
    finally:
        if background_idle_timer:
            background_idle_timer.cancel()
        if command_timer is not None:
            command_timer.cancel()
        if gemini_startup_timer is not None:
            gemini_startup_timer.cancel()
        with LOCK:
            RUNNING.pop(job['id'], None)
            for approval in job.get('approvals', ()):
                if approval['status'] == 'pending':
                    approval['status'] = 'expired'  # the turn ended (stopped or failed) before anyone answered
        if not kept_warm and process is not None:
            _reap_process(process)
        if process is not None and native_command and not command_validated and isinstance(getattr(process, 'pid', None), int):
            # This initializer belongs to this rejected command, not another native window.
            # Reap it before releasing the job so retries cannot accumulate owned children.
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                    process.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            except OSError:
                pass
        if gemini_control and process is not None:
            # Commands use dedicated children, never the warm chat worker.
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                    process.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            except OSError:
                pass
            if stderr_thread is not None:
                stderr_thread.join(timeout=1)
            for name in ('stdin', 'stdout', 'stderr'):
                stream = getattr(process, name, None)
                if stream is not None:
                    try: stream.close()
                    except OSError: pass
        clear_thread_streams(thread_id)
        if provider == 'gemini' and GEMINI_ACCOUNT is not None:
            GEMINI_ACCOUNT.refresh_soon()  # the task used quota (or found agy signed out): show it now, not in 5 minutes
        with LOCK:
            request = job.get('interrupt_request') or {}
            if request.get('turn_id') == job.get('current_turn_id') and request.get('outcome') == 'interrupted':
                job['status'] = 'cancelled'
            elif request.get('status') == 'requested' and provider != 'codex':
                request['status'] = 'completed'
            settle_steers(job)
            item['updated_at'] = item['bridge_finished_at'] = time.time()
            phase, text = {'completed': ('turn_completed', '本轮已完成'), 'cancelled': ('turn_interrupted', '已停止')}.get(
                job['status'], ('turn_failed', job.get('error', '执行失败')))
            if compact_id and job['status'] == 'completed':
                text = '已压缩上下文'
            append_message(item, {'id': job['id'] + ':end', 'role': 'system', 'phase': phase, 'text': text,
                                     'completed_at': time.time()})
            save({'projects': True, 'history': True, 'jobs': True}, thread_ids={thread_id})
        for _, confirmed in list(steer_calls.values()):
            confirmed.set()  # steer requests Codex never answered: theirs are settled above
        for receipt in list(goal_calls.values()):
            if receipt.get('error') is None and receipt.get('reply') is None:
                receipt['error'] = codex_native.CodexRpcError('Native connection closed; operation result may be unknown')
            receipt['event'].set()


def codex_error(text):
    """Codex's own error text, or a clear reason for the one users hit: the thread is open in another window."""
    return CODEX_OPEN_ELSEWHERE if 'active writer' in str(text) else text


def descendants(pid):
    """Every process below pid (children, their children, …), from the parent links in /proc."""
    children = {}
    for entry in os.listdir('/proc'):
        if entry.isdigit():
            try:
                with open(f'/proc/{entry}/stat', 'rb') as stat:
                    parent = int(stat.read().rsplit(b')', 1)[1].split()[1])  # the name before ')' may hold spaces
            except (OSError, ValueError, IndexError):
                continue  # it ended meanwhile
            children.setdefault(parent, []).append(int(entry))
    found, pending = [], [pid]
    while pending:
        below = children.get(pending.pop(), [])
        found += below
        pending += below
    return found



def _reap_process(proc):
    """Ensure a non-warm subprocess exits cleanly and releases pipe FDs without leaving zombies."""
    if proc is None:
        return
    try:
        if getattr(proc, 'stdin', None) and not getattr(proc.stdin, 'closed', False):
            proc.stdin.close()
    except (OSError, ValueError):
        pass
    if callable(getattr(proc, 'poll', None)) and proc.poll() is None:
        try:
            if os.name != 'nt' and isinstance(getattr(proc, 'pid', None), int) and proc.pid > 1:
                os.killpg(proc.pid, signal.SIGTERM)
            elif hasattr(proc, 'terminate'):
                proc.terminate()
        except (OSError, ProcessLookupError):
            pass
        try:
            proc.wait(timeout=2)
        except Exception:
            try:
                if os.name != 'nt' and isinstance(getattr(proc, 'pid', None), int) and proc.pid > 1:
                    os.killpg(proc.pid, signal.SIGKILL)
                elif hasattr(proc, 'kill'):
                    proc.kill()
            except (OSError, ProcessLookupError):
                pass
            try:
                proc.wait(timeout=1)
            except Exception:
                pass
    for stream_name in ('stdout', 'stderr'):
        stream = getattr(proc, stream_name, None)
        if stream is not None and callable(getattr(stream, 'close', None)):
            try:
                stream.close()
            except (OSError, ValueError):
                pass


def _close_gemini_entry(entry):
    if not entry:
        return
    timer = entry.get('timer')
    if timer is not None:
        try:
            timer.cancel()
        except Exception:
            pass
        entry['timer'] = None
    proc = entry.get('process')
    if proc is not None:
        try:
            if getattr(proc, 'stdin', None):
                proc.stdin.close()
        except (OSError, ValueError):
            pass
        if callable(getattr(proc, 'poll', None)) and proc.poll() is None:
            try:
                proc.wait(timeout=2)
            except (TypeError, OSError, subprocess.TimeoutExpired):
                pass
        _reap_process(proc)
    stderr_thread = entry.get('stderr_thread')
    if stderr_thread is not None and stderr_thread.is_alive():
        try:
            stderr_thread.join(timeout=1)
        except RuntimeError:
            pass


def _gemini_pool_acquire(thread_id, native_id, cwd, model):
    with GEMINI_POOL_LOCK:
        entry = GEMINI_POOL.pop(thread_id, None)
        if entry is None:
            return None
        timer = entry.get('timer')
        if timer is not None:
            timer.cancel()
            entry['timer'] = None
    proc = entry.get('process')
    valid = (
        bool(native_id)
        and entry.get('native_id') == native_id
        and entry.get('cwd') == cwd
        and entry.get('model') == model
        and proc is not None
        and callable(getattr(proc, 'poll', None))
        and proc.poll() is None
        and getattr(proc, 'stdin', None) is not None
        and not getattr(proc.stdin, 'closed', False)
    )
    if valid:
        tail = entry.get('stderr_tail')
        if tail is not None:
            tail.clear()
        return entry
    threading.Thread(target=_close_gemini_entry, args=(entry,), daemon=True).start()
    return None


def _gemini_pool_release(thread_id, entry):
    max_idle = GEMINI_POOL_MAX_IDLE
    idle_seconds = GEMINI_POOL_IDLE_SECONDS
    if max_idle <= 0 or idle_seconds <= 0 or not entry.get('native_id'):
        _close_gemini_entry(entry)
        return False
    evict = []
    with GEMINI_POOL_LOCK:
        previous = GEMINI_POOL.pop(thread_id, None)
        if previous is not None:
            if previous.get('timer') is not None:
                previous['timer'].cancel()
                previous['timer'] = None
            evict.append(previous)
        entry['last_used'] = time.monotonic()

        def expire(tid=thread_id, target=entry):
            expired = None
            with GEMINI_POOL_LOCK:
                if GEMINI_POOL.get(tid) is target:
                    expired = GEMINI_POOL.pop(tid)
            if expired is not None:
                _close_gemini_entry(expired)

        timer = threading.Timer(idle_seconds, expire)
        timer.daemon = True
        entry['timer'] = timer
        GEMINI_POOL[thread_id] = entry
        timer.start()
        while len(GEMINI_POOL) > max_idle:
            oldest_tid = min(
                (tid for tid in GEMINI_POOL if tid != thread_id),
                key=lambda tid: GEMINI_POOL[tid].get('last_used', 0),
                default=None,
            )
            if oldest_tid is None:
                break
            old = GEMINI_POOL.pop(oldest_tid)
            if old.get('timer') is not None:
                old['timer'].cancel()
                old['timer'] = None
            evict.append(old)
    for old in evict:
        threading.Thread(target=_close_gemini_entry, args=(old,), daemon=True).start()
    return True


def _acp_tool_output_text(update):
    raw_out = update.get('rawOutput')
    if isinstance(raw_out, dict) and raw_out.get('output'):
        return str(raw_out['output'])
    if isinstance(raw_out, str) and raw_out:
        return raw_out
    parts = []
    for entry in (update.get('content') or []):
        if isinstance(entry, dict):
            inner = entry.get('content') if isinstance(entry.get('content'), dict) else entry
            if isinstance(inner, dict) and inner.get('text'):
                parts.append(str(inner['text']))
    return '\n'.join(parts)


def _run_gemini_acp_turn(job, item, thread_id, native_id, resume, cwd):
    """Execute one Gemini turn over the single persistent `agy acp` shared daemon."""
    status_id = job['id'] + ':status'
    status_active = [True]

    def clear_status():
        if status_active[0]:
            status_active[0] = False
            emit_stream_status(thread_id, status_id, '')

    emit_stream_status(thread_id, status_id, 'Gemini 思考中…' if GEMINI_ACP.is_running() else '正在启动 Gemini…')
    last_err = None
    sid = None
    for attempt in range(2):
        try:
            try:
                sid = GEMINI_ACP.open_session(native_id=native_id if resume else None, cwd=cwd, model=job['model'])
            except gemini_acp.AcpSessionNotFoundError:
                resume = False
                sid = GEMINI_ACP.open_session(native_id=None, cwd=cwd, model=job['model'])
            break
        except gemini_acp.AcpDisconnectedError as exc:
            last_err = exc
            if attempt == 0 and not job.get('cancel_requested'):
                continue
            raise
    if not sid:
        raise last_err or gemini_acp.AcpError('Failed to open Gemini ACP session')

    sid_ref = [sid]
    steer_open = [True]

    def acp_steer(steer_text, message_id):
        if not steer_open[0] or job.get('cancel_requested'):
            return False
        return GEMINI_ACP.steer_prompt(sid_ref[0], steer_text, steer_id=message_id)

    with LOCK:
        item['native_id'] = sid
        item['native_store'] = 'cli'
        item['resumable'] = True
        save({})
        job['current_turn_id'] = job['id']
        acp_handle = {
            'process': GEMINI_ACP._proc,
            'shared_process': True,
            'interrupt': lambda: GEMINI_ACP.cancel_session(sid_ref[0]),
            'steer': acp_steer,
            'answers': {},
            'turn_id': job['id'],
        }
        RUNNING[job['id']] = acp_handle
        stop_now = job.get('cancel_requested')

    if stop_now:
        clear_status()
        GEMINI_ACP.cancel_session(sid)
        return {'code': 1, 'result': {'is_error': True, 'error': '已停止'}, 'last_assistant_id': None, 'stderr_tail': deque()}

    if status_active[0]:
        emit_stream_status(thread_id, status_id, 'Gemini 思考中…')

    acp_text_steps = {}
    acp_text_seq = [0]
    acp_active_msg_key = [None]
    acp_active_msg_id = [None]
    acp_cmd_steps = {}
    acp_hidden_tools = set()
    acp_ask_tools = set()
    acp_done_tools = set()
    acp_saved = set()
    last_assistant = [None]
    all_final_texts = []
    got_any_update = [False]

    def finalize_text_step():
        msg_id = acp_active_msg_id[0]
        acp_active_msg_key[0] = None
        acp_active_msg_id[0] = None
        if not msg_id or msg_id not in acp_text_steps:
            return
        text = acp_text_steps.pop(msg_id, '').strip()
        if text:
            all_final_texts.append(text)
            with LOCK:
                append_message(item, {'id': msg_id, 'role': 'assistant', 'phase': 'commentary', 'text': text[:30000]})
                item['last_message_at'] = item['updated_at'] = time.time()
                save({'history': True}, thread_ids={thread_id})
            last_assistant[0] = msg_id
            emit_stream_done(thread_id, msg_id, final_text=text, phase='commentary')
        else:
            emit_stream_done(thread_id, msg_id, phase='commentary')

    def on_update(update):
        got_any_update[0] = True
        utype = update.get('sessionUpdate') or ''
        if utype == 'agent_message_chunk':
            content = update.get('content') or {}
            if content.get('type') != 'text':
                return
            delta = content.get('text') or ''
            if not delta:
                return
            clear_status()
            msg_key = str(update.get('messageId') or 'agent')
            if acp_active_msg_id[0] and acp_active_msg_key[0] != msg_key:
                finalize_text_step()
            if not acp_active_msg_id[0]:
                acp_text_seq[0] += 1
                acp_active_msg_key[0] = msg_key
                acp_active_msg_id[0] = f"{job['id']}:acp:{acp_text_seq[0]}:{msg_key}"
                acp_text_steps[acp_active_msg_id[0]] = ''
            msg_id = acp_active_msg_id[0]
            acp_text_steps[msg_id] += delta
            emit_stream_delta(thread_id, msg_id, delta, phase='')
            return

        if utype in ('tool_call', 'tool_call_update'):
            if acp_active_msg_id[0]:
                finalize_text_step()
            tool_name = update.get('name') or ''
            tool_id = str(update.get('toolCallId') or 'tool')
            tool_status = str(update.get('status') or '').lower()
            if tool_name in native_sessions.GEMINI_HIDDEN_TOOLS:
                acp_hidden_tools.add(tool_id)
                return
            if tool_id in acp_hidden_tools:
                return
            if tool_name == 'ask_question' or tool_id in acp_ask_tools:
                acp_ask_tools.add(tool_id)
                msg_id = f"{job['id']}:ask:{tool_id}"
                if tool_status in ('completed', 'done', 'in_progress') and msg_id not in acp_saved:
                    try:
                        found = native_sessions.gemini_pending_question(sid)
                    except Exception:
                        found = None
                    if found:
                        clear_status()
                        acp_saved.add(msg_id)
                        with LOCK:
                            append_message(item, {**found, 'id': msg_id})
                            item['last_message_at'] = item['updated_at'] = time.time()
                            publish_changes({'projects': True}, thread_ids={thread_id})
                        emit_stream_done(thread_id, msg_id, final_text=found['text'], phase=found['phase'], role=found['role'])
                return
            if tool_id in acp_done_tools:
                return
            clear_status()
            msg_id = f"{job['id']}:cmd:{tool_id}"
            args = update.get('args') or update.get('rawInput') or {}
            if tool_id not in acp_cmd_steps:
                header = native_sessions.gemini_tool_summary(tool_name or (update.get('kind') or 'tool'), args if isinstance(args, dict) else {})
                acp_cmd_steps[tool_id] = header
                emit_stream_delta(thread_id, msg_id, header, phase='command', role='command')
            if tool_status in ('completed', 'failed', 'error', 'done'):
                acp_done_tools.add(tool_id)
                output = ANSI_ESCAPE.sub('', _acp_tool_output_text(update)).replace('\r\n', '\n').strip()
                if output and acp_cmd_steps[tool_id].startswith('$ '):
                    tail_out = '\n' + output[-2000:]
                    acp_cmd_steps[tool_id] = (acp_cmd_steps[tool_id] + tail_out)[-4000:]
                    emit_stream_delta(thread_id, msg_id, tail_out, phase='command', role='command')
                final_cmd = acp_cmd_steps.pop(tool_id, '').strip()
                if final_cmd and msg_id not in acp_saved:
                    acp_saved.add(msg_id)
                    with LOCK:
                        append_message(item, {'id': msg_id, 'role': 'command', 'phase': 'command', 'text': final_cmd[:4000]})
                        item['updated_at'] = time.time()
                emit_stream_done(thread_id, msg_id, final_text=final_cmd, phase='command', role='command')

    def on_steer_rejected(message_id, _err):
        with LOCK:
            requeue_steer(job, message_id)

    stderr_snapshot = deque(maxlen=20)
    resp = None
    try:
        for prompt_attempt in range(2):
            try:
                resp = GEMINI_ACP.run_prompt(
                    sid_ref[0],
                    job['input_text'],
                    on_update=on_update,
                    on_started=lambda: GEMINI_ACP.cancel_session(sid_ref[0]) if job.get('cancel_requested') else None,
                    on_steered=lambda _mid: finalize_text_step(),
                    on_steer_accepted=lambda mid: mark_steer_delivered(job, mid),
                    on_steer_rejected=on_steer_rejected,
                )
                break
            except gemini_acp.AcpDisconnectedError as exc:
                if prompt_attempt == 0 and not got_any_update[0] and not job.get('cancel_requested'):
                    try:
                        sid = GEMINI_ACP.open_session(native_id=sid_ref[0], cwd=cwd, model=job['model'])
                        sid_ref[0] = sid
                        with LOCK:
                            if job['id'] in RUNNING:
                                RUNNING[job['id']]['process'] = GEMINI_ACP._proc
                                RUNNING[job['id']]['interrupt'] = lambda: GEMINI_ACP.cancel_session(sid_ref[0])
                        continue
                    except Exception:
                        pass
                clear_status()
                for line in GEMINI_ACP.stderr_summary().splitlines()[-20:]:
                    stderr_snapshot.append(line)
                if acp_active_msg_id[0]:
                    finalize_text_step()
                for tid_k, text in list(acp_cmd_steps.items()):
                    if text.strip():
                        with LOCK:
                            append_message(item, {'id': f"{job['id']}:cmd:{tid_k}", 'role': 'command', 'phase': 'command', 'text': text.strip()[:4000]})
                return {'code': 1, 'result': {'is_error': True, 'error': str(exc)}, 'last_assistant_id': last_assistant[0], 'stderr_tail': stderr_snapshot}
    finally:
        steer_open[0] = False
        with LOCK:
            if job['id'] in RUNNING:
                RUNNING[job['id']]['steer'] = None

    clear_status()
    if acp_active_msg_id[0]:
        finalize_text_step()
    for line in GEMINI_ACP.stderr_summary().splitlines()[-20:]:
        stderr_snapshot.append(line)

    if 'error' in resp:
        err_msg = gemini_acp._extract_error_message(resp['error'])
        return {'code': 1, 'result': {'is_error': True, 'error': err_msg}, 'last_assistant_id': last_assistant[0], 'stderr_tail': stderr_snapshot}

    res_obj = resp.get('result') or {}
    stop_reason = str(res_obj.get('stopReason') or '').lower()
    if stop_reason == 'cancelled' or job.get('cancel_requested'):
        for tid_k, text in list(acp_cmd_steps.items()):
            if text.strip():
                with LOCK:
                    append_message(item, {'id': f"{job['id']}:cmd:{tid_k}", 'role': 'command', 'phase': 'command', 'text': text.strip()[:4000]})
        return {'code': 1, 'result': {'is_error': True, 'error': '已停止'}, 'last_assistant_id': last_assistant[0], 'stderr_tail': stderr_snapshot}

    for tid_k, text in list(acp_cmd_steps.items()):
        if text.strip():
            msg_id = f"{job['id']}:cmd:{tid_k}"
            if msg_id not in acp_saved:
                acp_saved.add(msg_id)
                with LOCK:
                    append_message(item, {'id': msg_id, 'role': 'command', 'phase': 'command', 'text': text.strip()[:4000]})
            emit_stream_done(thread_id, msg_id, final_text=text.strip(), phase='command', role='command')

    final_text = all_final_texts[-1] if all_final_texts else ''
    return {'code': 0, 'result': {'is_error': False, 'result': final_text}, 'last_assistant_id': last_assistant[0], 'stderr_tail': stderr_snapshot}


def _gemini_pool_discard(thread_id, *, sync=False):
    with GEMINI_POOL_LOCK:
        entry = GEMINI_POOL.pop(thread_id, None)
        if entry is not None and entry.get('timer') is not None:
            entry['timer'].cancel()
            entry['timer'] = None
    if entry is not None:
        if sync:
            _close_gemini_entry(entry)
        else:
            threading.Thread(target=_close_gemini_entry, args=(entry,), daemon=True).start()


def _gemini_pool_close_all():
    with GEMINI_POOL_LOCK:
        entries = list(GEMINI_POOL.values())
        GEMINI_POOL.clear()
        for entry in entries:
            if entry.get('timer') is not None:
                entry['timer'].cancel()
                entry['timer'] = None
    for entry in entries:
        _close_gemini_entry(entry)


atexit.register(_gemini_pool_close_all)

def interrupt_job(handle, *, strict=False, force_after=True):
    # Shared persistent daemons (e.g. `agy acp`) cancel a single session cleanly via RPC; never kill the shared daemon.
    if handle.get('shared_process') and handle.get('interrupt'):
        try:
            sent = handle['interrupt']()
        except (OSError, ValueError, gemini_acp.AcpDisconnectedError):
            if strict:
                raise OSError('Shared daemon disconnected') from None
            return None
        if strict and sent is False:
            raise OSError('Shared daemon is not running')
        return sent
    # Ask the task to stop (Codex: the same turn/interrupt its own clients send; others: SIGTERM to the
    # process group), then kill it if it is still running after STOP_GRACE seconds.
    process = handle['process']
    if strict and process.poll() is not None:
        return
    if not isinstance(process.pid, int) or process.pid <= 1:
        if strict: raise OSError('Invalid process identity')
        return  # killpg(1) is kill(-1): it would signal every process of this account
    receipt = None
    try:
        if handle.get('interrupt'):
            receipt = handle['interrupt']()
        elif os.name == 'nt':
            process.terminate()
        else:
            os.killpg(process.pid, signal.SIGTERM)
    except (OSError, ValueError):
        if strict: raise
    if not force_after:
        return receipt
    def force():
        if process.poll() is None:
            if os.name == 'nt':
                try: process.kill()
                except OSError: pass
                return
            # agy runs each command in a session of its own, out of reach of the group kill: kill everything below it first.
            # macOS runs Claude and Codex in a dedicated process group. The
            # Linux agy workaround uses /proc, which does not exist on macOS.
            for pid in ([] if sys.platform == 'darwin' else descendants(process.pid)):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                pass
    timer = threading.Timer(STOP_GRACE, force)
    timer.daemon = True
    timer.start()


_CODEX_FORKS = set()


def fork_codex_thread(thread_id, title):
    """Explicit native continuation for an idle thread owned by a different Codex process."""
    if not isinstance(title, str) or not title.strip() or len(title) > 200 or re.search(r'[\x00-\x1f\x7f]', title):
        raise ValueError('请输入 1 至 200 字的单行会话名称')
    title = title.strip()
    with LOCK:
        source = STATE['threads'].get(thread_id)
        if not source or source.get('provider') != 'codex' or not source.get('resumable'):
            raise KeyError(thread_id)
        native_id = source.get('native_id') or thread_id
        cwd = source.get('cwd')
        if not cwd or not Path(cwd).is_dir():
            raise ValueError('原会话项目目录不可用')
        if thread_id in _CODEX_FORKS:
            raise RuntimeError('正在创建接续会话，请勿重复提交')
        if source.get('external_active') or any(j['thread_id'] == thread_id and j['status'] in ('running', 'waiting')
                                                for j in STATE['jobs'].values()):
            raise RuntimeError('原会话仍有任务，请等本轮结束后再接续')
        if not native_sessions.codex_thread_open(native_id):
            raise RuntimeError('原窗口已释放会话，请刷新后直接在原会话发送')
        source = dict(source)
        _CODEX_FORKS.add(thread_id)
    try:
        binary = native_sessions.codex_binary()
        latest = codex_native.rpc_call(binary, 'thread/turns/list', {'threadId': native_id, 'limit': 1}, timeout=5)
        last = next(iter(latest.get('data') or []), {})
        if not last.get('id') or last.get('status') not in ('completed', 'interrupted', 'failed'):
            raise RuntimeError('未确认原会话已空闲，请等本轮结束再接续')
        # Pin the last completed turn. A source with an active goal must not start work on fork.
        result = codex_native.rpc_call(binary, 'thread/fork', {
            'threadId': native_id, 'lastTurnId': last['id'], 'cwd': cwd,
            'excludeTurns': True, 'deferGoalContinuation': True,
        }, timeout=10)
        branch = result.get('thread') or {}
        tid = branch.get('id')
        if (not isinstance(tid, str) or not re.fullmatch(r'[0-9a-f-]{36}', tid) or tid in (native_id, thread_id)
                or branch.get('forkedFromId') != native_id or branch.get('cwd') != cwd):
            raise RuntimeError('未能核实 Codex 分支，请刷新会话列表确认')
        try:
            parents = native_sessions.codex_fork_history(source, branch)
        except (KeyError, OSError, ValueError, TypeError) as error:
            raise RuntimeError('分支已创建，但历史暂不可读取，请刷新列表核对') from error
        with LOCK:
            # Native discovery may already have found the new branch while the RPC was returning.
            item = STATE['threads'].setdefault(tid, {'id': tid, 'messages': [], 'provider': 'codex', 'native_id': tid})
            if item.get('provider') != 'codex' or item.get('native_id') != tid:
                raise RuntimeError('新会话身份冲突，请刷新会话列表')
            item.update(title=title, title_override=title, continued_from=thread_id, imported=True, codex_parents=parents,
                        session_origin='cli',
                        cwd=cwd, updated_at=time.time(), model=source.get('model') or result.get('model') or 'default',
                        native_path=branch.get('path') or '', resumable=True, permission=source.get('permission', 'full'))
            queue_codex_name(item)
            save({'projects': True, 'history': True}, thread_ids={tid})
        return {'thread_id': tid, 'title': title, 'continued_from': thread_id}
    except codex_native.CodexRpcError as error:
        raise RuntimeError('Codex 暂时无法确认接续结果，请刷新会话列表后重试。原会话已保留。') from error
    finally:
        with LOCK:
            _CODEX_FORKS.discard(thread_id)


CODEX_NAME_WAKE = threading.Event()


def queue_codex_name(item):
    """Under LOCK, persist rename intent with the caller's next save. Never send a prompt as a name."""
    if item.get('provider') == 'codex' and item.get('title_override'):
        item.pop('codex_name_synced_at', None)
        item['codex_name_pending'] = True
        CODEX_NAME_WAKE.set()


def sync_codex_names():
    """One writer, independent of turn execution. A slow CLI must not hold the bridge lock."""
    with LOCK:
        pending = [tid for tid, item in STATE['threads'].items() if item.get('codex_name_pending')]
    retry = False
    for tid in pending:
        with LOCK:
            item = STATE['threads'].get(tid)
            if not item or not item.get('codex_name_pending'):
                continue
            native_id, name = codex_session_id(item), item.get('title_override')
            if not native_id or not name:
                continue  # A named empty session wakes us again at its first turn.
        try:
            codex_native.rpc_call(native_sessions.codex_binary(), 'thread/name/set',
                                  {'threadId': native_id, 'name': name}, timeout=6)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            print('Codex name sync deferred:', tid, type(exc).__name__, flush=True)
            retry = True
            continue
        with LOCK:
            # A second rename or replacement thread may have arrived while the RPC ran.
            if (STATE['threads'].get(tid) is item and codex_session_id(item) == native_id
                    and item.get('title_override') == name):
                item.pop('codex_name_pending', None)
                item['codex_name_synced_at'] = time.time()
                save({'projects': True}, thread_ids={tid})
    return retry


def codex_name_worker():
    while True:
        CODEX_NAME_WAKE.clear()  # also scan persisted pending names once at startup
        try:
            retry = LIVE.current['sync_codex_names']()
        except Exception as exc:
            print('Codex name sync failed:', type(exc).__name__, flush=True)
            retry = True
        CODEX_NAME_WAKE.wait(60 if retry else None)


def delete_thread(thread_id):
    global _SOURCE_MIGRATION_PENDING
    with LOCK:
        item = STATE['threads'][thread_id]
        if item.get('provider', 'claude') not in ENABLED:
            raise KeyError(thread_id)
        busy = thread_id in _CODEX_FORKS or any(
            job_id in RUNNING and job.get('thread_id') == thread_id for job_id, job in STATE['jobs'].items())
        if item.get('provider') == 'codex':
            native_id = codex_session_id(item)
            if native_id and native_sessions.codex_thread_open(native_id):
                busy = True
        if _SOURCE_MIGRATION_PENDING:
            queue_recovery.backup_file(STATE_FILE)
        result = session_policy.delete_session(STATE, thread_id, busy=busy,
            persist=lambda value: queue_recovery.atomic_json(STATE_FILE, value))
        _SOURCE_MIGRATION_PENDING = False
        LOCK.notify_all()
    clear_thread_streams(thread_id)
    publish_changes({'projects': True, 'jobs': True}, thread_ids={thread_id})
    if item.get('provider') == 'gemini':
        _gemini_pool_discard(thread_id)
        if GEMINI_ACP is not None and item.get('native_id'):
            threading.Thread(target=GEMINI_ACP.drop_session, args=(item.get('native_id'),), daemon=True).start()
    if item.get('native_path'):
        native_sessions.forget(item['native_path'])
    return result


def rename_thread(thread_id, title):
    """Save the display name immediately, even while native Codex is unavailable."""
    if not isinstance(title, str) or not title.strip() or len(title) > 200 or re.search(r'[\x00-\x1f\x7f]', title):
        raise ValueError('请输入 1 至 200 字的单行会话名称')
    title = title.strip()
    with LOCK:
        item = STATE['threads'].get(thread_id)
        if item is None:
            raise KeyError(thread_id)
        # Re-saving a pre-sync web alias explicitly requests its first native write.
        if item.get('title_override') != title or item['title'] != title or codex_session_id(item):
            item.pop('untitled', None)  # named now: its first message no longer names it
            item.update(title=title, title_override=title)
            queue_codex_name(item)
            save({'projects': True}, thread_ids={thread_id})
    return {'ok': True, 'title': title}


def edit_waiting_job(job_id, payload=None):
    with LOCK:
        job = STATE['jobs'].get(job_id)
        if job and job.get('codex_compact'):
            raise queue_edit.EditError(409, '压缩任务不能编辑')
        if job and job.get('gemini_command'):
            raise queue_edit.EditError(409, '原生指令任务不能编辑，请取消后重新发送')
        if payload is None:
            return queue_edit.snapshot(job, user_text)
        updated = queue_edit.candidate(job, payload, user_text)
        if STATE['threads'][job['thread_id']].get('provider') == 'codex' and re.match(r'^/compact(?:\s|$)', updated['draft_text'].strip(), re.I):
            raise queue_edit.EditError(400, '请等待排队消息完成后单独压缩上下文')
        if STATE['threads'][job['thread_id']].get('provider', 'claude') == 'claude':
            command = claude_commands.parse(updated['draft_text'])
            if command and command[0] in claude_commands.BLOCKED:
                raise queue_edit.EditError(400, claude_commands.BLOCKED[command[0]])
        if STATE['threads'][job['thread_id']].get('provider') == 'gemini' and gemini_commands.parse(updated['draft_text']):
            raise queue_edit.EditError(400, 'Gemini 原生指令请单独发送，不能从排队消息编辑')
        revision = STATE['revision'] + 1
        durable = {**STATE, 'jobs': {**STATE['jobs'], job_id: updated}, 'revision': revision}
        queue_edit.atomic_json(STATE_FILE, durable)
        STATE['jobs'][job_id], STATE['revision'] = updated, revision
        LOCK.notify_all()
        publish_changes({'jobs': True, 'history': True}, thread_ids={job['thread_id']})
        return queue_edit.snapshot(updated, user_text)


def cancel_waiting_job(job_id):
    """Claiming and cancellation share LOCK: a started turn is never interrupted here."""
    with LOCK:
        job = STATE['jobs'].get(job_id)
        if job is None:
            raise KeyError(job_id)
        if job['status'] == 'waiting':
            job.update(status='cancelled', dropped=True)
            save({'projects': True, 'jobs': True, 'history': True}, thread_ids={job['thread_id']})
        elif job['status'] != 'cancelled' or not job.get('dropped'):
            raise RuntimeError('这条指令已开始执行或已经结束，无法再取消排队')
        return {'status': 'cancelled', 'thread_id': job['thread_id']}



def interrupt_status(thread_id, jobs=None):
    with LOCK:
        jobs = jobs if jobs is not None else [j for j in STATE['jobs'].values() if j['thread_id'] == thread_id]
        running = next((j for j in jobs if j['status'] == 'running'), None)
        handle = RUNNING.get(running['id']) if running else None
        token = handle.get('turn_id') if handle else None
        if token:
            return {'can_stop_current': True, 'interrupt_control': {'job_id': running['id'], 'turn_id': token}}
        return {'can_stop_current': False, 'interrupt_control': None,
                'stop_reason': '当前轮次尚未就绪，或由其他原生窗口执行，网页无法确认中断目标；请同步状态或在原窗口停止'}


def interrupt_current_turn(thread_id, payload):
    job_id, token = current_turn.target(payload)
    with LOCK:
        if thread_id not in STATE['threads']:
            raise current_turn.TurnError(404, '会话不存在')
        job = STATE['jobs'].get(job_id)
        if not job or job['thread_id'] != thread_id:
            raise current_turn.TurnError(404, '当前任务不属于这条会话')
        provider = STATE['threads'][thread_id].get('provider', 'claude')
        expected = job.get('current_turn_id', job_id if provider != 'codex' else None)
        if expected != token:
            raise current_turn.TurnError(409, '当前轮次已变化，未中断下一轮，请同步状态')
        if job['status'] != 'running':
            return current_turn.result(job_id, token, 'already_finished')
        handle = RUNNING.get(job_id)
        previous = job.get('interrupt_request') or {}
        if previous.get('turn_id') == token and previous.get('status') in ('requested', 'completed'):
            return current_turn.result(job_id, token, 'already_finished' if previous['status'] == 'completed' else 'interrupt_requested')
        if not handle or handle.get('turn_id') != token:
            raise current_turn.TurnError(409, '本轮已经结束或尚未就绪，请同步状态')
        proc = handle.get('process')
        if not handle.get('shared_process') and (proc is None or proc.poll() is not None):
            return current_turn.result(job_id, token, 'already_finished')
        captured = dict(handle)  # immutable turn callback; a later native turn cannot replace this target.
        if provider == 'codex' and handle.get('current_interrupt'):
            captured['interrupt'] = handle['current_interrupt']
        old_cancel = job.get('cancel_requested')
        if provider != 'codex': job['cancel_requested'] = True
        job['interrupt_request'] = {'turn_id': token, 'status': 'requested'}
        try:
            save({'jobs': True}, thread_ids={thread_id})
        except OSError:
            job['interrupt_request'] = previous
            if old_cancel is None: job.pop('cancel_requested', None)
            else: job['cancel_requested'] = old_cancel
            raise
    try:
        # Never kill Codex's persistent app-server: its native Goal may already be in a new turn.
        receipt = interrupt_job(captured, strict=True, force_after=provider != 'codex')
        if isinstance(receipt, dict) and receipt.get('event'):
            receipt['event'].wait(1.0)
            if receipt.get('rejected'):
                raise OSError('Native interrupt rejected')
    except (OSError, ValueError):
        with LOCK:
            if job.get('interrupt_request', {}).get('turn_id') == token:
                if job['interrupt_request'].get('status') == 'completed':
                    return current_turn.result(job_id, token, 'already_finished')
                job['interrupt_request']['status'] = 'failed'
                if old_cancel is None: job.pop('cancel_requested', None)
                else: job['cancel_requested'] = old_cancel
                save({'jobs': True}, thread_ids={thread_id})
        raise current_turn.TurnError(503, '中断请求未确认，请保留草稿并核对本轮状态') from None
    return current_turn.result(job_id, token)


def stop_thread(thread_id):
    """Stop a thread's running web task and drop its queued ones; None for an unknown thread."""
    with LOCK:
        if thread_id not in STATE['threads']:
            return None
        jobs = sorted((j for j in STATE['jobs'].values() if j['thread_id'] == thread_id), key=lambda j: j.get('created_at', 0))
        if any(j.get('codex_local') and j['status'] == 'running' for j in jobs):
            return {'stopped': None, 'cancelled': [], 'reason': '请在本地 Codex 窗口停止或取消排队'}
        cancelled, withdrawn = [], []
        for job in jobs:
            if job['status'] == 'waiting':
                job['status'], job['dropped'] = 'cancelled', True
                cancelled.append((job.get('created_at', 0), user_text(job)))
        running = next((j for j in jobs if j['status'] == 'running'), None)
        handle = None
        if running:
            running['cancel_requested'] = True
            handle = RUNNING.get(running['id'])
            # Messages sent into the turn that it has not taken yet go back to the user too; `withdrawn` names them
            # so the page can take their bubbles away.
            messages = STATE['threads'][thread_id]['messages']
            for record in unsettled_steers(running):
                record['dropped'] = True
                cancelled.append((record['at'], record['text']))
                withdrawn.append(record['id'])
                messages[:] = [m for m in messages if m['id'] != record['id']]
        save({'projects': True, 'jobs': True, 'history': True}, thread_ids={thread_id})
    _gemini_pool_discard(thread_id)
    if handle:
        interrupt_job(handle)
        wake = handle.get('wake')
        if wake:
            wake()
    return {'stopped': running['id'] if running else None, 'cancelled': [text for _, text in sorted(cancelled, key=lambda c: c[0])],
            **({'withdrawn': withdrawn} if withdrawn else {})}


def claim_job():
    if UPDATES.paused():
        return None
    # Called under LOCK: serialize turns only within the same thread so distinct chats run concurrently.
    busy = {j['thread_id'] for j in STATE['jobs'].values() if j['status'] == 'running'}
    waiting = sorted(
        (j for j in STATE['jobs'].values()
         if j['status'] == 'waiting' and j['thread_id'] not in busy
         and not (STATE['threads'].get(j['thread_id'],{}).get('native_import_source')
                  and not STATE['threads'].get(j['thread_id'],{}).get('gemini_import'))
         and (j.get('codex_local') or not STATE['threads'].get(j['thread_id'], {}).get('external_active'))),
        key=lambda j: j.get('created_at', 0),
    )
    if not waiting:
        return None
    job = waiting[0]
    job['status'] = 'running'
    try:
        save({'projects': True, 'jobs': True}, thread_ids={job['thread_id']})
    except Exception:
        job['status'] = 'waiting'  # not started: a later claim takes it again
        raise
    return job


def fail_interrupted_jobs():
    """At startup: the tasks the bridge was running when it stopped have failed, and what was sent into their turns and
    not taken runs next, in the order it was sent, as after any failed turn."""
    with LOCK:
        for job in list(STATE['jobs'].values()):
            if job['status'] == 'running':
                if job.get('codex_local'):
                    # The owning Codex outlives this bridge. Reconcile, never resubmit.
                    job.setdefault('codex_local_state', 'checking')
                    continue
                job.update(status='failed', error='桥接重启中断了任务，请查看结果后再决定是否重试')
                for record in job.get('steers', ()):
                    record.pop('writing', None)  # its writer went with the old bridge
                settle_steers(job)
        save()


def worker():
    while True:
        job = None
        try:
            with LOCK:
                # Version selection and queue claiming share the activation lock.
                if LIVE.checking:
                    LOCK.wait(1)
                    continue
                version = LIVE.current
                job = claim_job()
                if not job:
                    LOCK.wait(5)
                    continue
            version['execute'](job)
        except Exception as exc:
            # An error outside the task's own handling (saving the state on a full disk, say) must not end this
            # worker for good, nor leave its task running forever.
            print('Worker error:', type(exc).__name__, flush=True)
            if job is None:
                time.sleep(1)
                continue
            with LOCK:
                RUNNING.pop(job['id'], None)
                if job['status'] == 'running':
                    job.update(status='failed', error='桥接内部出错，任务未完成，请重试')
                try:
                    settle_steers(job)
                    save({'projects': True, 'jobs': True, 'history': True}, thread_ids={job['thread_id']})
                except Exception:
                    pass


class BridgeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True



def forward_delivery_store():
    return forward_delivery.DeliveryStore(STATE_FILE.parent / 'forward-deliveries')


def forward_delivery_receipt(ident, intent):
    # Memory alone is not proof: a failed state write must not turn into a
    # confirmed receipt that disappears after a restart.
    with LOCK:
        try: saved = json.loads(STATE_FILE.read_text(encoding='utf-8'))
        except FileNotFoundError: return None
        except (ValueError, UnicodeError): raise RuntimeError('目标任务状态文件不可用') from None
        if not isinstance(saved, dict) or not isinstance(saved.get('jobs'), dict) or not isinstance(saved.get('threads'), dict):
            raise RuntimeError('目标任务状态文件不可用')
        job = saved.get('jobs', {}).get(ident)
        if not job or job.get('_forward_delivery') != intent or job.get('thread_id') not in saved.get('threads', {}): return None
        return {'job_id': ident, 'thread_id': job['thread_id'], 'status': job['status'],
                'attachments': job.get('attachments', []), 'attachment_schema': 1}


def accept_forward_delivery(ident, intent, packet):
    target = packet['target']
    with LOCK:
        if ident in STATE['jobs']:
            prior = forward_delivery_receipt(ident, intent)
            if prior: return prior
            raise forward_delivery.DeliveryError(409, '任务身份已有记录，不能覆盖或重新提交', uncertain=True)
        tid, project = None, None
        if target['kind'] == 'thread':
            tid = target['thread_id']
            if tid not in STATE['threads']: raise forward_delivery.DeliveryError(404, '目标会话不存在')
        elif target['kind'] == 'project':
            project = catalog().get(target['project_id'])
            if not project: raise forward_delivery.DeliveryError(404, '目标项目不存在')
        else:
            chat_root = Path.home() / '.workanywhere-chat'; chat_root.mkdir(parents=True, exist_ok=True)
            project = {'root': str(chat_root.resolve()), 'provider': target['provider'], 'plain_chat': True}
        original_threads, old_jobs = set(STATE['threads']), dict(STATE['jobs'])
        original = copy.deepcopy(STATE['threads'].get(tid))
        try:
            return submit(tid, {**packet['turn'], 'confirmed': True, 'mode': 'queue'}, project,
                          delivery={'id': ident, 'fingerprint': intent})
        except BaseException as error:
            try: durable = forward_delivery_receipt(ident, intent)
            except (OSError, ValueError): durable = None
            if durable: return durable
            # Never expose an in-memory, unpersisted job to the worker after a
            # failed save. A partially persisted result stays uncertain in the
            # delivery journal and can only be recovered by its durable ID.
            STATE['jobs'].pop(ident, None)
            for job_id, job in old_jobs.items(): STATE['jobs'].setdefault(job_id, job)
            for created in set(STATE['threads']) - original_threads: STATE['threads'].pop(created, None)
            if original is not None: STATE['threads'][tid] = original
            if isinstance(error, AttachmentError):
                raise forward_delivery.DeliveryError(error.status, str(error)) from None
            if isinstance(error, KeyError): raise forward_delivery.DeliveryError(404, '目标会话不存在') from None
            if isinstance(error, ValueError): raise forward_delivery.DeliveryError(400, str(error)) from None
            if isinstance(error, RuntimeError): raise forward_delivery.DeliveryError(409, str(error)) from None
            raise


def export_forward(thread_id, payload):
    wanted, _ = forward_export.selection(payload)
    with LOCK:
        source = STATE['threads'].get(thread_id)
        if source is None: raise KeyError(thread_id)
        item = {**source, 'messages': [dict(message) for message in source.get('messages', [])]}
        all_jobs = [dict(job) for job in STATE['jobs'].values() if job['thread_id'] == thread_id]
        jobs = [job for job in all_jobs if job['status'] in ('waiting', 'running')]
        catalog_items = list(catalog().values()) if payload.get('shared_scope') is not None else []
    scope_root = forward_export.shared_root(payload, item, catalog_items)
    messages = item['messages']
    native_history = bool(item.get('native_path') and Path(item['native_path']).is_file())
    if native_history:
        try: messages = native_sessions.history(item)
        except (OSError, ValueError, sqlite3.Error):
            confirmed = {job.get('reply_message_id') for job in all_jobs
                if job.get('status') == 'completed' and not job.get('reply_export_error')
                and isinstance(job.get('reply_snapshot'), dict)
                and job['reply_snapshot'].get('id') == job.get('reply_message_id')
                and job['reply_snapshot'].get('role') == 'assistant'
                and job['reply_snapshot'].get('phase') == 'final_answer'}
            if not set(wanted) <= confirmed:
                raise forward_export.ExportError(503, '原生历史暂不可用，未使用其他消息代替') from None
            messages = []
    elif item.get('provider') == 'gemini':
        messages = native_sessions.visible_messages(messages)
    selected, seen = [], set()
    for original in messages:
        row = dict(original); mid = row.get('id', '')
        match = re.fullmatch(r'([0-9a-f]{32}):user', mid)
        row['_aliases'] = ['local:' + match[1]] if match else []
        if mid in wanted or any(alias in wanted for alias in row['_aliases']): selected.append(row)
        seen.add(mid)
    # A native transcript may omit the bridge final result. Only a completed
    # task's exact recorded snapshot can supply that requested identity.
    for job in all_jobs:
        mid = job.get('reply_message_id')
        if job['status'] != 'completed' or mid not in wanted: continue
        snapshot = job.get('reply_snapshot')
        if not isinstance(snapshot, dict):
            snapshot = next((row for row in item['messages'] if row.get('id') == mid), None)
        if (isinstance(snapshot, dict) and snapshot.get('id') == mid and snapshot.get('role') == 'assistant'
                and snapshot.get('phase') == 'final_answer'):
            if mid in seen:
                for index, row in enumerate(selected):
                    if row.get('id') != mid: continue
                    text, full = row.get('text', ''), snapshot.get('text', '')
                    if not native_history or (isinstance(text, str) and isinstance(full, str)
                            and len(text) == 30000 and len(full) > len(text) and full.startswith(text)):
                        selected[index] = {**row, **snapshot}
            else:
                selected.append(dict(snapshot)); seen.add(mid)
    for job in sorted(jobs, key=lambda entry: entry.get('created_at', 0)):
        mid = job['id'] + ':user'
        if job['status'] == 'waiting' and mid not in seen and (mid in wanted or 'local:' + job['id'] in wanted):
            if job.get('draft_text') is None and (job.get('attachments') or job.get('image_paths')):
                raise forward_export.ExportError(409, '旧排队附件缺少独立正文，请恢复关联后再转发')
            selected.append({'id': mid, '_aliases': ['local:' + job['id']], 'role': 'user',
                             'text': user_text(job), 'attachments': job.get('attachments', [])})
    store = asset_store()
    selected = [dict(row) for row in store.enrich(thread_id, selected)]
    waiting = {job['id'] + ':user': job for job in jobs if job['status'] == 'waiting'}
    for row in selected:
        if row['id'] in waiting:
            row['text'] = user_text(waiting[row['id']]); row['attachments'] = waiting[row['id']].get('attachments', [])
    return forward_export.build(thread_id, selected, payload, store, item.get('cwd'), root=scope_root, title=item.get('title') or '',
                                allowed_roots=[] if scope_root else None, frozen_root=scope_root,
                                allow_local_links=payload.get('allow_local_links') is not False)


def goal_controller(tid):
    with LOCK: item = dict(STATE['threads'].get(tid) or {})
    if not item: raise KeyError(tid)
    if item.get('provider') != 'codex': raise ValueError('Goal requires Codex')
    def active_owner():
        with LOCK:
            current = STATE['threads'].get(tid, {})
            native_id = current.get('native_id', tid)
            jobs = [j for j in STATE['jobs'].values() if j['thread_id'] == tid]
            running_job = next((j for j in jobs if j['status'] == 'running'), None)
            pending = any(j['status'] == 'waiting' for j in jobs)
            external = bool(current.get('external_active'))
            handle = RUNNING.get(running_job['id']) if running_job else None
            proc = handle.get('process') if handle else None
            alive = bool(handle and (proc is None or proc.poll() is None))
            owned = bool(running_job and alive)
            rpc = handle.get('goal_rpc') if (owned and handle.get('goal_ready')) else None
            owner_tid = (handle.get('codex_thread_id') if owned else None) or native_id
        return {
            'native_id': owner_tid,
            'running': running_job is not None,
            'pending': pending,
            'external': external,
            'owned': owned,
            'controllable': bool(owned and rpc is not None and not external),
            'rpc': rpc,
        }
    def runtime():
        info = active_owner()
        opened = info['external'] or (not info['running'] and native_sessions.codex_thread_open(info['native_id']))
        return {
            'state': 'running' if info['running'] or info['external'] else 'idle',
            'writer_busy': bool(opened),
            'pending': info['pending'],
            'controllable': info['controllable'],
            'control_source': 'bridge_owner' if info['owned'] else 'external_or_unowned',
        }
    unowned = object()
    def owner_rpc(method, params):
        info = active_owner()
        if not info['owned']:
            return unowned
        if not info['controllable'] or info['rpc'] is None:
            raise codex_native.CodexRpcError('Owned connection unavailable; readback required, no competing writer started')
        result = info['rpc'](method, {'threadId': info['native_id'], **params})
        if not isinstance(result, dict):
            raise codex_native.CodexRpcError('Invalid owner receipt; no competing fallback permitted')
        return result
    def read():
        info = active_owner()
        res = owner_rpc('thread/goal/get', {})
        result = ({'goal': codex_native.normalize_goal(res.get('goal'))}
                  if res is not unowned else codex_native.get_goal(native_sessions.codex_binary(), info['native_id']))
        if not result.get('warning') and 'goal' in result:
            with LOCK:
                if tid in STATE['threads']: STATE['threads'][tid]['goal'] = result['goal']
        return result
    def write(fields):
        info = active_owner()
        rpc_params = {'origin': 'user', **{('tokenBudget' if k == 'token_budget' else k): v for k, v in fields.items()}}
        res = owner_rpc('thread/goal/set', rpc_params)
        result = ({'goal': codex_native.normalize_goal(res.get('goal'))}
                  if res is not unowned else codex_native.set_goal(native_sessions.codex_binary(), info['native_id'], **fields))
        with LOCK:
            if tid in STATE['threads']:
                STATE['threads'][tid]['goal'] = result.get('goal')
                save({'projects': True, 'history': True}, thread_ids={tid})
        return result
    def clear():
        info = active_owner()
        res = owner_rpc('thread/goal/clear', {'origin': 'user'})
        result = ({'cleared': bool(res.get('cleared', True))}
                  if res is not unowned else codex_native.clear_goal(native_sessions.codex_binary(), info['native_id']))
        if result.get('cleared'):
            with LOCK:
                if tid in STATE['threads']:
                    STATE['threads'][tid].pop('goal', None)
                    save({'projects': True, 'history': True}, thread_ids={tid})
        return result
    def start(goal, model, operation):
        post_turn(tid, {'confirmed': True, 'mode': 'immediate', 'model': model or item.get('model', 'default'),
            'permission': item.get('permission', 'full'), 'goal_mode': True,
            'text': "请围绕以下原生目标持续推进直到达成或被暂停：\n" + goal['objective']})
        return True
    return goal_control.GoalControl(STATE_FILE.parent / 'goal-operations', tid,
        read, runtime, write, clear, start)

def plan_controller(tid):
    def authorize():
        with LOCK: item = dict(STATE['threads'].get(tid) or {})
        if not item: raise KeyError(tid)
        if item.get('provider') != 'codex': raise PermissionError('Codex required')
        return item
    initial = authorize()
    native_id = initial.get('native_id', tid)
    home = native_sessions.HOME / '.codex'
    def read():
        item = authorize()
        if item.get('native_id', tid) != native_id: raise PermissionError('Thread identity changed')
        return codex_plan.read_mode(item.get('native_path', ''), native_id, home)
    def check():
        if authorize().get('native_id', tid) != native_id: raise PermissionError('Thread identity changed')
    return plan_control.PlanControl(('codex', str(home.resolve()), native_id), check, read,
        goal_controller(tid).runtime,
        lambda target, **expected: codex_plan.set_mode(native_sessions.codex_binary(), native_id, target, **expected))


class Handler(BaseHTTPRequestHandler):
    timeout = 30

    def log_message(self, *args):
        pass

    def relay_settings(self):
        """POST /relays {label, address} adds an internal-network device; POST /relays/<id>/remove drops one."""
        if self.path != '/relays':
            removed = RELAYS.remove(self.path.split('/')[2])
            return self.send_json(200 if removed else 404, {'relays': RELAYS.listing(detail=True)} if removed else {'error': '没有这台内网设备'})
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if self.headers.get('Content-Type', '').split(';')[0] != 'application/json' or not 1 <= length <= 2000:
                raise ValueError
            payload = json.loads(self.rfile.read(length))
            label, address = payload['label'], payload['address']
            if not isinstance(label, str) or not isinstance(address, str):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            return self.send_json(400, {'error': '请填写名称和地址'})
        try:
            relay = RELAYS.add(label, address)
        except relays.RelayError as exc:
            return self.send_json(400, {'error': str(exc)})
        return self.send_json(200, {'relay': relay, 'relays': RELAYS.listing(detail=True)})

    @staticmethod
    def notification_events():
        # Called locally by the hosted extension, only after notification opt-in.
        with LOCK:
            events = set()
            for jid, job in STATE['jobs'].items():
                if job.get('status') in ('completed', 'failed', 'cancelled'):
                    events.add(('end', jid))
                elif job.get('status') in ('running', 'waiting'):
                    for approval in job.get('approvals', ()):
                        if approval.get('status') == 'pending':
                            events.add(('approval', jid, approval.get('id'), approval.get('created_at')))
            return events

    @staticmethod
    def encryption_required():
        # A missing or unreadable key directory must not reopen the plain API.
        for path in (STATE_FILE.parent / 'e2ee-required', STATE_FILE.parent / 'e2ee/required'):
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                return True
            return True
        return False

    def encryption_request(self):
        if getattr(self, '_wa_private', False):
            return False
        root = STATE_FILE.parent / 'e2ee'
        active = self.encryption_required()
        if not active and not os.path.lexists(root):
            return False
        try:
            try:
                from wa_hosted_v2 import intercept
                # 130 uses the existing SSH forward on 217. Only pass the
                # sealed protocol through to RELAYS.proxy after the token check.
                if CONFIG['device_name'] == '217' and (
                        (self.command == 'GET' and self.path in ('/relay/130/e2ee', '/relay/130/e2ee/notice'))
                        or (self.command == 'POST' and self.path in ('/relay/130/e2ee', '/relay/130/e2ee/challenge'))):
                    return False
            except ModuleNotFoundError as missing:
                # Standalone hosts still using the original package can upgrade
                # separately. A broken dependency must never change packages.
                if missing.name != 'wa_hosted_v2':
                    raise
                from wa_hosted import intercept
        except ImportError:
            self.send_json(503, {'error': '加密模块未就绪'})
            return True
        return intercept(self, root, CONFIG['device_name'], active=active)

    def authorized(self):
        return hmac.compare_digest(self.headers.get('X-Voiceide-Bridge-Token', ''), TOKEN)

    def send_json(self, code, value):
        payload = normalize_message_links(value) if isinstance(value, dict) and ('messages' in value or value.get('role') == 'assistant') else value
        body = json.dumps(payload, ensure_ascii=False).encode()
        compressed = False
        if len(body) >= 1024 and 'gzip' in (self.headers.get('Accept-Encoding') or '').lower():
            body = gzip.compress(body, compresslevel=4)
            compressed = True
        try:
            self.send_response(code)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            if compressed:
                self.send_header('Content-Encoding', 'gzip')
                self.send_header('Vary', 'Accept-Encoding')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def codex_settings(self, tid, post=False):
        # The web id may differ from the native Codex id. Never trust an id,
        # endpoint, or filesystem path supplied in the body.
        with LOCK:
            item = STATE['threads'].get(tid) or {}
            native_id = codex_session_id(item)
            jobs = [j for j in STATE['jobs'].values() if j['thread_id'] == tid and j['status'] in ('running', 'waiting')]
            eligible = MULTI and can_queue_codex(item, jobs)
        if not native_id or not eligible or not codex_terminal_open(native_id):
            return self.send_json(409, {'error': '原会话已释放或未连接共享终端'})
        try:
            payload = None
            if post:
                if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                    return self.send_json(415, {'error': 'JSON required'})
                length = int(self.headers.get('Content-Length', '0'))
                if not 1 <= length <= 4096:
                    raise ValueError('无效的请求长度')
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError('无效的设置请求')
            code, data = codex_shared.request(native_id, payload)
        except (TypeError, ValueError):
            return self.send_json(400, {'error': '请检查模型、推理强度、Fast 和权限选项'})
        except codex_shared.Unavailable as exc:
            return self.send_json(409, {'code': 'settings_unavailable', 'error': str(exc)})
        return self.send_json(code, data)

    def do_GET(self):
        if not self.authorized():
            return self.send_json(403, {'error': 'Forbidden'})
        if self.encryption_request():
            return
        if urlsplit(self.path).path == '/updates':
            return UPDATES.handle(self)
        if self.path.startswith('/relay/'):
            return RELAYS.proxy(self, 'GET')
        if queue_recovery.handle(self, urlsplit(self.path).path, recovery_controller): return
        url = urlsplit(self.path)
        if forward_delivery.handle(self, url.path, forward_delivery_store(), accept_forward_delivery, forward_delivery_receipt, method='GET'):
            return
        if serve_asset(self,url.path,asset_store(),lambda tid:tid in STATE['threads']):return
        def gemini_extra_roots(item):
            if not isinstance(item, dict) or item.get('provider') != 'gemini':
                return ()
            store = 'antigravity' if item.get('native_store') == 'desktop' else native_sessions.GEMINI_CLI_STORE
            return gemini_artifact_roots(item.get('native_id'), home=native_sessions.HOME, store=store)
        def image_context(tid):
            with LOCK:
                item = STATE['threads'].get(tid)
                return {'cwd': item.get('cwd'), 'extra_roots': gemini_extra_roots(item)} if item else None
        if serve_image(self, url, image_context): return
        if serve_file(self, url, image_context): return
        file_match = re.fullmatch(r'/threads/([0-9a-f-]{36})/file', url.path)
        if file_match:
            with LOCK:
                source = STATE['threads'].get(file_match[1])
                item = dict(source) if source else None
            if not item:
                return self.send_json(404, {'error': '会话不存在'})
            try:
                return self.send_json(200, preview_file(parse_qs(url.query).get('path', [''])[0], item.get('cwd'),
                                                        extra_roots=gemini_extra_roots(item)))
            except PreviewError as exc:
                return self.send_json(exc.status, {'error': str(exc)})
        if MULTI and url.path == '/project-directories':
            path = parse_qs(url.query).get('path', [''])[0]
            try:
                return self.send_json(200, {'path': path, 'directories': project_children(path)})
            except ValueError as error:
                return self.send_json(400, {'error': str(error)})
            except OSError:
                return self.send_json(404, {'error': '目录不存在或无法打开'})
        if url.path == '/relays':
            return self.send_json(200, {'relays': RELAYS.listing(detail=True)})
        if url.path == '/events':
            thread_id = parse_qs(url.query).get('thread', [''])[0]
            sock = getattr(self, 'request', None)
            if sock is not None:
                try:
                    sock.settimeout(30)
                except OSError:
                    pass
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Cache-Control', 'no-cache')
            self.send_header('X-Accel-Buffering', 'no')
            self.end_headers()
            subscriber, snap = subscribe_events(thread_id, with_snapshot=True)
            try:
                self.wfile.write(b'event: ready\ndata: {}\n\n')
                # snapshot captured atomically with subscription above
                if snap:
                    self.wfile.write(('event: stream\ndata: ' + json.dumps({'op': 'snapshot', 'thread_id': thread_id, 'messages': snap}, ensure_ascii=False) + '\n\n').encode('utf-8'))
                self.wfile.flush()
                while True:
                    events = subscriber.drain(8)
                    if not getattr(self, '_wa_private', False) and self.encryption_required():
                        break
                    if not events:
                        self.wfile.write(b': keepalive\n\n')
                        self.wfile.flush()
                        continue
                    for kind, payload in events:
                        self.wfile.write(('event: ' + kind + '\ndata: ' + json.dumps(payload, ensure_ascii=False) + '\n\n').encode('utf-8'))
                    self.wfile.flush()
            except (OSError, ConnectionError):
                pass
            finally:
                unsubscribe_events(subscriber)
                self.close_connection = True
            return
        match = re.fullmatch(r'/threads/([0-9a-f-]{36})', url.path)
        if match:
            with LOCK:
                source = STATE['threads'].get(match[1])
                item = {**source, 'messages': [dict(m) for m in source['messages']]} if source else None
                waiting_jobs = [dict(j) for j in STATE['jobs'].values() if j['thread_id'] == match[1] and j['status'] == 'waiting' and not j.get('codex_compact')]
                steering = [dict(s) for j in STATE['jobs'].values() if j['thread_id'] == match[1] and j['status'] == 'running'
                            for s in unsettled_steers(j)]
                approvals = [public_approval(a) for j in STATE['jobs'].values() if j['thread_id'] == match[1] and j['status'] == 'running'
                             for a in j.get('approvals', ()) if a['status'] == 'pending']
                # Queued messages dropped by a stop never ran, so the turn that ran last is the one to report on.
                latest_job = max((dict(j) for j in STATE['jobs'].values() if j['thread_id'] == match[1] and not j.get('dropped')),
                                 key=lambda j: j.get('created_at', 0), default=None)
                notes = [dict(n) for n in (latest_job or {}).get('notes', ())]
            if item is None:
                return self.send_json(404, {'error': 'Not found'})
            try:
                query = parse_qs(url.query)
                cursor = int(query['cursor'][0]) if 'cursor' in query else None
                limit = int(query.get('limit', ['20'])[0])
                if (cursor is not None and cursor < 0) or not 1 <= limit <= 20:
                    raise ValueError()
            except ValueError:
                return self.send_json(400, {'error': 'Invalid cursor'})
            if query.get('commands') == ['1']:
                info = (CLAUDE_COMMANDS.snapshot(CONFIG['claude'], item.get('cwd', str(ROOT))) if item.get('provider') == 'claude' else
                        gemini_commands.catalog(item) if item.get('provider') == 'gemini' else {'state': 'unsupported', 'commands': []})
                return self.send_json(200, {'native_commands': info})
            messages = native_sessions.visible_messages(item['messages']) if item.get('provider') == 'gemini' else item['messages']
            # Parsing large transcripts and writing to slow clients must never
            # hold the state lock needed by jobs, events and other requests.
            if item.get('native_path') and Path(item['native_path']).exists():
                try:
                    native = native_sessions.history(item)
                    if native:
                        messages = native
                except (OSError, ValueError, sqlite3.Error, KeyError, TypeError):
                    pass
            live = live_stream_snapshot(match[1])
            if live:
                messages = list(messages)
                existing_ids = {m.get('id') for m in messages}
                last_assistant = next((m.get('text', '').strip() for m in reversed(messages) if m.get('role') == 'assistant'), None)
                for entry in live:
                    if entry['id'] in existing_ids:
                        continue
                    if last_assistant and entry['text'].strip() == last_assistant:
                        continue
                    messages.append(entry)
            messages = list(messages)
            # A session file gets a message sent into the running turn only once the turn takes it (Claude: at its
            # next step); until then it shows here, after what the turn has done so far.
            shown_ids = {m.get('id') for m in messages}
            if latest_job and latest_job.get('native_command'):
                notes = [n for n in notes if n.get('role') != 'assistant' or not any(
                    m.get('role') == 'assistant' and m.get('text') == n.get('text') for m in messages)]
            # The bridge's own notes on its latest turn (a request it could not put to the user) are in no session file.
            messages += [n for n in notes if n['id'] not in shown_ids]
            messages += [{'id': s['id'], 'role': 'user', 'text': user_text(s), 'attachments': s.get('attachments', []), **native_sessions.message_time(s.get('at'))} for s in steering if s['id'] not in shown_ids]
            # What the running turn waits on: the page shows each as a card with 允许 / 本会话都允许 / 拒绝.
            messages += [{'id': 'approval:' + a['id'], 'role': 'approval', 'text': a['title'], 'approval': a} for a in approvals]
            separate_queue = query.get('queue') == ['separate']
            if not separate_queue:
                for job in waiting_jobs:
                    messages += [{'id': job['id'] + ':user', 'role': 'user', 'text': user_text(job), 'attachments': job.get('attachments', []), **native_sessions.message_time(job.get('created_at'))},
                                 {'id': job['id'] + ':waiting', 'role': 'system', 'text': '任务已收到，等待执行'}]
            # A session file has no record of a web stop or failure, so its latest such turn ends with the note here.
            note = (('turn_interrupted', '已停止') if latest_job and latest_job['status'] == 'cancelled' and latest_job.get('cancel_requested')
                    else ('turn_failed', latest_job.get('error') or '执行失败') if latest_job and latest_job['status'] == 'failed' else None)
            if note and not any(m.get('id') == latest_job['id'] + ':end' or m.get('phase') == note[0] for m in messages[-3:]):
                messages.append({'id': latest_job['id'] + ':end', 'role': 'system', 'phase': note[0], 'text': note[1]})
            end = min(len(messages), cursor) if cursor is not None else len(messages)
            start = max(0, end - limit * 10)
            page = {'messages': messages[start:end], 'next_cursor': str(start) if start else None}
            if separate_queue or item.get('provider') == 'codex':
                # Every supported CLI exposes its whole queue, independent of history pagination.
                page['queued_instructions'] = [{'id': j['id'], 'preview': (user_text(j))[:240], 'attachments': j.get('attachments', []), 'version': j.get('edit_version', 0)}
                                               for j in sorted(waiting_jobs, key=lambda j: j.get('created_at', 0))]
            try:
                page['messages']=asset_store().enrich(match[1],page['messages'])
                # Waiting placeholders are job drafts, not delivered native receipts. Their latest
                # version lives atomically in the queue; refresh the asset index only before delivery.
                queued_text = {j['id'] + ':user': user_text(j) for j in waiting_jobs}
                for message in page['messages']:
                    if message.get('id') in queued_text:
                        message['text'] = queued_text[message['id']]
            except (OSError,sqlite3.Error):
                return self.send_json(503,{'error':'附件索引暂不可用，请稍后重试'})
            return self.send_json(200, page)
        if url.path == '/capabilities':
            force = parse_qs(url.query).get('refresh', [''])[0] == '1'
            try:
                cbin = native_sessions.codex_binary() if MULTI else None
            except codex_native.CodexRpcError:
                cbin = None
            return self.send_json(200, codex_native.probe_capabilities(cbin, force=force))
        settings = re.fullmatch(r'/threads/([0-9a-f-]{36})/settings', url.path)
        if settings:
            return self.codex_settings(settings[1])
        if plan_control.handle(self, url.path, plan_controller): return
        if goal_control.handle(self, url.path, goal_controller, operation_id=parse_qs(url.query).get('operation_id', [None])[0]):
            return
        def _thread_snapshot(tid):
            with LOCK:
                row = STATE['threads'].get(tid)
                return dict(row) if row is not None else None
        if claude_plugins.handle_request(self, url.path, parse_qs(url.query), _thread_snapshot, CONFIG['claude'], CLAUDE_COMMANDS.snapshot):
            return
        if url.path == '/plugins/search':
            if not MULTI:
                return self.send_json(400, {'error': '当前设备未启用 Codex'})
            qs = parse_qs(url.query)
            q = qs.get('q', [''])[0]
            scope = qs.get('scope', [None])[0] or None
            limit_s = qs.get('limit', ['20'])[0]
            limit = int(limit_s) if limit_s.isdecimal() else 20
            cwd_arg = qs.get('cwd', [''])[0].strip()
            cwds = [cwd_arg] if cwd_arg and Path(cwd_arg).is_dir() else None
            try:
                return self.send_json(200, codex_native.search_plugins(native_sessions.codex_binary(), q, scope=scope, limit=limit, cwds=cwds))
            except codex_native.CodexRpcError as exc:
                return self.send_json(502, {'error': str(exc)})
        if url.path == '/plugins/read':
            if not MULTI:
                return self.send_json(400, {'error': '当前设备未启用 Codex'})
            qs = parse_qs(url.query)
            name = qs.get('name', [''])[0]
            mp_path = qs.get('marketplace_path', [''])[0] or None
            rm_name = qs.get('remote_marketplace', [''])[0] or None
            try:
                return self.send_json(200, codex_native.read_plugin(native_sessions.codex_binary(), name, marketplace_path=mp_path, remote_marketplace=rm_name))
            except ValueError as exc:
                return self.send_json(400, {'error': str(exc)})
            except codex_native.CodexRpcError as exc:
                return self.send_json(502, {'error': str(exc)})
        if url.path == '/agent-updates':
            force = parse_qs(url.query).get('refresh', [''])[0] == '1'
            return AGENT_UPDATES.handle_get(self, refresh=force)
        if CODEX_ACCOUNT is not None and url.path == '/models':
            native_sessions.refresh_codex_models()
        data = None
        task_ids = {}
        with LOCK:
            if url.path == '/projects':
                tasks = parse_qs(url.query).get('tasks') == ['1']
                data = snapshot(tasks=tasks)
                if tasks and MULTI:
                    task_ids = {t['id']: t.get('native_id') for t in STATE['threads'].values()
                                if t.get('provider') == 'codex' and t.get('native_id')}
            elif url.path == '/models':
                data = {'models': model_catalog()}
            elif url.path == '/usage':
                usage = {'claude': ACCOUNT.usage} if 'claude' in ENABLED else {}
                if CODEX_ACCOUNT is not None:
                    usage['codex'] = CODEX_ACCOUNT.usage
                if GEMINI_ACCOUNT is not None:
                    usage['gemini'] = GEMINI_ACCOUNT.usage
                data = {'usageByProvider': usage, 'accounts': ACCOUNT_DETAILS.snapshot(),
                        'loginProviders': sorted(CLI_LOGIN.binaries),
                        'agentUpdates': AGENT_UPDATES.snapshot()}
            if queue_edit.handle(self, url.path, edit_waiting_job):
                return
            match = re.fullmatch(r'/jobs/([0-9a-f]{32})', url.path)
            if match and match[1] in STATE['jobs']:
                job = STATE['jobs'][match[1]]
                data = {**job, 'events': [], 'next': 0}
                if job.get('attachment_schema'):
                    data.pop('image_paths',None);data['input_text']=user_text(job)
                    data['steers']=[{key:value for key,value in record.items() if key not in ('image_paths','text')}|{'text':user_text(record)} for record in job.get('steers',[])]
        if task_ids:
            data = codex_native.with_task_times(data, task_ids, native_sessions.HOME / '.codex')
        if data is not None:
            return self.send_json(200, data)
        return self.send_json(404, {'error': 'Not found'})

    def do_POST(self):
        if not self.authorized():
            return self.send_json(403, {'error': 'Forbidden'})
        if self.encryption_request():
            return
        if urlsplit(self.path).path == '/updates':
            return UPDATES.handle(self, post=True)
        if self.path.startswith('/relay/'):
            return RELAYS.proxy(self, 'POST')
        try:
            with UPDATES.writer():
                return self._do_POST()
        except release_control.UpdateError as error:
            return self.send_json(503, {'error': str(error)})

    def _do_POST(self):
        if not self.authorized():
            return self.send_json(403, {'error': 'Forbidden'})
        if self.path == '/account-login':
            return CLI_LOGIN.handle(self)
        if urlsplit(self.path).path == '/agent-updates':
            return AGENT_UPDATES.handle_post(self)
        if queue_recovery.handle(self, urlsplit(self.path).path, recovery_controller, post=True): return
        if self.path == '/relays' or re.fullmatch(r'/relays/[a-z0-9-]{1,24}/remove', self.path):
            return self.relay_settings()
        if forward_delivery.handle(self, urlsplit(self.path).path, forward_delivery_store(), accept_forward_delivery, forward_delivery_receipt):
            return
        if forward_export.handle(self, urlsplit(self.path).path, export_forward):
            return
        settings = re.fullmatch(r'/threads/([0-9a-f-]{36})/settings', urlsplit(self.path).path)
        if settings:
            return self.codex_settings(settings[1], post=True)
        if plan_control.handle(self, urlsplit(self.path).path, plan_controller, post=True): return
        if goal_control.handle(self, urlsplit(self.path).path, goal_controller, post=True):
            return
        if queue_edit.handle(self, urlsplit(self.path).path, edit_waiting_job, post=True):
            return
        if session_policy.handle_delete(self, delete_thread):
            return
        fork = re.fullmatch(r'/threads/([0-9a-f-]{36})/fork', self.path)
        rename = re.fullmatch(r'/threads/([0-9a-f-]{36})/rename', self.path)
        cancel = re.fullmatch(r'/jobs/([0-9a-f]{32})/cancel', self.path)
        project_request = MULTI and self.path == '/projects'
        if fork or rename or cancel or project_request:
            if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                return self.send_json(415, {'error': 'JSON required'})
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 1 <= length <= (16384 if project_request else 4096):
                    raise ValueError('请求内容过长或为空')
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError('无效的请求内容')
                if project_request:
                    try:
                        return self.send_json(200, manage_project(payload))
                    except FileExistsError:
                        return self.send_json(409, {'error': '这个名称已被占用。已有文件夹可以通过「添加已有项目」接入。'})
                    except (FileNotFoundError, NotADirectoryError):
                        return self.send_json(404, {'error': '目录不存在或无法打开'})
                    except PermissionError:
                        return self.send_json(403, {'error': '当前账号没有这个目录的访问权限'})
                    except OSError:
                        return self.send_json(500, {'error': '无法保存项目，请检查目录权限和磁盘空间'})
                if fork:
                    return self.send_json(200, fork_codex_thread(fork[1], payload.get('title')))
                result = rename_thread(rename[1], payload.get('title')) if rename else cancel_waiting_job(cancel[1])
            except KeyError:
                return self.send_json(404, {'error': '会话或排队指令不存在'})
            except ValueError as error:
                return self.send_json(400, {'error': str(error)})
            except RuntimeError as error:
                return self.send_json(409, {'error': str(error)})
            return self.send_json(200, result)
        approval = re.fullmatch(r'/threads/([0-9a-f-]{36})/approvals/([A-Za-z0-9_-]{1,80})', self.path)
        if approval:
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if self.headers.get('Content-Type', '').split(';')[0] != 'application/json' or not 1 <= length <= 1000:
                    raise ValueError
                decision = json.loads(self.rfile.read(length)).get('decision')
                if decision not in APPROVAL_DECISIONS:
                    raise ValueError
            except (ValueError, AttributeError):
                return self.send_json(400, {'error': '无效的批准结果'})
            answered = answer_approval(approval[1], approval[2], decision)
            if answered is None:
                return self.send_json(409, {'error': '这个请求已经处理过，或者这一轮已经结束'})
            return self.send_json(200, {'approval': answered})
        if current_turn.handle(self, urlsplit(self.path).path, interrupt_current_turn):
            return
        stop = re.fullmatch(r'/threads/([0-9a-f-]{36})/stop', self.path)
        if stop:
            stopped = stop_thread(stop[1])
            return self.send_json(404, {'error': 'Not found'}) if stopped is None else self.send_json(200, stopped)
        quick_chat = self.path == '/quick-chat'
        new_match = re.fullmatch(r'/projects/([0-9a-f-]{36})/threads', self.path)
        with LOCK:
            project = catalog().get(new_match[1]) if new_match else None
        create = quick_chat or project is not None
        match = re.fullmatch(r'/threads/([0-9a-f-]{36})/turns', self.path)
        if not create and not match:
            return self.send_json(404, {'error': 'Not found'})
        if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
            return self.send_json(415, {'error': 'JSON required'})
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if length > MAX_REQUEST_BYTES:
                return self.send_json(413, {'error': '请求过大（上限 32 MiB）'})
            if length < 1:
                raise ValueError('Invalid length')
            payload = json.loads(self.rfile.read(length))
            if quick_chat:
                chat_root = Path.home() / '.workanywhere-chat'
                chat_root.mkdir(parents=True, exist_ok=True)
                req_provider = payload.get('provider') or 'gemini'
                if req_provider not in ('claude', 'codex', 'gemini'):
                    req_provider = 'gemini'
                project = {'id': str(uuid.uuid5(uuid.NAMESPACE_URL, 'workanywhere-chat:' + req_provider)),
                           'name': '普通对话', 'root': str(chat_root.resolve()), 'provider': req_provider, 'plain_chat': True}
            elif create and isinstance(payload, dict) and 'text' not in payload and 'title' in payload:
                ensure_codex_model_catalog(payload, None, project)
                with LOCK:
                    created = create_thread(payload, project)  # 新建会话: a name and no text creates the session empty
                return self.send_json(201, created)
            response = post_turn(None if create else match[1], payload, project)
        except AttachmentError as exc:
            return self.send_json(exc.status, {'error': str(exc)})
        except (ValueError, TypeError) as exc:
            return self.send_json(400, {'error': str(exc)})
        except OSError:
            return self.send_json(503, {'error': '图片保存失败，请稍后重试'})
        except KeyError:
            return self.send_json(404, {'error': '会话不存在'})
        except RuntimeError as exc:
            return self.send_json(409, {'error': str(exc)})
        return self.send_json(202, response)


def start_workers():
    fail_interrupted_jobs()
    refresh_native()
    if MULTI:
        threading.Thread(target=codex_name_worker, daemon=True).start()
    threading.Thread(target=native_monitor, daemon=True).start()
    threading.Thread(target=preread_worker, daemon=True).start()
    threading.Thread(target=active_thread_monitor, daemon=True).start()
    threading.Thread(target=account_monitor, daemon=True).start()
    for _ in range(MAX_WORKERS):
        threading.Thread(target=worker, daemon=True).start()
    UPDATES.start()


if __name__ == '__main__':
    os.umask(0o077)
    server = BridgeHTTPServer(('127.0.0.1', CONFIG.get('port', 18998)), LIVE.handle)
    start_workers()
    if not UPDATES.instance:
        try:
            LIVE.start()
        except (OSError, ValueError) as exc:
            print('Hot updates unavailable:', type(exc).__name__, flush=True)
    atexit.register(RELAYS.close)
    RELAYS.start()
    server.serve_forever()
