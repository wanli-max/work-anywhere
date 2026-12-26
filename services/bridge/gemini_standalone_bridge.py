"""Standalone Windows Gemini (Antigravity CLI) bridge for Work Anywhere.

Listens only on loopback and maintains a restricted reverse SSH tunnel.
Reads paths, port, device name, and project directories from
~/.config/voice-ide/bridge-paths.json and the bridge token from
~/.config/voice-ide/bridge-token.
"""

import hmac
import copy
import gemini_links
import session_policy
import native_sessions
import queue_recovery
import queue_edit
import current_turn
import forward_export
import forward_delivery
import json
import os
import queue
import re
import sqlite3
import subprocess
import threading
import time
import uuid
from contextlib import closing
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from urllib.request import url2pathname
from file_preview import PreviewError, preview_file, normalize_message_links, gemini_artifact_roots
from image_attachments import MAX_REQUEST_BYTES
from attachment_store import AttachmentStore, AttachmentError
from attachment_http import serve_asset
from image_http import serve_image
from file_http import serve_file

HOME = Path.home()
CFG_DIR = HOME / ".config" / "voice-ide"
TOKEN_FILE = Path(os.environ.get("VOICEIDE_BRIDGE_TOKEN_FILE", CFG_DIR / "bridge-token"))
PATHS_FILE = CFG_DIR / "bridge-paths.json"
STATE_FILE = CFG_DIR / "gemini-state.json"

PATHS = json.loads(PATHS_FILE.read_text(encoding="utf-8")) if PATHS_FILE.exists() else {}
SSH_KEY = Path(os.environ.get("VOICEIDE_BRIDGE_SSH_KEY", PATHS.get("ssh_key") or HOME / ".ssh" / "workanywhere_bridge"))
SERVER = os.environ.get("VOICEIDE_BRIDGE_SERVER", PATHS.get("server") or "47.250.220.160")
PORT = int(os.environ.get("VOICEIDE_BRIDGE_PORT", str(PATHS.get("port") or 19001)))
DEVICE_NAME = os.environ.get("VOICEIDE_DEVICE_NAME", PATHS.get("device") or os.environ.get("COMPUTERNAME") or "Windows")
AGY = Path(PATHS.get("agy") or HOME / "AppData" / "Local" / "agy" / "bin" / "agy.exe")
SSH = PATHS.get("ssh") or r"C:\Windows\System32\OpenSSH\ssh.exe"
DEFAULT_PROJECTS = PATHS.get("projects") or [str(HOME / "Desktop")]
FALLBACK_CWD = str(HOME / "Desktop") if (HOME / "Desktop").is_dir() else str(HOME)
DESKTOP_CHAT_PROJECT_ID = str(uuid.uuid5(uuid.NAMESPACE_URL, "gemini:desktop-chats"))
FALLBACK_MODELS = [
    {"id": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)", "provider": "gemini"},
    {"id": "gemini-4-neon-medium", "name": "Gemini 4 Neon (Medium)", "provider": "gemini"},
    {"id": "gemini-4-carbon-high", "name": "Gemini 4 Carbon (High)", "provider": "gemini"},
    {"id": "gemini-4-carbon-medium", "name": "Gemini 4 Carbon (Medium)", "provider": "gemini"},
]


def project_id(root: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "gemini:" + str(Path(root).resolve()).lower()))


def parse_ts(value) -> float:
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
        raw = url2pathname(unquote(parsed.path)) if parsed.scheme == "file" else uri
        resolved = Path(raw).resolve()
        if resolved.is_dir():
            return str(resolved)
    except (OSError, ValueError):
        pass
    return None


def asset_store():
    return AttachmentStore(CFG_DIR / 'attachments')


