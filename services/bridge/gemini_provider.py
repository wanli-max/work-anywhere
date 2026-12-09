"""Gemini (Antigravity CLI) provider for the Windows Work Anywhere bridge."""

import json
import copy
import forward_delivery
import forward_export
import queue_edit
import current_turn
import os
import sqlite3
import subprocess
import threading
import time
import uuid
from contextlib import closing
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname

HOME = Path.home()
STATE_FILE = HOME / ".config" / "voice-ide" / "gemini-state.json"
DEFAULT_AGY = HOME / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
PATHS_FILE = HOME / ".config" / "voice-ide" / "bridge-paths.json"
FALLBACK_MODELS = [
    {"id": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)", "provider": "gemini"},
    {"id": "gemini-4-neon-medium", "name": "Gemini 4 Neon (Medium)", "provider": "gemini"},
    {"id": "gemini-4-carbon-high", "name": "Gemini 4 Carbon (High)", "provider": "gemini"},
    {"id": "gemini-4-carbon-medium", "name": "Gemini 4 Carbon (Medium)", "provider": "gemini"},
]


def agy_binary() -> Path:
    try:
        paths = json.loads(PATHS_FILE.read_text(encoding="utf-8")) if PATHS_FILE.exists() else {}
        configured = paths.get("agy") or paths.get("gemini")
        if configured:
            return Path(configured)
    except (OSError, ValueError):
        pass
    return DEFAULT_AGY


def is_ready() -> bool:
    return agy_binary().is_file()


def project_id(root: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "gemini:" + str(Path(root).resolve()).lower()))


def parse_timestamp(value) -> float:
    try:
        if isinstance(value, (int, float)):
            return value / 1000.0 if value > 1e12 else float(value)
        if isinstance(value, str) and value:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        pass
    return 0.0


def uri_to_local_path(uri: str) -> str | None:
    if not uri:
        return None
    try:
        parsed = urlsplit(uri)
        if parsed.scheme == "file":
            raw = url2pathname(unquote(parsed.path))
        else:
            raw = uri
        resolved = Path(raw).resolve()
        if resolved.is_dir():
            return str(resolved)
    except (OSError, ValueError):
        pass
    return None


