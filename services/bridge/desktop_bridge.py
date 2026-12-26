"""Expose this Windows user's Codex projects and threads through an SSH-only tunnel.

The HTTP listener binds to loopback. The server-side API holds a separate bridge token;
the browser never receives it. Codex runs on this computer, beside its existing files.
"""

import gzip
import hmac
import json
import queue_recovery
import queue_edit
import os
import queue
import re
import sqlite3
import subprocess
import sys
from collections import deque
from contextlib import closing
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from image_attachments import MAX_REQUEST_BYTES
from attachment_store import AttachmentStore, AttachmentError
from attachment_http import serve_asset
import current_turn
import goal_control
import plan_control
import codex_plan
import forward_export
from image_http import serve_image
from file_http import serve_file
import file_preview as file_access
from reply_identity import ReplyIdentityStore
import forward_delivery
import question_replies
import legacy_images
from file_preview import PreviewError, preview_file, normalize_message_links
from change_monitor import ChangeMonitor
import claude_plugins
import codex_native
from codex_session import NativeSession, SessionError
from gemini_provider import GeminiProvider, is_ready as gemini_ready

HOME = Path.home()
CODEX_HOME = Path(os.environ.get("CODEX_HOME", HOME / ".codex"))
CHAT_ROOT = HOME / ".workanywhere-chat"
TOKEN_FILE = Path(os.environ.get("VOICEIDE_BRIDGE_TOKEN_FILE", HOME / ".config" / "voice-ide" / "bridge-token"))
PATHS_FILE = HOME / ".config" / "voice-ide" / "bridge-paths.json"
PATHS = json.loads(PATHS_FILE.read_text(encoding="utf-8")) if PATHS_FILE.exists() else {}
CODEX = PATHS.get("codex", "codex")
GIT = PATHS.get("git", "git")
SSH_KEY = Path(os.environ.get("VOICEIDE_BRIDGE_SSH_KEY", HOME / ".ssh" / "voiceide_bridge"))
SERVER = os.environ.get("VOICEIDE_BRIDGE_SERVER", "47.250.220.160")
PORT = 18997
UUID = re.compile(r"^[0-9a-f-]{36}$")
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.RLock()
QUEUE_DIR = HOME / '.config' / 'voice-ide' / 'pending'
QUEUE_WORKERS = set()
THREAD_CACHE: dict[str, dict] = {}
THREAD_CACHE_AT = 0.0
# A platform launcher may provide a complete, account-scoped metadata index.
THREAD_METADATA_READER = None
HISTORY_THREAD_READER = None
THREAD_CACHE_LOCK = threading.Lock()
PROJECTS_SNAPSHOT = None
PROJECTS_SNAPSHOT_AT = 0.0
PROJECTS_SNAPSHOT_GENERATION = 0
PROJECTS_SNAPSHOT_LOCK = threading.Lock()
PROJECTS_REFRESHING = False


def asset_store():
    return AttachmentStore(HOME / '.config' / 'voice-ide' / 'attachments')



def reply_identity_store():
    return ReplyIdentityStore(QUEUE_DIR.parent / 'reply-identities')


def resolve_reply_identity(job_id):
    store = reply_identity_store(); record = store.get(job_id)
    if not record or not record['actual_thread']: return record
    if record['reply'] is not None: return record
    cursor, seen = None, set()
    for _ in range(100):
        try: page = history(record['actual_thread'], cursor, 20)
        except (OSError, ValueError, RuntimeError, sqlite3.Error): return record
        record = store.get(job_id)
        if record is None or record['reply'] is not None: return record
        if record['native_id'] and any(row.get('id') == record['native_id'] for row in page.get('messages', [])): return record
        cursor = page.get('next_cursor')
        if not cursor or cursor in seen: return record
        seen.add(cursor)
    return record


def reply_identity_fields(record):
    result = {'reply_identity_pending': record['reply'] is None}
    if record.get('native_id'): result['reply_user_message_id'] = record['native_id']
    if record['reply']:
        if record['reply'].get('error'):
            result['reply_export_error'] = {'status': record['reply']['error']}
            if record['reply'].get('state') in ('interrupted', 'failed'):
                result['status'] = 'cancelled' if record['reply']['state'] == 'interrupted' else 'failed'
                result['error'] = '原生轮次已中断' if result['status'] == 'cancelled' else '原生轮次执行失败'
        else: result['reply_message_id'] = record['reply']['id']
    return result

def user_text(job):
    return job['draft_text'] if job.get('draft_text') is not None else job.get('input_text', '')


def invalidate_projects_snapshot() -> None:
    global PROJECTS_SNAPSHOT, PROJECTS_SNAPSHOT_AT, PROJECTS_SNAPSHOT_GENERATION, THREAD_CACHE_AT
    with PROJECTS_SNAPSHOT_LOCK:
        PROJECTS_SNAPSHOT_GENERATION += 1
        PROJECTS_SNAPSHOT = None
        PROJECTS_SNAPSHOT_AT = 0.0
        with THREAD_CACHE_LOCK:
            THREAD_CACHE_AT = 0.0


def refresh_projects_async() -> None:
    global PROJECTS_SNAPSHOT, PROJECTS_SNAPSHOT_AT, PROJECTS_REFRESHING
    with PROJECTS_SNAPSHOT_LOCK:
        if PROJECTS_REFRESHING:
            return
        PROJECTS_REFRESHING = True
        generation = PROJECTS_SNAPSHOT_GENERATION

    def _run():
        global PROJECTS_SNAPSHOT, PROJECTS_SNAPSHOT_AT, PROJECTS_REFRESHING
        try:
            snap = threads_snapshot()
            with PROJECTS_SNAPSHOT_LOCK:
                if generation == PROJECTS_SNAPSHOT_GENERATION:
                    PROJECTS_SNAPSHOT = snap
                    PROJECTS_SNAPSHOT_AT = time.monotonic()
        except Exception:
            pass
        finally:
            with PROJECTS_SNAPSHOT_LOCK:
                PROJECTS_REFRESHING = False

    threading.Thread(target=_run, daemon=True).start()


def get_projects_snapshot() -> dict:
    global PROJECTS_SNAPSHOT, PROJECTS_SNAPSHOT_AT
    while True:
        with PROJECTS_SNAPSHOT_LOCK:
            snap = PROJECTS_SNAPSHOT
            age = time.monotonic() - PROJECTS_SNAPSHOT_AT
            generation = PROJECTS_SNAPSHOT_GENERATION
        if snap is not None:
            if age >= 3.0:
                refresh_projects_async()
            return snap
        fresh = threads_snapshot()
        with PROJECTS_SNAPSHOT_LOCK:
            if generation != PROJECTS_SNAPSHOT_GENERATION:
                continue  # A rename committed while this snapshot was being read.
            PROJECTS_SNAPSHOT = fresh
            PROJECTS_SNAPSHOT_AT = time.monotonic()
            return fresh
MODEL_CACHE = None
MODEL_CACHE_AT = 0.0
MODEL_LOCK = threading.Lock()
GEMINI = GeminiProvider()


def watched_thread_ids():
    with THREAD_CACHE_LOCK:
        return list(THREAD_CACHE)


def job_revisions():
    with JOBS_LOCK:
        rev = {key: (job['status'], len(job['events'])) for key, job in JOBS.items()}
    rev['__gemini__'] = GEMINI.revision_signature()
    return rev


MONITOR = ChangeMonitor(CODEX_HOME, watched_thread_ids, job_revisions)


def _claim_queued_job_locked(job_id, action):
    job = JOBS.get(job_id)
    if not job or job['status'] != 'waiting':
        return False
    path = QUEUE_DIR / (job_id + '.json')
    if action == 'cancel':
        path.unlink(missing_ok=True)
        job.update(status='cancelled', finished_at=time.time())
    else:
        path.replace(QUEUE_DIR / (job_id + '.sending.json'))
        job['status'] = 'queued'
    return True


def claim_queued_job(job_id, action):
    with JOBS_LOCK:
        return _claim_queued_job_locked(job_id, action)


def cancel_waiting_job(job_id):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return 404, {'error': '排队指令不存在或跟踪记录已失效'}
        if job['status'] not in ('waiting', 'cancelled'):
            return 409, {'error': '指令已开始投递或执行，未取消'}
        if job['status'] == 'waiting':
            _claim_queued_job_locked(job_id, 'cancel')
        return 200, {'job_id': job_id, 'thread_id': job['thread_id'], 'status': 'cancelled'}


def edit_waiting_job(job_id, payload=None):
    if GEMINI.has_job(job_id):
        return GEMINI.edit_waiting_job(job_id, payload)
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if payload is None:
            return queue_edit.snapshot(job, user_text)
        updated = queue_edit.candidate(job, payload, user_text)
        target = QUEUE_DIR / (job_id + '.json')
        if not target.is_file():
            raise queue_edit.EditError(409, '队列文件已移出等待区，未恢复或修改任务')
        queue_edit.atomic_json(target, updated)
        JOBS[job_id] = updated
        return queue_edit.snapshot(updated, user_text)


def interrupt_current_turn(thread_id, payload):
    if GEMINI.has_thread(thread_id):
        return GEMINI.interrupt_current_turn(thread_id, payload)
    if not visible_thread(thread_id):
        raise current_turn.TurnError(404, '会话不存在')
    raise current_turn.TurnError(501, 'Codex 桌面原生窗口尚无可确认的远程当前轮次中断接口，请在电脑窗口停止；排队消息未取消')


def claim_waiting_job(job_id):
    return QUEUE_DIR / (job_id + '.sending.json') if claim_queued_job(job_id, 'run') else None


def send_claimed_job(job_id):
    job = JOBS[job_id]
    try:
        run_turn(job_id, job['thread_id'], job['cwd'], job['input_text'])
    finally:
        (QUEUE_DIR / (job_id + '.sending.json')).unlink(missing_ok=True)


