"""Plan Mode: daily & weekly goal lists automatically scheduled and executed by Super Agent.

Users write simple daily or weekly plan items. Their personal Super Agent maps each
item onto their own repositories/threads (or delegates to a teammate's Super Agent
when appropriate), dispatches execution, tracks live job progress, and reports both
overall and per-task progress bars.
"""

import json
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from inbox import STORE_LOCK as INBOX_STORE_LOCK
from inbox import UUID_RE, _known_users, _load_inbox, deliver_inbox_message
from super_agent import (
    _call_llm_json,
    _extract_completed_reply,
    _latest_assistant_id,
    _resolve_machine_endpoint,
    collect_user_targets,
    display_name_for,
    refresh_user_project_summaries,
)

PLAN_WAKE = threading.Event()
PLAN_POLL_INTERVAL = 3.0
PLAN_IDLE_INTERVAL = 15.0
PLAN_TTL_SECONDS = 7200
MAX_TASKS_PER_PLAN = 40
MAX_TITLE_LEN = 300
MAX_DETAIL_LEN = 1200
TZ_SHANGHAI = timezone(timedelta(hours=8))

PLAN_ARRANGE_PROMPT = """你是用户的专属 Super Agent（私人规划与项目调度秘书）。
用户列出了自己的每日或每周计划清单。请根据【当前用户自身角色】、【团队角色分工】、【用户自己的项目仓库摘要】和【候选已有活跃会话】，为清单中的每一项任务安排最合适的执行去向。

安排规则：
1. 优先在本用户自己的项目仓库中安排执行：
   - 如果任务与某个【已有活跃会话】高度相关，选 `action: "route_thread"` 并返回该会话编号 `target_index`（1..N）。
   - 如果任务明确对应某个【项目仓库】但无合适已有会话，选 `action: "new_thread"` 并返回该仓库编号 `target_index`（1..M）。
   - 如果任务属于通用的信息查询/写作/思路整理（无对应代码仓库），选 `action: "new_thread"` 且 `target_index: 0`。
2. 仅当任务明确需要交给另一位团队负责人处理（如非管理员提出权限申请或明确指派某位队友处理）时，选 `action: "delegate_peer"`，并在 `delegate_to` 中填入【可转发队友列表】中完全匹配的用户名（严禁填自己），`target_index: 0`。
3. 仅当任务明显是纯线下/人工事务（如“下午3点开会”、“买机票”、“约谈候选人”）无法由 AI 代理执行时，选 `action: "manual"`，`target_index: 0`。
4. 严禁编造不存在的编号或用户名。

输出格式：只输出一个合法 JSON 对象，键为任务编号字符串（"1", "2", ...），值为：
{"action": "route_thread" | "new_thread" | "delegate_peer" | "manual", "target_index": 整数, "delegate_to": "", "reason": "不超过24字的简洁中文安排说明", "exec_prompt": "给执行 Agent 的清晰指令（若无需改写可留空字符串）"}"""


def current_period_key(scope: str, now_ts: float | None = None) -> tuple[str, str]:
    dt = datetime.fromtimestamp(now_ts if now_ts is not None else time.time(), tz=TZ_SHANGHAI)
    if scope == "weekly":
        iso = dt.isocalendar()
        key = f"{iso.year}-W{iso.week:02d}"
        # Monday..Sunday date range label
        monday = dt - timedelta(days=dt.weekday())
        sunday = monday + timedelta(days=6)
        label = f"{iso.year} 第{iso.week}周（{monday.strftime('%m/%d')} - {sunday.strftime('%m/%d')}）"
        return key, label
    key = dt.strftime("%Y-%m-%d")
    weekdays = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
    label = f"{key} {weekdays[dt.weekday()]}"
    return key, label


def normalize_scope(scope: str | None) -> str:
    return "weekly" if (scope or "").strip().lower() == "weekly" else "daily"


def validate_period_key(scope: str, period_key: str | None) -> tuple[str, str]:
    default_key, default_label = current_period_key(scope)
    raw = (period_key or "").strip()
    if not raw:
        return default_key, default_label
    if scope == "weekly" and re.fullmatch(r"\d{4}-W\d{2}", raw):
        try:
            y, w = int(raw[:4]), int(raw[6:8])
            monday = datetime.fromisocalendar(y, w, 1).replace(tzinfo=TZ_SHANGHAI)
            sunday = monday + timedelta(days=6)
            return raw, f"{y} 第{w}周（{monday.strftime('%m/%d')} - {sunday.strftime('%m/%d')}）"
        except ValueError:
            return default_key, default_label
    if scope == "daily" and re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        try:
            dt = datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=TZ_SHANGHAI)
            weekdays = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
            return raw, f"{raw} {weekdays[dt.weekday()]}"
        except ValueError:
            return default_key, default_label
    return default_key, default_label


