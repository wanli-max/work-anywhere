"""Cross-user message forwarding and inbox storage for Work Anywhere."""
import base64
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import quote
from forward_store import ForwardStore, ForwardError
from forward_prepare import prepare as prepare_forward
from forward_dispatch import dispatch as dispatch_forward, receipt as dispatch_receipt, history as dispatch_history

INBOX_DIR = Path(os.environ.get("VOICEIDE_INBOX", "/var/lib/voiceide/inbox"))
WORKSPACES_FILE = Path(os.environ.get("VOICEIDE_WORKSPACES", "/etc/voiceide-workspaces.json"))
STORE_LOCK = threading.Lock()
RATE_LOCK = threading.Lock()
RATES: dict[str, tuple[int, float]] = {}

MAX_INBOX_MESSAGES = 50
MAX_TEXT_LEN = 32000
MAX_NOTE_LEN = 500
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _legacy_ascii_user_file(user: str) -> Path | None:
    if not isinstance(user, str) or not user or user in (".", "..") or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", user):
        return None
    path = INBOX_DIR / f"{user}.json"
    return path if path.parent == INBOX_DIR else None


def _safe_user_file(user: str) -> Path:
    digest = hashlib.sha256(user.encode("utf-8")).hexdigest()[:32]
    path = INBOX_DIR / f"{digest}.json"
    if path.parent != INBOX_DIR:
        raise ValueError("invalid user path")
    return path


def _load_legacy_inbox(user: str) -> list[dict]:
    path = _safe_user_file(user)
    if not path.is_file():
        legacy_path = _legacy_ascii_user_file(user)
        if legacy_path is None or not legacy_path.is_file():
            return []
        path = legacy_path
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        msgs = data.get("messages", [])
        return msgs if isinstance(msgs, list) else []
    except (OSError, ValueError):
        return []


def _save_legacy_inbox(user: str, legacy: list[dict]) -> None:
    INBOX_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = _safe_user_file(user)
    trimmed = sorted(legacy, key=lambda m: m.get("created_at", 0), reverse=True)[:MAX_INBOX_MESSAGES]
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    raw = json.dumps({"messages": trimmed}, ensure_ascii=False).encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    old_path = _legacy_ascii_user_file(user)
    if old_path is not None and old_path != path:
        old_path.unlink(missing_ok=True)


def _forward_store():
    try: return ForwardStore(INBOX_DIR / 'forward-store', os.environ.get('VOICEIDE_FORWARD_RETENTION_DAYS', '30'))
    except (ValueError, TypeError): raise ForwardError(503, '转发保留期配置无效，请检查服务配置') from None


def start_forward_cleanup(stop=None, interval=3600):
    """The running API reclaims expired copies hourly; reads also enforce expiry."""
    stop = stop if stop is not None else threading.Event()
    def run():
        while not stop.is_set():
            try: _forward_store().cleanup()
            except (ForwardError, OSError, sqlite3.Error): pass
            stop.wait(interval)
    worker = threading.Thread(target=run, name='inbox-copy-cleanup', daemon=True)
    worker.start()
    return stop, worker


def _load_inbox(user: str) -> list[dict]:
    store = _forward_store()
    messages = _load_legacy_inbox(user) + store.list_messages(user)
    return sorted(messages, key=lambda message: message.get('created_at', 0), reverse=True)[:MAX_INBOX_MESSAGES]


def _save_inbox(user: str, messages: list[dict]) -> None:
    legacy = [message for message in messages if not message.get("_forward_store")]
    forward_msgs = [message for message in messages if message.get("_forward_store")]
    if legacy or _safe_user_file(user).is_file() or ((_legacy_ascii_user_file(user) or Path("/nonexistent")).is_file()):
        _save_legacy_inbox(user, legacy)
    # Updating a stale agent snapshot must never delete a newer forward package.
    if forward_msgs:
        _forward_store().update_messages(user, forward_msgs)


def _known_users() -> dict[str, dict]:
    try:
        raw = json.loads(WORKSPACES_FILE.read_text(encoding="utf-8"))
        return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, dict)}
    except (OSError, ValueError):
        return {}


