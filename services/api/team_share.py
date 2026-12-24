"""Team account sharing: owner-managed delegated access with strict thread isolation.

Allows a machine owner (host) to grant selected workspace users (guests) access to
specific providers (e.g. Gemini, Codex, Claude) on one of the owner's machines.
Guest sessions live in a dedicated sandbox folder (`wa-team-<guest>`) and are
strictly tracked in SQLite:
  - Guests ONLY see and can ONLY access threads/jobs they created under their share.
  - Hosts NEVER see guest-created threads or guest sandbox folders in their own list
    or push notifications.
"""
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

VALID_PROVIDERS = ("gemini", "codex", "claude")
SHARE_ID_RE = re.compile(r"^[a-z0-9]{8,24}$")
SHARED_MACHINE_PREFIX = "team-"


def _safe_slug(name: str) -> str:
    raw = (name or "").strip()
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-._").lower()
    if raw and raw.isascii() and slug:
        return slug[:32]
    suffix = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    base = (slug[:23] or "guest").strip("-._") or "guest"
    return f"{base}-{suffix}"


def sandbox_project_name(guest_user: str) -> str:
    return f"wa-team-{_safe_slug(guest_user)}"


def effective_project_name(share: dict, guest_user: str) -> str:
    if share.get("guest_user") == "*":
        return sandbox_project_name(guest_user)
    return share.get("project_name") or sandbox_project_name(guest_user)


def virtual_team_project_id(share_id: str, provider: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"wa-team-virtual:{share_id}:{provider}"))


def is_guest_sandbox_project(project_name: str, sandbox: str) -> bool:
    if not project_name or not sandbox:
        return False
    return project_name == sandbox or project_name.startswith(sandbox + "-")


def is_exclusive_guest_sandbox_project(
    project_name: str,
    sandbox: str,
    guest_user: str,
    host_user: str,
    known_users: dict | set | list | None = None,
) -> bool:
    """Prevent prefix collisions (e.g. `chen` matching `wa-team-chen-feng` belonging to user `chen-feng`)."""
    if not is_guest_sandbox_project(project_name, sandbox):
        return False
    if project_name == sandbox:
        return True
    if known_users is None:
        from inbox import _known_users
        known_users = _known_users()
    low_name = project_name.casefold()
    low_sandbox = sandbox.casefold()
    for other in known_users:
        if other in (guest_user, host_user):
            continue
        other_sandbox = sandbox_project_name(other).casefold()
        if other_sandbox != low_sandbox and is_guest_sandbox_project(low_name, other_sandbox):
            if len(other_sandbox) >= len(low_sandbox):
                return False
    return True


def display_guest_project_name(project_name: str, sandbox: str) -> str:
    if project_name == sandbox:
        return "团队工作区"
    prefix = sandbox + "-"
    if project_name.startswith(prefix):
        suffix = project_name[len(prefix):].strip()
        if suffix:
            return suffix
    return "团队工作区"


def guest_subproject_name(sandbox: str, requested_name: str) -> str:
    raw = (requested_name or "").strip()
    if not raw or len(raw) > 40 or raw in (".", "..") or any(ch in raw for ch in '<>:"/\\|?*'):
        raise ValueError("项目名称不能包含特殊字符，且长度需在 1-40 字以内")
    slug = re.sub(r"\s+", "-", raw).strip("-.")
    if not slug:
        raise ValueError("请输入有效的项目名称")
    return f"{sandbox}-{slug}"