def parse_plan_lines(raw_text: str) -> list[str]:
    """Split user-entered single or multi-line plan items into clean task titles."""
    items: list[str] = []
    for line in (raw_text or "").splitlines():
        s = line.strip()
        if not s:
            continue
        # Strip common bullet/checkbox/numbering prefixes
        s = re.sub(r"^(?:[-*•·]\s*|\[\s*[xX ]?\s*\]\s*|\d+[.、)\]]\s*)+", "", s).strip()
        if s:
            items.append(s[:MAX_TITLE_LEN])
    return items


class PlanStore:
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
                    CREATE TABLE IF NOT EXISTS plans (
                        id TEXT PRIMARY KEY,
                        user TEXT NOT NULL,
                        scope TEXT NOT NULL,
                        period_key TEXT NOT NULL,
                        title TEXT NOT NULL DEFAULT '',
                        created_at INTEGER NOT NULL,
                        updated_at INTEGER NOT NULL,
                        UNIQUE(user, scope, period_key)
                    );
                    CREATE TABLE IF NOT EXISTS plan_tasks (
                        id TEXT PRIMARY KEY,
                        plan_id TEXT NOT NULL,
                        user TEXT NOT NULL,
                        sort_order INTEGER NOT NULL DEFAULT 0,
                        title TEXT NOT NULL,
                        detail TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'pending',
                        progress INTEGER NOT NULL DEFAULT 0,
                        action TEXT NOT NULL DEFAULT '',
                        machine_id TEXT NOT NULL DEFAULT '',
                        machine_label TEXT NOT NULL DEFAULT '',
                        project_id TEXT NOT NULL DEFAULT '',
                        project_name TEXT NOT NULL DEFAULT '',
                        thread_id TEXT NOT NULL DEFAULT '',
                        thread_title TEXT NOT NULL DEFAULT '',
                        provider TEXT NOT NULL DEFAULT '',
                        delegate_to TEXT NOT NULL DEFAULT '',
                        collab_id TEXT NOT NULL DEFAULT '',
                        job_id TEXT NOT NULL DEFAULT '',
                        exec_prompt TEXT NOT NULL DEFAULT '',
                        sent_text_prefix TEXT NOT NULL DEFAULT '',
                        prior_assistant_id TEXT NOT NULL DEFAULT '',
                        plan_reason TEXT NOT NULL DEFAULT '',
                        result_summary TEXT NOT NULL DEFAULT '',
                        error TEXT NOT NULL DEFAULT '',
                        retries INTEGER NOT NULL DEFAULT 0,
                        started_at INTEGER NOT NULL DEFAULT 0,
                        finished_at INTEGER NOT NULL DEFAULT 0,
                        created_at INTEGER NOT NULL,
                        updated_at INTEGER NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_plan_tasks_plan
                        ON plan_tasks(plan_id, sort_order ASC, created_at ASC);
                    CREATE INDEX IF NOT EXISTS idx_plan_tasks_status
                        ON plan_tasks(status, updated_at ASC);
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

    def get_or_create_plan(self, user: str, scope: str, period_key: str, label: str = "") -> dict:
        now = int(time.time())
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM plans WHERE user=? AND scope=? AND period_key=?",
                (user, scope, period_key),
            ).fetchone()
            if row:
                return dict(row)
            pid = str(uuid.uuid4())
            conn.execute(
                "INSERT INTO plans (id, user, scope, period_key, title, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (pid, user, scope, period_key, label or period_key, now, now),
            )
            return {
                "id": pid,
                "user": user,
                "scope": scope,
                "period_key": period_key,
                "title": label or period_key,
                "created_at": now,
                "updated_at": now,
            }

    def list_tasks(self, user: str, plan_id: str) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM plan_tasks WHERE user=? AND plan_id=? ORDER BY sort_order ASC, created_at ASC",
                (user, plan_id),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_task(self, user: str, task_id: str) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM plan_tasks WHERE user=? AND id=?",
                (user, task_id),
            ).fetchone()
            return dict(row) if row else None

    def add_tasks(self, user: str, plan_id: str, titles: list[str], detail: str = "") -> list[dict]:
        now = int(time.time())
        created: list[dict] = []
        with self._lock, self._connect() as conn:
            cur_count = conn.execute(
                "SELECT COUNT(*) FROM plan_tasks WHERE user=? AND plan_id=?",
                (user, plan_id),
            ).fetchone()[0]
            max_order = conn.execute(
                "SELECT COALESCE(MAX(sort_order), 0) FROM plan_tasks WHERE user=? AND plan_id=?",
                (user, plan_id),
            ).fetchone()[0]
            room = max(0, MAX_TASKS_PER_PLAN - int(cur_count))
            for idx, title in enumerate(titles[:room], 1):
                tid = str(uuid.uuid4())
                order = int(max_order) + idx
                clean_title = title.strip()[:MAX_TITLE_LEN]
                clean_detail = (detail or "").strip()[:MAX_DETAIL_LEN] if len(titles) == 1 else ""
                conn.execute(
                    "INSERT INTO plan_tasks (id, plan_id, user, sort_order, title, detail, status, progress, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?)",
                    (tid, plan_id, user, order, clean_title, clean_detail, now, now),
                )
                row = conn.execute("SELECT * FROM plan_tasks WHERE id=?", (tid,)).fetchone()
                created.append(dict(row))
            if created:
                conn.execute("UPDATE plans SET updated_at=? WHERE id=?", (now, plan_id))
        return created

    def update_task(self, user: str, task_id: str, **fields) -> dict | None:
        allowed = {
            "title", "detail", "status", "progress", "action",
            "machine_id", "machine_label", "project_id", "project_name",
            "thread_id", "thread_title", "provider", "delegate_to", "collab_id",
            "job_id", "exec_prompt", "sent_text_prefix", "prior_assistant_id",
            "plan_reason", "result_summary", "error", "retries", "started_at", "finished_at",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return self.get_task(user, task_id)
        updates["updated_at"] = int(time.time())
        cols = ", ".join(f"{k}=?" for k in updates)
        vals = list(updates.values()) + [user, task_id]
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE plan_tasks SET {cols} WHERE user=? AND id=?", vals)
            row = conn.execute("SELECT * FROM plan_tasks WHERE user=? AND id=?", (user, task_id)).fetchone()
            return dict(row) if row else None

    def delete_task(self, user: str, task_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM plan_tasks WHERE user=? AND id=?", (user, task_id))
            return cur.rowcount > 0

    def claim_task_for_dispatch(self, user: str, task_id: str, allowed_statuses=("planned", "failed")) -> bool:
        now = int(time.time())
        placeholders = ",".join("?" for _ in allowed_statuses)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                f"UPDATE plan_tasks SET status='dispatching', updated_at=? "
                f"WHERE user=? AND id=? AND status IN ({placeholders})",
                (now, user, task_id, *allowed_statuses),
            )
            return cur.rowcount == 1

    def recover_stale_planning(self, max_age: int = 180) -> int:
        cutoff = int(time.time()) - max(10, int(max_age))
        with self._lock, self._connect() as conn:
            cur1 = conn.execute(
                "UPDATE plan_tasks SET status='pending', progress=0, error='' "
                "WHERE status='planning' AND updated_at<?",
                (cutoff,),
            )
            cur2 = conn.execute(
                "UPDATE plan_tasks SET status=CASE WHEN action!='' THEN 'planned' ELSE 'pending' END "
                "WHERE status='dispatching' AND updated_at<?",
                (cutoff,),
            )
            return cur1.rowcount + cur2.rowcount

    def list_active_running_tasks(self) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM plan_tasks WHERE status IN ('queued', 'running') ORDER BY updated_at ASC LIMIT 60"
            ).fetchall()
            return [dict(r) for r in rows]

    def summary_for_user(self, user: str, scope: str, period_key: str, label: str = "") -> dict:
        plan = self.get_or_create_plan(user, scope, period_key, label=label)
        tasks = self.list_tasks(user, plan["id"])
        total = len(tasks)
        done = sum(1 for t in tasks if t["status"] == "done")
        running = sum(1 for t in tasks if t["status"] in ("queued", "running", "planning"))
        failed = sum(1 for t in tasks if t["status"] in ("failed", "need_human"))
        pending = total - done - running - failed
        if total == 0:
            overall = 0
        else:
            overall = round(sum(max(0, min(100, int(t.get("progress") or 0))) for t in tasks) / total)
        return {
            "plan": {**plan, "label": label or plan.get("title") or period_key},
            "tasks": tasks,
            "stats": {
                "total": total,
                "done": done,
                "running": running,
                "failed": failed,
                "pending": pending,
                "overall_progress": overall,
                "done_percent": round(done * 100 / total) if total else 0,
            },
        }