def deliver_inbox_message(
    from_user: str,
    to_user: str,
    text: str,
    *,
    note: str = "",
    source_title: str = "",
    auto_reply: bool = False,
    reply_to_msg_id: str = "",
    collab_id: str = "",
    collab_round: int = 1,
    source_thread_id: str = "",
    source_machine_id: str = "",
    return_thread_id: str = "",
    return_machine_id: str = "",
    human_notice: bool = False,
) -> dict:
    """Persist a message into `to_user`'s inbox and return the created record."""
    msg = {
        "id": str(uuid.uuid4()),
        "from": from_user,
        "text": (text or "").strip()[:MAX_TEXT_LEN],
        "note": (note or "").strip()[:MAX_NOTE_LEN],
        "source_title": (source_title or "").strip()[:120],
        "created_at": time.time(),
        "read": False,
        "collab_id": collab_id or str(uuid.uuid4()),
        "collab_round": max(1, int(collab_round or 1)),
    }
    if auto_reply:
        msg["auto_reply"] = True
    if human_notice:
        msg["human_notice"] = True
    if reply_to_msg_id:
        msg["reply_to_msg_id"] = reply_to_msg_id
    if source_thread_id:
        msg["source_thread_id"] = source_thread_id
    if source_machine_id:
        msg["source_machine_id"] = source_machine_id
    if return_thread_id:
        msg["return_thread_id"] = return_thread_id
    if return_machine_id:
        msg["return_machine_id"] = return_machine_id
    with STORE_LOCK:
        legacy_msgs = _load_legacy_inbox(to_user)
        legacy_msgs.insert(0, msg)
        _save_legacy_inbox(to_user, legacy_msgs)
    return msg


