"""Cross-user message forwarding and inbox storage for Work Anywhere."""
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path

INBOX_DIR = Path(os.environ.get("VOICEIDE_INBOX", "/var/lib/voiceide/inbox"))
WORKSPACES_FILE = Path(os.environ.get("VOICEIDE_WORKSPACES", "/etc/voiceide-workspaces.json"))
STORE_LOCK = threading.Lock()
RATE_LOCK = threading.Lock()
RATES: dict[str, tuple[int, float]] = {}

MAX_INBOX_MESSAGES = 50
MAX_TEXT_LEN = 32000
MAX_NOTE_LEN = 500
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _safe_user_file(user: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", user)[:64] or "user"
    path = INBOX_DIR / f"{safe}.json"
    if path.parent != INBOX_DIR:
        raise ValueError("invalid user path")
    return path


def _load_inbox(user: str) -> list[dict]:
    path = _safe_user_file(user)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        msgs = data.get("messages", [])
        return msgs if isinstance(msgs, list) else []
    except (OSError, ValueError):
        return []


def _save_inbox(user: str, messages: list[dict]) -> None:
    INBOX_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = _safe_user_file(user)
    trimmed = sorted(messages, key=lambda m: m.get("created_at", 0), reverse=True)[:MAX_INBOX_MESSAGES]
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps({"messages": trimmed}, ensure_ascii=False), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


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
        "created_at": int(time.time()),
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
        msgs = _load_inbox(to_user)
        msgs.insert(0, msg)
        _save_inbox(to_user, msgs)
    return msg


class InboxMixin:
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
            return body
        except (ValueError, TypeError):
            self.send_json(400, {"error": "请求格式无效"})
            return None

    def inbox_get(self, path: str) -> bool:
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
            self.send_json(200, {"users": users})
            return True
        if path == "/api/inbox":
            me = self.workspace()[0]
            with STORE_LOCK:
                msgs = _load_inbox(me)
            msgs = sorted(msgs, key=lambda m: m.get("created_at", 0), reverse=True)
            unread = sum(1 for m in msgs if not m.get("read"))
            self.send_json(200, {"messages": msgs, "unread": unread})
            return True
        return False

    def inbox_post(self, path: str) -> bool:
        if path == "/api/inbox/send":
            body = self._inbox_post_json(max_len=45000)
            if body is None:
                return True
            me = self.workspace()[0]
            to_user = body.get("to")
            text = body.get("text")
            note = body.get("note") or ""
            source_title = body.get("source_title") or ""
            known = _known_users()
            if not isinstance(to_user, str) or to_user not in known or to_user == me:
                self.send_json(400, {"error": "请选择有效的接收用户"})
                return True
            if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_LEN:
                self.send_json(400, {"error": "转发内容不能为空或超过长度限制"})
                return True
            if not isinstance(note, str):
                note = ""
            if not isinstance(source_title, str):
                source_title = ""
            now_mono = time.monotonic()
            with RATE_LOCK:
                for name in list(RATES):
                    if RATES[name][1] <= now_mono:
                        del RATES[name]
                count, expiry = RATES.get(me, (0, now_mono + 60))
                if count >= 30:
                    self.send_json(429, {"error": "转发过于频繁，请稍后再试"})
                    return True
                RATES[me] = (count + 1, expiry)
            source_thread_id = body.get("source_thread_id") if isinstance(body.get("source_thread_id"), str) else ""
            source_machine_id = body.get("source_machine_id") if isinstance(body.get("source_machine_id"), str) else ""
            if source_thread_id and not UUID_RE.fullmatch(source_thread_id):
                source_thread_id = ""
            if len(source_machine_id) > 64:
                source_machine_id = ""
            msg = deliver_inbox_message(
                me,
                to_user,
                text,
                note=note,
                source_title=source_title,
                source_thread_id=source_thread_id,
                source_machine_id=source_machine_id,
            )
            hook = getattr(self, "on_inbox_received", None)
            if callable(hook):
                try:
                    hook(to_user, dict(msg))
                except Exception:
                    pass
            self.send_json(200, {"ok": True, "id": msg["id"]})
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
                msgs = _load_inbox(me)
                if action == "delete":
                    kept = [m for m in msgs if m.get("id") != msg_id]
                    if len(kept) == len(msgs):
                        self.send_json(404, {"error": "消息不存在"})
                        return True
                    _save_inbox(me, kept)
                    unread = sum(1 for m in kept if not m.get("read"))
                else:
                    found = False
                    for m in msgs:
                        if m.get("id") == msg_id:
                            m["read"] = True
                            found = True
                            break
                    if not found:
                        self.send_json(404, {"error": "消息不存在"})
                        return True
                    _save_inbox(me, msgs)
                    unread = sum(1 for m in msgs if not m.get("read"))
            self.send_json(200, {"ok": True, "unread": unread})
            return True

        return False