def call_plan_arranger_llm(user_prompt: str) -> dict:
    return _call_llm_json(PLAN_ARRANGE_PROMPT, user_prompt, max_tokens=1800, timeout=55)


def _build_arrange_prompt(
    user: str,
    scope: str,
    period_label: str,
    tasks: list[dict],
    threads: list[dict],
    projects: list[dict],
    *,
    config: dict,
    summaries_map: dict[str, dict],
    team_directory: list[dict],
) -> str:
    dname = config.get("display_name") or display_name_for(user)
    u_label = f"{user}（{dname}）" if dname else user
    lines = [
        f"【当前用户自身角色】{u_label}：{config.get('role') or '团队成员'}",
    ]
    if team_directory:
        lines.append("【团队角色分工】")
        for td in team_directory:
            dn = f"（{td['display_name']}）" if td.get("display_name") else ""
            lines.append(f"- {td['user']}{dn}：{td.get('role') or '团队成员'}")
        lines.append("")
    teammates = [td["user"] for td in team_directory if td["user"] != user]
    if teammates:
        lines.append(f"【可转发队友列表】{', '.join(teammates)}")
    if config.get("rules"):
        lines.append(f"【用户自定义偏好】\n{config['rules']}")
    lines.append("")
    lines.append(f"【待安排的{'本周' if scope == 'weekly' else '今日'}计划任务（{period_label}）】")
    for i, t in enumerate(tasks, 1):
        det = f" | 补充：{t['detail']}" if t.get("detail") else ""
        lines.append(f"{i}. {t['title']}{det}")
    lines.append("")
    lines.append("【用户自己的项目仓库摘要与新建候选（1..M；0 仅用于非项目通用问答）】")
    if projects:
        for i, p in enumerate(projects, 1):
            s = summaries_map.get(p.get("repo_key") or "") or {}
            parts = [f"{i}. [{p['provider']}] 仓库={p['project_name']}", f"设备={p['machine_label']}"]
            if s.get("summary"):
                parts.append(f"摘要={s['summary']}")
            if s.get("keywords"):
                parts.append(f"关键词={s['keywords']}")
            lines.append(" | ".join(parts))
    else:
        lines.append("（暂无在线项目仓库，仅支持 0: 普通对话）")
    lines.append("")
    lines.append("【候选已有活跃会话（1..N）】")
    if threads:
        for i, th in enumerate(threads, 1):
            st = "运行中" if th.get("running") else "空闲"
            lines.append(
                f"{i}. [{th['provider']}] 仓库={th['project_name']} | 会话={th['title']} | 设备={th['machine_label']} | 状态={st}"
            )
    else:
        lines.append("（暂无在线已有会话）")
    return "\n".join(lines)