def queue_worker(thread_id):
    with JOBS_LOCK:
        if thread_id in QUEUE_WORKERS:
            return
        QUEUE_WORKERS.add(thread_id)
    try:
        owns_worker = True
        previous_signature = None
        last_check = 0
        while True:
            with JOBS_LOCK:
                waiting = sorted((j for j in JOBS.values() if j['thread_id'] == thread_id and j['status'] == 'waiting'), key=lambda j: j['started_at'])
                if not waiting:
                    QUEUE_WORKERS.discard(thread_id)
                    owns_worker = False
                    return
                job = waiting[0]
            try:
                with closing(sqlite3.connect((CODEX_HOME / 'thread_history_1.sqlite').resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
                    signature = db.execute('SELECT turn_id,status,completed_at FROM thread_turns WHERE thread_id=? ORDER BY rollout_ordinal DESC LIMIT 1', (thread_id,)).fetchone()
                if signature != previous_signature or time.monotonic() - last_check > 15:
                    previous_signature, last_check = signature, time.monotonic()
                    result = subprocess.run([sys.executable, str(Path(__file__).with_name('desktop_send.py'))],
                        input=json.dumps({'action': 'statuses', 'thread_id': thread_id}).encode(),
                        capture_output=True, timeout=7, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                    state = next((t['status'] for t in json.loads(result.stdout).get('threads', []) if t['id'] == thread_id), None)
                    if state in (None, 'notLoaded') and signature:
                        state = recorded_runtime(signature[1], signature[2])
                    if state in ('idle', 'notLoaded'):
                        # Pending files may predate the current session policy.
                        with JOBS_LOCK:
                            if job['status'] != 'waiting':
                                continue
                        if not visible_thread(thread_id):
                            return  # Keep an unavailable target's pending file off the send path.
                        if claim_queued_job(job['id'], 'run'):
                            send_claimed_job(job['id'])
                        previous_signature = None
                time.sleep(1)
            except (OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired):
                time.sleep(3)
    finally:
        if owns_worker:
            with JOBS_LOCK:
                QUEUE_WORKERS.discard(thread_id)


def _plugin_queue_targets():
    # Inspect only the same account index used for listing, without sending
    # anything to a native window. An unavailable index never authorizes deletion.
    try:
        if THREAD_METADATA_READER is not None:
            rows = THREAD_METADATA_READER()
        else:
            path = (CODEX_HOME / 'state_5.sqlite').resolve()
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
                db.row_factory = sqlite3.Row
                columns = {col[1] for col in db.execute('PRAGMA table_info(threads)')}
                optional = ''.join(',' + key for key in ('rollout_path', 'originator') if key in columns)
                rows = [dict(r) for r in db.execute(f'SELECT id,source{optional} FROM threads')]
        return {r['id'] for r in rows if codex_native.session_origin(
            r['id'], r.get('source'), r.get('path') or r.get('rollout_path'), r.get('originator')) == 'plugin'}
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return set()


def restore_queue():
    QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    pending = list(QUEUE_DIR.glob('*.json'))
    plugins = _plugin_queue_targets() if pending else set()
    for path in pending:
        try:
            job = json.loads(path.read_text(encoding='utf-8'))
            if job.get('thread_id') in plugins and job.get('status') == 'waiting' and not job.get('_recovery_confirmed') and not job.get('_forward_delivery'):
                # Preserve the original record on disk; discovery is not cancellation
                # or permission to replay a formerly excluded destination.
                job['recovery_original_status'] = job['status']
                job.update(status='recovery_pending', recovery_reason='source_review_required')
            if path.name.endswith('.sending.json'):
                job.update(status='failed', error='上次投递状态不确定，请查看电脑会话后再决定是否重发')
                job['recovery_reason'] = 'delivery_uncertain'
            if job.get('recovery_reason'):
                queue_recovery.backup_file(path)
                queue_recovery.atomic_json(path, job)
            JOBS[job['id']] = job
        except (OSError, ValueError, KeyError):
            continue
    for job in list(JOBS.values()):
        if job.get('_forward_delivery') and job['status'] in ('forward_prepared', 'waiting'):
            job['status'] = 'forward_prepared'
            try:
                forward_delivery_store()._accepted(job['id'], {'job_id': job['id'], 'thread_id': job['thread_id'],
                    'status': 'waiting', 'attachments': job.get('attachments', []), 'attachment_schema': 1}, job['_forward_delivery'])
            except (OSError, sqlite3.Error, forward_delivery.DeliveryError): continue
            schedule_forward_delivery(job['id'])
    for thread_id in {j['thread_id'] for j in JOBS.values() if j['status'] == 'waiting' and not j.get('_forward_delivery')}:
        threading.Thread(target=queue_worker, args=(thread_id,), daemon=True).start()


def recovery_controller(thread_id, *, provider=None):
    if thread_id is not None and provider is None and GEMINI.has_thread(thread_id) and visible_thread(thread_id):
        raise ValueError('Ambiguous provider; review the retained record first')
    if thread_id is not None and (provider == 'gemini' or provider is None and GEMINI.has_thread(thread_id)):
        return GEMINI.recovery_controller(thread_id, asset_store, provider=provider)
    if provider not in (None, 'codex'):
        return None
    if thread_id is not None and not visible_thread(thread_id):
        return None
    def persist(ident, job):
        queue_recovery.atomic_json(QUEUE_DIR / (ident + '.json'), job)
    def verify(tid, job):
        try:
            disk = json.loads((QUEUE_DIR / (job['id'] + '.json')).read_text(encoding='utf-8'))
            if queue_recovery.version(disk) != queue_recovery.version(job):
                return '磁盘队列记录已变化，请刷新核对，未恢复执行'
        except (OSError, ValueError, KeyError):
            return '原持久队列记录暂不可核对，未恢复执行'
        return queue_recovery.validate_assets(asset_store(), tid, job)
    def wake(tid):
        threading.Thread(target=queue_worker, args=(tid,), daemon=True).start()
    own = queue_recovery.Recovery({'jobs': JOBS}, JOBS_LOCK, visible_thread, persist,
        started_is_execution=False,
        verify=verify,
        backup=lambda job: queue_recovery.backup_file(QUEUE_DIR / (job['id'] + '.json')),
        wake=wake)
    return [own, GEMINI.recovery_controller(None, asset_store)] if thread_id is None else own


def rpc(method: str, params: dict) -> dict:
    try:
        return codex_native.rpc_call(CODEX, method, params, timeout=20.0)
    except OSError as error:
        raise codex_native.CodexStartupError("Codex app-server could not start") from error


def model_catalog() -> dict:
    global MODEL_CACHE, MODEL_CACHE_AT
    with MODEL_LOCK:
        if MODEL_CACHE is None or time.monotonic() - MODEL_CACHE_AT >= 600:
            models, cursor = [], None
            while True:
                result = rpc('model/list', {'cursor': cursor} if cursor else {})
                for m in result.get('data', []):
                    if m.get('hidden'):
                        continue
                    entry = {'id': m['model'], 'name': m.get('displayName') or m['model'], 'provider': 'codex'}
                    tiers = m.get('serviceTiers', m.get('service_tiers'))
                    if isinstance(tiers, list):
                        fast = next((t['id'] for t in tiers if isinstance(t, dict) and t.get('id') in ('priority', 'fast')), None)
                    else:
                        fast = 'fast' if 'fast' in (m.get('additionalSpeedTiers') or m.get('additional_speed_tiers') or []) else None
                    if fast:
                        entry['fast_tier'] = fast
                    efforts = []
                    for opt in m.get('supportedReasoningEfforts') or m.get('supported_reasoning_levels') or []:
                        if isinstance(opt, dict):
                            eff = opt.get('reasoningEffort') or opt.get('effort')
                            if isinstance(eff, str) and eff and eff not in efforts:
                                efforts.append(eff)
                    if efforts:
                        default_eff = m.get('defaultReasoningEffort') or m.get('default_reasoning_level')
                        entry['reasoning_efforts'] = efforts
                        entry['default_effort'] = default_eff if default_eff in efforts else efforts[0]
                    models.append(entry)
                cursor = result.get('nextCursor')
                if not cursor:
                    break
            MODEL_CACHE, MODEL_CACHE_AT = models, time.monotonic()
        codex_models = list(MODEL_CACHE)
    return {'models': codex_models + GEMINI.models()}


CUSTOM_PROJECTS_FILE = Path.home() / ".workanywhere-projects.json"


def _load_custom_projects() -> list[dict]:
    try:
        raw = json.loads(CUSTOM_PROJECTS_FILE.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            return []
        result = []
        for entry in raw:
            if not isinstance(entry, dict) or not isinstance(entry.get("root"), str):
                continue
            p = Path(entry["root"])
            if p.is_dir():
                resolved = str(p.resolve())
                result.append({
                    "id": entry.get("id") or str(uuid.uuid5(uuid.NAMESPACE_URL, "workanywhere-project:" + resolved.lower())),
                    "name": entry.get("name") or p.name,
                    "root": resolved,
                })
        return result
    except (OSError, ValueError):
        return []


def _save_custom_projects(entries: list[dict]) -> None:
    tmp = CUSTOM_PROJECTS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(CUSTOM_PROJECTS_FILE)


def list_project_directories(rel_path: str) -> dict:
    home = Path.home().resolve()
    rel = (rel_path or "").strip().replace("\\", "/").strip("/")
    target = (home / rel).resolve() if rel else home
    if target != home and home not in target.parents:
        raise ValueError("只能浏览主目录下的文件夹")
    if not target.is_dir():
        raise ValueError("目录不存在")
    dirs = []
    try:
        for child in sorted(target.iterdir(), key=lambda x: x.name.lower()):
            if child.name.startswith(".") or child.name.startswith("$"):
                continue
            try:
                if child.is_dir():
                    dirs.append(child.name)
            except OSError:
                continue
    except OSError as exc:
        raise ValueError(f"无法读取目录：{exc}")
    norm = "" if target == home else target.relative_to(home).as_posix()
    return {"path": norm, "directories": dirs[:200]}


def manage_project(action: str, value: str) -> tuple[int, dict]:
    global PROJECTS_SNAPSHOT_AT
    home = Path.home().resolve()
    if action == "create":
        name = (value or "").strip()
        if not name or len(name) > 80 or name in (".", "..") or any(ch in name for ch in '<>:"/\\|?*'):
            return 400, {"error": "项目名称不能包含特殊字符，且长度需在 1-80 字以内"}
        target = (home / name).resolve()
        if target.parent != home:
            return 400, {"error": "项目名称不合法"}
        if target.exists():
            return 409, {"error": "同名目录已存在，请换一个名称或使用「添加已有项目」"}
        try:
            target.mkdir(parents=False, exist_ok=False)
        except OSError as exc:
            return 500, {"error": f"创建目录失败：{exc}"}
        status_code = 201
    elif action == "add":
        rel = (value or "").strip().replace("\\", "/").strip("/")
        if not rel:
            return 400, {"error": "请选择主目录下的子目录"}
        target = (home / rel).resolve()
        if target == home or home not in target.parents or not target.is_dir():
            return 400, {"error": "目录不存在或不在主目录下"}
        status_code = 200
    else:
        return 400, {"error": "不支持的操作"}
    resolved = str(target)
    pid = str(uuid.uuid5(uuid.NAMESPACE_URL, "workanywhere-project:" + resolved.lower()))
    custom = _load_custom_projects()
    if not any(p["root"].lower() == resolved.lower() for p in custom):
        custom.append({"id": pid, "name": target.name, "root": resolved})
        _save_custom_projects(custom)
    PROJECTS_SNAPSHOT_AT = 0.0
    rows = [{"id": pid, "name": target.name, "root": resolved, "provider": "codex", "threads": []}]
    if gemini_ready():
        gpid = str(uuid.uuid5(uuid.NAMESPACE_URL, "gemini-project:" + resolved.lower()))
        rows.append({"id": gpid, "name": target.name, "root": resolved, "provider": "gemini", "threads": []})
    return status_code, {"root": resolved, "projects": rows}


def project_roots() -> list[dict]:
    db = CODEX_HOME / "state_5.sqlite"
    connection = sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)
    try:
        rows = connection.execute("SELECT p.id,p.name,r.path FROM projects p "
                                  "JOIN project_roots r ON r.project_id=p.id ORDER BY p.position,r.position")
        items = []
        for project_id, name, raw_root in rows:
            root = Path(raw_root).resolve()
            label = name if isinstance(name, str) and name.strip() else root.name
            items.append({"id": project_id, "native_project_id": project_id, "name": label, "root": str(root)})
        seen = {p["root"].lower() for p in items}
        for custom in _load_custom_projects():
            if custom["root"].lower() not in seen:
                items.append(custom)
                seen.add(custom["root"].lower())
        if CHAT_ROOT.is_dir():
            chat_root = str(CHAT_ROOT.resolve())
            if chat_root.lower() not in seen:
                items.append({
                    "id": str(uuid.uuid5(uuid.NAMESPACE_URL, "workanywhere-chat:" + chat_root.lower())),
                    "name": "普通对话",
                    "root": chat_root,
                    "plain_chat": True,
                })
        registry = HOME / '.config' / 'voice-ide' / 'quick-chat-roots.json'
        try:
            registered = json.loads(registry.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            registered = []
        for value in registered if isinstance(registered, list) else []:
            if not isinstance(value, str) or not Path(value).is_absolute() or not Path(value).is_dir():
                continue
            root = str(Path(value).resolve())
            if root.lower() not in seen:
                items.append({'id': str(uuid.uuid5(uuid.NAMESPACE_URL, 'workanywhere-chat:' + str(CHAT_ROOT).lower())),
                              'name': '普通对话', 'root': root, 'plain_chat': True})
                seen.add(root.lower())
        return items
    finally:
        connection.close()


def match_project(cwd: str, projects: list[dict]) -> dict | None:
    if not cwd:
        return None
    cwd = cwd.removeprefix("\\\\?\\")
    path = Path(cwd)
    direct = [(len(project["root"]), project) for project in projects
              if path == Path(project["root"]) or Path(project["root"]) in path.parents]
    if direct:
        return max(direct, key=lambda item: item[0])[1]
    if not path.exists():
        if ".codex\\worktrees\\" in cwd.lower():
            by_name = [project for project in projects
                       if Path(project["root"]).name.lower() == path.name.lower()]
            return by_name[0] if len(by_name) == 1 else None
        return None
    possible = [path]
    try:
        common = subprocess.run([GIT, "-C", str(path), "rev-parse", "--git-common-dir"],
                                capture_output=True, text=True, timeout=3, check=True,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)).stdout.strip()
        possible.append((path / common).resolve().parent)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        pass
    matches = [(len(project["root"]), project) for project in projects
               if any(candidate == Path(project["root"])
                      or Path(project["root"]) in candidate.parents for candidate in possible)]
    return max(matches, default=(0, None), key=lambda item: item[0])[1]


def recorded_runtime(status: str, completed_at: int | None) -> str | None:
    if status == 'inProgress' and completed_at is None:
        return 'active'
    if status in ('completed', 'failed', 'interrupted') and completed_at is not None:
        return 'idle'
    return None


def apply_recorded_runtime(projects: list[dict], private_threads: dict) -> None:
    """Use explicit turn records for CLI chats absent from desktop runtime state."""
    with closing(sqlite3.connect((CODEX_HOME / 'thread_history_1.sqlite').resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
        for project in projects:
            for entry in project['threads']:
                try:
                    message = db.execute("SELECT MAX(created_at_ms) FROM thread_items WHERE thread_id=? AND item_type IN ('userMessage','agentMessage')", (entry['id'],)).fetchone()
                except sqlite3.OperationalError:
                    message = None  # Older history schemas may have turn records only.
                if message and message[0] is not None:
                    entry['last_message_at'] = message[0] / 1000
                    private_threads[entry['id']]['last_message_at'] = entry['last_message_at']
                # The owning desktop's loaded state is authoritative.
                if entry.get('status', {}).get('type') not in (None, 'notLoaded'):
                    continue
                row = db.execute('SELECT status,started_at,completed_at FROM thread_turns '
                    'WHERE thread_id=? ORDER BY rollout_ordinal DESC LIMIT 1', (entry['id'],)).fetchone()
                if not row:
                    continue
                status, started_at, completed_at = row
                runtime = recorded_runtime(status, completed_at)
                if runtime is None:
                    # An interrupted read without a recorded end is not proof of termination.
                    continue
                entry['status'] = {'type': runtime}
                entry['status_source'] = 'turn_record'
                entry['updated_at'] = max(entry.get('updated_at') or 0, completed_at or started_at or 0)
                private_threads[entry['id']].update(entry)


def _codex_thread_metadata():
    if THREAD_METADATA_READER is not None:
        # An account-scoped reader is authoritative. Never supplement it with
        # unscoped rows from this profile's local database.
        yield from THREAD_METADATA_READER()
        return
    # The CLI and desktop app can both report source=vscode. Merge the creator
    # information first so a second index cannot add a filtered record back.
    index = {}
    indexed = False
    try:
        with closing(sqlite3.connect((CODEX_HOME / 'state_5.sqlite').resolve().as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            columns = {col[1] for col in db.execute("PRAGMA table_info(threads)")}
            optional = ''.join(',' + key for key in ('rollout_path', 'originator', 'project_id') if key in columns)
            rows = db.execute(f"SELECT id,name,title,cwd,updated_at,model,source{optional} FROM threads "
                              "WHERE archived=0 AND source IN ('cli','vscode','exec','appServer') "
                              "ORDER BY updated_at DESC")
            index = {row['id']: dict(row) for row in rows}
            indexed = True
    except sqlite3.OperationalError:
        pass  # Older profiles can rely on thread/list alone.
    cursor = None
    for _ in range(10):
        params = {"limit": 100, "archived": False, "currentAccountOnly": False,
                  "sourceKinds": ["cli", "vscode", "exec", "appServer"],
                  "sortKey": "updated_at", "sortDirection": "desc"}
        if cursor:
            params["cursor"] = cursor
        try:
            result = rpc("thread/list", params)
        except codex_native.CodexRpcError:
            if not indexed:
                raise
            break  # Preserve already read pages and the scoped local catalog.
        for thread in result.get("data", []):
            meta = index.pop(thread['id'], {})
            yield {**thread, 'path': thread.get('path') or meta.get('rollout_path'),
                   'originator': thread.get('originator') or meta.get('originator'),
                   'native_project_id': meta.get('project_id'),
                   'source': thread.get('source') or meta.get('source')}
        cursor = result.get("nextCursor")
        if not cursor:
            break
    # Include newly created desktop chats not yet returned by thread/list.
    for row in index.values():
        yield {'id': row['id'], 'name': row['name'], 'preview': row['title'], 'cwd': row['cwd'],
               'updatedAt': row['updated_at'], 'model': row['model'], 'status': {'type': 'notLoaded'},
               'source': row['source'], 'path': row.get('rollout_path'), 'originator': row.get('originator'),
               'native_project_id': row.get('project_id')}


def threads_snapshot(include_cwd: bool = False) -> dict:
    global THREAD_CACHE, THREAD_CACHE_AT
    with PROJECTS_SNAPSHOT_LOCK:
        generation = PROJECTS_SNAPSHOT_GENERATION
    projects = project_roots()
    grouped = {}
    registered_roots = {}
    for project in projects:
        root = project["root"]
        native_id = project.get("native_project_id")
        key = ("native", native_id) if native_id else ("directory", root)
        group = grouped.setdefault(key, {"id": project["id"], "name": project["name"],
                                         "root": root, "provider": "codex", "threads": [], "roots": []})
        if native_id:
            group["native_project_id"] = native_id
        if root not in group["roots"]:
            group["roots"].append(root)
        if native_id:
            registered_roots.setdefault(native_id, []).append(project)
    public = list(grouped.values())
    private_threads = {}
    cwd_cache: dict[tuple[str, str | None], dict | None] = {}
    for thread in _codex_thread_metadata():
        cwd = thread.get("cwd") or ""
        native_id = thread.get("native_project_id")
        key = (cwd, native_id)
        if key not in cwd_cache:
            # Membership selects among visible roots and grants no path access.
            registered = registered_roots.get(native_id)
            project = match_project(cwd, registered) if registered else None
            cwd_cache[key] = project or match_project(cwd, projects)
        project = cwd_cache[key]
        if not project or thread["id"] in private_threads:
            continue
        title = thread.get("name") or thread.get("preview") or "未命名任务"
        if not thread.get("name") and "## My request:" in title:
            title = title.split("## My request:")[-1].strip()
        entry = {
            "id": thread["id"], "title": title.strip() if thread.get("name") else title.strip()[:140],
            "updated_at": thread.get("updatedAt"), "status": thread.get("status"),
            "can_accept_input": thread.get("canAcceptDirectInput", True),
            "model": thread.get("model"), "provider": "codex",
        }
        origin = codex_native.session_origin(thread['id'], thread.get('source'), thread.get('path'),
                                             thread.get('originator'))
        entry['session_origin'] = origin or 'unknown'
        if include_cwd:
            entry["cwd"] = thread.get("cwd")
        native_id = project.get("native_project_id")
        key = ("native", native_id) if native_id else ("directory", project["root"])
        grouped[key]["threads"].append(entry)
        private_threads[thread["id"]] = {**entry, "cwd": thread.get("cwd")}
    # A separate app-server sees every desktop thread as notLoaded. Ask the owning
    # desktop for runtime state so active work is not mistaken for completion.
    if private_threads:
        try:
            result = subprocess.run(
                [sys.executable, str(Path(__file__).with_name("desktop_send.py"))],
                input=json.dumps({"action": "statuses", "thread_id": next(iter(private_threads))}).encode(),
                capture_output=True, timeout=5, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            states = {t["id"]: t for t in json.loads(result.stdout).get("threads", [])}
            for project in public:
                for entry in project["threads"]:
                    state = states.get(entry["id"])
                    if state:
                        entry["status"] = {"type": state["status"]}
                        entry["desktop_unread"] = state["unread"]
                        entry["updated_at"] = state["updated_at"] or entry["updated_at"]
                        private_threads[entry["id"]].update(entry)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    try:
        apply_recorded_runtime(public, private_threads)
    except (OSError, sqlite3.Error):
        pass
    with PROJECTS_SNAPSHOT_LOCK:
        if generation == PROJECTS_SNAPSHOT_GENERATION:
            with THREAD_CACHE_LOCK:
                THREAD_CACHE = private_threads
                THREAD_CACHE_AT = time.monotonic()
    goals_by_thread = codex_native.read_goals_sqlite(CODEX_HOME)
    with GOAL_RUNNERS_LOCK:
        active_goal_runners = {tid for tid, r in GOAL_RUNNERS.items() if not r["stop"].is_set() and r.get("proc") and r["proc"].poll() is None}
    with JOBS_LOCK:
        for project in public:
            for entry in project['threads']:
                if project.get('plain_chat'):
                    entry['plain_chat'] = True
                if entry['id'] in goals_by_thread:
                    entry['goal'] = goals_by_thread[entry['id']]
                if entry['id'] in active_goal_runners:
                    entry['status'] = {'type': 'active'}
                entry['queued_count'] = sum(j['thread_id'] == entry['id'] and j['status'] == 'waiting' for j in JOBS.values())
    gemini_on = gemini_ready()
    if gemini_on:
        public.extend(GEMINI.projects(projects))
    for project in public:
        for thread in project.get("threads", []):
            thread["can_cancel_queued"] = True
            thread["can_edit_queued"] = True
            thread.setdefault('can_stop_current', False)
            thread.setdefault('stop_reason', '此原生窗口不支持网页确认的当前轮次中断，请在电脑窗口停止；队列保留')
    return {
        "provider": "multi" if gemini_on else "codex",
        "desktop_ui": True,
        "can_manage_projects": True,
        "device": os.environ.get("COMPUTERNAME") or "Windows",
        "providers": [
            {"id": "codex", "name": "Codex", "ready": True},
            {"id": "gemini", "name": "Gemini", "ready": gemini_on},
            {"id": "claude", "name": "Claude Code", "ready": False},
        ],
        "projects": public,
        "online": True, "image_paste": True, "file_attachments": True, "attachment_schema": 1,
        "image_delivery": "file_tool",
    }


def visible_thread(thread_id: str) -> dict | None:
    with THREAD_CACHE_LOCK:
        if time.monotonic() - THREAD_CACHE_AT < 20 and thread_id in THREAD_CACHE:
            return THREAD_CACHE[thread_id]
    for project in threads_snapshot(include_cwd=True)["projects"]:
        for thread in project["threads"]:
            if thread["id"] == thread_id:
                return thread
    return None


def history_thread_visible(thread_id: str) -> bool:
    if HISTORY_THREAD_READER is None:
        return bool(visible_thread(thread_id))
    thread = HISTORY_THREAD_READER(thread_id)
    return bool(thread and thread.get("id") == thread_id
                and match_project(thread.get("cwd") or "", project_roots()))


class HistoryIdentityError(RuntimeError):
    pass


def history(thread_id: str, cursor: str | None, limit: int = 20, *, export_text=False) -> dict:
    params = {"threadId": thread_id, "limit": limit, "itemsView": "full"}
    if cursor:
        params["cursor"] = cursor
    result = rpc("thread/turns/list", params)
    messages = []
    reply_texts = []
    for turn in result.get('data', []):
        for item in turn.get('items', []):
            if item.get('type') == 'userMessage':
                text = '\n'.join(part.get('text', '') for part in item.get('content', []) if part.get('type') == 'text')
                if question_replies.is_reply(text): reply_texts.append(text)
    questions = question_replies.from_codex(CODEX_HOME, thread_id, reply_texts) if reply_texts else question_replies.QuestionReplies()
    attachment_failed = False
    unconfirmed_end_ids = []
    for turn in reversed(result.get("data", [])):
        message_start = len(messages)
        for item in turn.get("items", []):
            questions.observe(item)
            message_id = f"{turn['id']}:{item['id']}" if item.get("id") else None
            if item.get("type") == "userMessage":
                content = "\n".join(part.get("text", "") for part in item.get("content", [])
                                    if part.get("type") == "text")
                if content:
                    shown = questions.render(content)
                    messages.append({"id": message_id, "role": "user", "text": shown, '_bridge_creation': True,
                                     '_bridge_question_reply': question_replies.is_reply(content) and shown != content})
            elif (item.get("type") == "functionCallOutput"
                  and item.get("namespace") == "codex_app"
                  and item.get("name") == "send_message_to_thread"):
                # The desktop app records same-thread mobile submissions as forwarded input.
                output = item.get("output", "")
                prefix = f"<codex_delegation>\n  <source_thread_id>{thread_id}</source_thread_id>\n  <input>"
                suffix = "</input>\n</codex_delegation>"
                if isinstance(output, str) and output.startswith(prefix) and output.endswith(suffix):
                    content = output[len(prefix):-len(suffix)]
                    if content:
                        shown = questions.render(content)
                        messages.append({"id": message_id, "role": "user", "text": shown, '_bridge_delivery': True,
                                         '_bridge_question_reply': question_replies.is_reply(content) and shown != content})
            elif item.get("type") == "agentMessage":
                text = item.get("text", "")
                if text or item.get('questions'):
                    messages.append({"id": message_id, "role": "assistant", "phase": item.get("phase"),
                                     "text": text if export_text else text[:30000], 'questions': item.get('questions') or [],
                                     **({'_bridge_reply_text': text} if len(text) <= 32000 else {'_bridge_reply_oversize': True})})
        try:
            legacy_images.bind_turn(thread_id, turn, messages[message_start:], asset_store(), HOME)
        except (OSError, sqlite3.Error, AttachmentError):
            attachment_failed = True
        ending = {"completed": "本轮已完成", "failed": "本轮执行失败", "interrupted": "本轮已中断"}.get(turn.get("status"))
        # A read-only app-server can report a live desktop turn as interrupted.
        # Its status alone is not proof of an ending; require a recorded end time.
        if ending and turn.get("completedAt") is not None:
            messages.append({"id": f"{turn['id']}:end", "role": "system", "text": ending,
                             "phase": "turn_" + turn["status"], "completed_at": turn.get("completedAt")})
        else:
            unconfirmed_end_ids.append(f"{turn['id']}:end")
        for row in messages[message_start:]:
            row['_bridge_turn_id'] = turn['id']
            row['_bridge_turn_completed'] = turn.get('status') == 'completed' and turn.get('completedAt') is not None
            row['_bridge_turn_ended'] = turn.get('completedAt') is not None
            row['_bridge_turn_status'] = turn.get('status')
    def attachment_error():
        nonlocal attachment_failed
        attachment_failed = True
    try:
        messages = question_replies.annotate(reply_identity_store().enrich(
            thread_id, messages, asset_store(), attachment_error=attachment_error))
    except (OSError, sqlite3.Error) as error:
        raise HistoryIdentityError('History identity index unavailable') from error
    return {"messages": messages, "next_cursor": result.get("nextCursor"),
            "unconfirmed_end_ids": unconfirmed_end_ids,
            **({"attachment_warning": "附件索引暂不可用，正文已加载；附件恢复后请刷新重试。"} if attachment_failed else {})}


GOAL_RUNNERS: dict[str, dict] = {}
GOAL_RUNNERS_LOCK = threading.Lock()


def stop_goal_runner(thread_id: str) -> None:
    with GOAL_RUNNERS_LOCK:
        runner = GOAL_RUNNERS.pop(thread_id, None)
    if not runner:
        return
    runner["stop"].set()
    proc = runner.get("proc")
    if proc and proc.poll() is None:
        try:
            if runner.get("turn_id") and proc.stdin:
                session = runner.get("session")
                if session and session.connected:
                    session.request("turn/interrupt", {"threadId": thread_id, "turnId": runner["turn_id"]})
        except OSError:
            pass
        codex_native._kill_quiet(proc)


def start_goal_runner(thread_id: str, cwd: str, prompt_text: str, model: str | None = None) -> bool:
    """Keep a persistent `codex app-server` connection alive across turns while the thread's
    native Goal remains `active`, so phone disconnects never interrupt multi-turn progress."""
    with GOAL_RUNNERS_LOCK:
        existing = GOAL_RUNNERS.get(thread_id)
        if existing and not existing["stop"].is_set() and (existing.get("proc") is None or existing["proc"].poll() is None):
            session = existing.get("session")
            if not existing.get("ready") or not session or not session.connected:
                return False
            if existing.get("turn_id") or existing.get("starting"):
                return False
            existing["starting"] = True
            params = {"threadId": thread_id, "cwd": cwd, "input": [{"type": "text", "text": prompt_text}]}
            if model:
                params["model"] = model
            # Reserve before sending; a timeout must not permit a second kickoff.
            existing["start_id"] = session.request("turn/start", params)
            return True
        stop_ev = threading.Event()
        runner = {"stop": stop_ev, "proc": None, "turn_id": None, "ready": False, "starting": True}
        GOAL_RUNNERS[thread_id] = runner

    def _run():
        global PROJECTS_SNAPSHOT_AT
        proc = None
        try:
            proc = subprocess.Popen(
                [codex_native.resolve_binary(CODEX), "app-server", "--stdio"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
            runner["proc"] = proc
            session = NativeSession(proc)
            runner["session"] = session
            req_id = session.request("initialize", {
                "clientInfo": {"name": "work-anywhere", "title": "Work Anywhere", "version": "1.0.0"},
                "capabilities": {"experimentalApi": True}})
            resume_id = 0
            start_id = 0
            goal_check_id = 0
            goal_active = True
            waiting_next_until: float | None = None

            while not stop_ev.is_set():
                wait_s = 1.0 if waiting_next_until is None else max(0.1, min(1.0, waiting_next_until - time.monotonic()))
                try:
                    ev = session.events.get(timeout=wait_s)
                except queue.Empty:
                    if not session.connected:
                        break
                    continue
                if ev.get("method") and "id" in ev:
                    # Server requests must never collide with our RPC IDs or be
                    # silently approved. Retain a bounded owner-local inbox.
                    request_thread = (ev.get("params") or {}).get("threadId")
                    if request_thread != thread_id:
                        continue
                    requests = runner.setdefault("requests", [])
                    if len(requests) >= 32:
                        runner["error"] = "Native approval inbox full; local handling required"
                        session.detach()
                        break
                    requests.append(ev)
                    PROJECTS_SNAPSHOT_AT = 0.0
                    continue
                if ev.get("id") == 1:
                    if "error" in ev:
                        break
                    session.send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
                    rp = {"threadId": thread_id, "cwd": cwd}
                    if model:
                        rp["model"] = model
                    resume_id = session.request("thread/resume", rp)
                    continue
                if resume_id and ev.get("id") == resume_id:
                    if "error" in ev:
                        break
                    tp = {"threadId": thread_id, "cwd": cwd, "input": [{"type": "text", "text": prompt_text}]}
                    if model:
                        tp["model"] = model
                    start_id = session.request("turn/start", tp)
                    runner["start_id"] = start_id
                    continue
                with GOAL_RUNNERS_LOCK:
                    current_start_id = runner.get("start_id")
                if current_start_id and ev.get("id") == current_start_id:
                    if "error" in ev:
                        break
                    runner["ready"] = True
                    runner["starting"] = False
                    acknowledged_turn = ((ev.get("result") or {}).get("turn") or {}).get("id")
                    if acknowledged_turn != runner.get("last_completed_turn"):
                        runner["turn_id"] = acknowledged_turn
                    waiting_next_until = None
                    continue
                if goal_check_id and ev.get("id") == goal_check_id:
                    goal_check_id = 0
                    g = codex_native.normalize_goal((ev.get("result") or {}).get("goal"))
                    if not g or g.get("status") != "active":
                        goal_active = False
                    waiting_next_until = time.monotonic() + 10.0
                    continue
                method = ev.get("method")
                params = ev.get("params") or {}
                event_thread = params.get("threadId") or (params.get("turn") or {}).get("threadId")
                if event_thread is not None and event_thread != thread_id:
                    continue
                if method == "serverRequest/resolved":
                    request_id = params.get("requestId")
                    if event_thread == thread_id and type(request_id) in (int, str):
                        runner["requests"] = [request for request in runner.get("requests", [])
                                              if not (type(request.get("id")) is type(request_id)
                                                      and request.get("id") == request_id)]
                        PROJECTS_SNAPSHOT_AT = 0.0
                elif method == "thread/goal/updated":
                    g = codex_native.normalize_goal(params.get("goal"))
                    PROJECTS_SNAPSHOT_AT = 0.0
                    if g and g.get("status") != "active":
                        goal_active = False
                elif method == "thread/goal/cleared":
                    PROJECTS_SNAPSHOT_AT = 0.0
                    goal_active = False
                elif method == "turn/started":
                    t = params.get("turn") or {}
                    if t.get("id"):
                        runner["turn_id"] = t["id"]
                    waiting_next_until = None
                elif method == "turn/completed":
                    completed = (params.get("turn") or {}).get("id")
                    runner["last_completed_turn"] = completed
                    if not completed or runner.get("turn_id") == completed:
                        runner["turn_id"] = None
                    PROJECTS_SNAPSHOT_AT = 0.0
                    t_status = (params.get("turn") or {}).get("status")
                    # Keep the owner available for metadata controls when paused;
                    # Goal pause/clear never kills a live or completed turn.
                    goal_check_id = session.request("thread/goal/get", {"threadId": thread_id})
        except (OSError, SessionError) as exc:
            runner["error"] = str(exc)
        finally:
            runner["ready"] = False
            with GOAL_RUNNERS_LOCK:
                if GOAL_RUNNERS.get(thread_id) is runner and (proc is None or proc.poll() is not None):
                    GOAL_RUNNERS.pop(thread_id, None)
            PROJECTS_SNAPSHOT_AT = 0.0

    threading.Thread(target=_run, daemon=True).start()
    return True


def run_turn(job_id: str, thread_id: str | None, cwd: str, prompt: str) -> None:
    with JOBS_LOCK:
        job = JOBS[job_id]
        job["status"] = "running"
    try:
        managed_reply = bool(job.get('_forward_delivery'))
        if managed_reply:
            prompt = reply_identity_store().prepare(job_id, thread_id, user_text(job), prompt, delivery_intent=job['_forward_delivery'])
        if thread_id and job.get('attachments'):
            try:
                if job.get('edit_version'):
                    asset_store().bind(job['attachments'],thread_id,job_id,job_id+':user',text=user_text(job))
                asset_store().register_delivery(thread_id,job_id,prompt)
            except (OSError,sqlite3.Error):
                raise RuntimeError('附件投递关联保存失败，尚未发送到桌面，请稍后重试') from None
        request = {'thread_id': thread_id, 'text': prompt}
        if job.get('model'):
            request['model'] = job['model']
        if not thread_id:
            # Desktop creation registers project membership and sidebar visibility.
            with THREAD_CACHE_LOCK:
                anchor = next(iter(THREAD_CACHE), None)
            if not anchor:
                raise RuntimeError('请先在电脑 Codex 中打开一条会话后再新建')
            request.update(action='create', thread_id=anchor, cwd=cwd)
            if job.get('attachments'):
                original=user_text(job).strip()
                request['title']=original.splitlines()[0][:80] if original else '附件消息'
        result = subprocess.run(
            [sys.executable, str(Path(__file__).with_name('desktop_send.py'))],
            input=json.dumps(request).encode('utf-8'),
            capture_output=True, timeout=25, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        response = json.loads(result.stdout.decode('utf-8'))
        if not response.get('delivered'):
            raise RuntimeError(response.get('error') or 'Codex 桌面未确认接收')
        actual_thread = response.get('thread_id') or thread_id
        if managed_reply:
            reply_identity_store().confirm(job_id, actual_thread)
        if job.get('attachments') and actual_thread != thread_id:
            try:
                asset_store().register_delivery(actual_thread,job_id,prompt,mode='file_tool_create')
            except (OSError,sqlite3.Error):
                with JOBS_LOCK: job['thread_id']=actual_thread
                raise RuntimeError('桌面已接收，但附件历史关联保存失败，请检查电脑会话，勿重复发送') from None
        with JOBS_LOCK:
            job.update(status='delivered', thread_id=actual_thread,
                       finished_at=time.time())
    except Exception as exc:
        message = ('等待桌面确认超时，请先查看电脑会话是否已收到，再决定是否重发'
                   if isinstance(exc, subprocess.TimeoutExpired) else str(exc))
        with JOBS_LOCK:
            job.update(status='failed', error=message, finished_at=time.time())



def queue_codex_task(thread_id, cwd, prompt, payload, model, mode, *, delivery=None):
    if model == 'default':
        model = None
    if model:
        try:
            if model not in {m['id'] for m in model_catalog()['models'] if (m.get('provider') or 'codex') == 'codex'}:
                return (400, {'error': '所选模型已不可用，请刷新模型列表后重试'})
        except Exception:
            return (503, {'error': '无法核对 Codex 模型，请稍后重试'})
    with JOBS_LOCK:
        if thread_id is None and any(job['thread_id'] is None and job["status"] in ("waiting", "queued", "running") for job in JOBS.values()):
            return (409, {"error": "Another local Codex task is running"})
        try:
            original_prompt = prompt
            bundle = asset_store().prepare_tool_input(prompt,payload.get('images'),payload.get('files'),forwarded=delivery is not None,
                                                      forward_context=payload.get('forward_context') if delivery else None)
            prompt = bundle['input_text']
        except AttachmentError as exc:
            return (exc.status, {'error': str(exc)})
        except ValueError as exc:
            return (400, {"error": str(exc)})
        except (OSError,sqlite3.Error):
            return (503, {"error": "图片保存失败，请稍后重试"})
        job_id = delivery['id'] if delivery else uuid.uuid4().hex
        JOBS[job_id] = {"id": job_id, "thread_id": thread_id,
                        "status": 'forward_prepared' if delivery else ('waiting' if mode == 'queue' and thread_id else 'queued'),
                        "events": [], "started_at": time.time(), "input_text": prompt, 'cwd': cwd, 'model': model,
                        'draft_text':original_prompt,'attachments':bundle['attachments'],'attachment_schema':1,
                        **({'_forward_delivery': delivery['fingerprint']} if delivery else {})}
        try:
            asset_store().bind(bundle['attachments'],thread_id,job_id,job_id+':user',text=original_prompt)
        except (OSError,sqlite3.Error,AttachmentError):
            del JOBS[job_id]
            return (503,{'error':'附件关联保存失败，请稍后重试'})
        if delivery or JOBS[job_id]['status'] == 'waiting':
            try:
                QUEUE_DIR.mkdir(parents=True, exist_ok=True)
                target = QUEUE_DIR / (job_id + '.json')
                temporary = target.with_suffix('.tmp')
                temporary.write_text(json.dumps(JOBS[job_id], ensure_ascii=False), encoding='utf-8')
                temporary.replace(target)
            except OSError:
                del JOBS[job_id]
                return (503, {'error': '无法保存排队指令，请重试'})
    if delivery:
        return (202, {'job_id': job_id, 'thread_id': thread_id, 'status': 'waiting',
                      'attachments': bundle['attachments'], 'attachment_schema': 1})
    if mode == 'queue' and thread_id:
        threading.Thread(target=queue_worker, args=(thread_id,), daemon=True).start()
    else:
        threading.Thread(target=run_turn, args=(job_id, thread_id, cwd, prompt), daemon=True).start()
    return (202, {"job_id": job_id, "status": JOBS[job_id]['status'],
                              'attachments':bundle['attachments'],'attachment_schema':1})



def forward_delivery_store():
    return forward_delivery.DeliveryStore(HOME / '.config' / 'voice-ide' / 'forward-deliveries')


def forward_delivery_receipt(ident, intent):
    gemini_receipt = GEMINI.forward_delivery_receipt(ident, intent)
    if gemini_receipt: return gemini_receipt
    with JOBS_LOCK:
        for path in (QUEUE_DIR / (ident + '.json'), QUEUE_DIR / (ident + '.sending.json')):
            try: job = json.loads(path.read_text(encoding='utf-8'))
            except FileNotFoundError: continue
            except (ValueError, UnicodeError): raise RuntimeError('目标队列记录不可用') from None
            if not isinstance(job, dict): raise RuntimeError('目标队列记录不可用')
            if job.get('id') == ident and job.get('_forward_delivery') == intent:
                return {'job_id': ident, 'thread_id': job.get('thread_id'), 'status': 'waiting',
                        'attachments': job.get('attachments', []), 'attachment_schema': 1}
    thread_id = reply_identity_store().confirmed_creation(ident, intent)
    if thread_id:
        return {'job_id': ident, 'thread_id': thread_id, 'status': 'delivered',
                'attachments': asset_store().for_message(thread_id, ident + ':user'), 'attachment_schema': 1}
    return None


def schedule_forward_delivery(ident):
    if GEMINI.has_job(ident):
        with GEMINI.lock: GEMINI.lock.notify_all()
        return
    with JOBS_LOCK:
        job = JOBS.get(ident)
        if job is None:
            try: job = json.loads((QUEUE_DIR / (ident + '.json')).read_text(encoding='utf-8'))
            except FileNotFoundError: return
            except (ValueError, UnicodeError): raise RuntimeError('目标队列记录不可用') from None
            if not isinstance(job, dict): raise RuntimeError('目标队列记录不可用')
            if job.get('id') != ident or not job.get('_forward_delivery'): return
            JOBS[ident] = job
        if not job.get('_forward_delivery') or job.get('status') not in ('forward_prepared', 'waiting'): return
        if not forward_delivery_store().admitted(ident, job['_forward_delivery']): return
        job['status'] = 'waiting'
        tid = job.get('thread_id')
        if tid is None:
            if not claim_queued_job(ident, 'run'): return
            worker, args = send_claimed_job, (ident,)
        else: worker, args = queue_worker, (tid,)
    threading.Thread(target=worker, args=args, daemon=True).start()


def accept_gemini_delivery(ident, intent, packet, tid, cwd):
    with JOBS_LOCK:
        if ident in JOBS or any(path.exists() for path in (QUEUE_DIR / (ident + '.json'), QUEUE_DIR / (ident + '.sending.json'))):
            raise forward_delivery.DeliveryError(409, '任务身份已有其他队列记录，未改投Gemini', uncertain=True)
    with GEMINI.lock:
        if GEMINI.has_job(ident):
            prior = GEMINI.forward_delivery_receipt(ident, intent)
            if prior: return prior
            raise forward_delivery.DeliveryError(409, 'Gemini任务身份已有记录，未重复创建', uncertain=True)
        turn = packet['turn']
        try:
            store = asset_store()
            bundle = store.prepare_tool_input(turn['text'], turn.get('images'), turn.get('files'),
                                              forwarded=True, forward_context=turn.get('forward_context'))
            return GEMINI.submit(tid, cwd, turn['text'], turn.get('model'), 'queue', bundle=bundle, store=store,
                                 delivery={'id': ident, 'fingerprint': intent})
        except Exception as error:
            try: prior = GEMINI.forward_delivery_receipt(ident, intent)
            except (OSError, RuntimeError):
                raise forward_delivery.DeliveryError(503, 'Gemini交付结果尚未确认，请核对回执', uncertain=True) from None
            if prior: return prior
            if isinstance(error, forward_delivery.DeliveryError): raise
            if isinstance(error, AttachmentError): raise forward_delivery.DeliveryError(error.status, str(error)) from None
            if isinstance(error, ValueError): raise forward_delivery.DeliveryError(400, str(error)) from None
            if isinstance(error, RuntimeError): raise forward_delivery.DeliveryError(409, str(error)) from None
            raise forward_delivery.DeliveryError(503, 'Gemini交付尚未受理，请稍后重试') from None


def accept_forward_delivery(ident, intent, packet):
    target, payload = packet['target'], packet['turn']
    tid = None
    if target['kind'] == 'thread':
        tid = target['thread_id']
        if GEMINI.has_thread(tid): return accept_gemini_delivery(ident, intent, packet, tid, '')
        thread = visible_thread(tid)
        if not thread or not Path(thread.get('cwd') or '').is_dir(): raise forward_delivery.DeliveryError(404, '目标会话或项目不可用')
        cwd = thread['cwd']
    elif target['kind'] == 'project':
        roots = project_roots()
        gemini_project = GEMINI.find_project(target['project_id'], roots)
        if gemini_project: return accept_gemini_delivery(ident, intent, packet, None, gemini_project['root'])
        project = next((item for item in roots if item['id'] == target['project_id']), None)
        if not project or not Path(project['root']).is_dir(): raise forward_delivery.DeliveryError(404, '目标项目不可用')
        cwd = project['root']
    else:
        if target['provider'] == 'gemini':
            CHAT_ROOT.mkdir(parents=True, exist_ok=True)
            return accept_gemini_delivery(ident, intent, packet, None, str(CHAT_ROOT.resolve()))
        if target['provider'] != 'codex': raise forward_delivery.DeliveryError(501, '此桥接不支持所选工具的完整附件交付')
        CHAT_ROOT.mkdir(parents=True, exist_ok=True); cwd = str(CHAT_ROOT.resolve())
    if GEMINI.has_job(ident): raise forward_delivery.DeliveryError(409, '任务身份已有Gemini记录，未改投其他工具', uncertain=True)
    with JOBS_LOCK:
        if ident in JOBS:
            prior = forward_delivery_receipt(ident, intent)
            if prior: return prior
            raise forward_delivery.DeliveryError(409, '任务身份已有记录，不能覆盖或重新提交', uncertain=True)
        code, result = queue_codex_task(tid, cwd, payload['text'], payload, payload.get('model'), 'queue',
                                       delivery={'id': ident, 'fingerprint': intent})
        if code != 202:
            prior = forward_delivery_receipt(ident, intent)
            if prior: return prior
            raise forward_delivery.DeliveryError(code, result.get('error', '附件交付失败'), uncertain=code >= 500)
        return result


def export_forward(thread_id, payload):
    wanted, _ = forward_export.selection(payload)
    gemini = GEMINI.has_thread(thread_id)
    thread = GEMINI.get_thread(thread_id) if gemini else visible_thread(thread_id)
    if not thread: raise KeyError(thread_id)
    scope_root = None
    if payload.get('shared_scope') is not None:
        roots = project_roots()
        scoped_projects = GEMINI.projects(roots) if gemini else [{**project, 'provider': 'codex'} for project in roots]
    else: scoped_projects = []
    scope_root = forward_export.shared_root(payload, {**thread, 'provider': 'gemini' if gemini else 'codex'}, scoped_projects)
    cursor, cursors, selected, found = None, set(), [], set()
    snapshots = GEMINI.reply_snapshots(thread_id, wanted) if gemini else reply_identity_store().snapshots(thread_id, wanted)
    with JOBS_LOCK:
        pending = [] if gemini else [dict(job) for job in JOBS.values() if job.get('thread_id') == thread_id and job.get('status') in ('waiting', 'running')]
    pending_ids = {alias for job in pending if job['status'] == 'waiting' for alias in (job['id'] + ':user', 'local:' + job['id'])}
    while True:
        try: page = GEMINI.history(thread_id, cursor, 20, export_text=True) if gemini else history(thread_id, cursor, 20, export_text=True)
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            if set(wanted) <= found | set(snapshots) | pending_ids: break
            raise forward_export.ExportError(503, '源历史暂不可用，未使用其他消息代替') from None
        current = []
        queued = {entry['id'] + ':user': entry for entry in page.get('queued_instructions', [])}
        for original in page.get('messages', []):
            row = dict(original); mid = row.get('id', '')
            match = re.fullmatch(r'([0-9a-f]{32}):user', mid)
            row['_aliases'] = ['local:' + match[1]] if match else []
            if mid in queued: row['attachments'] = queued[mid].get('attachments', [])
            if mid in wanted or any(alias in wanted for alias in row['_aliases']):
                full = snapshots.get(mid) if gemini else None
                if full is not None:
                    if row.get('role') != 'assistant' or row.get('phase') != 'final_answer' or not full.get('text', '').startswith(row.get('text', '')):
                        raise forward_export.ExportError(409, '源Gemini消息身份或正文已变化')
                    row = {**row, **full}
                current.append(row); found.add(mid); found.update(row['_aliases'])
        selected = current + selected
        if set(wanted) <= found | pending_ids: break
        cursor = page.get('next_cursor')
        if not cursor: break
        if cursor in cursors: raise forward_export.ExportError(503, '源历史分页未完成，请刷新后重试')
        cursors.add(cursor)
    if not gemini: snapshots.update(reply_identity_store().snapshots(thread_id, wanted))
    for mid, snapshot in snapshots.items():
        if mid not in found:
            selected.append(dict(snapshot)); found.add(mid)
    for job in sorted(pending, key=lambda entry: entry.get('started_at', 0)):
        mid = job['id'] + ':user'
        if job['status'] == 'waiting' and mid not in found and (mid in wanted or 'local:' + job['id'] in wanted):
            if job.get('draft_text') is None and (job.get('attachments') or job.get('image_paths')):
                raise forward_export.ExportError(409, '旧排队附件缺少独立正文，请恢复关联后再转发')
            selected.append({'id': mid, '_aliases': ['local:' + job['id']], 'role': 'user',
                             'text': user_text(job), 'attachments': job.get('attachments', [])})
    cwd = thread.get('cwd') or ''
    project = None if gemini else match_project(cwd, project_roots())
    root = cwd if gemini else (project or {}).get('root')
    if not gemini and project is None: cwd = ''
    return forward_export.build(thread_id, selected, payload, asset_store(), cwd, root=scope_root or root,
                                title=thread.get('title') or '', allowed_roots=[] if scope_root else None, frozen_root=scope_root,
                                allow_local_links=payload.get('allow_local_links') is not False)


GOAL_CACHE_MAX_AGE = 1.5


def goal_controller(tid):
    if GEMINI.has_thread(tid): raise ValueError('Goal requires Codex')
    thread = visible_thread(tid)
    if not thread: raise KeyError(tid)
    def runtime():
        with GOAL_RUNNERS_LOCK:
            runner = GOAL_RUNNERS.get(tid)
            owned = bool(runner and not runner['stop'].is_set() and (runner.get('proc') is None or runner['proc'].poll() is None))
        if not owned:
            global THREAD_CACHE_AT
            with THREAD_CACHE_LOCK:
                if THREAD_CACHE_AT and time.monotonic() - THREAD_CACHE_AT >= GOAL_CACHE_MAX_AGE:
                    THREAD_CACHE_AT = 0.0
        current = visible_thread(tid) or {}
        kind = (current.get('status') or {}).get('type')
        with JOBS_LOCK:
            jobs = [j for j in JOBS.values() if j.get('thread_id') == tid]
            running = any(j.get('status') == 'running' for j in jobs)
            pending = any(j.get('status') == 'waiting' for j in jobs)
        session = runner.get('session') if owned else None
        controllable = bool(owned and runner.get('ready') and session and session.connected)
        owner_busy = bool(owned and (not runner.get('ready') or runner.get('turn_id') or runner.get('starting')))
        state = 'running' if owner_busy or running or (not owned and kind == 'active') else ('idle' if controllable or kind == 'idle' else 'unknown')
        return {'state': state, 'pending': pending or bool(owned and runner.get('requests')), 'controllable': controllable, 'control_source': 'bridge_owner' if owned else 'external_or_unowned', 'approval_pending': bool(owned and runner.get('requests'))}
    unowned = object()
    def owner_rpc(method, params):
        with GOAL_RUNNERS_LOCK:
            owner = GOAL_RUNNERS.get(tid)
        if owner is None:
            return unowned
        session = owner.get('session')
        if not owner.get('ready') or not session or not session.connected:
            raise SessionError('Owned connection unavailable; readback required, no competing writer started')
        result = session.call(method, params)
        if not isinstance(result, dict):
            raise SessionError('Invalid owner receipt; no competing fallback permitted')
        return result
    def read():
        result = owner_rpc('thread/goal/get', {'threadId': tid})
        return {'goal': codex_native.normalize_goal(result.get('goal'))} if result is not unowned else codex_native.get_goal(CODEX, tid, CODEX_HOME)
    def write(fields):
        global PROJECTS_SNAPSHOT_AT
        params = {'threadId': tid, 'origin': 'user', **{('tokenBudget' if key == 'token_budget' else key): value for key, value in fields.items()}}
        result = owner_rpc('thread/goal/set', params)
        result = {'goal': codex_native.normalize_goal(result.get('goal'))} if result is not unowned else codex_native.set_goal(CODEX, tid, **fields)
        PROJECTS_SNAPSHOT_AT = 0.0
        return result
    def clear():
        global PROJECTS_SNAPSHOT_AT
        result = owner_rpc('thread/goal/clear', {'threadId': tid, 'origin': 'user'})
        result = {'cleared': bool(result.get('cleared', True))} if result is not unowned else codex_native.clear_goal(CODEX, tid)
        PROJECTS_SNAPSHOT_AT = 0.0
        return result
    def start(goal, model, operation):
        cwd = thread.get('cwd') or str(HOME)
        if not Path(cwd).is_dir(): raise ValueError('Thread directory unavailable')
        return start_goal_runner(tid, cwd, "请围绕以下原生目标持续推进直到达成或被暂停：\n" + goal['objective'], model=model)
    return goal_control.GoalControl(QUEUE_DIR.parent / 'goal-operations', tid,
        read, runtime, write, clear, start)

def plan_controller(tid):
    def authorize():
        if GEMINI.has_thread(tid): raise PermissionError('Codex required')
        if not visible_thread(tid): raise KeyError(tid)
    def read():
        authorize()
        with closing(sqlite3.connect((CODEX_HOME / 'state_5.sqlite').resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
            row = db.execute('SELECT rollout_path FROM threads WHERE id=?', (tid,)).fetchone()
        return codex_plan.read_mode(row[0], tid, CODEX_HOME) if row and row[0] else codex_plan.unknown('尚无原生模式记录')
    authorize()
    runtime = goal_controller(tid).runtime
    return plan_control.PlanControl(('codex', str(CODEX_HOME.resolve()), tid), authorize, read, runtime,
        lambda target, **expected: codex_plan.set_mode(CODEX, tid, target, **expected))


class Handler(BaseHTTPRequestHandler):
    def authorized(self) -> bool:
        expected = TOKEN_FILE.read_text(encoding="ascii").strip()
        supplied = self.headers.get("X-Voiceide-Bridge-Token", "")
        return hmac.compare_digest(expected, supplied)

    def send_json(self, code: int, data: dict) -> None:
        payload = normalize_message_links(data) if isinstance(data, dict) and ("messages" in data or data.get("role") == "assistant") else data
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        compressed = len(body) >= 512 and "gzip" in self.headers.get("Accept-Encoding", "").lower()
        if compressed:
            body = gzip.compress(body, compresslevel=4)
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if compressed:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if not self.authorized():
            return self.send_json(403, {"error": "Forbidden"})
        url = urlsplit(self.path)
        try:
            if forward_delivery.handle(self, url.path, forward_delivery_store(), accept_forward_delivery, forward_delivery_receipt,
                                       method='GET', schedule=schedule_forward_delivery): return
            if url.path == '/events':
                thread_id = parse_qs(url.query).get('thread', [''])[0]
                if thread_id and (not UUID.fullmatch(thread_id) or (not visible_thread(thread_id) and not GEMINI.has_thread(thread_id))):
                    return self.send_json(404, {'error': 'Thread unavailable'})
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.send_header('Cache-Control', 'no-cache')
                self.send_header('X-Accel-Buffering', 'no')
                self.end_headers()
                inbox = MONITOR.subscribe(thread_id)
                try:
                    self.wfile.write(b'event: ready\ndata: {}\n\n')
                    self.wfile.flush()
                    while True:
                        try:
                            changes = inbox.get(timeout=8)
                            body = ('event: changes\ndata: ' + json.dumps(changes) + '\n\n').encode()
                        except queue.Empty:
                            body = b': keepalive\n\n'
                        self.wfile.write(body)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionError, OSError):
                    pass
                finally:
                    MONITOR.unsubscribe(inbox)
                    self.close_connection = True
                return
            if url.path == "/usage":
                usage = rpc("account/rateLimits/read", {})
                codex_usage = {"rateLimits": usage.get("rateLimits"),
                               "rateLimitsByLimitId": usage.get("rateLimitsByLimitId")}
                payload = {**codex_usage, "checkedAt": time.time()}
                if gemini_ready():
                    payload["usageByProvider"] = {"codex": codex_usage, "gemini": GEMINI.usage()}
                return self.send_json(200, payload)
            if url.path == "/capabilities":
                force = parse_qs(url.query).get("refresh", [""])[0] == "1"
                return self.send_json(200, codex_native.probe_capabilities(CODEX, force=force))
            if queue_recovery.handle(self, url.path, recovery_controller): return
            if plan_control.handle(self, url.path, plan_controller): return
            if goal_control.handle(self, url.path, goal_controller, operation_id=parse_qs(url.query).get('operation_id', [None])[0]):
                return
            def plugin_thread(tid):
                item = GEMINI.get_thread(tid) if GEMINI.has_thread(tid) else visible_thread(tid)
                return {**item, 'provider': 'gemini' if GEMINI.has_thread(tid) else 'codex'} if item else None
            if claude_plugins.handle_request(self, url.path, parse_qs(url.query), plugin_thread, ''):
                return
            if url.path == "/plugins/search":
                qs = parse_qs(url.query)
                q = qs.get("q", [""])[0]
                scope = qs.get("scope", [None])[0] or None
                limit_s = qs.get("limit", ["20"])[0]
                limit = int(limit_s) if limit_s.isdecimal() else 20
                cwd_arg = qs.get("cwd", [""])[0].strip()
                cwds = [cwd_arg] if cwd_arg and Path(cwd_arg).is_dir() else None
                try:
                    return self.send_json(200, codex_native.search_plugins(CODEX, q, scope=scope, limit=limit, cwds=cwds))
                except codex_native.CodexRpcError as exc:
                    return self.send_json(502, {"error": str(exc)})
            if url.path == "/plugins/read":
                qs = parse_qs(url.query)
                name = qs.get("name", [""])[0]
                mp_path = qs.get("marketplace_path", [""])[0] or None
                rm_name = qs.get("remote_marketplace", [""])[0] or None
                try:
                    return self.send_json(200, codex_native.read_plugin(CODEX, name, marketplace_path=mp_path, remote_marketplace=rm_name))
                except ValueError as exc:
                    return self.send_json(400, {"error": str(exc)})
                except codex_native.CodexRpcError as exc:
                    return self.send_json(502, {"error": str(exc)})
            if url.path == "/models":
                return self.send_json(200, model_catalog())
            if serve_asset(self,url.path,asset_store(),lambda tid:GEMINI.has_thread(tid) or bool(visible_thread(tid))):
                return
            def image_context(tid):
                if GEMINI.has_thread(tid):
                    item = GEMINI.get_thread(tid)
                    return {'cwd': item.get('cwd'), 'extra_roots': file_access.gemini_artifact_roots(item.get('native_id') or tid, store='antigravity' if item.get('native_store') == 'desktop' else 'antigravity-cli')} if item else None
                item = visible_thread(tid)
                if not item: return None
                cwd = item.get('cwd') or ''
                if not cwd or not Path(cwd).is_dir(): raise PreviewError(409, '会话缺少有效的项目工作目录')
                roots = project_roots()
                project = match_project(cwd, roots)
                if not project: raise PreviewError(403, '会话目录不可用')
                native_id = project.get('native_project_id')
                siblings = [row['root'] for row in roots if native_id and row.get('native_project_id') == native_id]
                return {'cwd': cwd, 'root': project['root'],
                        'allowed_roots': lambda: [*file_access.configured_preview_roots(), *siblings]}
            if serve_image(self, url, image_context): return
            if serve_file(self, url, image_context): return
            file_match = re.fullmatch(r"/threads/([0-9a-f-]{36})/file", url.path)
            if file_match:
                if GEMINI.has_thread(file_match.group(1)):
                    gthread = GEMINI.get_thread(file_match.group(1))
                    cwd = (gthread or {}).get('cwd') or ''
                    if not cwd or not Path(cwd).is_dir():
                        return self.send_json(403, {'error': '会话目录不可用'})
                    try:
                        data = preview_file(parse_qs(url.query).get('path', [''])[0], cwd, extra_roots=file_access.gemini_artifact_roots((gthread or {}).get('native_id') or file_match.group(1), store='antigravity' if (gthread or {}).get('native_store') == 'desktop' else 'antigravity-cli'))
                        return self.send_json(200, data)
                    except PreviewError as error:
                        return self.send_json(error.status, {'error': str(error)})
                try:
                    scope = image_context(file_match.group(1))
                    if not scope:
                        return self.send_json(404, {'error': '会话不存在'})
                    data = preview_file(parse_qs(url.query).get('path', [''])[0], scope['cwd'], scope['root'],
                                        allowed_roots=scope['allowed_roots'])
                    return self.send_json(200, data)
                except PreviewError as error:
                    return self.send_json(error.status, {'error': str(error)})
            if url.path == "/project-directories":
                rel = parse_qs(url.query).get("path", [""])[0]
                try:
                    return self.send_json(200, list_project_directories(rel))
                except ValueError as exc:
                    return self.send_json(400, {"error": str(exc)})
            if url.path == "/projects":
                data = get_projects_snapshot()
                if parse_qs(url.query).get('tasks') == ['1'] and THREAD_METADATA_READER is None:
                    identities = {t['id']: t['id'] for p in data.get('projects', []) for t in p.get('threads', [])}
                    data = codex_native.with_task_times(data, identities, CODEX_HOME)
                return self.send_json(200, {**data, 'shared_project_exports': 1, 'message_image_exports': 1})
            match = re.fullmatch(r"/threads/([0-9a-f-]{36})", url.path)
            if match:
                cursor = parse_qs(url.query).get("cursor", [None])[0]
                requested = parse_qs(url.query).get("limit", ["20"])[0]
                if not requested.isdecimal() or not 1 <= int(requested) <= 20:
                    return self.send_json(400, {"error": "Invalid limit"})
                if GEMINI.has_thread(match.group(1)):
                    return self.send_json(200, GEMINI.history(match.group(1), cursor, int(requested)))
                try:
                    allowed = history_thread_visible(match.group(1))
                except (OSError, ValueError, RuntimeError, sqlite3.Error):
                    return self.send_json(503, {"error": "暂无法核对会话访问权限，请稍后重试",
                                                "code": "history_access_unavailable"})
                if allowed:
                    try:
                        data = history(match.group(1), cursor, int(requested))
                    except HistoryIdentityError:
                        return self.send_json(503, {"error": "消息关联索引暂不可用，请稍后重试", "code": "history_identity_unavailable"})
                    except codex_native.CodexStartupError:
                        return self.send_json(503, {"error": "本机 Codex 无法启动，请检查设备端 Codex 安装", "code": "codex_startup_unavailable"})
                    except codex_native.CodexRpcError:
                        return self.send_json(502, {"error": "Codex history service unavailable; please retry", "code": "codex_history_unavailable"})
                    except (OSError,sqlite3.Error,AttachmentError):
                        return self.send_json(503,{'error':'附件历史索引暂不可用，请稍后重试'})
                    with JOBS_LOCK:
                        data['queued_instructions'] = [
                            {'id': job['id'], 'preview': user_text(job), 'attachments': job.get('attachments', []), 'version': job.get('edit_version', 0)}
                            for job in sorted(JOBS.values(), key=lambda job: job.get('started_at', 0))
                            if job['thread_id'] == match[1] and job['status'] == 'waiting']
                    return self.send_json(200, data)
            if queue_edit.handle(self, url.path, edit_waiting_job):
                return
            match = re.fullmatch(r"/jobs/([0-9a-f]{32})", url.path)
            if match:
                after = parse_qs(url.query).get("after", ["0"])[0]
                if not after.isdecimal() or len(after) > 8:
                    return self.send_json(400, {"error": "Invalid cursor"})
                gjob = GEMINI.get_job(match.group(1))
                if gjob is not None:
                    return self.send_json(200, gjob)
                with JOBS_LOCK:
                    current = JOBS.get(match.group(1))
                    job = dict(current) if current else None
                record = None
                if job is None or job.get('_forward_delivery') and job.get('status') in ('delivered', 'failed'):
                    record = resolve_reply_identity(match.group(1))
                if record and record.get('native_id'):
                    job = {**(job or {}), 'id': match.group(1), 'thread_id': record['actual_thread'],
                           'status': 'delivered', 'error': '', 'draft_text': record['public_text'],
                           'events': (job or {}).get('events', []), 'attachment_schema': 1,
                           'attachments': job.get('attachments', []) if job else asset_store().for_message(record['actual_thread'], match.group(1)+':user')}
                if not job:
                    return self.send_json(404, {"error": "Job not found"})
                offset = min(int(after), len(job["events"]))
                data = {k: job.get(k) for k in ("id", "thread_id", "status", "final_message", "error")}
                if job["status"] in ("waiting", "failed"):
                    data["input_text"] = user_text(job)
                if job.get('attachment_schema'):
                    data.update(attachments=job.get('attachments', []),attachment_schema=1)
                if record: data.update(reply_identity_fields(record))
                data["events"] = job["events"][offset:offset + 100]
                data["next"] = offset + len(data["events"])
                return self.send_json(200, data)
        except Exception as exc:
            return self.send_json(503, {"error": str(exc)[:300]})
        return self.send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        global THREAD_CACHE_AT, PROJECTS_SNAPSHOT_AT
        if not self.authorized():
            return self.send_json(403, {"error": "Forbidden"})
        if forward_delivery.handle(self, urlsplit(self.path).path, forward_delivery_store(), accept_forward_delivery,
                                   forward_delivery_receipt, schedule=schedule_forward_delivery): return
        if forward_export.handle(self, urlsplit(self.path).path, export_forward):
            return
        rename_match = re.fullmatch(r"/threads/([0-9a-f-]{36})/rename", self.path)
        if rename_match:
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self.send_json(415, {"error": "JSON required"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= 4096:
                    raise ValueError()
                payload = json.loads(self.rfile.read(length))
                title = payload.get("title")
                if (not isinstance(title, str) or not title.strip() or len(title) > 200
                        or re.search(r"[\x00-\x1f\x7f]", title)):
                    raise ValueError()
                title = title.strip()
            except (ValueError, TypeError, AttributeError):
                return self.send_json(400, {"error": "请输入 1 至 200 字的单行会话名称"})
            try:
                thread_id = rename_match.group(1)
                if GEMINI.has_thread(thread_id):
                    return self.send_json(200, GEMINI.rename_thread(thread_id, title))
                if not visible_thread(thread_id):
                    return self.send_json(404, {"error": "Thread unavailable"})
                result = subprocess.run(
                    [sys.executable, str(Path(__file__).with_name("desktop_send.py"))],
                    input=json.dumps({"action": "rename", "thread_id": thread_id, "title": title}).encode("utf-8"),
                    capture_output=True, timeout=20, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                response = json.loads(result.stdout)
                if result.returncode or response.get("renamed") is not True:
                    raise RuntimeError(response.get("error") or "桌面未确认保存名称，请稍后重试")
            except subprocess.TimeoutExpired:
                return self.send_json(503, {"error": "保存名称超时，请刷新核对后重试"})
            except (OSError, ValueError, RuntimeError, AttributeError) as exc:
                return self.send_json(503, {"error": str(exc)[:300] or "无法保存名称，请稍后重试"})
            invalidate_projects_snapshot()
            return self.send_json(200, {"ok": True, "title": title})
        if queue_recovery.handle(self, urlsplit(self.path).path, recovery_controller, post=True): return
        if plan_control.handle(self, urlsplit(self.path).path, plan_controller, post=True): return
        if goal_control.handle(self, urlsplit(self.path).path, goal_controller, post=True):
            return
        if self.path == "/projects":
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self.send_json(415, {"error": "JSON required"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= 16384:
                    raise ValueError()
                payload = json.loads(self.rfile.read(length))
                action = payload["action"]
                key = {"create": "name", "add": "path"}[action]
                value = payload[key]
                if not isinstance(value, str):
                    raise ValueError()
            except (KeyError, ValueError, TypeError):
                return self.send_json(400, {"error": "请输入项目名称或选择目录"})
            code, data = manage_project(action, value)
            return self.send_json(code, data)
        delete_match = re.fullmatch(r"/threads/([0-9a-f-]{36})/delete", self.path)
        if delete_match:
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self.send_json(415, {"error": "JSON required"})
            thread_id = delete_match.group(1)
            if GEMINI.has_thread(thread_id):
                try:
                    res = GEMINI.delete_thread(thread_id)
                except KeyError:
                    return self.send_json(404, {"error": "会话不存在或已删除"})
                except OSError:
                    return self.send_json(503, {"error": "无法保存删除结果，请稍后重试"})
                PROJECTS_SNAPSHOT_AT = 0.0
                return self.send_json(200, res)
            if visible_thread(thread_id):
                with JOBS_LOCK:
                    waiting_ids = [jid for jid, job in JOBS.items() if job.get("thread_id") == thread_id and job.get("status") == "waiting"]
                for jid in waiting_ids:
                    claim_queued_job(jid, "cancel")
                try:
                    rpc("thread/archive", {"threadId": thread_id})
                except Exception as exc:
                    return self.send_json(502, {"error": f"删除会话失败：{str(exc)[:200]}"})
                THREAD_CACHE_AT = 0.0
                PROJECTS_SNAPSHOT_AT = 0.0
                return self.send_json(200, {"deleted": True, "thread_id": thread_id})
            return self.send_json(404, {"error": "会话不存在或已删除"})
        if current_turn.handle(self, urlsplit(self.path).path, interrupt_current_turn):
            return
        stop_match = re.fullmatch(r"/threads/([0-9a-f-]{36})/stop", self.path)
        if stop_match:
            thread_id = stop_match.group(1)
            if GEMINI.has_thread(thread_id):
                try:
                    if not GEMINI.stop_thread(thread_id):
                        return self.send_json(409, {"stopped": False, "error": "网页无法停止当前任务，请同步状态或在原窗口停止"})
                except current_turn.TurnError as exc:
                    return self.send_json(exc.status, {"stopped": False, "error": str(exc)})
                except OSError:
                    return self.send_json(503, {"stopped": False, "error": "无法确认停止结果，请刷新状态"})
                return self.send_json(200, {"stopped": True})
            if visible_thread(thread_id):
                with GOAL_RUNNERS_LOCK:
                    had_goal_runner = thread_id in GOAL_RUNNERS
                if had_goal_runner:
                    stop_goal_runner(thread_id)
                    try:
                        codex_native.set_goal(CODEX, thread_id, status="paused")
                    except Exception:
                        pass
                    PROJECTS_SNAPSHOT_AT = 0.0
                    return self.send_json(200, {"stopped": True})
                cancelled = []
                with JOBS_LOCK:
                    waiting_ids = [jid for jid, job in JOBS.items() if job.get("thread_id") == thread_id and job.get("status") == "waiting"]
                for jid in waiting_ids:
                    if claim_queued_job(jid, "cancel"):
                        text = user_text(JOBS.get(jid, {}))
                        if text:
                            cancelled.append(text)
                if cancelled:
                    return self.send_json(200, {"stopped": True, "cancelled": cancelled})
                return self.send_json(501, {"error": "Codex 桌面端暂不支持从网页远程停止运行中的任务，请在电脑 Codex 桌面窗口内点击停止"})
            return self.send_json(404, {"error": "会话不存在"})
        fork_match = re.fullmatch(r"/threads/([0-9a-f-]{36})/(fork|rename)", self.path)
        if fork_match:
            if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                return self.send_json(415, {'error': 'JSON required'})
            thread_id = fork_match.group(1)
            action = fork_match.group(2)
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 1 <= length <= 4096:
                    raise ValueError()
                payload = json.loads(self.rfile.read(length))
                title = payload.get('title', '')
                if not isinstance(title, str) or not title.strip() or len(title) > 200:
                    raise ValueError()
                title = title.strip()
            except (ValueError, TypeError):
                return self.send_json(400, {'error': '请输入 1 至 200 字的会话名称'})
            if GEMINI.has_thread(thread_id):
                if action == 'fork':
                    return self.send_json(201, GEMINI.fork_thread(thread_id, title))
                return self.send_json(200, GEMINI.rename_thread(thread_id, title))
            if not visible_thread(thread_id):
                return self.send_json(404, {'error': '会话不存在或不可访问'})
            try:
                result = subprocess.run([sys.executable, str(Path(__file__).with_name('desktop_send.py'))],
                    input=json.dumps({'action': action, 'thread_id': thread_id, 'title': title}).encode(),
                    capture_output=True, timeout=22, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                data = json.loads(result.stdout.decode('utf-8'))
                if data.get('error') or not UUID.fullmatch(data.get('thread_id', '')):
                    return self.send_json(502, {'error': data.get('error') or '分叉结果未确认，请查看会话列表，勿重复点击'})
                return self.send_json(201 if action == 'fork' else 200, data)
            except subprocess.TimeoutExpired:
                return self.send_json(504, {'error': '分叉结果暂未确认，请查看会话列表，勿重复点击'})
            except (OSError, ValueError):
                return self.send_json(503, {'error': '无法读取分叉结果，请查看会话列表'})
        if queue_edit.handle(self, urlsplit(self.path).path, edit_waiting_job, post=True):
            return
        queue_action = re.fullmatch(r"/jobs/([0-9a-f]{32})/(cancel|run)", self.path)
        if queue_action:
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self.send_json(415, {"error": "JSON required"})
            job_id, action = queue_action.groups()
            if GEMINI.has_job(job_id):
                try:
                    res = GEMINI.queue_action(job_id, action)
                except OSError:
                    return self.send_json(503, {"error": "无法更新队列，请重试"})
                if not res:
                    return self.send_json(409, {"error": "这条指令已开始执行或已移出队列，请刷新状态"})
                return self.send_json(200, res)
            try:
                if action == 'cancel':
                    return self.send_json(*cancel_waiting_job(job_id))
                if not claim_queued_job(job_id, action):
                    return self.send_json(409, {"error": "这条指令已开始执行或已移出队列，请刷新状态"})
            except OSError:
                return self.send_json(503, {"error": "无法更新队列，请重试"})
            if action == 'run':
                threading.Thread(target=send_claimed_job, args=(job_id,), daemon=True).start()
            return self.send_json(200, {"job_id": job_id, "status": JOBS[job_id]['status']})
        quick_chat = self.path == "/quick-chat"
        new_match = re.fullmatch(r"/projects/([0-9a-f-]{36})/threads", self.path)
        continue_match = re.fullmatch(r"/threads/([0-9a-f-]{36})/turns", self.path)
        if not quick_chat and not new_match and not continue_match:
            return self.send_json(404, {"error": "Not found"})
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            return self.send_json(415, {"error": "JSON required"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length > MAX_REQUEST_BYTES:
                return self.send_json(413, {"error": "请求过大（上限 32 MiB）"})
            if length < 1:
                raise ValueError("Invalid length")
            payload = json.loads(self.rfile.read(length))
            mentions = codex_native.validate_mentions(payload.get("mentions"))
            prompt = codex_native.format_prompt_with_mentions(payload["text"], mentions) if isinstance(payload.get("text"), str) else payload["text"]
            model = payload.get("model") or None
            if model is not None and (not isinstance(model, str) or not re.fullmatch(r"[a-zA-Z0-9._:-]{1,100}", model)):
                raise ValueError("Invalid model")
            mode = payload.get('mode', 'immediate')
            if mode not in ('immediate', 'queue'):
                raise ValueError('Invalid delivery mode')
            if payload.get("confirmed") is not True or not isinstance(prompt, str):
                raise ValueError("Confirmation required")
            if (not prompt.strip() and not payload.get("images") and not payload.get("files")) or len(prompt.encode("utf-8")) > 32000:
                raise ValueError("Invalid text")
            def submit_gemini(thread_id, cwd, selected_mode):
                if mentions:
                    raise ValueError('当前 Gemini 后端尚未支持插件显式引用，消息未发送')
                store = asset_store()
                bundle = store.prepare_tool_input(prompt, payload.get('images'), payload.get('files'))
                return GEMINI.submit(thread_id, cwd, prompt, model, selected_mode, bundle=bundle, store=store)
            if quick_chat:
                CHAT_ROOT.mkdir(parents=True, exist_ok=True)
                chat_root = str(CHAT_ROOT.resolve())
                req_provider = payload.get("provider") or ("gemini" if gemini_ready() else "codex")
                if req_provider == "gemini":
                    if not gemini_ready():
                        return self.send_json(503, {"error": "Gemini 未就绪，请检查本机 agy 登录状态"})
                    try:
                        return self.send_json(202, submit_gemini(None, chat_root, "immediate"))
                    except ValueError as exc:
                        return self.send_json(400, {"error": str(exc)})
                    except RuntimeError as exc:
                        return self.send_json(409, {"error": str(exc)})
                cwd = chat_root
                thread_id = None
            elif new_match:
                gproj = GEMINI.find_project(new_match.group(1), project_roots())
                if gproj:
                    try:
                        return self.send_json(202, submit_gemini(None, gproj["root"], mode))
                    except ValueError as exc:
                        return self.send_json(400, {"error": str(exc)})
                    except RuntimeError as exc:
                        return self.send_json(409, {"error": str(exc)})
                project = next((p for p in project_roots() if p["id"] == new_match.group(1)), None)
                if not project or not Path(project["root"]).is_dir():
                    return self.send_json(404, {"error": "Project unavailable"})
                cwd = project["root"]
                thread_id = None
            else:
                if GEMINI.has_thread(continue_match.group(1)):
                    try:
                        return self.send_json(202, submit_gemini(continue_match.group(1), "", mode))
                    except ValueError as exc:
                        return self.send_json(400, {"error": str(exc)})
                    except KeyError:
                        return self.send_json(404, {"error": "会话不存在"})
                    except RuntimeError as exc:
                        return self.send_json(409, {"error": str(exc)})
                thread = visible_thread(continue_match.group(1))
                if not thread or not Path(thread["cwd"]).exists():
                    return self.send_json(404, {"error": "Thread or workspace unavailable"})
                cwd = thread["cwd"]
                thread_id = continue_match.group(1)
        except (ValueError, KeyError, TypeError):
            return self.send_json(400, {"error": "Invalid task"})
        except OSError:
            return self.send_json(503, {"error": "附件或工作目录无法保存，请稍后重试"})
        return self.send_json(*queue_codex_task(thread_id, cwd, prompt, payload, model, mode))

    def log_message(self, format: str, *args: object) -> None:
        pass


def keep_tunnel() -> None:
    command = ["ssh", "-N", "-C", "-R", f"127.0.0.1:{PORT}:127.0.0.1:{PORT}",
               "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=10",
               "-o", "ServerAliveCountMax=2", "-o", "TCPKeepAlive=yes", "-o", "BatchMode=yes",
               "-o", "StrictHostKeyChecking=yes", "-i", str(SSH_KEY),
               f"voiceidebridge@{SERVER}"]
    while True:
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            process.wait()
        except OSError:
            pass
        time.sleep(5)


if __name__ == "__main__":
    TOKEN_FILE.read_text(encoding="ascii")
    restore_queue()
    GEMINI.start()
    refresh_projects_async()
    threading.Thread(target=keep_tunnel, daemon=True).start()
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
