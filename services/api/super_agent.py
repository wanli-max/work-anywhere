"""小助理 (MVP): automatic inbox message hosting & context-aware routing.

When a user enables 小助理 hosting, any incoming team collaboration message
arriving in their inbox (`POST /api/inbox/send`) is inspected by the background
LLM router (reusing the configured API endpoint & token) against the user's
active conversations across all online machines, then automatically dispatched
to the best matching thread (or a new thread if allowed, or held unread if
ambiguous/offline).
"""

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import urllib.request
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from inbox import STORE_LOCK as INBOX_STORE_LOCK
from inbox import UUID_RE, _known_users, _load_inbox, _save_inbox, deliver_inbox_message

ROUTER_SLOTS = threading.BoundedSemaphore(3)
WATCH_WAKE = threading.Event()
SUMMARY_LOCKS_GUARD = threading.Lock()
SUMMARY_USER_LOCKS: dict[str, threading.Lock] = {}
MAX_RULES_LEN = 600
MAX_CANDIDATE_THREADS = 28
MAX_CANDIDATE_PROJECTS = 36
MAX_COLLAB_ROUNDS = 50
WATCH_TTL_SECONDS = 7200
WATCH_POLL_INTERVAL = 3.0
WATCH_IDLE_INTERVAL = 15.0
SUMMARY_BATCH_SIZE = 12
REPO_DOC_CANDIDATES = ("README.md", "AGENTS.md", "CLAUDE.md", "pyproject.toml", "package.json")
MAX_ROLE_LEN = 240

DEFAULT_TEAM_ROLES: dict[str, dict[str, str]] = {
    "chenfeng": {"display_name": "陈峰", "role": 'Work Anywhere 联合开发者（与黄、宇豪同属联合开发团队；不具有管理员权限。权限申请、平台配置及 Work Anywhere 需求由小助理联系管理员 lipengwan267 的小助理处理）'},
    "lipengwan267": {
        "display_name": "万里",
        "role": "管理员用户 · Work Anywhere 项目管理者（拥有平台最高管理与配置权限；承接所有成员的权限申请、账号配置与 Work Anywhere 需求，需要对方补充信息时主动多轮追问让对方提供）",
    },
    "yuhao": {
        "display_name": "宇豪",
        "role": "Work Anywhere 联合开发者（与黄联合开发 Work Anywhere；有任何权限申请、平台配置或 Work Anywhere 需求时，由其 小助理 联系管理员 lipengwan267 的 小助理）",
    },
    "jontyhuang": {
        "display_name": "黄",
        "role": "Work Anywhere 联合开发者（与宇豪联合开发 Work Anywhere；有任何权限申请、平台配置或 Work Anywhere 需求时，由其 小助理 联系管理员 lipengwan267 的 小助理）",
    },
}


def default_role_for(user: str) -> str:
    return DEFAULT_TEAM_ROLES.get(user, {}).get("role", "")


def display_name_for(user: str) -> str:
    return DEFAULT_TEAM_ROLES.get(user, {}).get("display_name", "")

_ACK_WORD = (
    r"(?:收到|好的|好滴|好哒|好嘞|好|行|可以|没问题|明白|明白了|了解|知道了|知道啦|"
    r"已确认|确认|同意|赞|辛苦了|辛苦|谢谢|感谢|多谢|嗯|嗯嗯|哦|哦哦|"
    r"ok|okay|k|roger|got\s*it|copy|ack|noted|done|thx|thanks|ty|lgtm|sure|yep|yes|great|cool|"
    r"[👍👌✅🙏🤝🎉]+)"
)
TRIVIAL_ACK_RE = re.compile(
    rf"^{_ACK_WORD}(?:[\s。！!~～.，,、]+{_ACK_WORD})*[\s。！!~～.，,、👍👌✅🙏🤝]*$",
    re.IGNORECASE,
)

ROUTER_PROMPT = """你是用户的专属 小助理（私人秘书），只管理该用户自己的项目仓库，负责根据【当前用户自身角色】和【团队角色分工】托管协作消息、承接或转交团队需求、驱动 Agent 之间持续多轮迭代解决问题，并在得出结论或遇到无法自主解决的情况时自动停止并通知人类。

决策规则（按优先级严格判断）：
1. 判断是否【已得出最终结论 / 无需继续迭代】（`concluded`）：
   - 当消息是对方的协作回复（`is_auto_reply=true`）且问题已彻底解决、任务已全部完成、双方已达成明确结论，不需要我方仓库再做任何修改、验证、实验或追问：
   - 必须选择 `action: "concluded"`，`target_index: 0`，停止迭代并让人类查看最终结论。
2. 判断是否为【纯确认/知会类消息（无需执行）】（`no_action`）：
   - 如“收到”、“好的”、“OK”、“没问题”、“已确认”、“辛苦了”、“这个方案可以，先这样”、“已部署同步一声”等，没有要求新的操作或回答：
   - 必须选择 `action: "no_action"`，`target_index: 0`，切勿派发。
   - 注意：如果“好的/收到”后还附带了具体任务（如“好的，顺便帮我改下登录页”），则属于可执行指令。
3. 判断是否需要【跨人转交给对应负责人的 小助理】（`delegate_peer`）：
   - 结合【当前用户自身角色】与【团队角色分工】判断：
     - 当非管理员成员遇到**任何权限申请、账号/服务器/API 配置权限问题**，或提出应当由管理员/项目管理者统筹处理的 Work Anywhere 需求（如联合开发者宇豪、黄或其他成员提出需求/申请权限）→ 应选择 `action: "delegate_peer"`，转交给管理员用户 `lipengwan267` 的 小助理 处理（`delegate_to: "lipengwan267"`）。
     - 当管理员用户 `lipengwan267` 明确要求某位成员协助排查或开发时 → 转交给对应成员的 小助理。
     - 注意：在 `delegate_to` 中必须填入【可转发队友列表】中完全匹配的用户名（严禁填自己），`target_index: 0`；如果是对方已经发来请你本地仓库直接处理或补充信息的协作消息，不要无故再踢回给原发件人。
4. 判断是否【遇到无法自主解决的问题，需要人类介入】（`need_human`）：
   - 仅当确实无法由代码仓库 Agent 自行推进、也无法通过转交团队负责人解决时才选 `need_human`：例如对方明确要求人类审批/拍板、需要缺失的账号密码/API Key/外部权限、涉及不可逆高风险操作、双方反复报错陷入无法解决的僵局、或需要线下人工操作。
   - 只要我方项目仓库里的 Agent 还能继续查代码、修 bug、跑测试、补分析、提出修正方案来推进问题，就**不要**选 `need_human`，应当继续路由执行！
5. 如果可以在本用户自己的仓库继续自主解决，优先匹配本用户仓库下的【已有活跃会话】（`route_thread`）：
   - 如果提供了【优先续接的原会话编号】且仍与当前协作主题相关，**强烈优先**选择该原会话编号以保持多轮上下文连贯！
   - 否则结合【用户项目仓库摘要】和【候选已有活跃会话】选择最匹配的会话编号 `target_index`（1..N）。
6. 如果没有合适的已有会话，匹配【用户项目仓库列表】（`new_thread`）：
   - 当 `allow_new_thread` 为 true 时：根据仓库摘要与关键词匹配最对应的项目仓库，返回仓库编号 `target_index`（1..M）；仅当指令明显不属于任何项目仓库且适合普通问答时才返回 `target_index: 0`。
   - 当 `allow_new_thread` 为 false 且无匹配已有会话时，选择 `action: "need_human"`，`target_index: 0`。
7. 完成后的自动转发对象 `reply_to`：
   - 默认留空字符串 `""`（系统会在任务完成后自动回传给发件人继续下一轮协作）。
   - 仅当消息或用户自定义偏好明确要求“完成后转发给某位其他队友”时，才填入【可转发队友列表】中完全匹配的用户名。
8. 严禁编造不存在的编号或用户名。

输出格式：只输出一个合法 JSON 对象，不要包含 Markdown 代码块或任何多余文字：
{"action": "concluded" | "no_action" | "delegate_peer" | "need_human" | "route_thread" | "new_thread", "target_index": 整数, "delegate_to": "", "reply_to": "", "reason": "不超过28字的简洁中文理由"}"""

SUMMARY_PROMPT = """你是代码仓库与项目整理秘书。下面给出同一位用户自己拥有的若干个项目仓库的名称、路径、文档片段以及最近会话标题。
请为每个编号的项目生成一句精炼、准确的中文摘要（说明该仓库是做什么的、核心领域/技术/用途，不超过 60 字），并提取 3~6 个检索关键词（用顿号 `、` 分隔）。

要求：
1. 只能依据提供的信息总结，不要凭空捏造不存在的功能；信息较少时如实根据目录名和会话标题概括。
2. 输出严格为一个合法 JSON 对象，键为项目编号字符串（如 "1", "2"），值为 `{"summary": "...", "keywords": "..."}`。不要输出 Markdown 代码块或多余解释。"""


