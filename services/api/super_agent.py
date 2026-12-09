"""Super Agent (MVP): automatic inbox message hosting & context-aware routing.

When a user enables Super Agent hosting, any incoming team collaboration message
arriving in their inbox (`POST /api/inbox/send`) is inspected by the background
LLM router (reusing the configured API endpoint & token) against the user's
active conversations across all online machines, then automatically dispatched
to the best matching thread (or a new thread if allowed, or held unread if
ambiguous/offline).
"""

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
from urllib.parse import urlsplit

from inbox import STORE_LOCK as INBOX_STORE_LOCK
from inbox import UUID_RE, _load_inbox, _save_inbox
from team_share import (
    display_guest_project_name,
    effective_project_name,
    is_guest_sandbox_project,
    virtual_team_project_id,
)

ROUTER_SLOTS = threading.BoundedSemaphore(3)
MAX_RULES_LEN = 600
MAX_CANDIDATE_THREADS = 28
MAX_CANDIDATE_PROJECTS = 16

ROUTER_PROMPT = """你是用户的个人 Super Agent（消息托管与任务路由助手）。
当队友通过站内协作给用户转发消息时，你需要根据消息内容、附言、来源标题以及用户自定义的路由偏好，从用户当前的活跃会话列表中选出最合适接收并继续执行这条消息的目标对话。

决策规则：
1. 优先匹配【已有活跃会话】：
   - 仔细对比消息主题、项目名、代码/功能关键词、语言/领域与各候选会话的项目名称和标题。
   - 严格遵守用户的「自定义路由偏好」（如果非空）。
   - 如果有明确匹配的已有会话，选择 `action: "route_thread"` 并返回该会话的整数编号 `target_index`（从 1 开始）。
2. 如果所有已有会话都明显不相关：
   - 当 `allow_new_thread` 为 true 时：如果有明确对应的项目，选择 `action: "new_thread"` 并返回「候选项目」的整数编号 `target_index`（1..M）；如果属于通用问题/无对应代码项目，可返回 `action: "new_thread"` 且 `target_index: 0`（新建普通对话）。
   - 当 `allow_new_thread` 为 false，或消息极度模糊/缺少上下文/存在高风险需用户亲自判断时，选择 `action: "hold"`，`target_index: 0`。
3. 严禁编造不存在的编号。

输出格式：只输出一个合法 JSON 对象，不要包含 Markdown 代码块或任何多余文字：
{"action": "route_thread" | "new_thread" | "hold", "target_index": 整数, "reason": "不超过28字的简洁中文理由"}"""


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
                        enabled INTEGER NOT NULL DEFAULT 0,
                        allow_new_thread INTEGER NOT NULL DEFAULT 1,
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
                    """
                )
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
                    "enabled": False,
                    "allow_new_thread": True,
                    "rules": "",
                    "updated_at": 0,
                }
            return {
                "enabled": bool(row["enabled"]),
                "allow_new_thread": bool(row["allow_new_thread"]),
                "rules": row["rules"] or "",
                "updated_at": int(row["updated_at"] or 0),
            }

    def set_config(self, user: str, *, enabled: bool, allow_new_thread: bool = True, rules: str = "") -> dict:
        clean_rules = (rules or "").strip()[:MAX_RULES_LEN]
        now = int(time.time())
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO agent_config (user, enabled, allow_new_thread, rules, updated_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(user) DO UPDATE SET enabled=excluded.enabled, "
                "allow_new_thread=excluded.allow_new_thread, rules=excluded.rules, updated_at=excluded.updated_at",
                (user, 1 if enabled else 0, 1 if allow_new_thread else 0, clean_rules, now),
            )
        return {
            "enabled": bool(enabled),
            "allow_new_thread": bool(allow_new_thread),
            "rules": clean_rules,
            "updated_at": now,
        }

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


def call_router_llm(user_prompt: str) -> dict:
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
        "model": config["model"],
        "messages": [
            {"role": "system", "content": ROUTER_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.1,
        "max_tokens": 400,
    }
    request = urllib.request.Request(
        endpoint,
        json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        {"Content-Type": "application/json", "Authorization": "Bearer " + key},
    )

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            return None

    with urllib.request.build_opener(NoRedirect).open(request, timeout=35) as response:
        data = json.loads(response.read(200000))
    content = data["choices"][0]["message"]["content"]
    return _extract_json_obj(content)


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


def _update_inbox_agent_state(user: str, msg_id: str, agent_info: dict, *, mark_read: bool = False) -> bool:
    with INBOX_STORE_LOCK:
        msgs = _load_inbox(user)
        changed = False
        for m in msgs:
            if m.get("id") == msg_id:
                m["agent"] = agent_info
                if mark_read:
                    m["read"] = True
                changed = True
                break
        if changed:
            _save_inbox(user, msgs)
        return changed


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
    """Gather online candidate threads and projects for `user` respecting all isolation rules."""
    entry = lookup_workspace(user)
    if not entry:
        return [], []
    own = workspace_machines_fn(entry)
    custom_names = machine_names.get(user) if machine_names else {}
    archived_keys = set(archive_store.get(user)) if archive_store else set()

    machines: list[dict] = []
    for m in own:
        machines.append({
            **m,
            "display_label": custom_names.get(m["id"], m["label"]),
            "shared_share": None,
        })
    if team_store:
        for share in team_store.list_incoming(user):
            host_entry = lookup_workspace(share["host_user"])
            if not host_entry:
                continue
            host_m = next((hm for hm in workspace_machines_fn(host_entry) if hm["id"] == share["host_machine"]), None)
            if not host_m:
                continue
            machines.append({
                **host_m,
                "id": share["machine_id"],
                "label": share["label"],
                "display_label": custom_names.get(share["machine_id"], share["label"]),
                "shared_share": share,
            })

    threads: list[dict] = []
    projects: list[dict] = []

    for m in machines:
        code, data = bridge_request_fn("/projects", base=m["base"], token_file=m["token_file"])
        if code != 200 or not isinstance(data, dict) or not isinstance(data.get("projects"), list):
            continue
        orig_provider = data.get("provider") or "codex"
        share = m.get("shared_share")

        if share:
            allowed_provs = set(share["providers"])
            sandbox = effective_project_name(share, user)
            owned = team_store.guest_thread_ids(user, share["id"])
            raw_provs = data.get("providers") if isinstance(data.get("providers"), list) else []
            ready_allowed = {
                pid for pid in allowed_provs
                if any(isinstance(p, dict) and p.get("id") == pid and p.get("ready") for p in raw_provs)
                or (not raw_provs and orig_provider == pid)
            }
            seen_sandbox_provs = set()
            for proj in data["projects"]:
                if not isinstance(proj, dict):
                    continue
                p_prov = proj.get("provider") or (orig_provider if orig_provider != "multi" else "codex")
                if p_prov not in allowed_provs:
                    continue
                is_sb = is_guest_sandbox_project(proj.get("name", ""), sandbox)
                disp_name = display_guest_project_name(proj.get("name", ""), sandbox) if is_sb else "团队工作区"
                if is_sb:
                    seen_sandbox_provs.add(p_prov)
                    projects.append({
                        "machine": m,
                        "machine_id": m["id"],
                        "machine_label": m["display_label"],
                        "project_id": proj.get("id", ""),
                        "project_name": disp_name,
                        "provider": p_prov,
                        "virtual_team": False,
                        "shared_share": share,
                    })
                for t in proj.get("threads") or []:
                    if not isinstance(t, dict) or t.get("id") not in owned:
                        continue
                    threads.append({
                        "machine": m,
                        "machine_id": m["id"],
                        "machine_label": m["display_label"],
                        "project_id": proj.get("id", ""),
                        "project_name": disp_name,
                        "thread_id": t["id"],
                        "title": (t.get("title") or "未命名会话")[:120],
                        "provider": t.get("provider") or p_prov,
                        "running": _thread_is_running(t),
                        "updated_at": _thread_activity_ts(t),
                        "shared_share": share,
                    })
            for p_prov in share["providers"]:
                if p_prov in ready_allowed and p_prov not in seen_sandbox_provs:
                    projects.append({
                        "machine": m,
                        "machine_id": m["id"],
                        "machine_label": m["display_label"],
                        "project_id": virtual_team_project_id(share["id"], p_prov),
                        "project_name": "团队工作区",
                        "provider": p_prov,
                        "virtual_team": True,
                        "shared_share": share,
                    })
        else:
            hidden_t = team_store.host_hidden_thread_ids(user, m["id"]) if team_store else set()
            hidden_p = team_store.host_hidden_project_names(user, m["id"]) if team_store else set()
            for proj in data["projects"]:
                if not isinstance(proj, dict):
                    continue
                pname = proj.get("name") or ""
                if team_store and team_store.is_hidden_host_project(pname, hidden_p):
                    continue
                p_prov = proj.get("provider") or (orig_provider if orig_provider != "multi" else "codex")
                pid = proj.get("id") or ""
                is_archived = (
                    pid in archived_keys
                    or f"{m['id']}:{pid}" in archived_keys
                    or (proj.get("root") and f"folder:{proj['root']}" in archived_keys)
                )
                if pid and not is_archived and not proj.get("plain_chat"):
                    projects.append({
                        "machine": m,
                        "machine_id": m["id"],
                        "machine_label": m["display_label"],
                        "project_id": pid,
                        "project_name": pname or "未命名项目",
                        "provider": p_prov,
                        "virtual_team": False,
                        "shared_share": None,
                    })
                for t in proj.get("threads") or []:
                    if not isinstance(t, dict) or not t.get("id") or t["id"] in hidden_t:
                        continue
                    threads.append({
                        "machine": m,
                        "machine_id": m["id"],
                        "machine_label": m["display_label"],
                        "project_id": pid,
                        "project_name": "普通对话" if proj.get("plain_chat") else (pname or "未命名项目"),
                        "thread_id": t["id"],
                        "title": (t.get("title") or "未命名会话")[:120],
                        "provider": t.get("provider") or p_prov,
                        "running": _thread_is_running(t),
                        "updated_at": _thread_activity_ts(t),
                        "archived": bool(is_archived),
                        "shared_share": None,
                    })

    # Prioritize non-archived, most recently active threads
    threads.sort(key=lambda t: (0 if not t.get("archived") else 1, -t["updated_at"]))
    # Deduplicate projects by (machine_id, provider, project_name)
    dedup_projects = []
    seen_p = set()
    for p in projects:
        key = (p["machine_id"], p["provider"], p["project_id"])
        if key not in seen_p:
            seen_p.add(key)
            dedup_projects.append(p)
    return threads[:MAX_CANDIDATE_THREADS], dedup_projects[:MAX_CANDIDATE_PROJECTS]


def _build_router_prompt(msg: dict, config: dict, threads: list[dict], projects: list[dict]) -> str:
    lines = [
        "【收到队友转发消息】",
        f"- 发送人：{msg.get('from', '')}",
    ]
    if msg.get("source_title"):
        lines.append(f"- 来源会话：{msg['source_title']}")
    if msg.get("note"):
        lines.append(f"- 附言：{msg['note']}")
    body = (msg.get("text") or "").strip()
    if len(body) > 2500:
        body = body[:2500] + "\n…（已截断）"
    lines.append(f"- 正文内容：\n{body}")
    lines.append("")
    lines.append(f"【allow_new_thread】{'true' if config.get('allow_new_thread', True) else 'false'}")
    if config.get("rules"):
        lines.append(f"【用户自定义路由偏好】\n{config['rules']}")
    lines.append("")
    lines.append("【候选已有活跃会话（按最近活跃排序）】")
    if threads:
        for i, t in enumerate(threads, 1):
            st = "运行中" if t.get("running") else "空闲"
            lines.append(
                f"{i}. [{t['provider']}] 项目={t['project_name']} | 会话={t['title']} | 设备={t['machine_label']} | 状态={st}"
            )
    else:
        lines.append("（暂无在线已有会话）")
    lines.append("")
    lines.append("【候选新建会话项目（仅在无合适已有会话且 allow_new_thread=true 时选用；0 表示普通对话）】")
    if projects:
        for i, p in enumerate(projects, 1):
            lines.append(f"{i}. [{p['provider']}] 项目={p['project_name']} | 设备={p['machine_label']}")
    else:
        lines.append("（仅支持 0: 普通对话）")
    return "\n".join(lines)


def _format_forwarded_text(msg: dict) -> str:
    from_user = msg.get("from") or "队友"
    note = (msg.get("note") or "").strip()
    text = (msg.get("text") or "").strip()
    header = f"【来自 {from_user} 的转发】{note}\n\n" if note else f"【来自 {from_user} 的转发】\n"
    return header + text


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
) -> dict:
    """Run Super Agent routing & dispatch for one inbox message. Safe to run in background."""
    router = router_fn or call_router_llm
    msg_id = msg.get("id") or ""
    from_user = msg.get("from") or ""
    config = store.get_config(user)
    now = int(time.time())
    _update_inbox_agent_state(user, msg_id, {"status": "routing", "updated_at": now})

    def finish(action: str, reason: str, *, target: dict | None = None, tid: str = "", mark_read: bool = False) -> dict:
        t = target or {}
        info = {
            "status": action,
            "machine_id": t.get("machine_id", ""),
            "machine_label": t.get("machine_label", ""),
            "project_id": t.get("project_id", ""),
            "project_name": t.get("project_name", ""),
            "thread_id": tid or t.get("thread_id", ""),
            "thread_title": t.get("title") or ("新会话" if action == "new_thread" else ""),
            "provider": t.get("provider", ""),
            "reason": reason,
            "updated_at": int(time.time()),
        }
        _update_inbox_agent_state(user, msg_id, info, mark_read=mark_read)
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

    acquired = ROUTER_SLOTS.acquire(timeout=20)
    if not acquired:
        return finish("held", "托管队列繁忙，已保留在收件箱待手动处理")

    try:
        threads, projects = collect_user_targets(
            user,
            lookup_workspace=lookup_workspace,
            workspace_machines_fn=workspace_machines_fn,
            bridge_request_fn=bridge_request_fn,
            team_store=team_store,
            machine_names=machine_names,
            archive_store=archive_store,
        )
        if not threads and not projects:
            # Check if at least one own machine is online for quick-chat
            entry = lookup_workspace(user)
            own = workspace_machines_fn(entry) if entry else []
            if not own:
                return finish("held", "当前无在线设备，已保留在收件箱")

        prompt = _build_router_prompt(msg, config, threads, projects)
        try:
            decision = router(prompt)
        except Exception:
            return finish("failed", "Super Agent 模型暂不可用，已保留在收件箱")

        action = str(decision.get("action") or "hold").strip().lower()
        reason = str(decision.get("reason") or "").strip()[:120] or "智能匹配目标会话"
        try:
            idx = int(decision.get("target_index") or 0)
        except (ValueError, TypeError):
            idx = 0

        fwd_text = _format_forwarded_text(msg)

        if action == "route_thread" and 1 <= idx <= len(threads):
            target = threads[idx - 1]
            m = target["machine"]
            mode = "queue" if target.get("running") else "immediate"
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
                share = target.get("shared_share")
                if share and team_store and isinstance(data, dict) and data.get("job_id"):
                    team_store.record_job(data["job_id"], share, target["thread_id"], guest_user=user)
                return finish("routed", reason, target=target, tid=target["thread_id"], mark_read=True)
            err = data.get("error") if isinstance(data, dict) else f"HTTP {code}"
            return finish("failed", f"转发失败（{err}），已保留在收件箱", target=target)

        if action == "new_thread" and config.get("allow_new_thread", True):
            if 1 <= idx <= len(projects):
                target = projects[idx - 1]
                m = target["machine"]
                if target.get("virtual_team"):
                    b_path = "/quick-chat"
                    b_payload = {"confirmed": True, "mode": "immediate", "text": fwd_text, "provider": target["provider"]}
                else:
                    b_path = f"/projects/{target['project_id']}/threads"
                    b_payload = {"confirmed": True, "mode": "immediate", "text": fwd_text}
                code, data = bridge_request_fn(b_path, b_payload, base=m["base"], token_file=m["token_file"])
                if code in (200, 202):
                    new_tid = data.get("thread_id", "") if isinstance(data, dict) else ""
                    share = target.get("shared_share")
                    if share and team_store and isinstance(data, dict):
                        if new_tid:
                            team_store.record_thread(new_tid, share, target["provider"], guest_user=user)
                        if data.get("job_id"):
                            team_store.record_job(data["job_id"], share, new_tid, guest_user=user)
                    return finish("new_thread", reason, target=target, tid=new_tid, mark_read=True)
                err = data.get("error") if isinstance(data, dict) else f"HTTP {code}"
                return finish("failed", f"新建会话失败（{err}），已保留在收件箱", target=target)

            # idx == 0 -> quick-chat on first available own machine
            entry = lookup_workspace(user)
            own = workspace_machines_fn(entry) if entry else []
            if own:
                m = own[0]
                code, data = bridge_request_fn(
                    "/quick-chat",
                    {"confirmed": True, "mode": "immediate", "text": fwd_text},
                    base=m["base"],
                    token_file=m["token_file"],
                )
                if code in (200, 202):
                    new_tid = data.get("thread_id", "") if isinstance(data, dict) else ""
                    custom = machine_names.get(user) if machine_names else {}
                    q_target = {
                        "machine_id": m["id"],
                        "machine_label": custom.get(m["id"], m["label"]),
                        "project_id": "",
                        "project_name": "普通对话",
                        "provider": "codex",
                    }
                    return finish("new_thread", reason, target=q_target, tid=new_tid, mark_read=True)

        return finish("held", reason or "未找到明确匹配会话，已保留在收件箱待确认")
    finally:
        ROUTER_SLOTS.release()


class SuperAgentMixin:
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

    def _spawn_super_agent_route(self, target_user: str, msg: dict) -> None:
        bridge_fn = self.super_agent_bridge_request
        wm_fn = self.super_agent_workspace_machines

        def _worker():
            try:
                route_inbox_message(
                    target_user,
                    msg,
                    store=self.super_agent_store,
                    lookup_workspace=self.lookup_workspace,
                    workspace_machines_fn=wm_fn,
                    bridge_request_fn=bridge_fn,
                    team_store=self.team_store,
                    machine_names=self.machine_names,
                    archive_store=self.archive_store,
                )
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def on_inbox_received(self, target_user: str, msg: dict) -> None:
        cfg = self.super_agent_store.get_config(target_user)
        if cfg.get("enabled"):
            self._spawn_super_agent_route(target_user, msg)

    def super_agent_get(self, path: str) -> bool:
        if path == "/api/super-agent":
            me = self.workspace()[0]
            self.send_json(200, {
                "config": self.super_agent_store.get_config(me),
                "routes": self.super_agent_store.list_routes(me, limit=25),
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
            allow_new = body.get("allow_new_thread") if isinstance(body.get("allow_new_thread"), bool) else cur["allow_new_thread"]
            rules = body.get("rules") if isinstance(body.get("rules"), str) else cur["rules"]
            cfg = self.super_agent_store.set_config(me, enabled=enabled, allow_new_thread=allow_new, rules=rules)
            self.send_json(200, {
                "config": cfg,
                "routes": self.super_agent_store.list_routes(me, limit=25),
            })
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
            )
            self.send_json(200, {
                "ok": info.get("status") in ("routed", "new_thread"),
                "agent": info,
                "routes": self.super_agent_store.list_routes(me, limit=25),
            })
            return True

        return False
