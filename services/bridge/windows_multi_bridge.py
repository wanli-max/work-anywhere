"""Windows Codex + Claude router sharing the existing private SSH bridge."""
import io
from copy import deepcopy
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
from contextlib import closing
import threading
from urllib.parse import urlsplit, parse_qs

HERE = Path(__file__).resolve().parent
os.environ.setdefault('WORKANYWHERE_CONFIG', str(HERE / 'config.json'))
CONFIG = json.loads(Path(os.environ['WORKANYWHERE_CONFIG']).read_text(encoding='utf-8'))
import native_sessions
native_sessions.CONFIGURED_PROJECT_ROOTS = [CONFIG['project_root']]
import desktop_bridge as codex
import claude_bridge as claude
from image_attachments import MAX_REQUEST_BYTES

# This adapter is the existing CBCR-C14 private endpoint, not the desktop default.
codex.PORT = int(os.environ.get('VOICEIDE_DESKTOP_PORT', '19000'))


def cached_account_threads(thread_id=None):
    """Preserve the existing Windows account filter without hydrating every rollout."""
    auth = json.loads((codex.CODEX_HOME / 'auth.json').read_text(encoding='utf-8'))
    account_id = (auth.get('tokens') or {}).get('account_id')
    if not isinstance(account_id, str) or not account_id:
        raise RuntimeError('Cannot determine current Codex account for project listing')
    with closing(sqlite3.connect((codex.CODEX_HOME / 'state_5.sqlite').resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        columns = {col[1] for col in db.execute("PRAGMA table_info(threads)")}
        optional = ''.join(',' + key for key in ('rollout_path', 'originator', 'project_id') if key in columns)
        selected = thread_id is not None
        id_filter = ' AND id=?' if selected else ''
        params = (account_id, thread_id) if selected else (account_id,)
        rows = db.execute(f"""SELECT id,cwd,name,preview,title,updated_at,model,source{optional} FROM threads
            WHERE archived=0 AND (creator_account_id=? OR creator_account_id IS NULL)
            AND source IN ('cli','vscode','exec','appServer'){id_filter}
            ORDER BY updated_at DESC,id DESC LIMIT 1000""", params).fetchall()
    return [{'id':row['id'],'cwd':row['cwd'],'name':row['name'] or row['title'],
             'source':row['source'], 'path':row['rollout_path'] if 'rollout_path' in columns else None,
             'originator':row['originator'] if 'originator' in columns else None,
             'native_project_id':row['project_id'] if 'project_id' in columns else None,
             'preview':row['preview'] or '', 'updatedAt':row['updated_at'],'model':row['model'],
             'status':{'type':'notLoaded'},'canAcceptDirectInput':True} for row in rows]


def account_history_thread(thread_id):
    return next(iter(cached_account_threads(thread_id)), None)


codex.THREAD_METADATA_READER = cached_account_threads
codex.HISTORY_THREAD_READER = account_history_thread


def projects(tasks=False):
    data = deepcopy(codex.get_projects_snapshot())
    with claude.LOCK:
        other = claude.snapshot(tasks=tasks)
    data['projects'].extend(other['projects'])
    providers = [p for p in data.get('providers', []) if p['id'] != 'claude']
    if not any(p['id'] == 'codex' for p in providers):
        providers.insert(0, {'id': 'codex', 'name': 'Codex', 'ready': True})
    providers.append({'id': 'claude', 'name': 'Claude Code', 'ready': True})
    data.update(provider='multi', device=CONFIG.get('device_name', 'CBCR-C14'),
                shared_project_exports=1, message_image_exports=1,
                providers=providers, can_manage_projects=bool(data.get('can_manage_projects') and other.get('can_manage_projects')),
                image_paste=bool(data.get('image_paste') and other.get('image_paste')),
                file_attachments=bool(data.get('file_attachments') and other.get('file_attachments')))
    return data


def accept_forward_delivery(ident, intent, packet):
    target = packet['target']
    with claude.LOCK:
        use_claude = (target['thread_id'] in claude.STATE['threads'] if target['kind'] == 'thread'
                      else target['project_id'] in claude.catalog() if target['kind'] == 'project'
                      else target['provider'] == 'claude')
    adapter = claude if use_claude else codex
    return adapter.accept_forward_delivery(ident, intent, packet)


def forward_delivery_receipt(ident, intent):
    return claude.forward_delivery_receipt(ident, intent) or codex.forward_delivery_receipt(ident, intent)


def recovery_controller(thread_id, *, provider=None):
    if thread_id is None:
        return [*codex.recovery_controller(None), claude.recovery_controller(None)]
    candidates = [value for value in (codex.recovery_controller(thread_id, provider=provider),
                  claude.recovery_controller(thread_id, provider=provider)) if value is not None]
    if len(candidates) > 1:
        raise ValueError('Ambiguous provider; review the retained record first')
    return candidates[0] if candidates else None


class Handler(codex.Handler):
    def delegate(self, target, method):
        original = self.__class__
        try:
            self.__class__ = target
            getattr(target, method)(self)
        finally:
            self.__class__ = original

    def is_claude(self):
        url = urlsplit(self.path)
        match = re.match(r'/(threads|jobs|projects)/([0-9a-f-]+)', url.path)
        with claude.LOCK:
            if match:
                return match[2] in (claude.STATE[match[1]] if match[1] in ('threads', 'jobs') else claude.catalog())
            thread = parse_qs(url.query).get('thread', [''])[0]
            return thread in claude.STATE['threads'] or url.path.startswith(('/relays', '/relay/'))

    def do_GET(self):
        if not self.authorized():
            return self.send_json(403, {'error': 'Forbidden'})
        path = urlsplit(self.path).path
        try:
            if codex.forward_delivery.handle(self, path, codex.forward_delivery_store(), accept_forward_delivery,
                    forward_delivery_receipt, method='GET', schedule=codex.schedule_forward_delivery): return
            if codex.queue_recovery.handle(self, path, recovery_controller): return
            if path == '/projects':
                tasks = parse_qs(urlsplit(self.path).query).get('tasks') == ['1']
                return self.send_json(200, projects(tasks=tasks))
            if path == '/models':
                models = codex.model_catalog()['models']
                return self.send_json(200, {'models': models + claude.model_catalog()})
            if path == '/usage':
                usage = {}
                try:
                    usage = codex.rpc('account/rateLimits/read', {}) or {}
                except Exception:
                    usage = {}
                by_provider = {'codex': usage, 'claude': claude.ACCOUNT.usage}
                if getattr(claude, 'GEMINI_ACCOUNT', None) is not None:
                    by_provider['gemini'] = claude.GEMINI_ACCOUNT.usage
                return self.send_json(200, {**usage, 'usageByProvider': by_provider})
            return self.delegate(claude.Handler if self.is_claude() else codex.Handler, 'do_GET')
        except (OSError, ValueError, KeyError, RuntimeError) as exc:
            return self.send_json(503, {'error': str(exc)[:200]})

    def do_POST(self):
        if not self.authorized():
            return self.send_json(403, {'error': 'Forbidden'})
        if codex.forward_delivery.handle(self, urlsplit(self.path).path, codex.forward_delivery_store(), accept_forward_delivery,
                forward_delivery_receipt, schedule=codex.schedule_forward_delivery): return
        if codex.queue_recovery.handle(self, urlsplit(self.path).path, recovery_controller, post=True): return
        if urlsplit(self.path).path == '/quick-chat':
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if length > MAX_REQUEST_BYTES:
                    return self.send_json(413, {'error': '请求过大（上限 32 MiB）'})
                if length < 1:
                    raise ValueError('Invalid request size')
                raw = self.rfile.read(length)
                payload = json.loads(raw)
                if not isinstance(payload, dict) or payload.get('provider', 'codex') not in ('codex', 'claude', 'gemini'):
                    raise ValueError('Invalid provider')
                target = claude.Handler if payload.get('provider') == 'claude' else codex.Handler
            except (ValueError, AttributeError):
                return self.send_json(400, {'error': 'Invalid request'})
            stream = self.rfile
            try:
                self.rfile = io.BytesIO(raw)
                return self.delegate(target, 'do_POST')
            finally:
                self.rfile = stream
        return self.delegate(claude.Handler if self.is_claude() else codex.Handler, 'do_POST')


def start_workers():
    codex.TOKEN_FILE.read_text(encoding='ascii')
    codex.restore_queue()
    codex.GEMINI.start()
    codex.refresh_projects_async()
    claude.fail_interrupted_jobs()
    claude.refresh_native()
    claude.RELAYS.start()
    for task in (claude.native_monitor, claude.preread_worker, claude.active_thread_monitor, claude.account_monitor):
        threading.Thread(target=task, daemon=True).start()
    for _ in range(claude.MAX_WORKERS):
        threading.Thread(target=claude.worker, daemon=True).start()


if __name__ == '__main__':
    start_workers()
    port = int(os.environ.get('WORKANYWHERE_LISTEN_PORT', codex.PORT))
    if port == codex.PORT:
        threading.Thread(target=codex.keep_tunnel, daemon=True).start()
    ThreadingHTTPServer(('127.0.0.1', port), Handler).serve_forever()