class SuperAgentStore:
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
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS agent_config (
                        user TEXT PRIMARY KEY,
                        enabled INTEGER NOT NULL DEFAULT 1,
                        auto_reply INTEGER NOT NULL DEFAULT 1,
                        allow_new_thread INTEGER NOT NULL DEFAULT 1,
                        role TEXT NOT NULL DEFAULT '',
                        rules TEXT NOT NULL DEFAULT '',
                        updated_at INTEGER NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS agent_routes (
                        id TEXT PRIMARY KEY,
                        user TEXT NOT NULL,
                        msg_id TEXT NOT NULL,
                        from_user TEXT NOT NULL,
                        action TEXT NOT NULL,
                        machine_id TEXT NOT NULL DEFAULT '',
                        machine_label TEXT NOT NULL DEFAULT '',
                        project_id TEXT NOT NULL DEFAULT '',
                        project_name TEXT NOT NULL DEFAULT '',
                        thread_id TEXT NOT NULL DEFAULT '',
                        thread_title TEXT NOT NULL DEFAULT '',
                        provider TEXT NOT NULL DEFAULT '',
                        reason TEXT NOT NULL DEFAULT '',
                        created_at INTEGER NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_agent_routes_user
                        ON agent_routes(user, created_at DESC);
                    CREATE TABLE IF NOT EXISTS agent_watches (
                        id TEXT PRIMARY KEY,
                        user TEXT NOT NULL,
                        msg_id TEXT NOT NULL,
                        from_user TEXT NOT NULL,
                        reply_to TEXT NOT NULL,
                        machine_id TEXT NOT NULL,
                        machine_label TEXT NOT NULL DEFAULT '',
                        project_id TEXT NOT NULL DEFAULT '',
                        project_name TEXT NOT NULL DEFAULT '',
                        thread_id TEXT NOT NULL DEFAULT '',
                        thread_title TEXT NOT NULL DEFAULT '',
                        provider TEXT NOT NULL DEFAULT '',
                        job_id TEXT NOT NULL DEFAULT '',
                        sent_text_prefix TEXT NOT NULL DEFAULT '',
                        prior_assistant_id TEXT NOT NULL DEFAULT '',
                        collab_id TEXT NOT NULL DEFAULT '',
                        collab_round INTEGER NOT NULL DEFAULT 1,
                        source_thread_id TEXT NOT NULL DEFAULT '',
                        source_machine_id TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'watching',
                        retries INTEGER NOT NULL DEFAULT 0,
                        error TEXT NOT NULL DEFAULT '',
                        reply_msg_id TEXT NOT NULL DEFAULT '',
                        reply_preview TEXT NOT NULL DEFAULT '',
                        created_at INTEGER NOT NULL,
                        updated_at INTEGER NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_agent_watches_status
                        ON agent_watches(status, created_at ASC);
                    CREATE INDEX IF NOT EXISTS idx_agent_watches_user_msg
                        ON agent_watches(user, msg_id);
                    CREATE TABLE IF NOT EXISTS stopped_collabs (
                        collab_id TEXT PRIMARY KEY,
                        stopped_by TEXT NOT NULL,
                        reason TEXT NOT NULL DEFAULT '',
                        stopped_at INTEGER NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS project_summaries (
                        user TEXT NOT NULL,
                        repo_key TEXT NOT NULL,
                        machine_id TEXT NOT NULL DEFAULT '',
                        machine_label TEXT NOT NULL DEFAULT '',
                        project_name TEXT NOT NULL DEFAULT '',
                        root_path TEXT NOT NULL DEFAULT '',
                        summary TEXT NOT NULL DEFAULT '',
                        keywords TEXT NOT NULL DEFAULT '',
                        source_hash TEXT NOT NULL DEFAULT '',
                        manual INTEGER NOT NULL DEFAULT 0,
                        updated_at INTEGER NOT NULL,
                        PRIMARY KEY (user, repo_key)
                    );
                    CREATE INDEX IF NOT EXISTS idx_project_summaries_user
                        ON project_summaries(user, updated_at DESC);
                    """
                )
                cols = {r["name"] for r in conn.execute("PRAGMA table_info(agent_config)").fetchall()}
                if "auto_reply" not in cols:
                    conn.execute("ALTER TABLE agent_config ADD COLUMN auto_reply INTEGER NOT NULL DEFAULT 1")
                if "role" not in cols:
                    conn.execute("ALTER TABLE agent_config ADD COLUMN role TEXT NOT NULL DEFAULT ''")
                wcols = {r["name"] for r in conn.execute("PRAGMA table_info(agent_watches)").fetchall()}
                for cname, cdef in (
                    ("collab_id", "TEXT NOT NULL DEFAULT ''"),
                    ("collab_round", "INTEGER NOT NULL DEFAULT 1"),
                    ("source_thread_id", "TEXT NOT NULL DEFAULT ''"),
                    ("source_machine_id", "TEXT NOT NULL DEFAULT ''"),
                ):
                    if cname not in wcols:
                        conn.execute(f"ALTER TABLE agent_watches ADD COLUMN {cname} {cdef}")
                try:
                    os.chmod(self.path, 0o600)
                except OSError:
                    pass
                self._ready = True
            with conn:
                yield conn
        finally:
            conn.close()

    def get_config(self, user: str) -> dict:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM agent_config WHERE user=?", (user,)).fetchone()
            if not row:
                return {
                    "enabled": True,
                    "auto_reply": True,
                    "allow_new_thread": True,
                    "role": default_role_for(user),
                    "display_name": display_name_for(user),
                    "rules": "",
                    "updated_at": 0,
                }
            saved_role = (row["role"] if "role" in row.keys() else "") or ""
            return {
                "enabled": bool(row["enabled"]),
                "auto_reply": bool(row["auto_reply"]) if "auto_reply" in row.keys() else True,
                "allow_new_thread": bool(row["allow_new_thread"]),
                "role": saved_role or default_role_for(user),
                "display_name": display_name_for(user),
                "rules": row["rules"] or "",
                "updated_at": int(row["updated_at"] or 0),
            }

    def set_config(
        self,
        user: str,
        *,
        enabled: bool,
        auto_reply: bool = True,
        allow_new_thread: bool = True,
        role: str | None = None,
        rules: str = "",
    ) -> dict:
        clean_rules = (rules or "").strip()[:MAX_RULES_LEN]
        now = int(time.time())
        with self._lock, self._connect() as conn:
            cur_row = conn.execute("SELECT role FROM agent_config WHERE user=?", (user,)).fetchone()
            cur_role = (cur_row["role"] if cur_row and cur_row["role"] else default_role_for(user))
            clean_role = cur_role if role is None else (role or "").strip()[:MAX_ROLE_LEN]
            conn.execute(
                "INSERT INTO agent_config (user, enabled, auto_reply, allow_new_thread, role, rules, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(user) DO UPDATE SET enabled=excluded.enabled, "
                "auto_reply=excluded.auto_reply, allow_new_thread=excluded.allow_new_thread, "
                "role=excluded.role, rules=excluded.rules, updated_at=excluded.updated_at",
                (user, 1 if enabled else 0, 1 if auto_reply else 0, 1 if allow_new_thread else 0, clean_role, clean_rules, now),
            )
        return {
            "enabled": bool(enabled),
            "auto_reply": bool(auto_reply),
            "allow_new_thread": bool(allow_new_thread),
            "role": clean_role or default_role_for(user),
            "display_name": display_name_for(user),
            "rules": clean_rules,
            "updated_at": now,
        }

    def list_team_directory(self, known_users: dict[str, dict] | None = None) -> list[dict]:
        """Public team role directory (usernames + roles ONLY; never exposes private repos)."""
        users = sorted(known_users or _known_users())
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT user, role FROM agent_config").fetchall()
            saved = {r["user"]: (r["role"] or "") for r in rows}
        directory = []
        for u in users:
            role = saved.get(u) or default_role_for(u)
            directory.append({
                "user": u,
                "display_name": display_name_for(u),
                "role": role,
            })
        return directory

    def record_route(
        self,
        user: str,
        msg_id: str,
        from_user: str,
        action: str,
        *,
        machine_id: str = "",
        machine_label: str = "",
        project_id: str = "",
        project_name: str = "",
        thread_id: str = "",
        thread_title: str = "",
        provider: str = "",
        reason: str = "",
    ) -> dict:
        rec = {
            "id": uuid.uuid4().hex[:12],
            "user": user,
            "msg_id": msg_id,
            "from_user": from_user,
            "action": action,
            "machine_id": machine_id,
            "machine_label": machine_label,
            "project_id": project_id,
            "project_name": project_name,
            "thread_id": thread_id,
            "thread_title": thread_title,
            "provider": provider,
            "reason": (reason or "")[:200],
            "created_at": int(time.time()),
        }
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO agent_routes (id, user, msg_id, from_user, action, machine_id, machine_label, "
                "project_id, project_name, thread_id, thread_title, provider, reason, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    rec["id"], rec["user"], rec["msg_id"], rec["from_user"], rec["action"],
                    rec["machine_id"], rec["machine_label"], rec["project_id"], rec["project_name"],
                    rec["thread_id"], rec["thread_title"], rec["provider"], rec["reason"], rec["created_at"],
                ),
            )
            # Keep last 100 entries per user
            conn.execute(
                "DELETE FROM agent_routes WHERE user=? AND id NOT IN "
                "(SELECT id FROM agent_routes WHERE user=? ORDER BY created_at DESC LIMIT 100)",
                (user, user),
            )
        return rec

    def list_routes(self, user: str, limit: int = 20) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM agent_routes WHERE user=? ORDER BY created_at DESC LIMIT ?",
                (user, max(1, min(int(limit), 50))),
            ).fetchall()
            return [dict(r) for r in rows]

    def create_watch(
        self,
        *,
        user: str,
        msg_id: str,
        from_user: str,
        reply_to: str,
        machine_id: str,
        machine_label: str = "",
        project_id: str = "",
        project_name: str = "",
        thread_id: str = "",
        thread_title: str = "",
        provider: str = "",
        job_id: str = "",
        sent_text_prefix: str = "",
        prior_assistant_id: str = "",
        collab_id: str = "",
        collab_round: int = 1,
        source_thread_id: str = "",
        source_machine_id: str = "",
    ) -> dict:
        now = int(time.time())
        rec = {
            "id": uuid.uuid4().hex[:12],
            "user": user,
            "msg_id": msg_id,
            "from_user": from_user,
            "reply_to": reply_to,
            "machine_id": machine_id,
            "machine_label": machine_label,
            "project_id": project_id,
            "project_name": project_name,
            "thread_id": thread_id,
            "thread_title": thread_title,
            "provider": provider,
            "job_id": job_id,
            "sent_text_prefix": (sent_text_prefix or "")[:160],
            "prior_assistant_id": prior_assistant_id or "",
            "collab_id": collab_id or str(uuid.uuid4()),
            "collab_round": max(1, int(collab_round or 1)),
            "source_thread_id": source_thread_id or "",
            "source_machine_id": source_machine_id or "",
            "status": "watching",
            "retries": 0,
            "error": "",
            "reply_msg_id": "",
            "reply_preview": "",
            "created_at": now,
            "updated_at": now,
        }
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE agent_watches SET status='superseded', updated_at=? "
                "WHERE user=? AND msg_id=? AND status='watching'",
                (now, user, msg_id),
            )
            conn.execute(
                "INSERT INTO agent_watches (id, user, msg_id, from_user, reply_to, machine_id, machine_label, "
                "project_id, project_name, thread_id, thread_title, provider, job_id, sent_text_prefix, "
                "prior_assistant_id, collab_id, collab_round, source_thread_id, source_machine_id, "
                "status, retries, error, reply_msg_id, reply_preview, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    rec["id"], rec["user"], rec["msg_id"], rec["from_user"], rec["reply_to"],
                    rec["machine_id"], rec["machine_label"], rec["project_id"], rec["project_name"],
                    rec["thread_id"], rec["thread_title"], rec["provider"], rec["job_id"],
                    rec["sent_text_prefix"], rec["prior_assistant_id"],
                    rec["collab_id"], rec["collab_round"], rec["source_thread_id"], rec["source_machine_id"],
                    rec["status"], rec["retries"], rec["error"], rec["reply_msg_id"], rec["reply_preview"],
                    rec["created_at"], rec["updated_at"],
                ),
            )
            conn.execute(
                "DELETE FROM agent_watches WHERE status!='watching' AND id NOT IN "
                "(SELECT id FROM agent_watches WHERE status!='watching' ORDER BY updated_at DESC LIMIT 200)"
            )
        WATCH_WAKE.set()
        return rec

    def stop_collab(self, collab_id: str, stopped_by: str, reason: str = "") -> None:
        if not collab_id:
            return
        now = int(time.time())
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO stopped_collabs (collab_id, stopped_by, reason, stopped_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(collab_id) DO UPDATE SET stopped_by=excluded.stopped_by, "
                "reason=excluded.reason, stopped_at=excluded.stopped_at",
                (collab_id, stopped_by, (reason or "")[:200], now),
            )
            conn.execute(
                "UPDATE agent_watches SET status='stopped', updated_at=? "
                "WHERE collab_id=? AND status='watching'",
                (now, collab_id),
            )
            conn.execute(
                "DELETE FROM stopped_collabs WHERE collab_id NOT IN "
                "(SELECT collab_id FROM stopped_collabs ORDER BY stopped_at DESC LIMIT 500)"
            )

    def is_collab_stopped(self, collab_id: str) -> bool:
        if not collab_id:
            return False
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM stopped_collabs WHERE collab_id=?",
                (collab_id,),
            ).fetchone()
            return row is not None

    def list_active_watches(self) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM agent_watches WHERE status='watching' ORDER BY created_at ASC LIMIT 50"
            ).fetchall()
            return [dict(r) for r in rows]

    def update_watch(self, watch_id: str, **fields) -> None:
        allowed = {"thread_id", "status", "retries", "error", "reply_msg_id", "reply_preview"}
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return
        updates["updated_at"] = int(time.time())
        cols = ", ".join(f"{k}=?" for k in updates)
        vals = list(updates.values()) + [watch_id]
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE agent_watches SET {cols} WHERE id=?", vals)

    def cancel_watch_by_msg(self, user: str, msg_id: str) -> bool:
        now = int(time.time())
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE agent_watches SET status='cancelled', updated_at=? "
                "WHERE user=? AND msg_id=? AND status='watching'",
                (now, user, msg_id),
            )
            return cur.rowcount > 0

    def get_latest_watch(self, user: str, msg_id: str) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM agent_watches WHERE user=? AND msg_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (user, msg_id),
            ).fetchone()
            return dict(row) if row else None

    def list_summaries(self, user: str) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM project_summaries WHERE user=? ORDER BY project_name COLLATE NOCASE ASC",
                (user,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_summaries_map(self, user: str) -> dict[str, dict]:
        return {r["repo_key"]: r for r in self.list_summaries(user)}

    def upsert_summary(
        self,
        user: str,
        repo_key: str,
        *,
        machine_id: str = "",
        machine_label: str = "",
        project_name: str = "",
        root_path: str = "",
        summary: str = "",
        keywords: str = "",
        source_hash: str = "",
        manual: bool = False,
        overwrite_manual: bool = False,
    ) -> dict:
        now = int(time.time())
        clean_sum = (summary or "").strip()[:240]
        clean_kw = (keywords or "").strip()[:160]
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM project_summaries WHERE user=? AND repo_key=?",
                (user, repo_key),
            ).fetchone()
            if existing and existing["manual"] and not manual and not overwrite_manual:
                return dict(existing)
            conn.execute(
                "INSERT INTO project_summaries (user, repo_key, machine_id, machine_label, project_name, "
                "root_path, summary, keywords, source_hash, manual, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(user, repo_key) DO UPDATE SET "
                "machine_id=excluded.machine_id, machine_label=excluded.machine_label, "
                "project_name=excluded.project_name, root_path=excluded.root_path, "
                "summary=excluded.summary, keywords=excluded.keywords, "
                "source_hash=excluded.source_hash, manual=excluded.manual, updated_at=excluded.updated_at",
                (
                    user,
                    repo_key,
                    machine_id,
                    machine_label,
                    project_name,
                    root_path,
                    clean_sum,
                    clean_kw,
                    source_hash,
                    1 if manual else 0,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM project_summaries WHERE user=? AND repo_key=?",
                (user, repo_key),
            ).fetchone()
            return dict(row)


def _extract_json_obj(raw: str) -> dict:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE | re.DOTALL).strip()
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    match = re.search(r"\{[\s\S]*\}", text)
    if match:
        obj = json.loads(match.group(0))
        if isinstance(obj, dict):
            return obj
    raise ValueError("router returned non-JSON output")


def _call_llm_json(system_prompt: str, user_prompt: str, *, max_tokens: int = 500, timeout: int = 45, model_override: str | None = None) -> dict:
    cfg_path = Path(
        os.environ.get(
            "VOICEIDE_SUPER_AGENT_CONFIG",
            os.environ.get("VOICEIDE_REWRITE_CONFIG", "/etc/voiceide-rewrite.json"),
        )
    )
    config = json.loads(cfg_path.read_text(encoding="utf-8"))
    endpoint = config["endpoint"]
    if urlsplit(endpoint).scheme != "https":
        raise ValueError("invalid endpoint")
    key = Path(config["key_file"]).read_text(encoding="utf-8").strip()
    payload = {
        "model": model_override or config["model"],
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.1,
        "max_tokens": max_tokens,
    }
    request = urllib.request.Request(
        endpoint,
        json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        {"Content-Type": "application/json", "Authorization": "Bearer " + key},
    )

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            return None

    with urllib.request.build_opener(NoRedirect).open(request, timeout=timeout) as response:
        data = json.loads(response.read(400000))
    content = data["choices"][0]["message"]["content"]
    return _extract_json_obj(content)


def call_router_llm(user_prompt: str) -> dict:
    return _call_llm_json(ROUTER_PROMPT, user_prompt, max_tokens=400, timeout=35)


def call_summarizer_llm(user_prompt: str) -> dict:
    return _call_llm_json(SUMMARY_PROMPT, user_prompt, max_tokens=1600, timeout=55)


def _thread_activity_ts(thread: dict) -> float:
    for key in ("updated_at", "last_message_at", "created_at"):
        val = thread.get(key)
        if isinstance(val, (int, float)) and val > 0:
            return float(val)
    return 0.0


def _thread_is_running(thread: dict) -> bool:
    status = str(thread.get("status") or "").lower()
    phase = str(thread.get("runtime_phase") or "").lower()
    return status in ("running", "in_progress", "queued", "busy") or phase in ("running", "working", "streaming")


def _update_inbox_agent_state(
    user: str,
    msg_id: str,
    agent_info: dict,
    *,
    mark_read: bool = False,
    mark_unread: bool = False,
    merge: bool = False,
    expected_binding: dict | None = None,
) -> bool:
    with INBOX_STORE_LOCK:
        msgs = _load_inbox(user)
        changed = False
        for m in msgs:
            if m.get("id") == msg_id:
                current = m.get('agent') if isinstance(m.get('agent'), dict) else {}
                if expected_binding and any(current.get(key) and current[key] != value for key, value in expected_binding.items()):
                    return False
                if merge and isinstance(m.get("agent"), dict):
                    merged = dict(m["agent"])
                    merged.update(agent_info)
                    m["agent"] = merged
                else:
                    m["agent"] = agent_info
                if mark_read:
                    m["read"] = True
                elif mark_unread:
                    m["read"] = False
                changed = True
                break
        if changed:
            _save_inbox(user, msgs)
        return changed


def _repo_key_for(machine_id: str, project_name: str, root_path: str = "") -> str:
    root = (root_path or "").strip().rstrip("/\\").replace("\\", "/").lower()
    if root:
        return f"{machine_id}:root:{root}"
    return f"{machine_id}:name:{(project_name or '').strip().lower()}"


def _is_scratch_or_guest_project(pname: str, root_path: str = "", plain_chat: bool = False) -> bool:
    low = (pname or "").strip().lower()
    low_root = (root_path or "").strip().replace("\\", "/").lower()
    if plain_chat:
        return True
    if low.startswith("wa-team-") or "/wa-team-" in low_root:
        return True
    if low in (".workanywhere-chat", "普通对话", "桌面版对话") or low_root.endswith("/.workanywhere-chat"):
        return True
    return False


def _is_trivial_confirmation(msg: dict) -> bool:
    if msg.get('forward_package', {}).get('assets'):
        return False
    package = msg.get('forward_package') or {}
    if package.get('version') == 1 and package.get('messages'):
        texts = [(message.get('text') or '').strip() for message in package['messages'] if isinstance(message, dict)]
        note = (msg.get('note') or '').strip()
        if (len(texts) == len(package['messages']) and all(text and len(text) <= 20 and TRIVIAL_ACK_RE.fullmatch(text) for text in texts)
                and (msg.get('auto_reply') is True or not note or len(note) <= 20 and TRIVIAL_ACK_RE.fullmatch(note))):
            return True
    note = (msg.get("note") or "").strip()
    text = (msg.get("text") or "").strip()
    if not text and not note:
        return True
    # Only fast-path when BOTH text and note (if present) are short trivial confirmations
    if note and (len(note) > 20 or not TRIVIAL_ACK_RE.fullmatch(note)):
        return False
    if len(text) > 20:
        return False
    return bool(TRIVIAL_ACK_RE.fullmatch(text))


def collect_user_targets(
    user: str,
    *,
    lookup_workspace,
    workspace_machines_fn,
    bridge_request_fn,
    team_store,
    machine_names,
    archive_store,
) -> tuple[list[dict], list[dict]]:
    """Gather ONLY `user`'s own online repositories and threads (strict per-user isolation)."""
    entry = lookup_workspace(user)
    if not entry:
        return [], []
    own = workspace_machines_fn(entry)
    custom_names = machine_names.get(user) if machine_names else {}
    archived_keys = set(archive_store.get(user)) if archive_store else set()

    threads: list[dict] = []
    projects: list[dict] = []

    for m in own:
        m_info = {
            **m,
            "display_label": custom_names.get(m["id"], m["label"]),
            "shared_share": None,
        }
        code, data = bridge_request_fn("/projects", base=m["base"], token_file=m["token_file"])
        if code != 200 or not isinstance(data, dict) or not isinstance(data.get("projects"), list):
            continue
        orig_provider = data.get("provider") or "codex"
        hidden_t = team_store.host_hidden_thread_ids(user, m["id"]) if team_store else set()
        hidden_p = team_store.host_hidden_project_names(user, m["id"]) if team_store else set()

        for proj in data["projects"]:
            if not isinstance(proj, dict):
                continue
            pname = (proj.get("name") or "").strip()
            root_path = (proj.get("root") or "").strip()
            if team_store and team_store.is_hidden_host_project(pname, hidden_p):
                continue
            if pname.lower().startswith("wa-team-") or "/wa-team-" in root_path.replace("\\", "/").lower():
                continue

            p_prov = proj.get("provider") or (orig_provider if orig_provider != "multi" else "codex")
            pid = proj.get("id") or ""
            is_archived = (
                pid in archived_keys
                or f"{m['id']}:{pid}" in archived_keys
                or (root_path and f"folder:{root_path}" in archived_keys)
            )
            rkey = _repo_key_for(m["id"], pname or pid, root_path)

            own_threads = []
            for t in proj.get("threads") or []:
                if not isinstance(t, dict) or not t.get("id") or t["id"] in hidden_t:
                    continue
                t_obj = {
                    "machine": m_info,
                    "machine_id": m["id"],
                    "machine_label": m_info["display_label"],
                    "project_id": pid,
                    "project_name": "普通对话" if proj.get("plain_chat") else (pname or "未命名项目"),
                    "root_path": root_path,
                    "repo_key": rkey,
                    "thread_id": t["id"],
                    "title": (t.get("title") or "未命名会话")[:120],
                    "provider": t.get("provider") or p_prov,
                    "model": t.get("model") if isinstance(t.get("model"), str) else None,
                    "running": _thread_is_running(t),
                    "updated_at": _thread_activity_ts(t),
                    "archived": bool(is_archived),
                    "shared_share": None,
                }
                own_threads.append(t_obj)
                threads.append(t_obj)

            own_threads.sort(key=lambda x: -x["updated_at"])
            is_scratch = _is_scratch_or_guest_project(pname, root_path, bool(proj.get("plain_chat")))
            if pid and not is_archived and not is_scratch:
                projects.append({
                    "machine": m_info,
                    "machine_id": m["id"],
                    "machine_label": m_info["display_label"],
                    "project_id": pid,
                    "project_name": pname or "未命名项目",
                    "root_path": root_path,
                    "repo_key": rkey,
                    "provider": p_prov,
                    "recent_titles": [t["title"] for t in own_threads[:12]],
                    "sample_thread_id": own_threads[0]["thread_id"] if own_threads else "",
                    "thread_count": len(own_threads),
                    "latest_updated_at": own_threads[0]["updated_at"] if own_threads else 0.0,
                    "virtual_team": False,
                    "shared_share": None,
                })

    # Prioritize non-archived, most recently active threads
    threads.sort(key=lambda t: (0 if not t.get("archived") else 1, -t["updated_at"]))
    # Deduplicate projects by (machine_id, provider, project_id) and rank active repos first
    dedup_projects = []
    seen_p = set()
    for p in projects:
        key = (p["machine_id"], p["provider"], p["project_id"])
        if key not in seen_p:
            seen_p.add(key)
            dedup_projects.append(p)
    dedup_projects.sort(key=lambda p: (-p["latest_updated_at"], -p["thread_count"], p["project_name"].lower()))
    return threads[:MAX_CANDIDATE_THREADS], dedup_projects[:MAX_CANDIDATE_PROJECTS]


def _user_summary_lock(user: str) -> threading.Lock:
    with SUMMARY_LOCKS_GUARD:
        lock = SUMMARY_USER_LOCKS.get(user)
        if lock is None:
            lock = threading.Lock()
            SUMMARY_USER_LOCKS[user] = lock
        return lock


def _peek_repo_doc(machine: dict, thread_id: str, bridge_request_fn) -> str:
    if not thread_id:
        return ""
    for fname in REPO_DOC_CANDIDATES:
        code, data = bridge_request_fn(
            f"/threads/{thread_id}/file?{urlencode({'path': fname})}",
            base=machine["base"],
            token_file=machine["token_file"],
        )
        if code == 200 and isinstance(data, dict):
            txt = (data.get("text") or data.get("content") or "").strip()
            if txt:
                return f"[{fname}]\n{txt[:900]}"
    return ""


def _peek_latest_user_prompt(machine: dict, thread_id: str, bridge_request_fn) -> str:
    if not thread_id:
        return ""
    code, data = bridge_request_fn(
        f"/threads/{thread_id}?limit=4",
        base=machine["base"],
        token_file=machine["token_file"],
    )
    if code == 200 and isinstance(data, dict) and isinstance(data.get("messages"), list):
        for m in data["messages"]:
            if isinstance(m, dict) and m.get("role") == "user" and (m.get("text") or "").strip():
                return m["text"].strip()[:400]
    return ""


def refresh_user_project_summaries(
    user: str,
    *,
    store: SuperAgentStore,
    lookup_workspace,
    workspace_machines_fn,
    bridge_request_fn,
    team_store,
    machine_names,
    archive_store,
    projects: list[dict] | None = None,
    force: bool = False,
    summarizer_fn=None,
) -> list[dict]:
    """Generate/update cached repository summaries strictly for `user`'s own online projects."""
    summarizer = summarizer_fn or call_summarizer_llm
    with _user_summary_lock(user):
        if projects is None:
            _, projects = collect_user_targets(
                user,
                lookup_workspace=lookup_workspace,
                workspace_machines_fn=workspace_machines_fn,
                bridge_request_fn=bridge_request_fn,
                team_store=team_store,
                machine_names=machine_names,
                archive_store=archive_store,
            )

        # Group by logical repo_key (so e.g. same folder under codex & claude shares 1 summary)
        grouped: dict[str, dict] = {}
        for p in projects:
            rkey = p["repo_key"]
            g = grouped.get(rkey)
            if g is None:
                grouped[rkey] = {
                    "repo_key": rkey,
                    "machine": p["machine"],
                    "machine_id": p["machine_id"],
                    "machine_label": p["machine_label"],
                    "project_name": p["project_name"],
                    "root_path": p.get("root_path", ""),
                    "providers": [p["provider"]],
                    "titles": list(p.get("recent_titles") or []),
                    "sample_thread_id": p.get("sample_thread_id", ""),
                }
            else:
                if p["provider"] not in g["providers"]:
                    g["providers"].append(p["provider"])
                for t in p.get("recent_titles") or []:
                    if t not in g["titles"] and len(g["titles"]) < 14:
                        g["titles"].append(t)
                if not g["sample_thread_id"] and p.get("sample_thread_id"):
                    g["sample_thread_id"] = p["sample_thread_id"]

        existing = store.get_summaries_map(user)
        pending: list[dict] = []
        for rkey, g in grouped.items():
            cur = existing.get(rkey)
            if cur and cur.get("manual") and not force:
                continue
            sig_base = json.dumps(
                [g["project_name"], g["root_path"], g["titles"][:10]],
                ensure_ascii=False,
            )
            shash = hashlib.sha256(sig_base.encode("utf-8")).hexdigest()[:16]
            if cur and cur.get("summary") and cur.get("source_hash") == shash and not force:
                continue
            doc = _peek_repo_doc(g["machine"], g["sample_thread_id"], bridge_request_fn)
            if not doc and len(g["titles"]) < 3 and g["sample_thread_id"]:
                sample_q = _peek_latest_user_prompt(g["machine"], g["sample_thread_id"], bridge_request_fn)
                if sample_q:
                    doc = f"[最近提问]\n{sample_q}"
            g["doc_snippet"] = doc
            g["source_hash"] = shash
            pending.append(g)

        for start in range(0, len(pending), SUMMARY_BATCH_SIZE):
            batch = pending[start:start + SUMMARY_BATCH_SIZE]
            lines = [f"以下属于用户 {user} 自己的项目仓库："]
            for i, g in enumerate(batch, 1):
                lines.append(f"\n[{i}] 仓库名：{g['project_name']}")
                if g["root_path"]:
                    lines.append(f"路径：{g['root_path']}")
                lines.append(f"工具：{', '.join(g['providers'])} | 设备：{g['machine_label']}")
                if g["titles"]:
                    lines.append("最近会话标题：" + " / ".join(g["titles"][:10]))
                if g.get("doc_snippet"):
                    lines.append("仓库资料片段：\n" + g["doc_snippet"])
            try:
                parsed = summarizer("\n".join(lines))
            except Exception:
                parsed = {}

            for i, g in enumerate(batch, 1):
                entry = parsed.get(str(i)) if isinstance(parsed, dict) else None
                if isinstance(entry, dict) and (entry.get("summary") or "").strip():
                    summary_text = str(entry.get("summary")).strip()
                    kw_text = str(entry.get("keywords") or "").strip()
                else:
                    # Deterministic fallback if LLM batch missed an item
                    if g["titles"]:
                        summary_text = f"{g['project_name']} 仓库，近期涉及：" + "、".join(g["titles"][:3])
                    else:
                        summary_text = f"{g['project_name']} 项目仓库"
                    kw_text = g["project_name"]
                store.upsert_summary(
                    user,
                    g["repo_key"],
                    machine_id=g["machine_id"],
                    machine_label=g["machine_label"],
                    project_name=g["project_name"],
                    root_path=g["root_path"],
                    summary=summary_text,
                    keywords=kw_text,
                    source_hash=g["source_hash"],
                    manual=False,
                    overwrite_manual=False,
                )

        return store.list_summaries(user)


def prewarm_all_user_summaries(
    *,
    store: SuperAgentStore,
    lookup_workspace,
    workspace_machines_fn,
    bridge_request_fn,
    team_store,
    machine_names,
    archive_store,
) -> None:
    """Background startup pre-warmer: generate missing repo summaries per user, strictly isolated."""
    def _run():
        time.sleep(3.0)
        for user in sorted(_known_users()):
            try:
                cfg = store.get_config(user)
                if not cfg.get("enabled", True):
                    continue
                refresh_user_project_summaries(
                    user,
                    store=store,
                    lookup_workspace=lookup_workspace,
                    workspace_machines_fn=workspace_machines_fn,
                    bridge_request_fn=bridge_request_fn,
                    team_store=team_store,
                    machine_names=machine_names,
                    archive_store=archive_store,
                    force=False,
                )
            except Exception:
                pass

    threading.Thread(target=_run, name="super-agent-prewarm", daemon=True).start()


def _build_router_prompt(
    msg: dict,
    config: dict,
    threads: list[dict],
    projects: list[dict],
    teammates: list[str] | None = None,
    summaries_map: dict[str, dict] | None = None,
    team_directory: list[dict] | None = None,
    user: str = "",
) -> str:
    smap = summaries_map or {}
    c_round = max(1, int(msg.get("collab_round") or 1))
    is_auto = bool(msg.get("auto_reply"))
    is_self = bool(msg.get("self_request"))
    lines = []
    if user:
        dname = config.get("display_name") or display_name_for(user)
        u_label = f"{user}（{dname}）" if dname else user
        lines.append(f"【当前用户自身角色】{u_label}：{config.get('role') or '团队成员'}")
    if team_directory:
        lines.append("【团队角色分工】")
        for td in team_directory:
            dn = f"（{td['display_name']}）" if td.get("display_name") else ""
            rl = td.get("role") or "团队成员"
            lines.append(f"- {td['user']}{dn}：{rl}")
        lines.append("")
    lines.extend([
        "【收到待处理消息】",
        f"- 发送人：{msg.get('from', '')}",
        f"- is_self_request：{'true（本用户直接向自己的 小助理 提需求）' if is_self else 'false'}",
        f"- is_auto_reply：{'true（对方 Agent 执行完成后的协作回复）' if is_auto else 'false'}",
        f"- 当前协作轮次：第 {c_round} 轮",
    ])
    if msg.get("source_title"):
        lines.append(f"- 来源会话：{msg['source_title']}")
    if msg.get("note"):
        lines.append(f"- 附言：{msg['note']}")
    body = (msg.get("text") or "").strip()
    if len(body) > 3000:
        body = body[:3000] + "\n…（已截断）"
    lines.append(f"- 正文内容：\n{body}")
    package = msg.get('forward_package') or {}
    if package.get('version') == 1:
        lines.append('【完整消息包附件（选择目标后由服务器交付，不要猜测或读取源机器路径）】')
        for asset in package.get('assets', []):
            lines.append(json.dumps({key: asset.get(key) for key in ('id', 'name', 'kind', 'size', 'mime_type')}, ensure_ascii=False))
    lines.append("")
    lines.append(f"【allow_new_thread】{'true' if config.get('allow_new_thread', True) else 'false'}")
    if teammates:
        lines.append(f"【可转发队友列表】{', '.join(teammates)}")
    if config.get("rules"):
        lines.append(f"【用户自定义路由与转发偏好】\n{config['rules']}")

    # Highlight the original thread that initiated/participated in this collab chain
    ret_tid = (msg.get("return_thread_id") or "").strip()
    preferred_idx = next((i for i, t in enumerate(threads, 1) if t.get("thread_id") == ret_tid), 0) if ret_tid else 0
    if preferred_idx:
        lines.append(
            f"【优先续接的原会话编号】第 {preferred_idx} 号会话"
            "（本协作链原先在我方该会话中讨论；若还需继续迭代同一问题，强烈优先路由回该会话）"
        )

    lines.append("")
    lines.append("【用户自己的项目仓库摘要与新建候选（1..M；0 仅用于非项目通用问答）】")
    if projects:
        for i, p in enumerate(projects, 1):
            s = smap.get(p.get("repo_key") or "") or {}
            sum_txt = (s.get("summary") or "").strip()
            kw_txt = (s.get("keywords") or "").strip()
            parts = [f"{i}. [{p['provider']}] 仓库={p['project_name']}", f"设备={p['machine_label']}"]
            if sum_txt:
                parts.append(f"摘要={sum_txt}")
            if kw_txt:
                parts.append(f"关键词={kw_txt}")
            lines.append(" | ".join(parts))
    else:
        lines.append("（暂无在线项目仓库，仅支持 0: 普通对话）")
    lines.append("")
    lines.append("【候选已有活跃会话（按最近活跃排序，1..N）】")
    if threads:
        for i, t in enumerate(threads, 1):
            st = "运行中" if t.get("running") else "空闲"
            pref = " ★原协作会话" if i == preferred_idx else ""
            lines.append(
                f"{i}. [{t['provider']}] 仓库={t['project_name']} | 会话={t['title']} | 设备={t['machine_label']} | 状态={st}{pref}"
            )
    else:
        lines.append("（暂无在线已有会话）")
    return "\n".join(lines)


def _format_forwarded_text(msg: dict) -> str:
    from_user = msg.get("from") or "队友"
    note = (msg.get("note") or "").strip()
    text = (msg.get("text") or "").strip()
    c_round = max(1, int(msg.get("collab_round") or 1))
    if msg.get("auto_reply") or c_round > 1:
        tag = f"【来自 {from_user} 的协作回复 · 第 {c_round} 轮】"
        header = f"{tag}{note}\n\n" if note else f"{tag}\n"
        footer = "\n\n（注：此消息由 小助理 自动跨仓协作流转。如果你能自主解决请直接完成并给出清晰结果；若已彻底解决请明确写出最终结论；若遇到必须由人类拍板或补充权限/凭据的阻塞项，请明确说明需要人类处理什么。）"
        return header + text + footer
    header = f"【来自 {from_user} 的转发】{note}\n\n" if note else f"【来自 {from_user} 的转发】\n"
    return header + text


def _resolve_machine_endpoint(
    user: str,
    machine_id: str,
    *,
    lookup_workspace,
    workspace_machines_fn,
    team_store,
) -> dict | None:
    entry = lookup_workspace(user)
    if entry:
        for m in workspace_machines_fn(entry):
            if m["id"] == machine_id:
                return m
    return None


def _latest_assistant_id(messages: list[dict]) -> str:
    for m in reversed(messages or []):
        if isinstance(m, dict) and m.get("role") == "assistant" and (m.get("text") or "").strip():
            return str(m.get("id") or "")
    return ""


def _extract_completed_reply(
    messages: list[dict],
    *,
    sent_text_prefix: str = "",
    prior_assistant_id: str = "",
    fallback_final_message: str = "",
) -> str:
    """Extract the final assistant reply produced after our forwarded user prompt."""
    msgs = [m for m in (messages or []) if isinstance(m, dict)]
    prefix = (sent_text_prefix or "").strip()

    # 1. Try locating the exact forwarded user message in chronological history
    anchor_idx = -1
    if prefix:
        probe = prefix[:80]
        for i in range(len(msgs) - 1, -1, -1):
            if msgs[i].get("role") == "user" and probe in (msgs[i].get("text") or ""):
                anchor_idx = i
                break

    slice_msgs = msgs[anchor_idx + 1:] if anchor_idx >= 0 else msgs
    assistants = [
        m for m in slice_msgs
        if m.get("role") == "assistant" and (m.get("text") or "").strip()
    ]

    if anchor_idx >= 0 and assistants:
        finals = [m for m in assistants if m.get("phase") == "final_answer"]
        chosen = finals[-1] if finals else assistants[-1]
        return (chosen.get("text") or "").strip()

    # 2. If anchor wasn't found in history, check for a newer assistant message after prior_assistant_id
    if prior_assistant_id:
        prior_idx = -1
        for i, m in enumerate(msgs):
            if str(m.get("id") or "") == prior_assistant_id:
                prior_idx = i
        if prior_idx >= 0:
            newer = [
                m for m in msgs[prior_idx + 1:]
                if m.get("role") == "assistant" and (m.get("text") or "").strip()
            ]
            if newer:
                finals = [m for m in newer if m.get("phase") == "final_answer"]
                chosen = finals[-1] if finals else newer[-1]
                return (chosen.get("text") or "").strip()
    elif anchor_idx < 0 and not prior_assistant_id and assistants:
        # New thread (no prior assistant message): take latest assistant reply
        finals = [m for m in assistants if m.get("phase") == "final_answer"]
        chosen = finals[-1] if finals else assistants[-1]
        return (chosen.get("text") or "").strip()

    # 3. Fallback to bridge job's final_message
    return (fallback_final_message or "").strip()


def _deliver_auto_reply(watch: dict, reply_text: str, *, thread_id: str = "") -> dict:
    proj = watch.get("project_name") or ""
    title = watch.get("thread_title") or ""
    src = " · ".join(p for p in (proj, title) if p) or "小助理"
    next_round = max(1, int(watch.get("collab_round") or 1)) + 1
    note = f"小助理 完成后自动转发 · 第 {next_round} 轮（{src}）"
    return deliver_inbox_message(
        watch["user"],
        watch["reply_to"],
        reply_text,
        note=note,
        source_title=src,
        auto_reply=True,
        reply_to_msg_id=watch["msg_id"],
        collab_id=watch.get("collab_id") or "",
        collab_round=next_round,
        source_thread_id=thread_id or watch.get("thread_id") or "",
        source_machine_id=watch.get("machine_id") or "",
        return_thread_id=watch.get("source_thread_id") or "",
        return_machine_id=watch.get("source_machine_id") or "",
    )


def _notify_peer_human_needed(from_user: str, to_user: str, reason: str, *, collab_id: str = "", collab_round: int = 1) -> None:
    if not to_user or to_user == from_user or to_user not in _known_users():
        return
    deliver_inbox_message(
        from_user,
        to_user,
        f"⚠️ {from_user} 的 小助理 已暂停自动协作（第 {collab_round} 轮），遇到无法自主解决的情况，需要人类处理：\n\n{reason}",
        note="需要人类介入处理 · 已停止自动迭代",
        source_title="小助理 人工介入提醒",
        auto_reply=True,
        human_notice=True,
        collab_id=collab_id,
        collab_round=collab_round,
    )


def poll_watch_once(
    watch: dict,
    *,
    store: SuperAgentStore,
    lookup_workspace,
    workspace_machines_fn,
    bridge_request_fn,
    team_store,
    machine_names=None,
    archive_store=None,
    spawn_route_fn=None,
    reply_package_fn=None,
    package_dispatch_fn=None,
) -> str:
    """Poll one active watch once; forward completed reply to teammate and continue autonomous loop if enabled."""
    watch_id = watch["id"]
    user = watch["user"]
    msg_id = watch["msg_id"]
    collab_id = watch.get("collab_id") or ""
    collab_round = max(1, int(watch.get("collab_round") or 1))
    now = int(time.time())

    def finish_reply(delivered, reply_text, thread_id):
        preview = re.sub(r"\s+", " ", reply_text).strip()[:160]
        store.update_watch(
            watch_id,
            thread_id=thread_id,
            status="replied",
            reply_msg_id=delivered["id"],
            reply_preview=preview,
        )
        _update_inbox_agent_state(
            user,
            msg_id,
            {
                "thread_id": thread_id,
                "reply_status": "sent",
                "reply_to": reply_to,
                "reply_msg_id": delivered["id"],
                "reply_preview": preview,
                "reply_at": now,
                "reply_error": "",
                "updated_at": now,
            },
            merge=True,
        )

        # Trigger peer's 小助理 so both Agents can autonomously iterate until concluded or need_human!
        peer_cfg = store.get_config(reply_to)
        if (
            not delivered.get("deleted")
            and peer_cfg.get("enabled", True)
            and not (collab_id and store.is_collab_stopped(collab_id))
            and delivered.get("collab_round", 1) <= MAX_COLLAB_ROUNDS
        ):
            if callable(spawn_route_fn):
                spawn_route_fn(reply_to, dict(delivered))
            else:
                def _continue_peer():
                    try:
                        route_inbox_message(
                            reply_to,
                            dict(delivered),
                            store=store,
                            lookup_workspace=lookup_workspace,
                            workspace_machines_fn=workspace_machines_fn,
                            bridge_request_fn=bridge_request_fn,
                            team_store=team_store,
                            machine_names=machine_names,
                            archive_store=archive_store,
                            package_dispatch_fn=package_dispatch_fn,
                        )
                    except Exception:
                        pass
                threading.Thread(target=_continue_peer, daemon=True).start()

        return "replied"

    def try_package(messages, job=None, *, resume=False, actual_thread=None):
        from forward_store import ForwardError
        current = {**watch, 'thread_id': actual_thread or watch.get('thread_id') or ''}
        try:
            delivered = reply_package_fn(current, messages, job, resume_only=resume)
        except (ForwardError, OSError, sqlite3.Error) as error:
            retries = int(watch.get('retries') or 0) + 1
            retryable = (isinstance(error, (OSError, sqlite3.Error)) or getattr(error, 'status', 503) in (409, 500, 502, 503)) and retries <= 20
            reason = ('完整回复尚未确认，保留同一操作继续核对；未仅发送正文' if retryable else
                      '回复附件或权限/桥接暂不支持完整转发，请在原会话确认后重试；未仅发送正文')
            if getattr(error, 'status', None) == 428: reason = str(error)
            store.update_watch(watch_id, status='watching' if retryable else 'failed', retries=retries, error=reason)
            _update_inbox_agent_state(user, msg_id,
                {'reply_status': 'watching' if retryable else 'failed', 'reply_error': reason, 'updated_at': now,
                 **({} if retryable else {'status': 'need_human'})}, merge=True, mark_unread=not retryable)
            return 'watching' if retryable else 'failed'
        if delivered is None: return None
        text = '\n\n'.join(message.get('text', '') for message in delivered.get('forward_package', {}).get('messages', []))
        return finish_reply(delivered, text, delivered.get('source_thread_id') or current['thread_id'])

    if collab_id and store.is_collab_stopped(collab_id):
        store.update_watch(watch_id, status="stopped")
        _update_inbox_agent_state(
            user,
            msg_id,
            {"reply_status": "cancelled", "reply_error": "", "updated_at": now},
            merge=True,
        )
        return "stopped"

    if now - int(watch.get("created_at") or now) > WATCH_TTL_SECONDS:
        store.update_watch(watch_id, status="timeout", error="等待执行超时")
        _update_inbox_agent_state(
            user,
            msg_id,
            {"status": "need_human", "reply_status": "timeout", "reply_error": "等待任务完成超时，需要人类介入查看", "updated_at": now},
            mark_unread=True,
            merge=True,
        )
        _notify_peer_human_needed(user, watch.get("reply_to") or "", "目标会话等待完成超时", collab_id=collab_id, collab_round=collab_round)
        return "timeout"

    known = _known_users()
    reply_to = watch.get("reply_to") or ""
    if not reply_to or reply_to not in known or reply_to == user:
        store.update_watch(watch_id, status="failed", error="目标转发用户无效")
        _update_inbox_agent_state(
            user,
            msg_id,
            {"reply_status": "failed", "reply_error": "目标转发用户无效", "updated_at": now},
            mark_unread=True,
            merge=True,
        )
        return "failed"

    prior_retries = int(watch.get("retries") or 0)
    if prior_retries > 0:
        backoff = min(60, 3 * (2 ** min(prior_retries - 1, 5)))
        last_upd = int(watch.get("updated_at") or 0)
        if last_upd and now - last_upd < backoff:
            return "watching"
    if reply_package_fn is not None:
        resumed = try_package([], resume=True)
        if resumed is not None: return resumed

    resolver = getattr(reply_package_fn, 'machine', None)
    if callable(resolver):
        from forward_store import ForwardError
        try: m = resolver(watch)
        except ForwardError as error:
            pending = bool(getattr(error, 'retryable', False)) or error.status in (500, 502, 503, 504)
            state = 'watching' if pending else 'failed'
            reason = '回复源机器暂不可用，保留原操作等待恢复' if pending else '回复源机器/会话授权已变化，未读取或转发其他内容'
            store.update_watch(watch_id, status=state, error=reason)
            _update_inbox_agent_state(user, msg_id, {'reply_status': state,
                **({} if pending else {'status': 'need_human'}),
                'reply_error': reason, 'updated_at': now}, merge=True, mark_unread=not pending)
            return state
    else:
        m = _resolve_machine_endpoint(
            user, watch["machine_id"], lookup_workspace=lookup_workspace,
            workspace_machines_fn=workspace_machines_fn, team_store=team_store)

    if not m:
        return "watching"

    job_id = watch.get("job_id") or ""
    thread_id = watch.get("thread_id") or ""
    job_status = ""
    fallback_final = ""
    job_error = ""
    job_record = {}

    if job_id:
        code, jdata = bridge_request_fn(f"/jobs/{job_id}?after=0", base=m["base"], token_file=m["token_file"])
        if code == 200 and isinstance(jdata, dict):
            job_record = jdata
            job_status = str(jdata.get("status") or "").lower()
            fallback_final = str(jdata.get("final_message") or "")
            job_error = str(jdata.get("error") or "")
            jtid = str(jdata.get("thread_id") or "")
            if jtid and callable(resolver):
                try: m = resolver({**watch, 'thread_id': jtid}, job=jdata)
                except ForwardError as error:
                    pending = bool(getattr(error, 'retryable', False)) or error.status in (500, 502, 503, 504)
                    state = 'watching' if pending else 'failed'
                    reason = '任务返回的回复会话授权尚未确认，未读取其他会话'
                    store.update_watch(watch_id, status=state, error=reason)
                    _update_inbox_agent_state(user, msg_id, {'reply_status': state,
                        **({} if pending else {'status': 'need_human'}),
                        'reply_error': reason, 'updated_at': now}, merge=True, mark_unread=not pending)
                    return state
            if jtid and jtid != thread_id:
                thread_id = jtid
                store.update_watch(watch_id, thread_id=thread_id)
                _update_inbox_agent_state(user, msg_id, {"thread_id": thread_id, "updated_at": now}, merge=True)
            if job_status in ("waiting", "queued", "running", ""):
                return "watching"
        elif code == 404:
            job_status = "missing"
        else:
            return "watching"
    else:
        job_status = "missing"

    if job_status in ("failed", "cancelled"):
        err_msg = job_error or ("任务已取消" if job_status == "cancelled" else "目标会话执行失败")
        store.update_watch(watch_id, status="failed", error=err_msg[:200])
        _update_inbox_agent_state(
            user,
            msg_id,
            {"status": "need_human", "reply_status": "failed", "reply_error": err_msg[:180], "updated_at": now},
            mark_unread=True,
            merge=True,
        )
        _notify_peer_human_needed(user, reply_to, f"目标会话执行失败：{err_msg[:140]}", collab_id=collab_id, collab_round=collab_round)
        return "failed"

    history_msgs: list[dict] = []
    if thread_id:
        hcode, hdata = bridge_request_fn(f"/threads/{thread_id}?limit=20", base=m["base"], token_file=m["token_file"])
        if hcode == 200 and isinstance(hdata, dict) and isinstance(hdata.get("messages"), list):
            history_msgs = hdata["messages"]

    if reply_package_fn is not None:
        return try_package(history_msgs, job_record, actual_thread=thread_id)

    reply_text = _extract_completed_reply(
        history_msgs,
        sent_text_prefix=watch.get("sent_text_prefix") or "",
        prior_assistant_id=watch.get("prior_assistant_id") or "",
        fallback_final_message=fallback_final,
    )

    if not reply_text:
        retries = int(watch.get("retries") or 0)
        if job_status in ("completed", "delivered") and retries < 2:
            store.update_watch(watch_id, retries=retries + 1)
            return "watching"
        err_msg = "未提取到回复内容，请打开会话确认后手动转发" if job_status != "missing" else "任务状态已失效，请打开会话确认后手动转发"
        store.update_watch(watch_id, status="failed", error=err_msg)
        _update_inbox_agent_state(
            user,
            msg_id,
            {"status": "need_human", "reply_status": "failed", "reply_error": err_msg, "updated_at": now},
            mark_unread=True,
            merge=True,
        )
        _notify_peer_human_needed(user, reply_to, err_msg, collab_id=collab_id, collab_round=collab_round)
        return "failed"

    delivered = _deliver_auto_reply(watch, reply_text, thread_id=thread_id)
    return finish_reply(delivered, reply_text, thread_id)


_WATCHER_STARTED = False
_WATCHER_LOCK = threading.Lock()
_ROUTE_INFLIGHT_LOCK = threading.Lock()
_ROUTE_INFLIGHT: set[tuple[str, str]] = set()


def start_watch_loop(
    *,
    store: SuperAgentStore,
    lookup_workspace,
    workspace_machines_fn,
    bridge_request_fn,
    team_store,
    machine_names=None,
    archive_store=None,
    reply_package_fn=None,
    package_dispatch_fn=None,
    spawn_route_fn=None,
) -> None:
    """Start the singleton background watcher daemon for pending 小助理 auto-forwards."""
    global _WATCHER_STARTED
    with _WATCHER_LOCK:
        if _WATCHER_STARTED:
            return
        _WATCHER_STARTED = True

    def _loop():
        while True:
            try:
                watches = store.list_active_watches()
                for w in watches:
                    try:
                        poll_watch_once(
                            w,
                            store=store,
                            lookup_workspace=lookup_workspace,
                            workspace_machines_fn=workspace_machines_fn,
                            bridge_request_fn=bridge_request_fn,
                            team_store=team_store,
                            machine_names=machine_names,
                            archive_store=archive_store,
                            reply_package_fn=reply_package_fn,
                            package_dispatch_fn=package_dispatch_fn,
                            spawn_route_fn=spawn_route_fn,
                        )
                    except Exception:
                        pass
                wait_s = WATCH_POLL_INTERVAL if watches else WATCH_IDLE_INTERVAL
            except Exception:
                wait_s = WATCH_IDLE_INTERVAL
            WATCH_WAKE.wait(timeout=wait_s)
            WATCH_WAKE.clear()

    threading.Thread(target=_loop, name="super-agent-watcher", daemon=True).start()


def forward_latest_reply_for_msg(
    user: str, msg_id: str, *, to_user: str = '', request_id=None, repeat_of=None,
    store: SuperAgentStore, lookup_workspace, workspace_machines_fn, bridge_request_fn,
    team_store, reply_package_fn=None, forward_store=None,
) -> tuple[int, dict]:
    from forward_manual_reply import send
    return send(user, msg_id, to_user=to_user, request_id=request_id, repeat_of=repeat_of,
                store=store, bridge_request_fn=bridge_request_fn,
                reply_package_fn=reply_package_fn, forward_store=forward_store)


def route_inbox_message(
    user: str,
    msg: dict,
    *,
    store: SuperAgentStore,
    lookup_workspace,
    workspace_machines_fn,
    bridge_request_fn,
    team_store,
    machine_names,
    archive_store,
    router_fn=None,
    package_dispatch_fn=None,
) -> dict:
    """Run 小助理 routing & dispatch for one inbox message. Safe to run in background."""
    package = msg.get('forward_package', {}).get('version') == 1
    if (package or msg.get('forward_package', {}).get('assets')) and package_dispatch_fn is None:
        info = {'status': 'need_human', 'reason': '此消息包含附件；完整附件交付接口尚未就绪，未进行纯文字分派',
                'updated_at': int(time.time())}
        _update_inbox_agent_state(user, msg.get('id') or '', info)
        return info
    router = router_fn or call_router_llm
    msg_id = msg.get("id") or ""
    from_user = msg.get("from") or ""
    collab_id = str(msg.get("collab_id") or "") or (str(uuid.uuid5(uuid.NAMESPACE_URL, 'forward:' + user + ':' + msg_id)) if package else str(uuid.uuid4()))
    collab_round = max(1, int(msg.get("collab_round") or 1))
    src_tid = str(msg.get("source_thread_id") or "")
    src_mid = str(msg.get("source_machine_id") or "")
    config = store.get_config(user)
    now = int(time.time())
    _update_inbox_agent_state(
        user,
        msg_id,
        {"status": "routing", "collab_id": collab_id, "collab_round": collab_round, "updated_at": now},
    )

    def finish(
        action: str,
        reason: str,
        *,
        target: dict | None = None,
        tid: str = "",
        job_id: str = "",
        reply_to: str = "",
        sent_text_prefix: str = "",
        prior_assistant_id: str = "",
        mark_read: bool = False,
        mark_unread: bool = False,
    ) -> dict:
        t = target or {}
        final_tid = tid or t.get("thread_id", "")
        final_title = t.get("title") or ("新会话" if action == "new_thread" else "")
        info = {
            "status": action,
            "collab_id": collab_id,
            "collab_round": collab_round,
            "machine_id": t.get("machine_id", ""),
            "machine_label": t.get("machine_label", ""),
            "project_id": t.get("project_id", ""),
            "project_name": t.get("project_name", ""),
            "thread_id": final_tid,
            "thread_title": final_title,
            "provider": t.get("provider", ""),
            "job_id": job_id,
            "reason": reason,
            "updated_at": int(time.time()),
        }
        # Start completion watch to auto-forward the final reply back to teammate (and continue multi-round collab)
        should_watch = (
            action in ("routed", "new_thread")
            and bool(config.get("auto_reply", True))
            and not msg.get("human_notice")
            and not store.is_collab_stopped(collab_id)
            and collab_round < MAX_COLLAB_ROUNDS
            and bool(reply_to)
            and reply_to != user
            and bool(info["machine_id"])
            and bool(job_id or final_tid)
        )
        previous_watch = store.get_latest_watch(user, msg_id) if package and job_id else None
        if should_watch and previous_watch and previous_watch.get('job_id') == job_id:
            info['reply_status'] = {'replied': 'sent', 'stopped': 'cancelled', 'superseded': 'cancelled'}.get(
                previous_watch['status'], previous_watch['status'])
            info['reply_to'] = previous_watch['reply_to']
            info['watch_id'] = previous_watch['id']
            info['reply_preview'] = previous_watch.get('reply_preview', '')
            info['reply_error'] = previous_watch.get('error', '')
        elif should_watch:
            watch = store.create_watch(
                user=user,
                msg_id=msg_id,
                from_user=from_user,
                reply_to=reply_to,
                machine_id=info["machine_id"],
                machine_label=info["machine_label"],
                project_id=info["project_id"],
                project_name=info["project_name"],
                thread_id=final_tid,
                thread_title=final_title,
                provider=info["provider"],
                job_id=job_id,
                sent_text_prefix=sent_text_prefix,
                prior_assistant_id=prior_assistant_id,
                collab_id=collab_id,
                collab_round=collab_round,
                source_thread_id=src_tid,
                source_machine_id=src_mid,
            )
            info["reply_status"] = "watching"
            info["reply_to"] = reply_to
            info["watch_id"] = watch["id"]
        elif action in ("routed", "new_thread") and reply_to and reply_to != user:
            info["reply_status"] = "off"
            info["reply_to"] = reply_to

        _update_inbox_agent_state(user, msg_id, info, mark_read=mark_read, mark_unread=mark_unread)
        store.record_route(
            user,
            msg_id,
            from_user,
            action,
            machine_id=info["machine_id"],
            machine_label=info["machine_label"],
            project_id=info["project_id"],
            project_name=info["project_name"],
            thread_id=info["thread_id"],
            thread_title=info["thread_title"],
            provider=info["provider"],
            reason=reason,
        )
        return info

    def package_finish(target=None, kind=None):
        try:
            delivered = package_dispatch_fn(user, msg, target, kind)
        except Exception:
            # Never fall through to the legacy text-only bridge endpoints.
            return finish('held', '完整消息包交付尚未确认，请在收件箱核对回执后重试', target=target, mark_unread=True)
        if delivered is None: return None
        data, chosen = delivered['result'], delivered['target']
        return finish(delivered['action'], '完整消息包已由目标接收', target=chosen,
                      tid=data.get('thread_id') or chosen.get('thread_id', ''), job_id=data.get('job_id', ''),
                      reply_to=from_user if from_user in _known_users() and from_user != user else '',
                      sent_text_prefix=_format_forwarded_text(msg)[:160],
                      prior_assistant_id=chosen.get('prior_assistant_id', ''), mark_read=True)

    acquired = ROUTER_SLOTS.acquire(timeout=20)
    if not acquired:
        return finish("held", "托管队列繁忙，已保留在收件箱待手动处理")

    try:
        # 0. Stop immediately if collaboration was manually halted or pure notice
        if msg.get("human_notice"):
            return finish("need_human", "对方协作已暂停，需要人类介入处理", mark_unread=True)
        if store.is_collab_stopped(collab_id):
            return finish("no_action", "该协作已手动停止迭代")
        if collab_round > MAX_COLLAB_ROUNDS:
            store.stop_collab(collab_id, user, reason="达到安全轮次上限")
            _notify_peer_human_needed(user, from_user, f"已连续迭代 {MAX_COLLAB_ROUNDS} 轮仍未收敛，请人类介入查看", collab_id=collab_id, collab_round=collab_round)
            return finish("need_human", f"已迭代 {MAX_COLLAB_ROUNDS} 轮未收敛，需要人类介入处理", mark_unread=True)

        if package:
            resumed = package_finish()
            if resumed is not None: return resumed

        # 0b. Zero-token fast path for pure confirmation / acknowledgement messages
        if _is_trivial_confirmation(msg):
            return finish("no_action", "确认/知会类消息，无需转发执行")

        threads, projects = collect_user_targets(
            user,
            lookup_workspace=lookup_workspace,
            workspace_machines_fn=workspace_machines_fn,
            bridge_request_fn=bridge_request_fn,
            team_store=team_store,
            machine_names=machine_names,
            archive_store=archive_store,
        )
        if not threads and not projects and not msg.get("self_request"):
            entry = lookup_workspace(user)
            own = workspace_machines_fn(entry) if entry else []
            if not own:
                if collab_round > 1:
                    _notify_peer_human_needed(user, from_user, f"{user} 当前无在线设备，无法继续自动迭代", collab_id=collab_id, collab_round=collab_round)
                return finish("need_human", "当前无在线设备，需要人类介入处理", mark_unread=True)

        # Ensure every online own repository has a cached summary for this user
        summaries_map = store.get_summaries_map(user)
        if projects and any(p["repo_key"] not in summaries_map for p in projects):
            try:
                refresh_user_project_summaries(
                    user,
                    store=store,
                    lookup_workspace=lookup_workspace,
                    workspace_machines_fn=workspace_machines_fn,
                    bridge_request_fn=bridge_request_fn,
                    team_store=team_store,
                    machine_names=machine_names,
                    archive_store=archive_store,
                    projects=projects,
                    force=False,
                )
                summaries_map = store.get_summaries_map(user)
            except Exception:
                pass

        known_users = _known_users()
        teammates = [u for u in sorted(known_users) if u != user]
        team_dir = store.list_team_directory(known_users)
        prompt = _build_router_prompt(
            msg,
            config,
            threads,
            projects,
            teammates=teammates,
            summaries_map=summaries_map,
            team_directory=team_dir,
            user=user,
        )
        try:
            decision = router(prompt)
        except Exception:
            return finish("failed", "小助理 模型暂不可用，已保留在收件箱", mark_unread=True)

        action = str(decision.get("action") or "hold").strip().lower()
        reason = str(decision.get("reason") or "").strip()[:120] or "智能匹配目标会话"
        if action in ("concluded", "resolved", "done", "complete", "completed"):
            store.stop_collab(collab_id, user, reason=reason or "已得出最终结论")
            return finish("concluded", reason or "协作已得出最终结论，自动停止迭代", mark_unread=True)
        if action in ("no_action", "ack", "ignore", "none"):
            return finish("no_action", reason or "确认/知会类消息，无需转发执行")
        if action == "delegate_peer":
            if package:
                return finish("held", "跨用户转交尚未支持完整消息包，已保留原文与附件，请在收件箱选择目标执行", mark_unread=True)
            peer = str(decision.get("delegate_to") or "").strip()
            if peer and peer in known_users and peer != user and (peer != from_user or msg.get("self_request")):
                dn = display_name_for(user)
                role_tag = f"（{dn}）" if dn else ""
                note_txt = f"由 {user}{role_tag} 的 小助理 转交需求：{reason}"
                delivered = deliver_inbox_message(
                    user,
                    peer,
                    (msg.get("text") or "").strip(),
                    note=note_txt,
                    source_title=msg.get("source_title") or f"{user} 的 小助理 需求转交",
                    collab_id=collab_id,
                    collab_round=collab_round + 1,
                    source_thread_id=src_tid,
                    source_machine_id=src_mid,
                )
                # Wake up peer's 小助理 automatically!
                if store.get_config(peer).get("enabled", True) and not store.is_collab_stopped(collab_id):
                    def _run_peer():
                        try:
                            route_inbox_message(
                                peer,
                                dict(delivered),
                                store=store,
                                lookup_workspace=lookup_workspace,
                                workspace_machines_fn=workspace_machines_fn,
                                bridge_request_fn=bridge_request_fn,
                                team_store=team_store,
                                machine_names=machine_names,
                                archive_store=archive_store,
                            )
                        except Exception:
                            pass
                    threading.Thread(target=_run_peer, daemon=True).start()
                info = finish("delegated", f"已转交 → {peer} 的 小助理（{reason}）", mark_read=True)
                info["delegate_to"] = peer
                info["delegate_msg_id"] = delivered["id"]
                if msg_id:
                    _update_inbox_agent_state(user, msg_id, {"delegate_to": peer, "delegate_msg_id": delivered["id"]}, merge=True)
                return info
            return finish("need_human", "无法确定要转交的团队负责人，需要人类处理", mark_unread=True)
        if action in ("need_human", "escalate", "blocked"):
            store.stop_collab(collab_id, user, reason=reason or "遇到无法自主解决的问题")
            _notify_peer_human_needed(user, from_user, reason or "遇到无法自主解决的问题，请人类介入", collab_id=collab_id, collab_round=collab_round)
            return finish("need_human", reason or "遇到无法自主解决的情况，需要人类处理", mark_unread=True)
        try:
            idx = int(decision.get("target_index") or 0)
        except (ValueError, TypeError):
            idx = 0

        raw_reply_to = str(decision.get("reply_to") or "").strip()
        if raw_reply_to and raw_reply_to in known_users and raw_reply_to != user:
            reply_to = raw_reply_to
        elif from_user in known_users and from_user != user:
            reply_to = from_user
        else:
            reply_to = ""

        fwd_text = _format_forwarded_text(msg)
        sent_prefix = fwd_text[:160]

        if action == "route_thread" and 1 <= idx <= len(threads):
            target = threads[idx - 1]
            m = target["machine"]
            prior_aid = ""
            if config.get("auto_reply", True) and not msg.get("human_notice"):
                hc, hd = bridge_request_fn(f"/threads/{target['thread_id']}?limit=10", base=m["base"], token_file=m["token_file"])
                if hc == 200 and isinstance(hd, dict):
                    prior_aid = _latest_assistant_id(hd.get("messages") or [])
            mode = "queue" if target.get("running") else "immediate"
            if package:
                return package_finish({**target, 'prior_assistant_id': prior_aid}, 'thread')
            code, data = bridge_request_fn(
                f"/threads/{target['thread_id']}/turns",
                {"confirmed": True, "mode": mode, "text": fwd_text},
                base=m["base"],
                token_file=m["token_file"],
            )
            if code == 409 and mode == "immediate":
                code, data = bridge_request_fn(
                    f"/threads/{target['thread_id']}/turns",
                    {"confirmed": True, "mode": "queue", "text": fwd_text},
                    base=m["base"],
                    token_file=m["token_file"],
                )
            if code in (200, 202):
                job_id = str(data.get("job_id") or "") if isinstance(data, dict) else ""
                share = target.get("shared_share")
                if share and team_store and job_id:
                    team_store.record_job(job_id, share, target["thread_id"], guest_user=user)
                return finish(
                    "routed",
                    reason,
                    target=target,
                    tid=target["thread_id"],
                    job_id=job_id,
                    reply_to=reply_to,
                    sent_text_prefix=sent_prefix,
                    prior_assistant_id=prior_aid,
                    mark_read=True,
                )
            err = data.get("error") if isinstance(data, dict) else f"HTTP {code}"
            return finish("failed", f"转发失败（{err}），已保留在收件箱", target=target)

        if action == "new_thread" and config.get("allow_new_thread", True):
            if 1 <= idx <= len(projects):
                target = projects[idx - 1]
                m = target["machine"]
                if package:
                    return package_finish(target, 'project')
                if target.get("virtual_team"):
                    b_path = "/quick-chat"
                    b_payload = {"confirmed": True, "mode": "immediate", "text": fwd_text, "provider": target["provider"]}
                else:
                    b_path = f"/projects/{target['project_id']}/threads"
                    b_payload = {"confirmed": True, "mode": "immediate", "text": fwd_text}
                code, data = bridge_request_fn(b_path, b_payload, base=m["base"], token_file=m["token_file"])
                if code in (200, 202):
                    new_tid = str(data.get("thread_id") or "") if isinstance(data, dict) else ""
                    job_id = str(data.get("job_id") or "") if isinstance(data, dict) else ""
                    share = target.get("shared_share")
                    if share and team_store and isinstance(data, dict):
                        if new_tid:
                            team_store.record_thread(new_tid, share, target["provider"], guest_user=user)
                        if job_id:
                            team_store.record_job(job_id, share, new_tid, guest_user=user)
                    return finish(
                        "new_thread",
                        reason,
                        target=target,
                        tid=new_tid,
                        job_id=job_id,
                        reply_to=reply_to,
                        sent_text_prefix=sent_prefix,
                        mark_read=True,
                    )
                err = data.get("error") if isinstance(data, dict) else f"HTTP {code}"
                return finish("failed", f"新建会话失败（{err}），已保留在收件箱", target=target)

            # idx == 0 -> quick-chat on first available own machine
            entry = lookup_workspace(user)
            own = workspace_machines_fn(entry) if entry else []
            if own:
                m = own[0]
                if package:
                    custom = machine_names.get(user) if machine_names else {}
                    return package_finish({'machine_id': m['id'], 'machine_label': custom.get(m['id'], m.get('label', m['id'])),
                                           'project_name': '普通对话'}, 'quick')
                code, data = bridge_request_fn(
                    "/quick-chat",
                    {"confirmed": True, "mode": "immediate", "text": fwd_text},
                    base=m["base"],
                    token_file=m["token_file"],
                )
                if code in (200, 202):
                    new_tid = str(data.get("thread_id") or "") if isinstance(data, dict) else ""
                    job_id = str(data.get("job_id") or "") if isinstance(data, dict) else ""
                    custom = machine_names.get(user) if machine_names else {}
                    q_target = {
                        "machine_id": m["id"],
                        "machine_label": custom.get(m["id"], m["label"]),
                        "project_id": "",
                        "project_name": "普通对话",
                        "provider": "codex",
                    }
                    return finish(
                        "new_thread",
                        reason,
                        target=q_target,
                        tid=new_tid,
                        job_id=job_id,
                        reply_to=reply_to,
                        sent_text_prefix=sent_prefix,
                        mark_read=True,
                    )

        return finish("held", reason or "未找到明确匹配会话，已保留在收件箱待确认")
    finally:
        ROUTER_SLOTS.release()


class SuperAgentMixin:
    def super_agent_package_dispatch(self, user, msg, target=None, kind=None):
        # A forwarding request belongs to the sender. Build a separate context
        # with recipient identity and freshly resolved permissions, without HTTP
        # request/socket state or sender headers in the background worker.
        from forward_dispatch import account_context, automatic
        from inbox import _forward_store
        return automatic(account_context(type(self), user), msg['id'], target, kind, _forward_store())

    def _agent_post_json(self, max_len: int = 8192):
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

    def _spawn_super_agent_route(self, target_user: str, msg: dict):
        from forward_hosting import spawn
        return spawn(type(self), target_user, msg)

    def on_inbox_received(self, target_user: str, msg: dict):
        from forward_hosting import receive
        return receive(type(self), target_user, msg)

    def super_agent_get(self, path: str) -> bool:
        reply_match = re.fullmatch(r'/api/super-agent/reply/([0-9a-f-]{36})', path)
        if reply_match:
            from inbox import _forward_store
            from forward_manual_reply import status
            code, payload = status(self.workspace()[0], reply_match.group(1), _forward_store())
            self.send_json(code, payload)
            return True
        if path == "/api/super-agent":
            me = self.workspace()[0]
            self.send_json(200, {
                "config": self.super_agent_store.get_config(me),
                "routes": self.super_agent_store.list_routes(me, limit=25),
                "summaries": self.super_agent_store.list_summaries(me),
                "team_directory": self.super_agent_store.list_team_directory(),
            })
            return True
        return False

    def super_agent_post(self, path: str) -> bool:
        if path == "/api/super-agent/config":
            body = self._agent_post_json()
            if body is None:
                return True
            me = self.workspace()[0]
            cur = self.super_agent_store.get_config(me)
            enabled = body.get("enabled") if isinstance(body.get("enabled"), bool) else cur["enabled"]
            auto_reply = body.get("auto_reply") if isinstance(body.get("auto_reply"), bool) else cur.get("auto_reply", True)
            allow_new = body.get("allow_new_thread") if isinstance(body.get("allow_new_thread"), bool) else cur["allow_new_thread"]
            role = body.get("role") if isinstance(body.get("role"), str) else None
            rules = body.get("rules") if isinstance(body.get("rules"), str) else cur["rules"]
            cfg = self.super_agent_store.set_config(
                me,
                enabled=enabled,
                auto_reply=auto_reply,
                allow_new_thread=allow_new,
                role=role,
                rules=rules,
            )
            self.send_json(200, {
                "config": cfg,
                "routes": self.super_agent_store.list_routes(me, limit=25),
                "summaries": self.super_agent_store.list_summaries(me),
                "team_directory": self.super_agent_store.list_team_directory(),
            })
            return True

        if path == "/api/super-agent/ask":
            body = self._agent_post_json(max_len=16000)
            if body is None:
                return True
            text = (body.get("text") or "").strip() if isinstance(body.get("text"), str) else ""
            if not text:
                self.send_json(400, {"error": "请输入需求或指令内容"})
                return True
            me = self.workspace()[0]
            src_tid = body.get("source_thread_id") if isinstance(body.get("source_thread_id"), str) else ""
            src_mid = body.get("source_machine_id") if isinstance(body.get("source_machine_id"), str) else ""
            if src_tid and not UUID_RE.fullmatch(src_tid):
                src_tid = ""
            if len(src_mid) > 64:
                src_mid = ""
            synthetic_msg = {
                "id": "",
                "from": me,
                "text": text,
                "note": "",
                "source_title": (body.get("source_title") or "").strip()[:120] if isinstance(body.get("source_title"), str) else "",
                "self_request": True,
                "collab_id": str(uuid.uuid4()),
                "collab_round": 1,
                "source_thread_id": src_tid,
                "source_machine_id": src_mid,
            }
            info = route_inbox_message(
                me,
                synthetic_msg,
                store=self.super_agent_store,
                lookup_workspace=self.lookup_workspace,
                workspace_machines_fn=self.super_agent_workspace_machines,
                bridge_request_fn=self.super_agent_bridge_request,
                team_store=self.team_store,
                machine_names=self.machine_names,
                archive_store=self.archive_store,
            )
            self.send_json(200, {
                "ok": info.get("status") in ("routed", "new_thread", "delegated"),
                "agent": info,
                "routes": self.super_agent_store.list_routes(me, limit=25),
            })
            return True

        if path == "/api/super-agent/summaries/refresh":
            body = self._agent_post_json(max_len=1024)
            if body is None:
                return True
            me = self.workspace()[0]
            force = bool(body.get("force"))
            summaries = refresh_user_project_summaries(
                me,
                store=self.super_agent_store,
                lookup_workspace=self.lookup_workspace,
                workspace_machines_fn=self.super_agent_workspace_machines,
                bridge_request_fn=self.super_agent_bridge_request,
                team_store=self.team_store,
                machine_names=self.machine_names,
                archive_store=self.archive_store,
                force=force,
            )
            self.send_json(200, {"ok": True, "summaries": summaries})
            return True

        if path == "/api/super-agent/summaries/update":
            body = self._agent_post_json(max_len=4096)
            if body is None:
                return True
            me = self.workspace()[0]
            repo_key = str(body.get("repo_key") or "").strip()
            summary = str(body.get("summary") or "").strip()
            keywords = str(body.get("keywords") or "").strip()
            if not repo_key or not summary:
                self.send_json(400, {"error": "请提供仓库标识和摘要内容"})
                return True
            cur = self.super_agent_store.get_summaries_map(me).get(repo_key)
            if not cur:
                self.send_json(404, {"error": "未找到该仓库摘要"})
                return True
            self.super_agent_store.upsert_summary(
                me,
                repo_key,
                machine_id=cur["machine_id"],
                machine_label=cur["machine_label"],
                project_name=cur["project_name"],
                root_path=cur["root_path"],
                summary=summary,
                keywords=keywords or cur.get("keywords", ""),
                source_hash=cur.get("source_hash", ""),
                manual=True,
                overwrite_manual=True,
            )
            self.send_json(200, {"ok": True, "summaries": self.super_agent_store.list_summaries(me)})
            return True

        route_match = re.fullmatch(r"/api/super-agent/route/([0-9a-f-]{36})", path)
        if route_match:
            msg_id = route_match.group(1)
            if not UUID_RE.fullmatch(msg_id):
                self.send_json(400, {"error": "Invalid message id"})
                return True
            body = self._agent_post_json(max_len=1024)
            if body is None:
                return True
            me = self.workspace()[0]
            with INBOX_STORE_LOCK:
                msgs = _load_inbox(me)
                msg = next((m for m in msgs if m.get("id") == msg_id), None)
            if not msg:
                self.send_json(404, {"error": "消息不存在"})
                return True
            route_key = (me, msg_id)
            with _ROUTE_INFLIGHT_LOCK:
                if route_key in _ROUTE_INFLIGHT:
                    self.send_json(409, {"error": "该消息正在分派中，请稍候"})
                    return True
                _ROUTE_INFLIGHT.add(route_key)
            try:
                info = route_inbox_message(
                    me,
                    msg,
                    store=self.super_agent_store,
                    lookup_workspace=self.lookup_workspace,
                    workspace_machines_fn=self.super_agent_workspace_machines,
                    bridge_request_fn=self.super_agent_bridge_request,
                    team_store=self.team_store,
                    machine_names=self.machine_names,
                    archive_store=self.archive_store,
                    package_dispatch_fn=self.super_agent_package_dispatch,
                )
            finally:
                with _ROUTE_INFLIGHT_LOCK:
                    _ROUTE_INFLIGHT.discard(route_key)
            self.send_json(200, {
                "ok": info.get("status") in ("routed", "new_thread"),
                "agent": info,
                "routes": self.super_agent_store.list_routes(me, limit=25),
            })
            return True

        cancel_match = re.fullmatch(r"/api/super-agent/watch/([0-9a-f-]{36})/cancel", path)
        if cancel_match:
            msg_id = cancel_match.group(1)
            if not UUID_RE.fullmatch(msg_id):
                self.send_json(400, {"error": "Invalid message id"})
                return True
            body = self._agent_post_json(max_len=1024)
            if body is None:
                return True
            me = self.workspace()[0]
            self.super_agent_store.cancel_watch_by_msg(me, msg_id)
            _update_inbox_agent_state(
                me,
                msg_id,
                {"reply_status": "cancelled", "reply_error": "", "updated_at": int(time.time())},
                merge=True,
            )
            self.send_json(200, {"ok": True})
            return True

        stop_collab_match = re.fullmatch(r"/api/super-agent/collab/([0-9a-f-]{36})/stop", path)
        if stop_collab_match:
            cid = stop_collab_match.group(1)
            if not UUID_RE.fullmatch(cid):
                self.send_json(400, {"error": "Invalid collab id"})
                return True
            body = self._agent_post_json(max_len=1024)
            if body is None:
                return True
            me = self.workspace()[0]
            self.super_agent_store.stop_collab(cid, me, reason="用户手动停止协作迭代")
            msg_id = body.get("msg_id") if isinstance(body.get("msg_id"), str) else ""
            if msg_id and UUID_RE.fullmatch(msg_id):
                _update_inbox_agent_state(
                    me,
                    msg_id,
                    {"reply_status": "cancelled", "reply_error": "", "updated_at": int(time.time())},
                    merge=True,
                )
            self.send_json(200, {"ok": True})
            return True

        reply_match = re.fullmatch(r"/api/super-agent/reply/([0-9a-f-]{36})", path)
        if reply_match:
            msg_id = reply_match.group(1)
            if not UUID_RE.fullmatch(msg_id):
                self.send_json(400, {"error": "Invalid message id"})
                return True
            body = self._agent_post_json(max_len=1024)
            if body is None:
                return True
            me = self.workspace()[0]
            if set(body) - {'to', 'request_id', 'repeat_of'} or ('to' in body and not isinstance(body['to'], str)):
                self.send_json(400, {'error': '回复转发参数无效'})
                return True
            from inbox import _forward_store
            from forward_reply import reply_sender
            to_user = body.get('to') or ''
            code, payload = forward_latest_reply_for_msg(
                me,
                msg_id,
                to_user=to_user,
                request_id=body.get('request_id'), repeat_of=body.get('repeat_of'),
                reply_package_fn=reply_sender(type(self)), forward_store=_forward_store(),
                store=self.super_agent_store,
                lookup_workspace=self.lookup_workspace,
                workspace_machines_fn=self.super_agent_workspace_machines,
                bridge_request_fn=self.super_agent_bridge_request,
                team_store=self.team_store,
            )
            self.send_json(code, payload)
            return True

        return False