class GeminiProvider:
    @staticmethod
    def user_text(job):
        return job['draft_text'] if job.get('draft_text') is not None else job.get('input_text', '')

    def __init__(self):
        self.lock = threading.Condition(threading.RLock())
        self.state = self._load_state()
        self.processes: dict[str, subprocess.Popen] = {}
        self.model_cache = None
        self.model_cache_at = 0.0
        self.usage_cache = None
        self.usage_cache_at = 0.0
        self.started = False

    def _load_state(self) -> dict:
        if STATE_FILE.exists():
            try:
                data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    data.setdefault("threads", {})
                    data.setdefault("jobs", {})
                    data.setdefault("revision", 0)
                    return data
            except (OSError, ValueError):
                pass
        return {"threads": {}, "jobs": {}, "revision": 0}

    def _save(self) -> None:
        self.state["revision"] = self.state.get("revision", 0) + 1
        # Keep at most 60 finished jobs so gemini-state.json stays compact and fast.
        jobs = self.state.get("jobs", {})
        if len(jobs) > 80:
            finished = sorted(
                (jid for jid, j in jobs.items() if j.get("status") not in ("running", "waiting", "queued")),
                key=lambda jid: jobs[jid].get("finished_at") or jobs[jid].get("created_at") or 0,
            )
            for jid in finished[:-60]:
                jobs.pop(jid, None)
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.state, ensure_ascii=False)
        tmp = STATE_FILE.with_name(f".{STATE_FILE.name}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(payload, encoding="utf-8")
        for attempt in range(4):
            try:
                tmp.replace(STATE_FILE)
                break
            except PermissionError:
                if attempt == 3:
                    tmp.unlink(missing_ok=True)
                    raise
                time.sleep(0.05 * (attempt + 1))
        self.lock.notify_all()

    def start(self) -> None:
        with self.lock:
            if self.started:
                return
            self.started = True
            changed = False
            for job in self.state["jobs"].values():
                if job.get("status") == "running":
                    job.update(
                        status="failed",
                        error="桥接重启中断了任务，请查看结果后再决定是否重试",
                        finished_at=time.time(),
                    )
                    changed = True
            if changed:
                self._save()
        try:
            self.refresh_native()
        except Exception:
            pass
        threading.Thread(target=self._native_monitor, daemon=True).start()
        for _ in range(6):
            threading.Thread(target=self._worker, daemon=True).start()

    def revision_signature(self) -> tuple:
        with self.lock:
            jobs = tuple(
                sorted(
                    (
                        jid,
                        j.get("status"),
                        len(msgs := self.state["threads"].get(j.get("thread_id", ""), {}).get("messages", [])),
                        len(msgs[-1].get("text", "")) if msgs else 0,
                        int(self.state["threads"].get(j.get("thread_id", ""), {}).get("updated_at", 0) * 10),
                    )
                    for jid, j in self.state["jobs"].items()
                )
            )
            return (self.state.get("revision", 0), jobs)

    def models(self) -> list[dict]:
        if not is_ready():
            return []
        now = time.monotonic()
        if self.model_cache is not None and now - self.model_cache_at < 600:
            return list(self.model_cache)
        result = [{"id": "default", "name": "Gemini 默认", "provider": "gemini"}]
        parsed = []
        try:
            proc = subprocess.run(
                [str(agy_binary()), "models"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    if "\t" in line:
                        mid, name = line.split("\t", 1)
                        mid, name = mid.strip(), name.strip()
                        if mid and not mid.startswith("Fetching"):
                            parsed.append({"id": mid, "name": name or mid, "provider": "gemini"})
        except (OSError, subprocess.TimeoutExpired):
            pass
        result.extend(parsed or FALLBACK_MODELS)
        self.model_cache = result
        self.model_cache_at = now
        return list(result)

    def usage(self) -> dict:
        if not is_ready():
            return {}
        now = time.monotonic()
        if self.usage_cache is not None and now - self.usage_cache_at < 60:
            return dict(self.usage_cache)
        primary = None
        secondary = None
        try:
            proc = subprocess.run(
                [str(agy_binary()), "usage"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    parts = [p.strip() for p in line.split("\t")]
                    if len(parts) < 3 or "gemini" not in parts[0].lower():
                        continue
                    label, pct_str = parts[1].lower(), parts[2].rstrip("%")
                    try:
                        remaining = float(pct_str)
                    except ValueError:
                        continue
                    used = max(0.0, min(100.0, 100.0 - remaining))
                    resets_at = int(parse_timestamp(parts[3])) if len(parts) > 3 else 0
                    if resets_at <= 0:
                        resets_at = None
                    if "weekly" in label:
                        secondary = {"windowDurationMins": 10080, "usedPercent": used, "resetsAt": resets_at}
                    elif "five hour" in label or "5" in label:
                        primary = {"windowDurationMins": 300, "usedPercent": used, "resetsAt": resets_at}
        except (OSError, subprocess.TimeoutExpired):
            if self.usage_cache is not None:
                return {**self.usage_cache, "stale": True}
            return {"error": "Gemini 额度暂时无法读取"}
        data = {"rateLimits": {"primary": primary, "secondary": secondary}} if (primary or secondary) else {}
        self.usage_cache = data
        self.usage_cache_at = now
        return dict(data)

    def _discover_native(self) -> list[dict]:
        found: dict[str, dict] = {}
        for directory in ("antigravity", "antigravity-cli"):
            base = HOME / ".gemini" / directory
            db_path = base / "conversation_summaries.db"
            if not db_path.is_file():
                continue
            try:
                with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
                    db.row_factory = sqlite3.Row
                    for row in db.execute("SELECT * FROM conversation_summaries"):
                        if row["parent_conversation_id"] or row["nesting_depth"]:
                            continue
                        cid = row["conversation_id"]
                        native = base / "conversations" / (cid + ".db")
                        if not native.is_file():
                            continue
                        raw_uris = row["workspace_uris"] or "[]"
                        try:
                            uris = json.loads(raw_uris) if raw_uris.strip().startswith("[") else [raw_uris]
                        except ValueError:
                            uris = []
                        cwd = next((p for u in uris if (p := uri_to_local_path(u))), None)
                        if not cwd:
                            chat_root = HOME / ".workanywhere-chat"
                            chat_root.mkdir(parents=True, exist_ok=True)
                            cwd = str(chat_root.resolve())
                        item = {
                            "id": cid,
                            "native_id": cid,
                            "provider": "gemini",
                            "cwd": cwd,
                            "title": (row["title"] or "Gemini 会话").strip()[:140],
                            "updated_at": parse_timestamp(row["last_modified_time"]),
                            "model": "default",
                            "resumable": True,
                            "native_path": str(native),
                            "archived": False,
                            "external_active": row["status"] in ("CASCADE_RUN_STATUS_RUNNING", "CASCADE_RUN_STATUS_PENDING"),
                        }
                        prev = found.get(cid)
                        if prev is None or prev["updated_at"] < item["updated_at"]:
                            found[cid] = item
            except (sqlite3.Error, OSError):
                continue
        return list(found.values())

    def refresh_native(self) -> None:
        if not is_ready():
            return
        discovered = self._discover_native()
        with self.lock:
            deleted = set(self.state.get("deleted_threads") or [])
            by_native = {
                t.get("native_id", t["id"]): t
                for t in self.state["threads"].values()
            }
            changed = False
            for src in discovered:
                if src["id"] in deleted or src["native_id"] in deleted:
                    continue
                item = by_native.get(src["native_id"])
                if item is None:
                    item = {**src, "messages": [], "imported": True}
                    self.state["threads"][item["id"]] = item
                    changed = True
                else:
                    active = any(
                        j.get("thread_id") == item["id"] and j.get("status") == "running"
                        for j in self.state["jobs"].values()
                    )
                    fields = ["native_path", "cwd", "archived", "external_active"]
                    if item.get("imported") and not active and not item.get("custom_title"):
                        fields.extend(["updated_at", "title"])
                    stale_ext = (time.time() - src["updated_at"]) > 180
                    last_finished = max(
                        (j.get("finished_at") or 0 for j in self.state["jobs"].values() if j.get("thread_id") == item["id"]),
                        default=0,
                    )
                    if last_finished >= src["updated_at"] - 5:
                        stale_ext = True
                    for field in fields:
                        if field == "external_active":
                            val = False if (active or stale_ext) else src[field]
                        else:
                            val = src[field]
                        if item.get(field) != val:
                            item[field] = val
                            changed = True
            if changed:
                self._save()

    def _native_monitor(self) -> None:
        while True:
            try:
                self.refresh_native()
            except Exception:
                pass
            time.sleep(5)

    def projects(self, base_projects: list[dict]) -> list[dict]:
        if not is_ready():
            return []
        roots: dict[str, dict] = {}
        for p in base_projects:
            root = str(Path(p["root"]).resolve())
            if Path(root).is_dir():
                pid = project_id(root)
                roots[pid] = {
                    "id": pid,
                    "name": p["name"],
                    "root": root,
                    "provider": "gemini",
                    "threads": [],
                    **({"plain_chat": True} if p.get("plain_chat") else {}),
                }
        voice_ide = HOME / "Documents" / "ChatGPT" / "voice-ide"
        if voice_ide.is_dir():
            root = str(voice_ide.resolve())
            pid = project_id(root)
            roots.setdefault(
                pid,
                {"id": pid, "name": "work-anywhere", "root": root, "provider": "gemini", "threads": []},
            )
        with self.lock:
            for item in self.state["threads"].values():
                cwd = item.get("cwd") or ""
                if not cwd:
                    continue
                resolved = str(Path(cwd).resolve()) if Path(cwd).exists() else cwd
                pid = project_id(resolved)
                if pid not in roots:
                    # Match parent project if inside a known root
                    matched = None
                    try:
                        p_cwd = Path(resolved)
                        candidates = [
                            (len(entry["root"]), entry)
                            for entry in roots.values()
                            if p_cwd == Path(entry["root"]) or Path(entry["root"]) in p_cwd.parents
                        ]
                        if candidates:
                            matched = max(candidates, key=lambda x: x[0])[1]
                    except OSError:
                        pass
                    if matched:
                        pid = matched["id"]
                    else:
                        is_chat = resolved.lower() == str((HOME / ".workanywhere-chat").resolve()).lower()
                        roots[pid] = {
                            "id": pid,
                            "name": "普通对话" if is_chat else (Path(resolved).name or resolved),
                            "root": resolved,
                            "provider": "gemini",
                            "threads": [],
                            **({"plain_chat": True} if is_chat else {}),
                        }
                jobs = [j for j in self.state["jobs"].values() if j.get("thread_id") == item["id"]]
                running = bool(item.get("external_active")) or any(j.get("status") in ("running", "queued") for j in jobs)
                waiting = any(j.get("status") == "waiting" for j in jobs)
                active = running or waiting
                roots[pid]["threads"].append({
                    "id": item["id"],
                    "title": item.get("title") or "Gemini 会话",
                    "updated_at": item.get("updated_at") or 0,
                    "model": item.get("model") or "default",
                    "provider": "gemini",
                    "status": {"type": "active" if active else "idle"},
                    "runtime_phase": "running" if running else "waiting" if waiting else "idle",
                    "queued_count": sum(1 for j in jobs if j.get("status") == "waiting"),
                    "can_accept_input": True,
                    "can_edit_queued": True,
                    **self.interrupt_status(item['id']),
                    "cwd": resolved,
                    **({"plain_chat": True} if roots[pid].get("plain_chat") else {}),
                })
        for proj in roots.values():
            proj["threads"].sort(key=lambda t: t.get("updated_at") or 0, reverse=True)
        return list(roots.values())

    def find_project(self, pid: str, base_projects: list[dict]) -> dict | None:
        return next((p for p in self.projects(base_projects) if p["id"] == pid), None)

    def has_thread(self, thread_id: str) -> bool:
        with self.lock:
            return isinstance(self.state.get("threads"), dict) and thread_id in self.state["threads"]

    def get_thread(self, thread_id: str) -> dict | None:
        with self.lock:
            item = self.state["threads"].get(thread_id)
            return dict(item) if item else None

    def has_job(self, job_id: str) -> bool:
        with self.lock:
            return isinstance(self.state.get("jobs"), dict) and job_id in self.state["jobs"]

    def get_job(self, job_id: str) -> dict | None:
        with self.lock:
            job = self.state["jobs"].get(job_id)
            if not job:
                return None
            data = {
                "id": job["id"],
                "thread_id": job.get("thread_id"),
                "status": job.get("status"),
                "final_message": job.get("final_message"),
                "error": job.get("error"),
                "events": [],
                "next": 0,
            }
            if job.get("status") == "failed":
                data["input_text"] = self.user_text(job)
                data["attachments"] = job.get("attachments", [])
                data["attachment_schema"] = 1
            for key in ('reply_message_id', 'reply_export_error', 'reply_identity_pending'):
                if key in job: data[key] = job[key]
            if job.get('interrupt_request'):
                data['interrupt_request'] = dict(job['interrupt_request'])
            return data

    def reply_snapshots(self, thread_id, wanted):
        with self.lock:
            jobs = self.state.get('jobs')
            if not isinstance(jobs, dict) or any(not isinstance(job, dict) for job in jobs.values()):
                raise RuntimeError('Gemini任务状态不可用，未根据其他消息猜测')
            return {row['id']: dict(row) for job in self.state['jobs'].values()
                    if job.get('thread_id') == thread_id and job.get('status') == 'completed'
                    and isinstance(job.get('reply_snapshot'), dict) for row in [job['reply_snapshot']]
                    if row.get('id') in wanted and row.get('role') == 'assistant' and row.get('phase') == 'final_answer'}

    def _native_history(self, item: dict, *, full_text=False, strict=False) -> list[dict]:
        native_path = item.get("native_path")
        if not native_path:
            return []
        db_path = Path(native_path).parent.parent / "conversation_summaries.db"
        if not db_path.is_file():
            if strict: raise RuntimeError('原生Gemini历史暂不可用')
            return []
        records = []
        try:
            with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
                rows = db.execute(
                    "SELECT user_body,agent_body,user_step_byte_offsets,agent_step_byte_offsets "
                    "FROM conversations_fts WHERE conversation_id=? ORDER BY CAST(chunk_index AS INTEGER)",
                    (item["native_id"],),
                )
                for user, assistant, user_offsets, assistant_offsets in rows:
                    for role, body, offsets in (("user", user, user_offsets), ("assistant", assistant, assistant_offsets)):
                        raw = (body or "").encode("utf-8")
                        positions = json.loads(offsets or "[]")
                        for idx, (step, start) in enumerate(positions):
                            end = positions[idx + 1][1] if idx + 1 < len(positions) else len(raw)
                            text = raw[start:end].decode("utf-8", errors="replace").strip()
                            if text:
                                records.append({
                                    "id": f"{item['id']}:step:{step}",
                                    "role": role,
                                    "text": text[:forward_export.MAX_TEXT + 1] if full_text else text[:30000],
                                    "phase": "final_answer" if role == "assistant" else None,
                                    "_step": step,
                                })
        except (sqlite3.Error, OSError, ValueError):
            if strict: raise RuntimeError('原生Gemini历史暂不可用') from None
            return []
        records.sort(key=lambda r: r.pop("_step"))
        return records

    @staticmethod
    def _normalize_messages(messages: list[dict], running: bool = False) -> list[dict]:
        """Ensure historical turns with old ':live' IDs place final_answer AFTER their commands
        and only the very last message of an actively running turn can retain streaming=True."""
        out: list[dict] = []
        n = len(messages)
        i = 0
        while i < n:
            m = messages[i]
            mid = m.get("id") or ""
            if m.get("role") == "assistant" and mid.endswith(":live"):
                job_prefix = mid[:-5]  # "<job_id>"
                cmd_prefix = job_prefix + ":cmd:"
                cmds = []
                j = i + 1
                while j < n and (messages[j].get("id") or "").startswith(cmd_prefix):
                    c = dict(messages[j])
                    if m.get("phase") == "final_answer" or not m.get("streaming"):
                        c["streaming"] = False
                    cmds.append(c)
                    j += 1
                if cmds:
                    out.extend(cmds)
                    out.append(m)
                    i = j
                    continue
            out.append(m)
            i += 1
        last_idx = len(out) - 1
        cleaned: list[dict] = []
        for idx, m in enumerate(out):
            if m.get("streaming") and (not running or idx < last_idx):
                m = {**m, "streaming": False}
            cleaned.append(m)
        return cleaned

    def history(self, thread_id: str, cursor: str | None, limit: int = 20, *, export_text=False) -> dict:
        with self.lock:
            item = self.state["threads"].get(thread_id)
            if not item:
                raise KeyError("会话不存在")
            own = list(item.get("messages", []))
            native = self._native_history(item, full_text=export_text, strict=export_text) if item.get("native_path") else []
            if native:
                first_user = next((m["text"] for m in own if m.get("role") == "user"), None)
                if first_user:
                    cut = next((i for i, m in enumerate(native) if m["role"] == "user" and m["text"] == first_user), len(native))
                    native = native[:cut]
                messages = native + own
            else:
                messages = own
            is_running = any(
                j.get("thread_id") == thread_id and j.get("status") == "running"
                for j in self.state["jobs"].values()
            )
            queued = []
            for job in sorted(self.state["jobs"].values(), key=lambda entry: entry.get('created_at', 0)):
                if job.get("thread_id") == thread_id and job.get("status") == "waiting":
                    queued.append({'id': job['id'], 'preview': self.user_text(job), 'version': job.get('edit_version', 0),
                                   'attachments': job.get('attachments', [])})
                    messages.append({"id": job["id"] + ":user", "role": "user", "text": self.user_text(job), "attachments": job.get("attachments", [])})
                    messages.append({"id": job["id"] + ":waiting", "role": "system", "text": "任务已收到，等待执行"})
        messages = self._normalize_messages(messages, running=is_running)
        end = len(messages) if not cursor else min(len(messages), int(cursor))
        # Count pagination budget by conversation messages (user/assistant/system), not command steps,
        # so a long run of tool calls never pushes the final answer off the initial page.
        target_conv = max(limit * 2, 6)
        conv_count = 0
        start = end
        min_start = max(0, end - 240)
        while start > min_start and conv_count < target_conv:
            start -= 1
            if messages[start].get("role") != "command":
                conv_count += 1
        return {"messages": messages[start:end], "next_cursor": str(start) if start else None,
                "queued_instructions": queued}

    def submit(self, thread_id: str | None, cwd: str, prompt: str, model: str | None, mode: str, *, bundle=None, store=None, delivery=None) -> dict:
        chosen_model = model or "default"
        valid_models = {m["id"] for m in self.models()}
        if chosen_model not in valid_models:
            raise ValueError("所选 Gemini 模型不可用，请刷新模型列表后重试")
        with self.lock:
            if not isinstance(self.state.get('jobs'), dict) or not isinstance(self.state.get('threads'), dict):
                raise RuntimeError('Gemini任务状态不可用，请核对状态文件后重试')
            previous_state = copy.deepcopy(self.state)
            if thread_id is not None:
                if thread_id not in self.state["threads"]:
                    raise KeyError("会话不存在")
                item = self.state["threads"][thread_id]
                if item.get("external_active"):
                    raise RuntimeError("这条会话正在本机 Antigravity 中运行，请等待完成后再续聊")
                if mode == "immediate" and any(
                    j.get("thread_id") == thread_id and j.get("status") in ("running", "waiting")
                    for j in self.state["jobs"].values()
                ):
                    raise RuntimeError("这条会话正在执行，请选择排队执行")
            else:
                if not Path(cwd).is_dir():
                    raise ValueError("项目目录不存在")
                thread_id = str(uuid.uuid4())
                self.state["threads"][thread_id] = {
                    "id": thread_id,
                    "native_id": thread_id,
                    "provider": "gemini",
                    "cwd": str(Path(cwd).resolve()),
                    "title": (prompt.strip().splitlines() or ["附件消息"])[0][:80],
                    "updated_at": time.time(),
                    "model": chosen_model,
                    "resumable": False,
                    "messages": [],
                }
            is_busy = any(
                j.get("thread_id") == thread_id and j.get("status") in ("running", "waiting", "queued")
                for j in self.state["jobs"].values()
            )
            initial_status = "waiting" if is_busy else "queued"
            job_id = delivery["id"] if delivery else uuid.uuid4().hex
            self.state["jobs"][job_id] = {
                "id": job_id,
                "thread_id": thread_id,
                "status": initial_status,
                "input_text": bundle["input_text"] if bundle else prompt,
                "draft_text": prompt,
                "attachments": bundle["attachments"] if bundle else [],
                "attachment_schema": 1,
                **({"_forward_delivery": delivery["fingerprint"]} if delivery else {}),
                "model": chosen_model,
                "created_at": time.time(),
            }
            try:
                if bundle and bundle['attachments']:
                    if store is None: raise ValueError('附件存储未就绪')
                    store.bind(bundle['attachments'], thread_id, job_id, job_id + ':user', text=prompt)
                    store.register_delivery(thread_id, job_id, bundle['input_text'])
                self._save()
            except Exception:
                self.state = previous_state
                raise
            return {"job_id": job_id, "thread_id": thread_id, "status": initial_status,
                    "attachments": bundle['attachments'] if bundle else [], 'attachment_schema': 1}

    def edit_waiting_job(self, job_id, payload=None):
        with self.lock:
            job = self.state['jobs'].get(job_id)
            if payload is None:
                return queue_edit.snapshot(job, self.user_text)
            updated = queue_edit.candidate(job, payload, self.user_text)
            revision = self.state.get('revision', 0) + 1
            durable = {**self.state, 'jobs': {**self.state['jobs'], job_id: updated}, 'revision': revision}
            queue_edit.atomic_json(STATE_FILE, durable)
            self.state['jobs'][job_id], self.state['revision'] = updated, revision
            self.lock.notify_all()
            return queue_edit.snapshot(updated, self.user_text)

    def queue_action(self, job_id: str, action: str) -> dict | None:
        with self.lock:
            job = self.state["jobs"].get(job_id)
            if job and action == "cancel" and job.get("status") == "cancelled":
                return {"job_id": job_id, "thread_id": job["thread_id"], "status": "cancelled"}
            if not job or job.get("status") != "waiting":
                return None
            if action == "cancel":
                previous = dict(job)
                job.update(status="cancelled", finished_at=time.time())
                try:
                    self._save()
                except BaseException:
                    job.clear()
                    job.update(previous)
                    raise
                return {"job_id": job_id, "thread_id": job["thread_id"], "status": "cancelled"}
            # For 'run', move it to front of queue by resetting created_at
            job["created_at"] = 0
            self._save()
            return {"job_id": job_id, "status": "waiting"}

    def rename_thread(self, thread_id: str, title: str) -> dict:
        with self.lock:
            item = self.state["threads"].get(thread_id)
            if not item:
                raise KeyError("会话不存在")
            item["title"] = title
            item["custom_title"] = True
            self._save()
            return {"thread_id": thread_id, "title": title}

    def fork_thread(self, thread_id: str, title: str) -> dict:
        with self.lock:
            source = self.state["threads"].get(thread_id)
            if not source:
                raise KeyError("会话不存在")
            own = list(source.get("messages", []))
            native = self._native_history(source) if source.get("native_path") else []
            if native:
                first_user = next((m["text"] for m in own if m.get("role") == "user"), None)
                if first_user:
                    cut = next((i for i, m in enumerate(native) if m["role"] == "user" and m["text"] == first_user), len(native))
                    native = native[:cut]
                base_messages = native + own
            else:
                base_messages = own
            new_id = str(uuid.uuid4())
            copied = [
                {**m, "id": f"{new_id}:fork:{idx}"}
                for idx, m in enumerate(base_messages)
            ]
            # Build compact prior transcript so the first turn on the forked thread has full context.
            transcript_lines = []
            for m in base_messages:
                if m.get("role") in ("user", "assistant") and m.get("text"):
                    who = "User" if m["role"] == "user" else "Assistant"
                    transcript_lines.append(f"{who}: {m['text']}")
            fork_context = "\n\n".join(transcript_lines)[-24000:]
            self.state["threads"][new_id] = {
                "id": new_id,
                "native_id": new_id,
                "provider": "gemini",
                "cwd": source.get("cwd", str(HOME)),
                "title": title,
                "custom_title": True,
                "updated_at": time.time(),
                "model": source.get("model") or "default",
                "resumable": False,
                "messages": copied,
                "fork_context": fork_context,
            }
            self._save()
            return {"thread_id": new_id, "title": title}

    def interrupt_status(self, thread_id):
        with self.lock:
            job = next((entry for entry in self.state['jobs'].values() if entry.get('thread_id') == thread_id and entry.get('status') == 'running'), None)
            process = self.processes.get(thread_id)
            if job and process and process.poll() is None:
                return {'can_stop_current': True, 'interrupt_control': {'job_id': job['id'], 'turn_id': job['id']}}
            return {'can_stop_current': False, 'interrupt_control': None,
                    'stop_reason': '当前轮次尚未就绪，或由原生窗口执行；网页无法确认中断目标，请同步状态或在原窗口停止'}

    def interrupt_current_turn(self, thread_id, payload):
        job_id, token = current_turn.target(payload)
        with self.lock:
            job = self.state['jobs'].get(job_id)
            if not job or job.get('thread_id') != thread_id:
                raise current_turn.TurnError(404, '当前任务不属于这条会话')
            if token != job_id:
                raise current_turn.TurnError(409, '当前轮次已变化，未停止其他任务')
            if job.get('status') != 'running':
                return current_turn.result(job_id, token, 'already_finished')
            process = self.processes.get(thread_id)
            if not process:
                raise current_turn.TurnError(409, '当前执行器尚未就绪，或已结束，请同步状态')
            if process.poll() is not None:
                return current_turn.result(job_id, token, 'already_finished')
            if job.get('interrupt_request', {}).get('status') in ('requested', 'completed'):
                return current_turn.result(job_id, token)
            previous = dict(job)
            job['cancel_requested'] = True
            job['interrupt_request'] = {'turn_id': token, 'status': 'requested'}
            try:
                self._save()
            except OSError:
                job.clear(); job.update(previous)
                raise
            try:
                process.terminate()
            except OSError:
                job.clear(); job.update(previous)
                self._save()
                raise
            return current_turn.result(job_id, token)

    def stop_thread(self, thread_id: str) -> bool:
        with self.lock:
            proc = self.processes.get(thread_id)
            stopped = False
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                    stopped = True
                except OSError:
                    pass
            item = self.state["threads"].get(thread_id)
            if item and item.get("external_active"):
                item["external_active"] = False
                self._save(force=True)
                stopped = True
            return stopped

    def delete_thread(self, thread_id: str) -> dict:
        with self.lock:
            item = self.state["threads"].get(thread_id)
            if not item:
                raise KeyError("会话不存在")
            proc = self.processes.pop(thread_id, None)
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
            now = time.time()
            for j in self.state["jobs"].values():
                if j.get("thread_id") == thread_id and j.get("status") in ("waiting", "queued", "running"):
                    j["status"] = "cancelled"
                    j["finished_at"] = now
            deleted = self.state.setdefault("deleted_threads", [])
            for key in (thread_id, item.get("native_id")):
                if key and key not in deleted:
                    deleted.append(key)
            if len(deleted) > 500:
                del deleted[:-500]
            self.state["threads"].pop(thread_id, None)
            self._save(force=True)
            return {"deleted": True, "thread_id": thread_id}

    def forward_delivery_receipt(self, ident, intent):
        with self.lock:
            jobs = self.state.get('jobs')
            memory_job = jobs.get(ident) if isinstance(jobs, dict) else None
            if not isinstance(memory_job, dict) or memory_job.get('_forward_delivery') != intent: return None
            try: saved = json.loads(STATE_FILE.read_text(encoding='utf-8'))
            except FileNotFoundError: return None
            except (ValueError, UnicodeError): raise RuntimeError('Gemini任务状态文件不可用') from None
            if not isinstance(saved, dict) or not isinstance(saved.get('jobs'), dict) or not isinstance(saved.get('threads'), dict):
                raise RuntimeError('Gemini任务状态文件不可用')
            job = saved['jobs'].get(ident)
            if not job or job.get('_forward_delivery') != intent or job.get('thread_id') not in saved['threads']: return None
            return {'job_id': ident, 'thread_id': job['thread_id'], 'status': job['status'],
                    'attachments': job.get('attachments', []), 'attachment_schema': 1}

    def delivery_admitted(self, job):
        intent = job.get('_forward_delivery')
        if not intent: return True
        try:
            return forward_delivery.DeliveryStore(HOME / '.config' / 'voice-ide' / 'forward-deliveries').admitted(job['id'], intent)
        except (OSError, sqlite3.Error): return False

    def _claim_job(self) -> dict | None:
        busy = {j["thread_id"] for j in self.state["jobs"].values() if j.get("status") == "running"}
        waiting = sorted(
            (
                j for j in self.state["jobs"].values()
                if j.get("status") in ("waiting", "queued")
                and j["thread_id"] not in busy
                and not self.state["threads"].get(j["thread_id"], {}).get("external_active")
                and self.delivery_admitted(j)
            ),
            key=lambda j: j.get("created_at", 0),
        )
        if not waiting:
            return None
        job = waiting[0]
        job["status"] = "running"
        self._save()
        return job

    def _worker(self) -> None:
        while True:
            with self.lock:
                job = self._claim_job()
                if not job:
                    self.lock.wait(3)
                    continue
            self._execute(job)

    def _execute(self, job: dict) -> None:
        thread_id = job["thread_id"]
        with self.lock:
            item = self.state["threads"][thread_id]
            item["updated_at"] = time.time()
            item["model"] = job["model"]
            item["messages"].append({"id": job["id"] + ":user", "role": "user", "text": self.user_text(job), "attachments": job.get("attachments", [])})
            resume = bool(item.get("resumable"))
            native_id = item.get("native_id", thread_id)
            cwd = Path(item.get("cwd", str(HOME)))
            fork_context = item.get("fork_context") if not resume else None
            self._save()

        process = None
        stderr_worker = None
        stop_watchdog = None
        result = None
        streamed_chunks: list[str] = []
        step_chunks: dict[int, list[str]] = {}
        try:
            prompt_text = job["input_text"]
            if fork_context:
                prompt_text = (
                    "This conversation was forked from an earlier session. "
                    "Here is the prior conversation transcript for context:\n\n"
                    f"{fork_context}\n\n"
                    "---\nContinue from here with the user's new message:\n"
                    f"{prompt_text}"
                )
            command = [
                str(agy_binary()),
                "-p",
                prompt_text,
                "--output-format",
                "stream-json",
                "--dangerously-skip-permissions",
            ]
            if resume and native_id:
                command += ["--conversation", native_id]
            if job["model"] != "default":
                command += ["--model", job["model"]]

            process = subprocess.Popen(
                command,
                cwd=str(cwd),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            stderr_chunks: list[str] = []

            def drain_stderr():
                if process.stderr is None:
                    return
                try:
                    for err_line in process.stderr:
                        if sum(len(x) for x in stderr_chunks) < 2000:
                            stderr_chunks.append(err_line)
                except OSError:
                    pass

            stderr_worker = threading.Thread(target=drain_stderr, daemon=True)
            stderr_worker.start()
            with self.lock:
                self.processes[thread_id] = process

            timed_out = False
            stop_watchdog = threading.Event()
            last_activity = [time.monotonic()]
            IDLE_TIMEOUT = 1800  # Only kill after 30 min of complete silence; active sessions run indefinitely.

            def watchdog():
                nonlocal timed_out
                while not stop_watchdog.wait(15):
                    if process.poll() is not None:
                        return
                    if time.monotonic() - last_activity[0] >= IDLE_TIMEOUT:
                        timed_out = True
                        try:
                            process.terminate()
                        except OSError:
                            pass
                        return

            threading.Thread(target=watchdog, daemon=True).start()

            assert process.stdout is not None
            last_stream_save = 0.0
            for line in process.stdout:
                last_activity[0] = time.monotonic()
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                kind = event.get("event")
                if kind == "init" and event.get("conversation_id"):
                    with self.lock:
                        item["native_id"] = event["conversation_id"]
                        item["resumable"] = True
                        self._save()
                elif kind == "step_update":
                    step = event.get("step_update", {})
                    step_type = step.get("step_type") or ""
                    step_index = step.get("step_index", 0)
                    if step_type == "agent_response" and step.get("text_delta"):
                        streamed_chunks.append(step["text_delta"])
                        chunks = step_chunks.setdefault(step_index, [])
                        chunks.append(step["text_delta"])
                        combined = "".join(chunks)[:30000]
                        step_msg_id = f"{job['id']}:msg:{step_index}"
                        now_mono = time.monotonic()
                        with self.lock:
                            for prev in item["messages"]:
                                if prev.get("streaming") and prev.get("id") != step_msg_id:
                                    prev["streaming"] = False
                            existing = next((m for m in reversed(item["messages"]) if m.get("id") == step_msg_id), None)
                            if existing:
                                existing["text"] = combined
                                existing["streaming"] = True
                            else:
                                item["messages"].append({
                                    "id": step_msg_id,
                                    "role": "assistant",
                                    "phase": "commentary",
                                    "text": combined,
                                    "streaming": True,
                                })
                            item["updated_at"] = time.time()
                            self.state["revision"] = self.state.get("revision", 0) + 1
                            if now_mono - last_stream_save >= 3.0:
                                last_stream_save = now_mono
                                self._save()
                    elif step_type and step_type not in ("user_input", "system_message", "agent_response", "unknown"):
                        tool_name = step.get("tool_name") or step_type
                        params = (step.get("tool_info") or {}).get("parameters") or step
                        if not isinstance(params, dict):
                            params = {}
                        summary = ""
                        if "command" in tool_name.lower() or params.get("CommandLine") or params.get("command"):
                            cmd_str = str(params.get("toolSummary") or params.get("CommandLine") or params.get("command") or "").strip()
                            summary = ("$ " + cmd_str[:160]) if cmd_str else ("▶ " + tool_name)
                        elif params.get("Path") or params.get("path"):
                            fname = Path(str(params.get("Path") or params.get("path"))).name
                            summary = f"▶ {tool_name} · {fname}"
                        else:
                            summary = f"▶ {tool_name}"
                        cmd_id = f"{job['id']}:cmd:{step_index}"
                        is_streaming = step.get("state") != "DONE"
                        now_mono = time.monotonic()
                        with self.lock:
                            for prev in item["messages"]:
                                if prev.get("role") == "assistant" and prev.get("streaming"):
                                    prev["streaming"] = False
                            existing = next((m for m in reversed(item["messages"]) if m.get("id") == cmd_id), None)
                            if existing:
                                existing["streaming"] = is_streaming
                            else:
                                item["messages"].append({
                                    "id": cmd_id,
                                    "role": "command",
                                    "phase": "command",
                                    "text": summary,
                                    "streaming": is_streaming,
                                })
                            item["updated_at"] = time.time()
                            self.state["revision"] = self.state.get("revision", 0) + 1
                            if not is_streaming or now_mono - last_stream_save >= 3.0:
                                last_stream_save = now_mono
                                self._save()
                elif kind == "result":
                    value = event.get("result", {})
                    result = {
                        "is_error": value.get("status") != "SUCCESS",
                        "status": value.get("status") or "",
                        "error": (value.get("error") or value.get("message") or "").strip(),
                        "result": (value.get("response") or "").strip(),
                    }
                    break
            try:
                code = process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    process.terminate()
                    code = process.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        process.kill()
                    except OSError:
                        pass
                    code = 0 if (result and not result.get("is_error")) else -1
            if not result or result.get("is_error") or (code and not result):
                if timed_out:
                    raise RuntimeError("Gemini 连续 30 分钟无任何输出已自动终止，可发送「继续」断点续跑")
                detail = (result.get("error") if result else "") or "".join(stderr_chunks).strip()
                detail = " ".join(detail.split())[:180]
                if detail:
                    raise RuntimeError(f"Gemini 执行未成功：{detail}")
                raise RuntimeError(f"Gemini 执行未成功（退出码 {code}），请稍后重试或发送「继续」")
            with self.lock:
                job_prefix = job["id"] + ":"
                for m in item["messages"]:
                    if (m.get("id") or "").startswith(job_prefix) and m.get("streaming"):
                        m["streaming"] = False
                final = result.get("result") or "".join(streamed_chunks).strip()
                last_msg = item["messages"][-1] if item["messages"] else None
                if last_msg and last_msg.get("role") == "assistant" and (last_msg.get("id") or "").startswith(job_prefix + "msg:"):
                    if final:
                        last_msg["text"] = final[:30000]
                    last_msg["phase"] = "final_answer"
                    last_msg["streaming"] = False
                elif final:
                    item["messages"].append({
                        "id": job["id"] + ":final",
                        "role": "assistant",
                        "phase": "final_answer",
                        "text": final[:30000],
                    })
                if final:
                    mid = last_msg['id'] if last_msg and last_msg.get('role') == 'assistant' and (last_msg.get('id') or '').startswith(job_prefix + 'msg:') else job['id'] + ':final'
                    job['reply_message_id'] = mid
                    job['reply_snapshot'] = {'id': mid, 'role': 'assistant', 'phase': 'final_answer',
                                             'text': final[:forward_export.MAX_TEXT + 1]}
                job["status"] = "completed"
                job["final_message"] = final[:4000] if final else ""
                job["finished_at"] = time.time()
                item["resumable"] = True
                item.pop("fork_context", None)
        except Exception as exc:
            with self.lock:
                job["status"] = "failed"
                job["error"] = str(exc)[:250] if isinstance(exc, RuntimeError) else "Gemini 进程启动失败，请检查桥接服务"
                job["finished_at"] = time.time()
        finally:
            if stop_watchdog:
                stop_watchdog.set()
            if process and process.poll() is not None:
                if stderr_worker: stderr_worker.join(timeout=1)
                for stream in (process.stdout, process.stderr if not stderr_worker or not stderr_worker.is_alive() else None):
                    if stream:
                        try: stream.close()
                        except OSError: pass
            with self.lock:
                if job.get('cancel_requested'):
                    job['status'] = 'cancelled'
                    job['error'] = '已停止当前轮次'
                    if job.get('interrupt_request'):
                        job['interrupt_request']['status'] = 'completed'
                job_prefix = job["id"] + ":"
                for m in item["messages"]:
                    if (m.get("id") or "").startswith(job_prefix) and m.get("streaming"):
                        m["streaming"] = False
                if self.processes.get(thread_id) is process:
                    self.processes.pop(thread_id, None)
                item["updated_at"] = time.time()
                item["messages"].append({
                    "id": job["id"] + ":end",
                    "role": "system",
                    "phase": "turn_interrupted" if job['status'] == 'cancelled' else "turn_completed" if job["status"] == "completed" else "turn_failed",
                    "text": "已停止当前轮次" if job['status'] == 'cancelled' else "本轮已完成" if job["status"] == "completed" else job.get("error", "执行失败"),
                    "completed_at": time.time(),
                })
                self._save()