class GeminiBridge:
    @staticmethod
    def user_text(job):
        return job['draft_text'] if job.get('draft_text') is not None else job.get('input_text', '')

    def __init__(self):
        self.lock = threading.Condition(threading.RLock())
        self.state = self._load_state()
        self._migration_pending = not self.state.get('source_retention_version')
        _, self._removed_sessions = session_policy.select_native(self.state)
        self.processes: dict[str, subprocess.Popen] = {}
        self.subscribers: list[tuple[str, queue.Queue]] = []
        self.model_cache = None
        self.model_cache_at = 0.0
        self.usage_cache = None
        self.usage_cache_at = 0.0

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

    def _notify(self, changes: dict) -> None:
        with self.lock:
            for _, inbox in list(self.subscribers):
                try:
                    inbox.put_nowait(changes)
                except queue.Full:
                    pass

    def recovery_controller(self, thread_id, *, provider=None):
        if provider not in (None, 'gemini'):
            return None
        if thread_id is not None and thread_id not in self.state['threads']:
            return None
        def wake(tid):
            with self.lock:
                self.lock.notify_all()
            self._notify({'projects': True, 'history': True, 'jobs': True})
        return queue_recovery.state_controller(self.state, self.lock,
            lambda tid: self.state['threads'].get(tid), STATE_FILE, asset_store, wake=wake)

    def _save(self, changes: dict | None = None) -> None:
        if self._migration_pending:
            queue_recovery.backup_file(STATE_FILE)
        self.state["revision"] = self.state.get("revision", 0) + 1
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(STATE_FILE)
        self._migration_pending = False
        self.lock.notify_all()
        self._notify(changes or {"projects": True, "history": True, "jobs": True})

    def start(self) -> None:
        with self.lock:
            changed = bool(self._removed_sessions or self._migration_pending)
            for job in self.state["jobs"].values():
                if job.get("status") == "running":
                    job.update(status="failed", error="桥接重启中断了任务，请查看结果后再决定是否重试", finished_at=time.time())
                    changed = True
            if changed:
                self._save()
                self._removed_sessions.clear()
        try:
            self.refresh_native()
        except Exception:
            pass
        threading.Thread(target=self._native_monitor, daemon=True).start()
        for _ in range(3):
            threading.Thread(target=self._worker, daemon=True).start()

    def models(self) -> list[dict]:
        now = time.monotonic()
        if self.model_cache is not None and now - self.model_cache_at < 600:
            return list(self.model_cache)
        result = [{"id": "default", "name": "Gemini 默认", "provider": "gemini"}]
        parsed = []
        try:
            proc = subprocess.run([str(AGY), "models"], capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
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
        self.model_cache, self.model_cache_at = result, now
        return list(result)

    def usage(self) -> dict:
        now = time.monotonic()
        if self.usage_cache is not None and now - self.usage_cache_at < 60:
            return dict(self.usage_cache)
        primary = secondary = None
        try:
            proc = subprocess.run([str(AGY), "usage"], capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    parts = [p.strip() for p in line.split("\t")]
                    if len(parts) < 3 or "gemini" not in parts[0].lower():
                        continue
                    label, pct = parts[1].lower(), parts[2].rstrip("%")
                    try:
                        remaining = float(pct)
                    except ValueError:
                        continue
                    used = max(0.0, min(100.0, 100.0 - remaining))
                    resets_at = int(parse_ts(parts[3])) if len(parts) > 3 else 0
                    resets_at = resets_at if resets_at > 0 else None
                    if "weekly" in label:
                        secondary = {"windowDurationMins": 10080, "usedPercent": used, "resetsAt": resets_at}
                    elif "five hour" in label or "5" in label:
                        primary = {"windowDurationMins": 300, "usedPercent": used, "resetsAt": resets_at}
        except (OSError, subprocess.TimeoutExpired):
            if self.usage_cache is not None:
                return {**self.usage_cache, "stale": True}
            return {"error": "Gemini 额度暂时无法读取"}
        data = {"rateLimits": {"primary": primary, "secondary": secondary}} if (primary or secondary) else {}
        self.usage_cache, self.usage_cache_at = data, now
        return dict(data)

    def _discover_native(self) -> list[dict]:
        found: dict[str, dict] = {}
        base = HOME / ".gemini" / gemini_links.CLI
        db_path = base / "conversation_summaries.db"
        if not db_path.is_file():
            return [{**row, 'workspace_less': False} for row in native_sessions.gemini_discover(home=HOME) if row.get('desktop_only')]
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
                    workspace_less = cwd is None
                    item = {
                        "id": cid, "native_id": cid, "provider": "gemini",
                        "gemini_origin": gemini_links.origin(native, row["source"] if "source" in row.keys() else ""),
                        "cwd": cwd or FALLBACK_CWD, "workspace_less": workspace_less,
                        "title": (row["title"] or "Gemini 会话").strip()[:140],
                        "updated_at": parse_ts(row["last_modified_time"]),
                        "model": "default", "resumable": True, "native_path": str(native),
                        "archived": False,
                        "external_active": row["status"] in ("CASCADE_RUN_STATUS_RUNNING", "CASCADE_RUN_STATUS_PENDING"),
                    }
                    prev = found.get(cid)
                    if prev is None or prev["updated_at"] < item["updated_at"]:
                        found[cid] = item
        except (sqlite3.Error, OSError):
            pass
        # Desktop histories remain visible; only a validated CLI alias shares
        # identity. A different physical store is never resumed as CLI.
        for row in native_sessions.gemini_discover(home=HOME):
            if row.get('desktop_only'):
                found[row['id']] = {**row, 'workspace_less': False}
        return list(found.values())

    def refresh_native(self) -> None:
        discovered = self._discover_native()
        with self.lock:
            if self.state.get('excluded_threads'):
                queue_recovery.backup_file(STATE_FILE)
            discovered, excluded = session_policy.select_native(self.state, discovered, persist=lambda value: queue_recovery.atomic_json(STATE_FILE, value))
            by_native = {session_policy.identity_key(t, "gemini"): t for t in self.state["threads"].values()}
            changed = bool(excluded or self._removed_sessions)
            for src in discovered:
                item = by_native.get(session_policy.identity_key(src, "gemini"))
                if item is None:
                    item = {**src, "id": session_policy.catalog_id(self.state["threads"], src, "gemini", reserved=self.state.get("deleted_sessions", {})), "messages": [], "imported": True}
                    self.state["threads"][item["id"]] = item
                    by_native[session_policy.identity_key(item, "gemini")] = item
                    changed = True
                else:
                    active = any(j.get("thread_id") == item["id"] and j.get("status") == "running"
                                 for j in self.state["jobs"].values())
                    fields = ["native_path", "cwd", "workspace_less", "archived", "external_active"]
                    if src.get("gemini_origin"):
                        fields.append("gemini_origin")
                    if item.get("imported") and not active and not item.get("custom_title"):
                        fields.extend(["updated_at", "title"])
                    for field in fields:
                        val = False if field == "external_active" and active else src[field]
                        if item.get(field) != val:
                            item[field] = val
                            changed = True
            if changed:
                self._save({"projects": True, "history": True})
                self._removed_sessions.clear()

    def _native_monitor(self) -> None:
        while True:
            try:
                self.refresh_native()
            except Exception:
                pass
            time.sleep(5)

    def projects_snapshot(self) -> dict:
        roots: dict[str, dict] = {}
        for raw in DEFAULT_PROJECTS:
            p = Path(raw)
            if p.is_dir():
                root = str(p.resolve())
                pid = project_id(root)
                roots[pid] = {"id": pid, "name": p.name or root, "root": root, "provider": "gemini", "threads": []}
        desktop_bucket = {"id": DESKTOP_CHAT_PROJECT_ID, "name": "普通会话", "root": FALLBACK_CWD, "provider": "gemini", "threads": []}
        with self.lock:
            for item in self.state["threads"].values():
                if item.get("workspace_less"):
                    target = desktop_bucket
                    resolved = item.get("cwd") or FALLBACK_CWD
                else:
                    cwd = item.get("cwd") or FALLBACK_CWD
                    resolved = str(Path(cwd).resolve()) if Path(cwd).exists() else cwd
                    pid = project_id(resolved)
                    if pid not in roots:
                        matched = None
                        try:
                            pcwd = Path(resolved)
                            cands = [(len(e["root"]), e) for e in roots.values()
                                     if pcwd == Path(e["root"]) or Path(e["root"]) in pcwd.parents]
                            if cands:
                                matched = max(cands, key=lambda x: x[0])[1]
                        except OSError:
                            pass
                        if matched:
                            pid = matched["id"]
                        else:
                            roots[pid] = {"id": pid, "name": Path(resolved).name or resolved, "root": resolved, "provider": "gemini", "threads": []}
                    target = roots[pid]
                jobs = [j for j in self.state["jobs"].values() if j.get("thread_id") == item["id"]]
                running = bool(item.get("external_active")) or any(j.get("status") == "running" for j in jobs)
                waiting = any(j.get("status") == "waiting" for j in jobs)
                active = running or waiting
                target["threads"].append({
                    "id": item["id"], "title": item.get("title") or "Gemini 会话",
                    "updated_at": item.get("updated_at") or 0, "model": item.get("model") or "default",
                    "session_origin": item.get("gemini_origin") if item.get("imported") else "cli",
                    **({"gemini_origin": item["gemini_origin"]} if item.get("gemini_origin") else {}),
                    "provider": "gemini", "status": {"type": "active" if active else "idle"},
                    "runtime_phase": "running" if running else "waiting" if waiting else "idle",
                    "queued_count": sum(1 for j in jobs if j.get("status") == "waiting"),
                    "can_accept_input": True, "can_delete": True, "can_cancel_queued": True, "can_edit_queued": True, "cwd": resolved,
                    **self.interrupt_status(item["id"]),
                })
        result = list(roots.values())
        if desktop_bucket["threads"]:
            result.append(desktop_bucket)
        for proj in result:
            proj["threads"].sort(key=lambda t: t.get("updated_at") or 0, reverse=True)
        return {
            "provider": "multi", "desktop_ui": True, "device": DEVICE_NAME,
            "providers": [
                {"id": "gemini", "name": "Gemini", "ready": True},
                {"id": "codex", "name": "Codex", "ready": False},
                {"id": "claude", "name": "Claude Code", "ready": False},
            ],
            "projects": result, "online": True,
            "shared_project_exports": 1, "message_image_exports": 1,
        }

    def _native_history(self, item: dict, *, full_text=False, strict=False) -> list[dict]:
        native_path = item.get("native_path")
        if not native_path:
            return []
        db_path = Path(native_path).parent.parent / "conversation_summaries.db"
        if not db_path.is_file():
            if strict: raise forward_export.ExportError(503, '原生历史暂不可用，未使用其他消息代替')
            return []
        records = []
        try:
            with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
                rows = db.execute(
                    "SELECT user_body,agent_body,user_step_byte_offsets,agent_step_byte_offsets "
                    "FROM conversations_fts WHERE conversation_id=? ORDER BY CAST(chunk_index AS INTEGER)",
                    (item["native_id"],),
                )
                for user, assistant, u_off, a_off in rows:
                    for role, body, offsets in (("user", user, u_off), ("assistant", assistant, a_off)):
                        raw = (body or "").encode("utf-8")
                        positions = json.loads(offsets or "[]")
                        for idx, (step, start) in enumerate(positions):
                            end = positions[idx + 1][1] if idx + 1 < len(positions) else len(raw)
                            text = raw[start:end].decode("utf-8", errors="replace").strip()
                            if text:
                                records.append({
                                    "id": f"{item['id']}:step:{step}", "role": role, "text": text[:forward_export.MAX_TEXT + 1] if full_text else text[:30000],
                                    "phase": "final_answer" if role == "assistant" else None, "_step": step,
                                })
        except (sqlite3.Error, OSError, ValueError):
            if strict: raise forward_export.ExportError(503, '原生历史暂不可用，未使用其他消息代替') from None
            return []
        records.sort(key=lambda r: r.pop("_step"))
        return records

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
            queued = []
            for job in sorted(self.state['jobs'].values(), key=lambda row: row.get('created_at', 0)):
                if job.get('thread_id') == thread_id and job.get('status') == 'waiting':
                    queued.append({'id': job['id'], 'preview': self.user_text(job), 'version': job.get('edit_version', 0), 'attachments': job.get('attachments', [])})
                    messages.append({'id': job['id'] + ':user', 'role': 'user', 'text': self.user_text(job),
                                     'attachments': job.get('attachments', [])})
                    messages.append({'id': job['id'] + ':waiting', 'role': 'system', 'text': '任务已收到，等待执行'})
        end = len(messages) if not cursor else min(len(messages), int(cursor))
        start = max(0, end - limit * 10)
        return {"messages": messages[start:end], "next_cursor": str(start) if start else None, "queued_instructions": queued}

    def export_forward(self, thread_id, payload):
        wanted, _ = forward_export.selection(payload)
        with self.lock:
            source = self.state['threads'].get(thread_id)
            if source is None: raise KeyError(thread_id)
            thread = {**source, 'messages': [dict(row) for row in source.get('messages', [])]}
            snapshots = {row['id']: dict(row) for job in self.state['jobs'].values()
                         if job.get('thread_id') == thread_id and job.get('status') == 'completed'
                         and isinstance(job.get('reply_snapshot'), dict)
                         for row in [job['reply_snapshot']] if row.get('role') == 'assistant'
                         and row.get('phase') == 'final_answer' and isinstance(row.get('id'), str)}
        projects = self.projects_snapshot()['projects'] if payload.get('shared_scope') is not None else []
        scope_root = forward_export.shared_root(payload, {**thread, 'provider': 'gemini'}, projects)
        cursor, cursors, selected, found = None, set(), [], set()
        own_ids = {row.get('id') for row in thread['messages']}
        while True:
            page = {'messages': thread['messages']} if set(wanted) <= own_ids else self.history(thread_id, cursor, 20, export_text=True)
            current = []
            for original in page.get('messages', []):
                row = dict(original); mid = row.get('id', '')
                match = re.fullmatch(r'([0-9a-f]{32}):user', mid)
                row['_aliases'] = ['local:' + match[1]] if match else []
                if mid in wanted or any(alias in wanted for alias in row['_aliases']):
                    current.append(row); found.add(mid); found.update(row['_aliases'])
            selected = current + selected
            if set(wanted) <= found: break
            cursor = page.get('next_cursor')
            if not cursor: break
            if cursor in cursors: raise forward_export.ExportError(503, '源历史分页未完成，请刷新后重试')
            cursors.add(cursor)
        for index, row in enumerate(selected):
            full = snapshots.get(row.get('id'))
            if full is not None:
                if (row.get('role') != 'assistant' or row.get('phase') != 'final_answer'
                        or not full.get('text', '').startswith(row.get('text', ''))):
                    raise forward_export.ExportError(409, '源消息身份或正文已变化')
                selected[index] = {**row, **full}
        return forward_export.build(thread_id, selected, payload, asset_store(), thread.get('cwd'),
            root=scope_root, title=thread.get('title', ''), allowed_roots=[] if scope_root else None,
            frozen_root=scope_root, allow_local_links=payload.get('allow_local_links') is not False)

    def edit_waiting_job(self, job_id, payload=None):
        with self.lock:
            job = self.state['jobs'].get(job_id)
            if payload is None: return queue_edit.snapshot(job, self.user_text)
            updated = queue_edit.candidate(job, payload, self.user_text)
            revision = self.state.get('revision', 0) + 1
            durable = {**self.state, 'jobs': {**self.state['jobs'], job_id: updated}, 'revision': revision}
            queue_edit.atomic_json(STATE_FILE, durable)
            self.state['jobs'][job_id], self.state['revision'] = updated, revision
            self.lock.notify_all()
            self._notify({'history': True, 'jobs': True})
            return queue_edit.snapshot(updated, self.user_text)

    def submit(self, thread_id: str | None, cwd: str, prompt: str, model: str | None, mode: str, *, bundle=None, delivery=None) -> dict:
        chosen_model = model or "default"
        if chosen_model not in {m["id"] for m in self.models()}:
            raise ValueError("所选 Gemini 模型不可用，请刷新模型列表后重试")
        with self.lock:
            previous_state = copy.deepcopy(self.state)
            if thread_id is not None:
                if thread_id not in self.state["threads"]:
                    raise KeyError("会话不存在")
                item = self.state["threads"][thread_id]
                if item.get("external_active"):
                    raise RuntimeError("这条会话正在本机 Antigravity 中运行，请等待完成后再续聊")
                if mode == "immediate" and any(j.get("thread_id") == thread_id and j.get("status") in ("running", "waiting")
                                               for j in self.state["jobs"].values()):
                    raise RuntimeError("这条会话正在执行，请选择排队执行")
            else:
                if not Path(cwd).is_dir():
                    raise ValueError("项目目录不存在")
                thread_id = str(uuid.uuid4())
                self.state["threads"][thread_id] = {
                    "id": thread_id, "native_id": thread_id, "provider": "gemini",
                    "cwd": str(Path(cwd).resolve()), "title": (prompt.strip().splitlines() or ["附件消息"])[0][:80],
                    "updated_at": time.time(), "model": chosen_model, "resumable": False, "messages": [],
                }
            job_id = delivery["id"] if delivery else uuid.uuid4().hex
            self.state["jobs"][job_id] = {
                "id": job_id, "thread_id": thread_id, "status": "waiting",
                "input_text": bundle["input_text"] if bundle else prompt, "draft_text": prompt,
                "attachments": bundle["attachments"] if bundle else [], "attachment_schema": 1, "model": chosen_model, "created_at": time.time(),
                **({"_forward_delivery": delivery["fingerprint"]} if delivery else {}),
            }
            try:
                if bundle and bundle['attachments']:
                    store = asset_store()
                    store.bind(bundle['attachments'], thread_id, job_id, job_id + ':user', text=prompt)
                    store.register_delivery(thread_id, job_id, bundle['input_text'])
                self._save()
            except Exception:
                self.state = previous_state
                raise
            return {"job_id": job_id, "thread_id": thread_id, "status": "waiting",
                    'attachments': bundle['attachments'] if bundle else [], 'attachment_schema': 1}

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

    def delete_thread(self, thread_id):
        with self.lock:
            if self._migration_pending:
                queue_recovery.backup_file(STATE_FILE)
            result = session_policy.delete_session(self.state, thread_id, default_provider='gemini',
                busy=thread_id in self.processes, persist=lambda value: queue_recovery.atomic_json(STATE_FILE, value))
            self._migration_pending = False
            self.lock.notify_all()
            self._notify({'projects': True, 'jobs': True})
            return result

    def stop_thread(self, thread_id: str) -> list[str]:
        cancelled = []
        with self.lock:
            proc = self.processes.get(thread_id)
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
            for job in self.state["jobs"].values():
                if job.get("thread_id") == thread_id and job.get("status") == "waiting":
                    job.update(status="cancelled", finished_at=time.time())
                    if job.get("input_text"):
                        cancelled.append(self.user_text(job))
            self._save()
        return cancelled

    def _claim_job(self) -> dict | None:
        busy = {j["thread_id"] for j in self.state["jobs"].values() if j.get("status") == "running"}
        waiting = sorted(
            (j for j in self.state["jobs"].values()
             if j.get("status") == "waiting" and j["thread_id"] not in busy
             and not self.state["threads"].get(j["thread_id"], {}).get("external_active")
             and delivery_admitted(j)),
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
            cwd = Path(item.get("cwd") or FALLBACK_CWD)
            fork_ctx = item.get("fork_context") if not resume else None
            self._save()
        process = stop_watchdog = result = None
        stderr_worker = None
        chunks: list[str] = []
        live_id = job["id"] + ":live"
        try:
            prompt_text = job["input_text"]
            if fork_ctx:
                prompt_text = f"Prior conversation transcript:\n\n{fork_ctx}\n\n---\nContinue:\n{prompt_text}"
            cmd = [str(AGY), "-p", prompt_text, "--output-format", "stream-json", "--dangerously-skip-permissions"]
            if resume and native_id:
                cmd += ["--conversation", native_id]
            if job["model"] != "default":
                cmd += ["--model", job["model"]]
            process = subprocess.Popen(cmd, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                       creationflags=subprocess.CREATE_NO_WINDOW)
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

            def watchdog():
                nonlocal timed_out
                while not stop_watchdog.wait(15):
                    if process.poll() is not None:
                        return
                    if time.monotonic() - last_activity[0] >= 1800:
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
                    ev = json.loads(line)
                except ValueError:
                    continue
                kind = ev.get("event")
                if kind == "init" and ev.get("conversation_id"):
                    with self.lock:
                        item["native_id"] = ev["conversation_id"]
                        item["native_store"] = "cli"
                        item["resumable"] = True
                        self._save({"projects": True})
                elif kind == "step_update":
                    step = ev.get("step_update", {})
                    step_type = step.get("step_type") or ""
                    step_index = step.get("step_index", 0)
                    if step_type == "agent_response" and step.get("text_delta"):
                        chunks.append(step["text_delta"])
                        combined = "".join(chunks)[:30000]
                        now_mono = time.monotonic()
                        with self.lock:
                            ex = next((m for m in reversed(item["messages"]) if m.get("id") == live_id), None)
                            if ex:
                                ex["text"] = combined
                                ex["streaming"] = True
                            else:
                                item["messages"].append({"id": live_id, "role": "assistant", "phase": "commentary", "text": combined, "streaming": True})
                            item["updated_at"] = time.time()
                            if now_mono - last_stream_save >= 3.0:
                                last_stream_save = now_mono
                                self._save({"history": True})
                    elif step_type and step_type not in ("user_input", "system_message", "agent_response", "unknown"):
                        tool_name = step.get("tool_name") or step_type
                        params = (step.get("tool_info") or {}).get("parameters") or step
                        if not isinstance(params, dict):
                            params = {}
                        if "command" in tool_name.lower() or params.get("CommandLine") or params.get("command"):
                            cmd_str = str(params.get("toolSummary") or params.get("CommandLine") or params.get("command") or "").strip()
                            summary = ("$ " + cmd_str[:160]) if cmd_str else ("▶ " + tool_name)
                        elif params.get("Path") or params.get("path"):
                            summary = f"▶ {tool_name}: {Path(str(params.get('Path') or params.get('path'))).name}"
                        else:
                            summary = f"▶ {tool_name}"
                        cmd_id = f"{job['id']}:cmd:{step_index}"
                        is_streaming = step.get("state") != "DONE"
                        now_mono = time.monotonic()
                        with self.lock:
                            ex = next((m for m in reversed(item["messages"]) if m.get("id") == cmd_id), None)
                            if ex:
                                ex["streaming"] = is_streaming
                            else:
                                item["messages"].append({"id": cmd_id, "role": "command", "phase": "command", "text": summary, "streaming": is_streaming})
                            item["updated_at"] = time.time()
                            if not is_streaming or now_mono - last_stream_save >= 3.0:
                                last_stream_save = now_mono
                                self._save({"history": True})
                elif kind == "result":
                    val = ev.get("result", {})
                    result = {
                        "is_error": val.get("status") != "SUCCESS",
                        "error": (val.get("error") or val.get("message") or "").strip(),
                        "result": (val.get("response") or "").strip(),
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
                detail = " ".join(((result.get("error") if result else "") or "".join(stderr_chunks)).split())[:180]
                if detail:
                    raise RuntimeError(f"Gemini 执行未成功：{detail}")
                raise RuntimeError(f"Gemini 执行未成功（退出码 {code}），请稍后重试")
            with self.lock:
                final = result.get("result") or "".join(chunks).strip()
                ex = next((m for m in reversed(item["messages"]) if m.get("id") == live_id), None)
                if ex:
                    if final:
                        ex["text"] = final[:30000]
                    ex["phase"] = "final_answer"
                elif final:
                    item["messages"].append({"id": job["id"] + ":final", "role": "assistant", "phase": "final_answer", "text": final[:30000]})
                if final:
                    job['reply_message_id'] = ex['id'] if ex else job['id'] + ':final'
                    job['reply_snapshot'] = {'id': ex['id'] if ex else job['id'] + ':final', 'role': 'assistant',
                                             'phase': 'final_answer', 'text': final[:forward_export.MAX_TEXT + 1]}
                job.update(status="completed", final_message=(final[:4000] if final else ""), finished_at=time.time())
                item["resumable"] = True
                item.pop("fork_context", None)
        except Exception as exc:
            with self.lock:
                job.update(status="failed", error=str(exc)[:250], finished_at=time.time())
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
                for message in item['messages']:
                    if (message.get('id') or '').startswith(job['id'] + ':'):
                        message.pop('streaming', None)
                if self.processes.get(thread_id) is process:
                    self.processes.pop(thread_id, None)
                item["updated_at"] = time.time()
                item["messages"].append({
                    "id": job["id"] + ":end", "role": "system",
                    "phase": "turn_interrupted" if job["status"] == "cancelled" else "turn_completed" if job["status"] == "completed" else "turn_failed",
                    "text": "已停止当前轮次" if job["status"] == "cancelled" else "本轮已完成" if job["status"] == "completed" else job.get("error", "执行失败"),
                    "completed_at": time.time(),
                })
                self._save()


def forward_delivery_store():
    return forward_delivery.DeliveryStore(CFG_DIR / 'forward-deliveries')


def delivery_admitted(job):
    intent = job.get('_forward_delivery')
    if not intent: return True
    try: return forward_delivery_store().admitted(job['id'], intent)
    except (OSError, sqlite3.Error): return False


def forward_delivery_receipt(ident, intent):
    with BRIDGE.lock:
        try: saved = json.loads(STATE_FILE.read_text(encoding='utf-8'))
        except FileNotFoundError: return None
        except (ValueError, UnicodeError): raise RuntimeError('目标任务状态文件不可用') from None
        if not isinstance(saved, dict) or not isinstance(saved.get('jobs'), dict) or not isinstance(saved.get('threads'), dict):
            raise RuntimeError('目标任务状态文件不可用')
        job = saved['jobs'].get(ident)
        if not job or job.get('_forward_delivery') != intent or job.get('thread_id') not in saved['threads']: return None
        return {'job_id': ident, 'thread_id': job['thread_id'], 'status': job['status'],
                'attachments': job.get('attachments', []), 'attachment_schema': 1}


def accept_forward_delivery(ident, intent, packet):
    with BRIDGE.lock:
        if ident in BRIDGE.state['jobs']:
            prior = forward_delivery_receipt(ident, intent)
            if prior: return prior
            raise forward_delivery.DeliveryError(409, '任务身份已有记录，未重复创建', uncertain=True)
        target, turn = packet['target'], packet['turn']
        tid, cwd = None, ''
        if target['kind'] == 'thread':
            tid = target['thread_id']
            if tid not in BRIDGE.state['threads']: raise forward_delivery.DeliveryError(404, '目标会话不存在')
        elif target['kind'] == 'project':
            project = next((p for p in BRIDGE.projects_snapshot()['projects'] if p['id'] == target['project_id']), None)
            if not project: raise forward_delivery.DeliveryError(404, '目标项目不存在')
            cwd = project['root']
        else:
            if target['provider'] != 'gemini': raise forward_delivery.DeliveryError(501, '此桥接仅支持Gemini交付，未改投其他工具')
            root = HOME / '.workanywhere-chat'; root.mkdir(parents=True, exist_ok=True); cwd = str(root.resolve())
        try:
            bundle = asset_store().prepare_tool_input(turn['text'], turn.get('images'), turn.get('files'),
                                                     forwarded=True, forward_context=turn.get('forward_context'))
            return BRIDGE.submit(tid, cwd, turn['text'], turn.get('model'), 'queue', bundle=bundle,
                                 delivery={'id': ident, 'fingerprint': intent})
        except Exception as error:
            try: prior = forward_delivery_receipt(ident, intent)
            except (OSError, RuntimeError):
                raise forward_delivery.DeliveryError(503, '交付结果尚未确认，请核对回执', uncertain=True) from None
            if prior: return prior
            if isinstance(error, forward_delivery.DeliveryError): raise
            if isinstance(error, AttachmentError): raise forward_delivery.DeliveryError(error.status, str(error)) from None
            if isinstance(error, ValueError): raise forward_delivery.DeliveryError(400, str(error)) from None
            if isinstance(error, RuntimeError): raise forward_delivery.DeliveryError(409, str(error)) from None
            raise forward_delivery.DeliveryError(503, '交付尚未受理，请稍后重试') from None


BRIDGE = GeminiBridge()


class Handler(BaseHTTPRequestHandler):
    def authorized(self) -> bool:
        expected = TOKEN_FILE.read_text(encoding="ascii").strip()
        return hmac.compare_digest(expected, self.headers.get("X-Voiceide-Bridge-Token", ""))

    def send_json(self, code: int, data: dict) -> None:
        payload = normalize_message_links(data) if isinstance(data, dict) and ("messages" in data or data.get("role") == "assistant") else data
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if not self.authorized():
            return self.send_json(403, {"error": "Forbidden"})
        url = urlsplit(self.path)
        try:
            if queue_recovery.handle(self, urlsplit(self.path).path, BRIDGE.recovery_controller): return
            if forward_delivery.handle(self, url.path, forward_delivery_store(), accept_forward_delivery,
                                       forward_delivery_receipt, method='GET'): return
            if queue_edit.handle(self, url.path, BRIDGE.edit_waiting_job): return
            file_match = re.fullmatch(r'/threads/([0-9a-f-]{36})/file', url.path)
            if file_match:
                with BRIDGE.lock:
                    source = BRIDGE.state['threads'].get(file_match[1])
                    item = dict(source) if source else None
                if not item:
                    return self.send_json(404, {"error": "会话不存在"})
                try:
                    return self.send_json(200, preview_file(parse_qs(url.query).get('path', [''])[0], item.get('cwd')))
                except PreviewError as exc:
                    return self.send_json(exc.status, {"error": str(exc)})
            if url.path == "/events":
                thread_id = parse_qs(url.query).get("thread", [""])[0]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                inbox: queue.Queue = queue.Queue(maxsize=32)
                entry = (thread_id, inbox)
                with BRIDGE.lock:
                    BRIDGE.subscribers.append(entry)
                try:
                    self.wfile.write(b"event: ready\ndata: {}\n\n")
                    self.wfile.flush()
                    while True:
                        try:
                            changes = inbox.get(timeout=10)
                            body = ("event: changes\ndata: " + json.dumps(changes) + "\n\n").encode()
                        except queue.Empty:
                            body = b": keepalive\n\n"
                        self.wfile.write(body)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionError, OSError):
                    pass
                finally:
                    with BRIDGE.lock:
                        if entry in BRIDGE.subscribers:
                            BRIDGE.subscribers.remove(entry)
                    self.close_connection = True
                return
            def image_context(tid):
                with BRIDGE.lock:
                    item = BRIDGE.state['threads'].get(tid)
                    if not item:
                        return None
                    store = 'antigravity' if item.get('native_store') == 'desktop' else 'antigravity-cli'
                    return {'cwd': item.get('cwd'), 'extra_roots': gemini_artifact_roots(item.get('native_id') or tid, store=store)}
            if serve_asset(self, url.path, asset_store(), lambda tid: tid in BRIDGE.state['threads']): return
            if serve_image(self, url, image_context): return
            if serve_file(self, url, image_context): return
            if url.path == "/projects":
                return self.send_json(200, {**BRIDGE.projects_snapshot(), "image_paste": True, "file_attachments": True, "attachment_schema": 1})
            if url.path == "/models":
                return self.send_json(200, {"models": BRIDGE.models()})
            if url.path == "/usage":
                gu = BRIDGE.usage()
                return self.send_json(200, {**gu, "checkedAt": time.time(), "usageByProvider": {"gemini": gu}})
            m = re.fullmatch(r"/threads/([0-9a-f-]{36})", url.path)
            if m:
                cursor = parse_qs(url.query).get("cursor", [None])[0]
                limit = int(parse_qs(url.query).get("limit", ["20"])[0])
                return self.send_json(200, BRIDGE.history(m.group(1), cursor, max(1, min(20, limit))))
            m = re.fullmatch(r"/jobs/([0-9a-f]{32})", url.path)
            if m:
                with BRIDGE.lock:
                    job = BRIDGE.state["jobs"].get(m.group(1))
                if not job:
                    return self.send_json(404, {"error": "Job not found"})
                return self.send_json(200, {**{key: value for key, value in job.items() if key not in ('input_text', 'image_paths')},
                                            'input_text': BRIDGE.user_text(job), "events": [], "next": 0})
        except KeyError:
            return self.send_json(404, {"error": "Not found"})
        except Exception as exc:
            return self.send_json(503, {"error": str(exc)[:300]})
        return self.send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        if not self.authorized():
            return self.send_json(403, {"error": "Forbidden"})
        if session_policy.handle_delete(self, BRIDGE.delete_thread): return
        if current_turn.handle(self, urlsplit(self.path).path, BRIDGE.interrupt_current_turn): return
        if queue_recovery.handle(self, urlsplit(self.path).path, BRIDGE.recovery_controller, post=True): return
        if forward_delivery.handle(self, urlsplit(self.path).path, forward_delivery_store(), accept_forward_delivery,
                                   forward_delivery_receipt): return
        if forward_export.handle(self, urlsplit(self.path).path, BRIDGE.export_forward): return
        if queue_edit.handle(self, urlsplit(self.path).path, BRIDGE.edit_waiting_job, post=True): return
        m = re.fullmatch(r"/threads/([0-9a-f-]{36})/stop", self.path)
        if m:
            cancelled = BRIDGE.stop_thread(m.group(1))
            return self.send_json(200, {"stopped": True, "cancelled": cancelled})
        m = re.fullmatch(r"/threads/([0-9a-f-]{36})/(fork|rename)", self.path)
        if m:
            tid, action = m.groups()
            payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
            title = (payload.get("title") or "").strip()[:200]
            if not title:
                return self.send_json(400, {"error": "请输入 1 至 200 字的会话名称"})
            with BRIDGE.lock:
                src = BRIDGE.state["threads"].get(tid)
                if not src:
                    return self.send_json(404, {"error": "会话不存在"})
                if action == "rename":
                    src["title"] = title
                    src["custom_title"] = True
                    BRIDGE._save()
                    return self.send_json(200, {"thread_id": tid, "title": title})
                base = BRIDGE.history(tid, None, 20)["messages"]
                nid = str(uuid.uuid4())
                ctx = "\n\n".join(f"{'User' if x.get('role') == 'user' else 'Assistant'}: {x['text']}"
                                  for x in base if x.get("role") in ("user", "assistant") and x.get("text"))[-24000:]
                BRIDGE.state["threads"][nid] = {
                    "id": nid, "native_id": nid, "provider": "gemini", "cwd": src.get("cwd") or FALLBACK_CWD,
                    "title": title, "custom_title": True, "updated_at": time.time(),
                    "model": src.get("model") or "default", "resumable": False,
                    "messages": [{**x, "id": f"{nid}:fork:{i}"} for i, x in enumerate(base)], "fork_context": ctx,
                }
                BRIDGE._save()
                return self.send_json(201, {"thread_id": nid, "title": title})
        m = re.fullmatch(r"/jobs/([0-9a-f]{32})/(cancel|run)", self.path)
        if m:
            jid, action = m.groups()
            with BRIDGE.lock:
                job = BRIDGE.state["jobs"].get(jid)
                if job and action == 'cancel' and job.get('status') == 'cancelled':
                    return self.send_json(200, {'job_id': jid, 'status': 'cancelled'})
                if not job or job.get("status") != "waiting":
                    return self.send_json(409, {"error": "这条指令已开始执行或已移出队列"})
                previous = copy.deepcopy(BRIDGE.state)
                if action == "cancel":
                    job.update(status="cancelled", finished_at=time.time())
                else:
                    job["created_at"] = 0
                try: BRIDGE._save()
                except OSError:
                    BRIDGE.state = previous
                    return self.send_json(503, {'error': '无法保存队列状态，请同步后重试'})
                return self.send_json(200, {"job_id": jid, "status": job["status"]})
        quick_chat = self.path == "/quick-chat"
        new_m = re.fullmatch(r"/projects/([0-9a-f-]{36})/threads", self.path)
        cont_m = re.fullmatch(r"/threads/([0-9a-f-]{36})/turns", self.path)
        if not quick_chat and not new_m and not cont_m:
            return self.send_json(404, {"error": "Not found"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length > MAX_REQUEST_BYTES:
                return self.send_json(413, {"error": "请求过大（上限 32 MiB）"})
            if length < 1:
                raise ValueError("Invalid length")
            payload = json.loads(self.rfile.read(length))
            prompt, model, mode = payload["text"], payload.get("model") or None, payload.get("mode", "immediate")
            if payload.get("confirmed") is not True or not isinstance(prompt, str) or len(prompt.encode("utf-8")) > 32000:
                raise ValueError("Invalid task")
            if not prompt.strip() and not payload.get("images") and not payload.get("files"):
                raise ValueError("任务内容为空")
            if mode not in ('queue', 'immediate'): raise ValueError('Invalid delivery mode')
            bundle = asset_store().prepare_tool_input(prompt, payload.get('images'), payload.get('files'))
            if quick_chat:
                chat_root = HOME / ".workanywhere-chat"
                chat_root.mkdir(parents=True, exist_ok=True)
                return self.send_json(202, BRIDGE.submit(None, str(chat_root.resolve()), prompt, model, "immediate", bundle=bundle))
            if new_m:
                proj = next((p for p in BRIDGE.projects_snapshot()["projects"] if p["id"] == new_m.group(1)), None)
                if not proj:
                    return self.send_json(404, {"error": "Project unavailable"})
                return self.send_json(202, BRIDGE.submit(None, proj["root"], prompt, model, mode, bundle=bundle))
            return self.send_json(202, BRIDGE.submit(cont_m.group(1), "", prompt, model, mode, bundle=bundle))
        except AttachmentError as error:
            return self.send_json(error.status, {'error': str(error)})
        except (OSError, sqlite3.Error):
            return self.send_json(503, {"error": "附件保存失败，请稍后重试"})
        except (ValueError, TypeError) as exc:
            return self.send_json(400, {"error": str(exc)})
        except RuntimeError as exc:
            return self.send_json(409, {"error": str(exc)})
        except KeyError:
            return self.send_json(404, {"error": "会话不存在"})

    def log_message(self, format: str, *args: object) -> None:
        pass


def keep_tunnel() -> None:
    cmd = [
        SSH, "-N", "-R", f"127.0.0.1:{PORT}:127.0.0.1:{PORT}",
        "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3", "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=yes", "-i", str(SSH_KEY),
        f"voiceidebridge@{SERVER}",
    ]
    while True:
        try:
            subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW).wait()
        except OSError:
            pass
        time.sleep(5)


if __name__ == "__main__":
    TOKEN_FILE.read_text(encoding="ascii")
    BRIDGE.start()
    threading.Thread(target=keep_tunnel, daemon=True).start()
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