class TeamShareStore:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._ready = False

    @contextmanager
    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        conn = sqlite3.connect(str(self.path), timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            if not self._ready:
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                except sqlite3.Error:
                    pass
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS team_shares (
                        id TEXT PRIMARY KEY,
                        host_user TEXT NOT NULL,
                        host_machine TEXT NOT NULL,
                        guest_user TEXT NOT NULL,
                        providers TEXT NOT NULL,
                        project_name TEXT NOT NULL,
                        label TEXT NOT NULL DEFAULT '',
                        created_at INTEGER NOT NULL,
                        UNIQUE(host_user, host_machine, guest_user)
                    );
                    CREATE TABLE IF NOT EXISTS team_threads (
                        thread_id TEXT PRIMARY KEY,
                        share_id TEXT NOT NULL,
                        host_user TEXT NOT NULL,
                        host_machine TEXT NOT NULL,
                        guest_user TEXT NOT NULL,
                        provider TEXT NOT NULL DEFAULT 'gemini',
                        created_at INTEGER NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_team_threads_host
                        ON team_threads(host_user, host_machine);
                    CREATE INDEX IF NOT EXISTS idx_team_threads_guest
                        ON team_threads(guest_user, share_id);
                    CREATE TABLE IF NOT EXISTS team_jobs (
                        job_id TEXT PRIMARY KEY,
                        share_id TEXT NOT NULL,
                        guest_user TEXT NOT NULL,
                        thread_id TEXT NOT NULL DEFAULT '',
                        created_at INTEGER NOT NULL,
                        provider TEXT NOT NULL DEFAULT ''
                    );
                    CREATE INDEX IF NOT EXISTS idx_team_jobs_guest
                        ON team_jobs(guest_user, share_id);
                    """
                )
                cols = {r["name"] for r in conn.execute("PRAGMA table_info(team_jobs)").fetchall()}
                if "provider" not in cols:
                    conn.execute("ALTER TABLE team_jobs ADD COLUMN provider TEXT NOT NULL DEFAULT ''")
                try:
                    os.chmod(self.path, 0o600)
                except OSError:
                    pass
                self._ready = True
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def _row_to_share(row: sqlite3.Row) -> dict:
        try:
            provs = [p for p in json.loads(row["providers"]) if p in VALID_PROVIDERS]
        except ValueError:
            provs = ["gemini"]
        return {
            "id": row["id"],
            "machine_id": SHARED_MACHINE_PREFIX + row["id"],
            "host_user": row["host_user"],
            "host_machine": row["host_machine"],
            "guest_user": row["guest_user"],
            "providers": provs or ["gemini"],
            "project_name": row["project_name"],
            "label": row["label"] or f"{row['host_user']} · 团队共享",
            "created_at": int(row["created_at"]),
        }

    def upsert_share(
        self,
        host_user: str,
        host_machine: str,
        guest_user: str,
        providers: list[str],
        label: str = "",
    ) -> dict:
        clean_provs = [p for p in VALID_PROVIDERS if p in providers]
        if not clean_provs:
            raise ValueError("请至少选择一个可共享的 AI 工具")
        clean_label = (label or "").strip()[:28] or f"{host_user} · 团队共享"
        proj_name = "wa-team-*" if guest_user == "*" else sandbox_project_name(guest_user)
        now = int(time.time())
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT id FROM team_shares WHERE host_user=? AND host_machine=? AND guest_user=?",
                (host_user, host_machine, guest_user),
            ).fetchone()
            if existing:
                share_id = existing["id"]
                conn.execute(
                    "UPDATE team_shares SET providers=?, label=?, project_name=? WHERE id=?",
                    (json.dumps(clean_provs), clean_label, proj_name, share_id),
                )
            else:
                share_id = uuid.uuid4().hex[:10]
                conn.execute(
                    "INSERT INTO team_shares (id, host_user, host_machine, guest_user, providers, project_name, label, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (share_id, host_user, host_machine, guest_user, json.dumps(clean_provs), proj_name, clean_label, now),
                )
            row = conn.execute("SELECT * FROM team_shares WHERE id=?", (share_id,)).fetchone()
            return self._row_to_share(row)

    def revoke_share(self, host_user: str, share_id: str) -> bool:
        if not SHARE_ID_RE.fullmatch(share_id or ""):
            return False
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM team_shares WHERE id=? AND host_user=?",
                (share_id, host_user),
            )
            return cur.rowcount > 0

    def get_share_for_guest(self, guest_user: str, share_id: str) -> dict | None:
        if not SHARE_ID_RE.fullmatch(share_id or ""):
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM team_shares WHERE id=? AND (guest_user=? OR (guest_user='*' AND host_user!=?))",
                (share_id, guest_user, guest_user),
            ).fetchone()
            return self._row_to_share(row) if row else None

    def list_outgoing(self, host_user: str) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT s.*, (SELECT COUNT(*) FROM team_threads t WHERE t.share_id = s.id) AS thread_count "
                "FROM team_shares s WHERE s.host_user=? ORDER BY s.created_at DESC",
                (host_user,),
            ).fetchall()
            out = []
            for r in rows:
                d = self._row_to_share(r)
                d["thread_count"] = int(r["thread_count"] or 0)
                out.append(d)
            return out

    def list_incoming(self, guest_user: str) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT s.*, (SELECT COUNT(*) FROM team_threads t WHERE t.share_id = s.id AND t.guest_user = ?) AS thread_count "
                "FROM team_shares s WHERE s.guest_user=? OR (s.guest_user='*' AND s.host_user!=?) "
                "ORDER BY CASE WHEN s.guest_user='*' THEN 1 ELSE 0 END, s.created_at ASC",
                (guest_user, guest_user, guest_user),
            ).fetchall()
            out = []
            seen_host_machine = set()
            for r in rows:
                hm = (r["host_user"], r["host_machine"])
                if hm in seen_host_machine:
                    continue
                seen_host_machine.add(hm)
                d = self._row_to_share(r)
                d["thread_count"] = int(r["thread_count"] or 0)
                out.append(d)
            return out

    def record_thread(self, thread_id: str, share: dict, provider: str = "gemini", guest_user: str | None = None) -> None:
        if not thread_id or not isinstance(thread_id, str):
            return
        actual_guest = guest_user or share["guest_user"]
        now = int(time.time())
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO team_threads (thread_id, share_id, host_user, host_machine, guest_user, provider, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    thread_id,
                    share["id"],
                    share["host_user"],
                    share["host_machine"],
                    actual_guest,
                    provider if provider in VALID_PROVIDERS else "gemini",
                    now,
                ),
            )

    def forget_thread(self, thread_id: str, guest_user: str) -> None:
        if not thread_id:
            return
        with self._lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM team_threads WHERE thread_id=? AND guest_user=?",
                (thread_id, guest_user),
            )

    def owns_thread(self, guest_user: str, share_id: str, thread_id: str) -> bool:
        if not thread_id or not share_id:
            return False
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM team_threads WHERE thread_id=? AND share_id=? AND guest_user=?",
                (thread_id, share_id, guest_user),
            ).fetchone()
            return row is not None

    def guest_thread_ids(self, guest_user: str, share_id: str) -> set[str]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT thread_id FROM team_threads WHERE share_id=? AND guest_user=?",
                (share_id, guest_user),
            ).fetchall()
            return {r["thread_id"] for r in rows}

    def host_hidden_thread_ids(self, host_user: str, host_machine: str) -> set[str]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT thread_id FROM team_threads WHERE host_user=? AND host_machine=?",
                (host_user, host_machine),
            ).fetchall()
            return {r["thread_id"] for r in rows}

    def host_hidden_project_names(self, host_user: str, host_machine: str) -> set[str]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT project_name FROM team_shares WHERE host_user=? AND host_machine=?",
                (host_user, host_machine),
            ).fetchall()
            names = {r["project_name"] for r in rows}
            trows = conn.execute(
                "SELECT DISTINCT guest_user FROM team_threads WHERE host_user=? AND host_machine=?",
                (host_user, host_machine),
            ).fetchall()
            for r in trows:
                names.add(sandbox_project_name(r["guest_user"]))
            return names

    def is_hidden_host_project(self, project_name: str, hidden_names: set[str]) -> bool:
        if not project_name:
            return False
        if project_name in hidden_names:
            return True
        if "wa-team-*" in hidden_names and project_name.startswith("wa-team-"):
            return True
        for h in hidden_names:
            if h and h != "wa-team-*" and project_name.startswith(h + "-"):
                return True
        return False

    def record_job(
        self,
        job_id: str,
        share: dict,
        thread_id: str = "",
        guest_user: str | None = None,
        provider: str = "",
    ) -> None:
        if not job_id or not isinstance(job_id, str):
            return
        actual_guest = guest_user or share["guest_user"]
        clean_provider = provider if provider in VALID_PROVIDERS else ""
        now = int(time.time())
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO team_jobs (job_id, share_id, guest_user, thread_id, created_at, provider) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (job_id, share["id"], actual_guest, thread_id or "", now, clean_provider),
            )
            # Prune old job records (>7 days)
            conn.execute("DELETE FROM team_jobs WHERE created_at < ?", (now - 7 * 86400,))

    def record_forward_delivery(self, job_id, share, thread_id, provider, guest_user, *, creating=False):
        """Atomically bind one admitted private delivery; never overwrite another guest/job."""
        if not re.fullmatch(r'[0-9a-f]{32}', job_id or ''):
            raise ValueError('Invalid delivery identity')
        if thread_id and not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', thread_id):
            raise ValueError('Invalid created thread')
        now = int(time.time())
        with self._lock, self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            current = conn.execute("SELECT * FROM team_shares WHERE id=? AND (guest_user=? OR (guest_user='*' AND host_user!=?))",
                                   (share['id'], guest_user, guest_user)).fetchone()
            if current is None or (current['host_user'], current['host_machine']) != (share['host_user'], share['host_machine']):
                raise PermissionError('Shared authorization changed')
            job = conn.execute('SELECT * FROM team_jobs WHERE job_id=?', (job_id,)).fetchone()
            if job and (job['share_id'], job['guest_user']) != (share['id'], guest_user):
                raise PermissionError('Delivery belongs to another guest')
            if job and job['thread_id'] and job['thread_id'] != (thread_id or ''):
                raise ValueError('Delivery thread cannot be rebound')
            thread = conn.execute('SELECT * FROM team_threads WHERE thread_id=?', (thread_id,)).fetchone() if thread_id else None
            if thread and (thread['share_id'], thread['guest_user'], thread['host_user'], thread['host_machine']) != (
                    share['id'], guest_user, share['host_user'], share['host_machine']):
                raise PermissionError('Thread belongs to another guest or machine')
            if creating and thread and (not job or job['thread_id'] != thread_id):
                raise PermissionError('Created delivery cannot claim an existing thread')
            if thread_id and not creating and not thread:
                raise PermissionError('Existing target is not owned by this guest')
            actual_provider = provider or (thread['provider'] if thread else None)
            if actual_provider not in json.loads(current['providers']):
                raise PermissionError('Provider no longer shared')
            if thread and thread['provider'] != actual_provider:
                raise PermissionError('Thread provider changed')
            if thread_id and not thread:
                conn.execute('INSERT INTO team_threads VALUES(?,?,?,?,?,?,?)',
                    (thread_id, share['id'], share['host_user'], share['host_machine'], guest_user, actual_provider, now))
            if job:
                conn.execute('UPDATE team_jobs SET thread_id=?, provider=? WHERE job_id=?', (thread_id or '', actual_provider or '', job_id))
            else:
                conn.execute('INSERT INTO team_jobs (job_id, share_id, guest_user, thread_id, created_at, provider) VALUES(?,?,?,?,?,?)',
                             (job_id, share['id'], guest_user, thread_id or '', now, actual_provider or ''))

    def thread_provider(self, guest_user, share_id, thread_id):
        with self._lock, self._connect() as conn:
            row = conn.execute('SELECT provider FROM team_threads WHERE thread_id=? AND share_id=? AND guest_user=?',
                               (thread_id, share_id, guest_user)).fetchone()
        return row['provider'] if row else None

    def job_provider(self, guest_user, share_id, job_id):
        with self._lock, self._connect() as conn:
            row = conn.execute('SELECT provider, thread_id FROM team_jobs WHERE job_id=? AND share_id=? AND guest_user=?',
                               (job_id, share_id, guest_user)).fetchone()
            if not row:
                return None
            if row['provider']:
                return row['provider']
            if row['thread_id']:
                trow = conn.execute('SELECT provider FROM team_threads WHERE thread_id=? AND share_id=? AND guest_user=?',
                                    (row['thread_id'], share_id, guest_user)).fetchone()
                return trow['provider'] if trow else None
        return None

    def job_thread(self, guest_user, share_id, job_id):
        with self._lock, self._connect() as conn:
            row = conn.execute('SELECT thread_id FROM team_jobs WHERE job_id=? AND share_id=? AND guest_user=?',
                               (job_id, share_id, guest_user)).fetchone()
        return row['thread_id'] if row else None

    def owns_job(self, guest_user: str, share_id: str, job_id: str) -> bool:
        if not job_id or not share_id:
            return False
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM team_jobs WHERE job_id=? AND share_id=? AND guest_user=?",
                (job_id, share_id, guest_user),
            ).fetchone()
            return row is not None


class TeamShareMixin:
    def _team_post_json(self, max_len: int = 8192):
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

    def _team_known_users(self) -> dict[str, dict]:
        from inbox import _known_users
        return _known_users()

    def _team_payload_for(self, login: str) -> dict:
        own_machines = self.own_machines()
        custom_names = self.machine_names.get(login)
        my_machines = [
            {"id": m["id"], "label": custom_names.get(m["id"], m["label"])}
            for m in own_machines
        ]
        m_labels = {m["id"]: m["label"] for m in my_machines}
        outgoing = self.team_store.list_outgoing(login)
        for item in outgoing:
            item["host_machine_label"] = m_labels.get(item["host_machine"], item["host_machine"])
        incoming = self.team_store.list_incoming(login)
        users = [
            {"id": name, "label": name}
            for name in sorted(self._team_known_users().keys())
            if name != login
        ]
        return {
            "outgoing": outgoing,
            "incoming": incoming,
            "my_machines": my_machines,
            "users": users,
        }

    def team_get(self, path: str) -> bool:
        if path == "/api/team/shares":
            login = self.workspace()[0]
            self.send_json(200, self._team_payload_for(login))
            return True
        return False

    def team_post(self, path: str) -> bool:
        if path == "/api/team/shares":
            body = self._team_post_json()
            if body is None:
                return True
            login = self.workspace()[0]
            own_machines = self.own_machines()
            if not own_machines:
                self.send_json(400, {"error": "你当前没有可共享的本机设备"})
                return True
            guest_user = body.get("guest_user")
            known = self._team_known_users()
            if not isinstance(guest_user, str) or (guest_user != "*" and (guest_user not in known or guest_user == login)):
                self.send_json(400, {"error": "请选择有效的队友账号"})
                return True
            host_machine = body.get("host_machine") or own_machines[0]["id"]
            if not any(m["id"] == host_machine for m in own_machines):
                self.send_json(400, {"error": "请选择你自己的设备"})
                return True
            providers = body.get("providers")
            if not isinstance(providers, list):
                providers = ["gemini"]
            clean_provs = [p for p in VALID_PROVIDERS if p in providers]
            if not clean_provs:
                self.send_json(400, {"error": "请至少选择一个要共享的 AI 工具"})
                return True
            label = body.get("label") if isinstance(body.get("label"), str) else ""
            if label and not label.strip().isprintable():
                self.send_json(400, {"error": "共享名称包含非法字符"})
                return True
            try:
                share = self.team_store.upsert_share(login, host_machine, guest_user, clean_provs, label)
            except (ValueError, sqlite3.Error, OSError) as exc:
                self.send_json(400, {"error": str(exc)})
                return True
            payload = self._team_payload_for(login)
            payload["share"] = share
            self.send_json(200, payload)
            return True

        revoke = re.fullmatch(r"/api/team/shares/([a-z0-9]{8,24})/revoke", path)
        if revoke:
            body = self._team_post_json(max_len=1024)
            if body is None:
                return True
            login = self.workspace()[0]
            share_id = revoke.group(1)
            if not self.team_store.revoke_share(login, share_id):
                self.send_json(404, {"error": "授权记录不存在"})
                return True
            self.send_json(200, self._team_payload_for(login))
            return True

        return False