class InboxMixin:
    def inbox_delivery_provider(self, delivery_id):
        return _forward_store().delivery_provider(self.workspace()[0], delivery_id)

    def inbox_get(self, path: str) -> bool:
        try: return self._inbox_get(path)
        except ForwardError as error:
            self.send_json(error.status, {'error': str(error), 'issues': error.issues,
                                         'uncertain': bool(getattr(error, 'uncertain', False))}); return True
        except (OSError, sqlite3.Error, ValueError, TypeError):
            self.send_json(503, {'error': '收件箱存储暂不可用，请重试'}); return True

    def inbox_post(self, path: str) -> bool:
        try: return self._inbox_post(path)
        except ForwardError as error:
            self.send_json(error.status, {'error': str(error), 'issues': error.issues,
                                         'uncertain': bool(getattr(error, 'uncertain', False))}); return True
        except (OSError, sqlite3.Error, ValueError, TypeError):
            self.send_json(503, {'error': '转发结果暂不可确认，请核对后重试', 'uncertain': True}); return True


    def _inbox_post_json(self, max_len: int = 40000):
        if self.headers.get("Origin") not in (None, self.allowed_origin):
            self.send_json(403, {"error": "Invalid origin"})
            return None
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            self.send_json(415, {"error": "JSON required"})
            return None
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if self.headers.get("Transfer-Encoding") or not 1 <= length <= max_len:
                raise ValueError()
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError()
            json.dumps(body, ensure_ascii=False).encode("utf-8")
            return body
        except (ValueError, TypeError):
            self.send_json(400, {"error": "请求格式无效"})
            return None

    def _inbox_get(self, path: str) -> bool:
        history = re.fullmatch(r'/api/inbox/([0-9a-f-]{36})/dispatches', path)
        if history:
            self.send_json(200, dispatch_history(self, history[1], _forward_store())); return True
        delivery = re.fullmatch(r'/api/inbox/dispatches/([0-9a-f]{32})', path)
        if delivery:
            self.send_json(200, dispatch_receipt(self, delivery[1], _forward_store())); return True
        if path in ("/api/inbox/sealed", "/api/inbox/sealed/summary"):
            me = self.workspace()[0]
            with STORE_LOCK:
                messages = [m for m in _load_inbox(me) if m.get('sealed') and m.get('sealed_to') == me]
            result = {'user': me, 'users': sorted(set(_known_users()) - {me}),
                      'unread': sum(not m.get('read') for m in messages)}
            if path == '/api/inbox/sealed':
                result['messages'] = messages
            self.send_json(200, result)
            return True
        if path == "/api/inbox/users":
            me = self.workspace()[0]
            known = _known_users()
            sa_store = getattr(self, "super_agent_store", None)
            roles = {d["user"]: d for d in sa_store.list_team_directory(known)} if sa_store else {}
            users = []
            for name, entry in sorted(known.items()):
                if name == me:
                    continue
                device = entry.get("device") if isinstance(entry.get("device"), str) else ""
                rinfo = roles.get(name) or {}
                dname = rinfo.get("display_name") or ""
                role_txt = rinfo.get("role") or ""
                short_role = role_txt.split("（")[0].strip() if role_txt else ""
                label = f"{name}（{dname}）" if dname else name
                if short_role:
                    label = f"{label} · {short_role}"
                users.append({"id": name, "label": label, "device": device, "role": short_role})
            preferred, ranked, warning = None, [], ''
            try:
                ranked = _forward_store().recipients(me, {item['id'] for item in users})
                if ranked: preferred = ranked[0]['recipient']
            except (OSError, sqlite3.Error):
                warning = '暂时无法读取常用接收人，请手动选择'
            self.send_json(200, {'users': users, 'preferred_recipient': preferred, 'recipient_history': ranked,
                                 'history_warning': warning, 'forward_capabilities': {'version': 1, 'packages': bool(getattr(self, 'package_dispatch_supported', False)), 'prepare': True, 'dispatch': True}})
            return True
        sent = re.fullmatch(r'/api/inbox/sent/([0-9a-f]{32})', path)
        if sent:
            receipt = _forward_store().receipt(self.workspace()[0], sent[1])
            if not receipt: raise ForwardError(404, '尚未确认这次转发，请保留选择并稍后重试')
            self.send_json(200, {'ok': True, **receipt}); return True
        draft = re.fullmatch(r'/api/inbox/drafts/([0-9a-f]{32})', path)
        if draft:
            self.send_json(200, _forward_store().draft(self.workspace()[0], draft[1])); return True
        asset = re.fullmatch(r'/api/inbox/(?:(drafts)/([0-9a-f]{32})|([0-9a-f-]{36}))/attachments/([0-9a-f]{32})', path)
        if asset:
            kind = 'draft' if asset[1] else 'message'
            meta, raw = _forward_store().asset(self.workspace()[0], kind, asset[2] or asset[3], asset[4])
            mime = meta['mime_type'] if meta['kind'] == 'image' else 'application/octet-stream'
            disposition = 'inline' if meta['kind'] == 'image' else 'attachment'
            self.send_response(200); self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(raw))); self.send_header('Cache-Control', 'private, no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Disposition', disposition + "; filename*=UTF-8''" + quote(meta['name'], safe=''))
            self.end_headers(); self.wfile.write(raw); return True
        if path == "/api/inbox":
            me = self.workspace()[0]
            with STORE_LOCK:
                msgs = _load_inbox(me)
            msgs = sorted(msgs, key=lambda m: m.get("created_at", 0), reverse=True)
            unread = sum(1 for m in msgs if not m.get("read"))
            self.send_json(200, {"messages": msgs, "unread": unread})
            return True
        return False

    def _inbox_post(self, path: str) -> bool:
        delivery = re.fullmatch(r'/api/inbox/([0-9a-f-]{36})/dispatch', path)
        if delivery:
            body = self._inbox_post_json(max_len=8192)
            if body is not None: self.send_json(202, dispatch_forward(self, body, delivery[1], _forward_store()))
            return True
        if path == '/api/inbox/prepare':
            body = self._inbox_post_json(max_len=65536)
            if body is not None: self.send_json(200, prepare_forward(self, body, _forward_store()))
            return True
        if path == "/api/inbox/sealed":
            # A read-only snapshot. Never submit it to a model, fetch source
            # messages on the server, or accept plaintext notes or routing rules.
            body = self._inbox_post_json(max_len=90000)
            if body is None:
                return True
            sender = self.workspace()[0]
            recipient = body.get('to')
            sealed = body.get('sealed')
            if (set(body) != {'to', 'request_id', 'sealed'} or not isinstance(recipient, str)
                    or not isinstance(sealed, str) or not re.fullmatch(r'[A-Za-z0-9_-]{39,87419}', sealed)):
                raise ForwardError(400, '加密消息格式无效')
            try:
                raw = base64.urlsafe_b64decode(sealed + '=' * (-len(sealed) % 4))
            except ValueError:
                raise ForwardError(400, '加密消息格式无效') from None
            if not 29 <= len(raw) <= 65536 + 28 or base64.urlsafe_b64encode(raw).rstrip(b'=').decode() != sealed:
                raise ForwardError(400, '加密消息格式无效')
            message, created = _forward_store().send_text(sender, recipient, body['request_id'], {
                'text': '加密消息', 'human_notice': True, 'sealed': sealed,
                'sealed_id': body['request_id'], 'sealed_to': recipient,
            }, eligible=set(_known_users()) - {sender})
            self.send_json(200, {'ok': True, 'id': message['id'], 'to': recipient,
                                 'replayed': not created, 'deleted': message.get('deleted', False)})
            return True
        if path == "/api/inbox/send":
            body = self._inbox_post_json(max_len=132000)
            if body is None: return True
            me = self.workspace()[0]
            to_user = body.get('to')
            known = _known_users()
            if not isinstance(to_user, str) or not to_user or len(to_user) > 128:
                raise ForwardError(400, '请选择有效的接收用户')
            operation = body.get('request_id', uuid.uuid4().hex)
            note = body.get('note') or ''
            if not isinstance(note, str) or len(note) > MAX_NOTE_LEN: raise ForwardError(400, '附言最多 500 字')
            store = _forward_store()
            if 'draft_id' in body:
                message, created = store.send_draft(me, to_user, operation, body['draft_id'], note=note,
                                                    omit=body.get('omit_ids', []), eligible=set(known) - {me})
            else:
                title = body.get('source_title') or ''
                thread = body.get('source_thread_id') or ''
                machine = body.get('source_machine_id') or ''
                if not isinstance(title, str): title = ''
                if not isinstance(thread, str) or not UUID_RE.fullmatch(thread): thread = ''
                if not isinstance(machine, str) or len(machine) > 128: machine = ''
                message, created = store.send_text(me, to_user, operation, {
                    'text': body.get('text'), 'note': note.strip(), 'source_title': title[:120],
                    'source_thread_id': thread, 'source_machine_id': machine}, eligible=set(known) - {me})
            if created:
                if message.get('forward_package', {}).get('version') == 1 and not getattr(self, 'package_dispatch_supported', False):
                    # Until the matching dispatch adapter is available, never
                    # feed only the text half into the legacy automatic agent.
                    message['agent'] = {'status': 'need_human', 'reason': '自动分派尚未支持完整附件；请在收件箱手动选择目标交付'}
                    with STORE_LOCK:
                        store.update_messages(to_user, [message])
                else:
                    hook = getattr(self, 'on_inbox_received', None)
                    if callable(hook):
                        try: hook(to_user, dict(message))
                        except Exception: pass
            self.send_json(200, {'ok': True, 'id': message['id'], 'to': to_user, 'replayed': not created,
                                 'deleted': message.get('deleted', False)})
            return True

        action_match = re.fullmatch(r"/api/inbox/([0-9a-f-]{36})/(read|delete)", path)
        if action_match:
            msg_id, action = action_match.groups()
            if not UUID_RE.fullmatch(msg_id):
                self.send_json(400, {"error": "Invalid message id"})
                return True
            body = self._inbox_post_json(max_len=1024)
            if body is None:
                return True
            me = self.workspace()[0]
            with STORE_LOCK:
                legacy_msgs = _load_legacy_inbox(me)
                store = _forward_store()
                if action == "delete":
                    removed_forward = store.delete(me, msg_id)
                    kept_legacy = [m for m in legacy_msgs if m.get("id") != msg_id]
                    removed_legacy = len(kept_legacy) != len(legacy_msgs)
                    if not removed_legacy and not removed_forward:
                        self.send_json(404, {"error": "消息不存在"})
                        return True
                    if removed_legacy:
                        _save_legacy_inbox(me, kept_legacy)
                    all_msgs = sorted(kept_legacy + store.list_messages(me), key=lambda m: m.get("created_at", 0), reverse=True)[:MAX_INBOX_MESSAGES]
                    unread = sum(1 for m in all_msgs if not m.get("read"))
                else:
                    found_legacy = False
                    for m in legacy_msgs:
                        if m.get("id") == msg_id:
                            m["read"] = True
                            found_legacy = True
                            break
                    if found_legacy:
                        _save_legacy_inbox(me, legacy_msgs)
                        all_msgs = sorted(legacy_msgs + store.list_messages(me), key=lambda m: m.get("created_at", 0), reverse=True)[:MAX_INBOX_MESSAGES]
                    else:
                        fwd_msgs = store.list_messages(me)
                        target_fwd = next((m for m in fwd_msgs if m.get("id") == msg_id), None)
                        if target_fwd is None:
                            self.send_json(404, {"error": "消息不存在"})
                            return True
                        target_fwd["read"] = True
                        store.update_messages(me, [target_fwd])
                        all_msgs = sorted(legacy_msgs + fwd_msgs, key=lambda m: m.get("created_at", 0), reverse=True)[:MAX_INBOX_MESSAGES]
                    unread = sum(1 for m in all_msgs if not m.get("read"))
            self.send_json(200, {"ok": True, "unread": unread})
            return True

        return False