def arrange_plan_tasks(
    user: str,
    plan_id: str,
    *,
    plan_store: PlanStore,
    super_agent_store,
    lookup_workspace,
    workspace_machines_fn,
    bridge_request_fn,
    team_store,
    machine_names,
    archive_store,
    scope: str = "daily",
    period_label: str = "",
    task_ids: list[str] | None = None,
    force: bool = False,
    arranger_fn=None,
) -> tuple[list[dict], list[dict], list[dict]]:
    """Assign target repositories/threads/peers for pending tasks in `plan_id`."""
    plan_store.recover_stale_planning()
    arranger = arranger_fn or call_plan_arranger_llm
    all_tasks = plan_store.list_tasks(user, plan_id)
    id_set = set(task_ids) if task_ids else None
    to_plan = [
        t for t in all_tasks
        if (id_set is None or t["id"] in id_set)
        and (
            t["status"] == "pending"
            or (t["status"] == "failed" and not (t.get("action") or "").strip())
            or (force and t["status"] in ("planned", "failed", "need_human"))
        )
    ]

    threads, projects = collect_user_targets(
        user,
        lookup_workspace=lookup_workspace,
        workspace_machines_fn=workspace_machines_fn,
        bridge_request_fn=bridge_request_fn,
        team_store=team_store,
        machine_names=machine_names,
        archive_store=archive_store,
    )
    if not to_plan:
        return plan_store.list_tasks(user, plan_id), threads, projects

    # Ensure repo summaries exist for accurate matching
    summaries_map = super_agent_store.get_summaries_map(user)
    if projects and any(p["repo_key"] not in summaries_map for p in projects):
        try:
            refresh_user_project_summaries(
                user,
                store=super_agent_store,
                lookup_workspace=lookup_workspace,
                workspace_machines_fn=workspace_machines_fn,
                bridge_request_fn=bridge_request_fn,
                team_store=team_store,
                machine_names=machine_names,
                archive_store=archive_store,
                projects=projects,
                force=False,
            )
            summaries_map = super_agent_store.get_summaries_map(user)
        except Exception:
            pass

    for t in to_plan:
        plan_store.update_task(user, t["id"], status="planning", progress=10, error="")

    known = _known_users()
    config = super_agent_store.get_config(user)
    tdir = super_agent_store.list_team_directory(known)
    prompt = _build_arrange_prompt(
        user,
        scope,
        period_label,
        to_plan,
        threads,
        projects,
        config=config,
        summaries_map=summaries_map,
        team_directory=tdir,
    )
    try:
        decisions = arranger(prompt)
    except Exception:
        for t in to_plan:
            plan_store.update_task(user, t["id"], status="failed", progress=0, error="AI 排期模型暂不可用，请重试")
        return plan_store.list_tasks(user, plan_id), threads, projects

    entry = lookup_workspace(user)
    own = workspace_machines_fn(entry) if entry else []
    custom = machine_names.get(user) if machine_names else {}

    for i, t in enumerate(to_plan, 1):
        dec = decisions.get(str(i)) if isinstance(decisions, dict) else None
        if not isinstance(dec, dict):
            plan_store.update_task(user, t["id"], status="need_human", progress=0, plan_reason="未能自动匹配项目，请手动确认")
            continue
        action = str(dec.get("action") or "manual").strip().lower()
        reason = str(dec.get("reason") or "").strip()[:120]
        exec_prompt = str(dec.get("exec_prompt") or "").strip()[:MAX_DETAIL_LEN]
        try:
            idx = int(dec.get("target_index") or 0)
        except (ValueError, TypeError):
            idx = 0

        if action == "route_thread" and 1 <= idx <= len(threads):
            th = threads[idx - 1]
            plan_store.update_task(
                user,
                t["id"],
                status="planned",
                progress=15,
                action="route_thread",
                machine_id=th["machine_id"],
                machine_label=th["machine_label"],
                project_id=th["project_id"],
                project_name=th["project_name"],
                thread_id=th["thread_id"],
                thread_title=th["title"],
                provider=th["provider"],
                delegate_to="",
                exec_prompt=exec_prompt,
                plan_reason=reason or f"安排至 {th['project_name']}",
                error="",
            )
        elif action == "new_thread" and 1 <= idx <= len(projects):
            pr = projects[idx - 1]
            plan_store.update_task(
                user,
                t["id"],
                status="planned",
                progress=15,
                action="new_thread",
                machine_id=pr["machine_id"],
                machine_label=pr["machine_label"],
                project_id=pr["project_id"],
                project_name=pr["project_name"],
                thread_id="",
                thread_title="新建会话",
                provider=pr["provider"],
                delegate_to="",
                exec_prompt=exec_prompt,
                plan_reason=reason or f"在 {pr['project_name']} 新建会话执行",
                error="",
            )
        elif action == "new_thread" and own:
            m0 = own[0]
            plan_store.update_task(
                user,
                t["id"],
                status="planned",
                progress=15,
                action="new_thread",
                machine_id=m0["id"],
                machine_label=custom.get(m0["id"], m0["label"]),
                project_id="",
                project_name="普通对话",
                thread_id="",
                thread_title="新建普通对话",
                provider="codex",
                delegate_to="",
                exec_prompt=exec_prompt,
                plan_reason=reason or "通用任务，新建对话处理",
                error="",
            )
        elif action == "delegate_peer":
            peer = str(dec.get("delegate_to") or "").strip()
            if peer and peer in known and peer != user:
                plan_store.update_task(
                    user,
                    t["id"],
                    status="planned",
                    progress=15,
                    action="delegate_peer",
                    machine_id="",
                    machine_label="",
                    project_id="",
                    project_name=f"委派给 {peer}",
                    thread_id="",
                    thread_title="",
                    provider="",
                    delegate_to=peer,
                    exec_prompt=exec_prompt,
                    plan_reason=reason or f"转交 {peer} 的 Super Agent 协助",
                    error="",
                )
            else:
                plan_store.update_task(user, t["id"], status="need_human", progress=0, action="manual", plan_reason="未找到对应团队成员，请手动处理")
        else:
            plan_store.update_task(
                user,
                t["id"],
                status="need_human",
                progress=0,
                action="manual",
                plan_reason=reason or "线下/人工任务，完成后可手动勾选",
            )

    return plan_store.list_tasks(user, plan_id), threads, projects


def _format_plan_exec_prompt(task: dict, scope: str, period_label: str) -> str:
    tag = "每周计划" if scope == "weekly" else "每日计划"
    body = (task.get("exec_prompt") or "").strip()
    if not body:
        body = task["title"]
        if task.get("detail"):
            body += "\n\n补充说明：" + task["detail"]
    return f"【Super Agent {tag}自动执行 · {period_label}】\n任务：{task['title']}\n\n{body}"


def execute_plan_tasks(
    user: str,
    plan_id: str,
    *,
    plan_store: PlanStore,
    super_agent_store,
    lookup_workspace,
    workspace_machines_fn,
    bridge_request_fn,
    team_store,
    machine_names,
    archive_store,
    scope: str = "daily",
    period_label: str = "",
    task_ids: list[str] | None = None,
    arranger_fn=None,
    spawn_peer_route_fn=None,
) -> list[dict]:
    """Arrange any pending tasks, then dispatch planned tasks to their assigned repos/peers."""
    tasks, threads, _ = arrange_plan_tasks(
        user,
        plan_id,
        plan_store=plan_store,
        super_agent_store=super_agent_store,
        lookup_workspace=lookup_workspace,
        workspace_machines_fn=workspace_machines_fn,
        bridge_request_fn=bridge_request_fn,
        team_store=team_store,
        machine_names=machine_names,
        archive_store=archive_store,
        scope=scope,
        period_label=period_label,
        task_ids=task_ids,
        force=False,
        arranger_fn=arranger_fn,
    )

    id_set = set(task_ids) if task_ids else None
    running_threads = {th["thread_id"] for th in threads if th.get("running")}
    dispatched_threads: set[str] = set()
    now = int(time.time())

    for t in tasks:
        if id_set is not None and t["id"] not in id_set:
            continue
        if t["status"] not in ("planned", "failed"):
            continue
        if not plan_store.claim_task_for_dispatch(user, t["id"]):
            continue
        action = t.get("action") or ""
        prompt_text = _format_plan_exec_prompt(t, scope, period_label)
        prefix = prompt_text[:160]

        if action == "delegate_peer":
            peer = t.get("delegate_to") or ""
            if not peer or peer == user or peer not in _known_users():
                plan_store.update_task(user, t["id"], status="failed", error="目标队友无效")
                continue
            cid = str(uuid.uuid4())
            delivered = deliver_inbox_message(
                user,
                peer,
                prompt_text,
                note=f"来自 {user} 的计划模式任务委派：{t['title']}",
                source_title=f"计划模式 · {t['title'][:40]}",
                collab_id=cid,
                collab_round=1,
            )
            plan_store.update_task(
                user,
                t["id"],
                status="running",
                progress=45,
                collab_id=cid,
                started_at=now,
                error="",
            )
            if callable(spawn_peer_route_fn):
                spawn_peer_route_fn(peer, dict(delivered))
            else:
                from super_agent import route_inbox_message
                def _run_peer(p_user=peer, p_msg=dict(delivered)):
                    try:
                        if super_agent_store.get_config(p_user).get("enabled", True):
                            route_inbox_message(
                                p_user,
                                p_msg,
                                store=super_agent_store,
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
            PLAN_WAKE.set()
            continue

        m = _resolve_machine_endpoint(
            user,
            t.get("machine_id") or "",
            lookup_workspace=lookup_workspace,
            workspace_machines_fn=workspace_machines_fn,
            team_store=team_store,
        )
        if not m:
            plan_store.update_task(user, t["id"], status="failed", error="目标设备当前不在线")
            continue

        if action == "route_thread" and t.get("thread_id"):
            tid = t["thread_id"]
            prior_aid = ""
            hc, hd = bridge_request_fn(f"/threads/{tid}?limit=10", base=m["base"], token_file=m["token_file"])
            if hc == 200 and isinstance(hd, dict):
                prior_aid = _latest_assistant_id(hd.get("messages") or [])
            mode = "queue" if (tid in running_threads or tid in dispatched_threads) else "immediate"
            code, data = bridge_request_fn(
                f"/threads/{tid}/turns",
                {"confirmed": True, "mode": mode, "text": prompt_text},
                base=m["base"],
                token_file=m["token_file"],
            )
            if code == 409 and mode == "immediate":
                mode = "queue"
                code, data = bridge_request_fn(
                    f"/threads/{tid}/turns",
                    {"confirmed": True, "mode": "queue", "text": prompt_text},
                    base=m["base"],
                    token_file=m["token_file"],
                )
            if code in (200, 202):
                dispatched_threads.add(tid)
                jid = str(data.get("job_id") or "") if isinstance(data, dict) else ""
                st = "queued" if mode == "queue" else "running"
                prog = 25 if mode == "queue" else 40
                plan_store.update_task(
                    user,
                    t["id"],
                    status=st,
                    progress=prog,
                    job_id=jid,
                    sent_text_prefix=prefix,
                    prior_assistant_id=prior_aid,
                    started_at=now,
                    error="",
                )
                PLAN_WAKE.set()
            else:
                err = data.get("error") if isinstance(data, dict) else f"HTTP {code}"
                plan_store.update_task(user, t["id"], status="failed", error=f"派发失败：{err}")
        elif action == "new_thread":
            if t.get("project_id"):
                b_path = f"/projects/{t['project_id']}/threads"
            else:
                b_path = "/quick-chat"
            code, data = bridge_request_fn(
                b_path,
                {"confirmed": True, "mode": "immediate", "text": prompt_text},
                base=m["base"],
                token_file=m["token_file"],
            )
            if code in (200, 202):
                new_tid = str(data.get("thread_id") or "") if isinstance(data, dict) else ""
                jid = str(data.get("job_id") or "") if isinstance(data, dict) else ""
                plan_store.update_task(
                    user,
                    t["id"],
                    status="running",
                    progress=40,
                    thread_id=new_tid,
                    job_id=jid,
                    sent_text_prefix=prefix,
                    prior_assistant_id="",
                    started_at=now,
                    error="",
                )
                PLAN_WAKE.set()
            else:
                err = data.get("error") if isinstance(data, dict) else f"HTTP {code}"
                plan_store.update_task(user, t["id"], status="failed", error=f"新建会话失败：{err}")

    return plan_store.list_tasks(user, plan_id)


def poll_plan_task_once(
    task: dict,
    *,
    plan_store: PlanStore,
    lookup_workspace,
    workspace_machines_fn,
    bridge_request_fn,
    team_store,
) -> str:
    """Poll one running/queued plan task and update its live progress & final result."""
    user = task["user"]
    task_id = task["id"]
    now = int(time.time())
    started = int(task.get("started_at") or task.get("created_at") or now)

    if now - started > PLAN_TTL_SECONDS:
        plan_store.update_task(user, task_id, status="need_human", error="执行等待超时，请打开会话查看", finished_at=now)
        return "timeout"

    # Delegated task: watch user's inbox for peer auto-reply in the same collab_id
    if task.get("action") == "delegate_peer" and task.get("collab_id"):
        cid = task["collab_id"]
        with INBOX_STORE_LOCK:
            msgs = _load_inbox(user)
        matched = [m for m in msgs if m.get("collab_id") == cid and m.get("auto_reply")]
        if matched:
            latest = matched[0]
            if latest.get("human_notice"):
                plan_store.update_task(
                    user,
                    task_id,
                    status="need_human",
                    error=re.sub(r"\s+", " ", latest.get("text") or "").strip()[:200],
                    finished_at=now,
                )
                return "need_human"
            summary = re.sub(r"\s+", " ", latest.get("text") or "").strip()[:240]
            plan_store.update_task(
                user,
                task_id,
                status="done",
                progress=100,
                result_summary=summary,
                error="",
                finished_at=now,
            )
            return "done"
        return task["status"]

    m = _resolve_machine_endpoint(
        user,
        task.get("machine_id") or "",
        lookup_workspace=lookup_workspace,
        workspace_machines_fn=workspace_machines_fn,
        team_store=team_store,
    )
    if not m:
        return task["status"]

    job_id = task.get("job_id") or ""
    thread_id = task.get("thread_id") or ""
    job_status = ""
    fallback_final = ""
    job_error = ""
    events_count = 0

    if job_id:
        code, jdata = bridge_request_fn(f"/jobs/{job_id}?after=0", base=m["base"], token_file=m["token_file"])
        if code == 200 and isinstance(jdata, dict):
            job_status = str(jdata.get("status") or "").lower()
            fallback_final = str(jdata.get("final_message") or "")
            job_error = str(jdata.get("error") or "")
            events_count = len(jdata.get("events") or []) if isinstance(jdata.get("events"), list) else 0
            jtid = str(jdata.get("thread_id") or "")
            if jtid and jtid != thread_id:
                thread_id = jtid
                plan_store.update_task(user, task_id, thread_id=thread_id)
            if job_status in ("waiting", "queued"):
                plan_store.update_task(user, task_id, status="queued", progress=max(25, int(task.get("progress") or 0)))
                return "queued"
            if job_status in ("running", ""):
                elapsed = max(0, now - started)
                # Smooth progress indicator 40%..88% based on bridge events & elapsed time
                prog = min(88, max(int(task.get("progress") or 40), 40 + min(30, events_count * 4) + min(18, elapsed // 8)))
                plan_store.update_task(user, task_id, status="running", progress=prog)
                return "running"
        elif code == 404:
            job_status = "missing"
        else:
            return task["status"]
    else:
        job_status = "missing"

    if job_status in ("failed", "cancelled"):
        err = job_error or ("任务已取消" if job_status == "cancelled" else "目标会话执行失败")
        plan_store.update_task(user, task_id, status="failed", error=err[:200], finished_at=now)
        return "failed"

    # Completed/delivered -> extract reply summary
    history_msgs: list[dict] = []
    if thread_id:
        hc, hd = bridge_request_fn(f"/threads/{thread_id}?limit=20", base=m["base"], token_file=m["token_file"])
        if hc == 200 and isinstance(hd, dict) and isinstance(hd.get("messages"), list):
            history_msgs = hd["messages"]

    reply = _extract_completed_reply(
        history_msgs,
        sent_text_prefix=task.get("sent_text_prefix") or "",
        prior_assistant_id=task.get("prior_assistant_id") or "",
        fallback_final_message=fallback_final,
    )
    if not reply and job_status in ("completed", "delivered") and int(task.get("retries") or 0) < 2:
        plan_store.update_task(user, task_id, retries=int(task.get("retries") or 0) + 1, progress=92)
        return "running"

    if not reply and job_status == "missing":
        plan_store.update_task(user, task_id, status="need_human", error="任务状态已失效，请打开会话确认", finished_at=now)
        return "need_human"

    summary = re.sub(r"\s+", " ", reply).strip()[:240] if reply else "已完成执行"
    plan_store.update_task(
        user,
        task_id,
        status="done",
        progress=100,
        thread_id=thread_id,
        result_summary=summary,
        error="",
        finished_at=now,
    )
    return "done"


_PLAN_WATCHER_STARTED = False
_PLAN_WATCHER_LOCK = threading.Lock()


def start_plan_watch_loop(
    *,
    plan_store: PlanStore,
    lookup_workspace,
    workspace_machines_fn,
    bridge_request_fn,
    team_store,
) -> None:
    global _PLAN_WATCHER_STARTED
    with _PLAN_WATCHER_LOCK:
        if _PLAN_WATCHER_STARTED:
            return
        _PLAN_WATCHER_STARTED = True

    def _loop():
        while True:
            try:
                active = plan_store.list_active_running_tasks()
                for t in active:
                    try:
                        poll_plan_task_once(
                            t,
                            plan_store=plan_store,
                            lookup_workspace=lookup_workspace,
                            workspace_machines_fn=workspace_machines_fn,
                            bridge_request_fn=bridge_request_fn,
                            team_store=team_store,
                        )
                    except Exception:
                        pass
                wait_s = PLAN_POLL_INTERVAL if active else PLAN_IDLE_INTERVAL
            except Exception:
                wait_s = PLAN_IDLE_INTERVAL
            PLAN_WAKE.wait(timeout=wait_s)
            PLAN_WAKE.clear()

    threading.Thread(target=_loop, name="plan-mode-watcher", daemon=True).start()


class PlanMixin:
    def _plan_post_json(self, max_len: int = 16384):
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

    def plan_get(self, path: str, query: dict) -> bool:
        if path == "/api/plans":
            me = self.workspace()[0]
            scope = normalize_scope((query.get("scope") or ["daily"])[0])
            raw_period = (query.get("period") or [""])[0]
            pkey, label = validate_period_key(scope, raw_period)
            self.send_json(200, self.plan_store.summary_for_user(me, scope, pkey, label=label))
            return True
        return False

    def plan_post(self, path: str) -> bool:
        if path == "/api/plans/tasks":
            body = self._plan_post_json()
            if body is None:
                return True
            me = self.workspace()[0]
            scope = normalize_scope(body.get("scope") if isinstance(body.get("scope"), str) else "daily")
            pkey, label = validate_period_key(scope, body.get("period") if isinstance(body.get("period"), str) else "")
            raw_text = body.get("text") if isinstance(body.get("text"), str) else ""
            detail = body.get("detail") if isinstance(body.get("detail"), str) else ""
            titles = parse_plan_lines(raw_text)
            if not titles:
                self.send_json(400, {"error": "请输入至少一条计划内容"})
                return True
            plan = self.plan_store.get_or_create_plan(me, scope, pkey, label=label)
            added = self.plan_store.add_tasks(me, plan["id"], titles, detail=detail)
            if not added:
                self.send_json(409, {"error": "当前计划项数量已达上限"})
                return True
            self.send_json(200, self.plan_store.summary_for_user(me, scope, pkey, label=label))
            return True

        if path in ("/api/plans/arrange", "/api/plans/run"):
            body = self._plan_post_json()
            if body is None:
                return True
            me = self.workspace()[0]
            scope = normalize_scope(body.get("scope") if isinstance(body.get("scope"), str) else "daily")
            pkey, label = validate_period_key(scope, body.get("period") if isinstance(body.get("period"), str) else "")
            plan = self.plan_store.get_or_create_plan(me, scope, pkey, label=label)
            raw_ids = body.get("task_ids")
            task_ids = [x for x in raw_ids if isinstance(x, str) and UUID_RE.fullmatch(x)] if isinstance(raw_ids, list) else None
            if path == "/api/plans/arrange":
                arrange_plan_tasks(
                    me,
                    plan["id"],
                    plan_store=self.plan_store,
                    super_agent_store=self.super_agent_store,
                    lookup_workspace=self.lookup_workspace,
                    workspace_machines_fn=self.super_agent_workspace_machines,
                    bridge_request_fn=self.super_agent_bridge_request,
                    team_store=self.team_store,
                    machine_names=self.machine_names,
                    archive_store=self.archive_store,
                    scope=scope,
                    period_label=label,
                    task_ids=task_ids,
                    force=bool(body.get("force")),
                )
            else:
                execute_plan_tasks(
                    me,
                    plan["id"],
                    plan_store=self.plan_store,
                    super_agent_store=self.super_agent_store,
                    lookup_workspace=self.lookup_workspace,
                    workspace_machines_fn=self.super_agent_workspace_machines,
                    bridge_request_fn=self.super_agent_bridge_request,
                    team_store=self.team_store,
                    machine_names=self.machine_names,
                    archive_store=self.archive_store,
                    scope=scope,
                    period_label=label,
                    task_ids=task_ids,
                )
            self.send_json(200, self.plan_store.summary_for_user(me, scope, pkey, label=label))
            return True

        task_action = re.fullmatch(r"/api/plans/tasks/([0-9a-f-]{36})/(run|toggle|delete)", path)
        if task_action:
            tid, act = task_action.groups()
            if not UUID_RE.fullmatch(tid):
                self.send_json(400, {"error": "Invalid task id"})
                return True
            body = self._plan_post_json(max_len=2048)
            if body is None:
                return True
            me = self.workspace()[0]
            task = self.plan_store.get_task(me, tid)
            if not task:
                self.send_json(404, {"error": "计划项不存在"})
                return True
            scope = normalize_scope(body.get("scope") if isinstance(body.get("scope"), str) else "daily")
            pkey, label = validate_period_key(scope, body.get("period") if isinstance(body.get("period"), str) else "")

            if act == "delete":
                self.plan_store.delete_task(me, tid)
            elif act == "toggle":
                if task["status"] == "done":
                    self.plan_store.update_task(me, tid, status="pending", progress=0, finished_at=0)
                else:
                    self.plan_store.update_task(me, tid, status="done", progress=100, error="", finished_at=int(time.time()))
            elif act == "run":
                if task["status"] in ("failed", "need_human", "done"):
                    self.plan_store.update_task(me, tid, status="pending", progress=0, error="", finished_at=0)
                execute_plan_tasks(
                    me,
                    task["plan_id"],
                    plan_store=self.plan_store,
                    super_agent_store=self.super_agent_store,
                    lookup_workspace=self.lookup_workspace,
                    workspace_machines_fn=self.super_agent_workspace_machines,
                    bridge_request_fn=self.super_agent_bridge_request,
                    team_store=self.team_store,
                    machine_names=self.machine_names,
                    archive_store=self.archive_store,
                    scope=scope,
                    period_label=label,
                    task_ids=[tid],
                )
            self.send_json(200, self.plan_store.summary_for_user(me, scope, pkey, label=label))
            return True

        return False
