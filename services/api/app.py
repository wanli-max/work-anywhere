"""Private mobile workbench API. Nginx authenticates protected routes; API is loopback-only."""

import gzip
import hashlib
import http.client
import json
import html
import os
import re
import sqlite3
import subprocess
import sys
import threading
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from machine_names import MachineNames
from project_archive import ArchiveFull, ArchiveStore
from thread_pins import PinFull, PinStore
from sidebar_sections import SectionMixin, SectionStore
from user_preferences import PreferenceMixin, PreferenceStore
from push import Notifier, PushMixin, PushStore
from web_auth import LOGOUT_HTML, WebAuthMixin
from web_sessions import SessionStore
from meetings import MeetingMixin
from rewrite import RewriteMixin
from inbox import InboxMixin, start_forward_cleanup
from onboarding_form import handle as onboarding_handle
from super_agent import SuperAgentMixin, SuperAgentStore, prewarm_all_user_summaries, start_watch_loop
from plan_mode import PlanMixin, PlanStore, start_plan_watch_loop
import sprout_monitor
import sprout_auth
import hosted_encryption
from feishu import FeishuMixin, FeishuService
from team_share import (
    SHARED_MACHINE_PREFIX,
    TeamShareMixin,
    TeamShareStore,
    display_guest_project_name,
    effective_project_name,
    guest_subproject_name,
    is_exclusive_guest_sandbox_project,
    is_guest_sandbox_project,
    virtual_team_project_id,
)
from urllib.parse import parse_qs, urlencode, urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "runner"))
from codex_runner import MAX_TASK_BYTES, read_project  # noqa: E402

REGISTRY = Path(os.environ.get("VOICEIDE_REGISTRY", "/var/lib/voiceide/registry.json"))
RUNTIME = Path(os.environ.get("VOICEIDE_RUNTIME", "/var/lib/voiceide/runtime"))
PREFERENCES = Path(os.environ.get("VOICEIDE_PREFERENCES", "/var/lib/voiceide/preferences"))
ATTACHMENT_SPOOL_DIR = Path(os.environ.get('VOICEIDE_ATTACHMENT_SPOOL', str(PREFERENCES.parent / 'attachment-spool')))
# Four concurrent 20 MiB downloads were measured in isolation. Keep both
# staging and slow-client responses inside the same process-wide budget.
ATTACHMENT_TRANSFERS = threading.BoundedSemaphore(4)
# Keep ordinary small messages available while bounding large JSON/base64 parses.
LARGE_MESSAGE_UPLOADS = threading.BoundedSemaphore(2)
RUNNER = ROOT / "services" / "runner" / "codex_runner.py"
CODEX_BINARY = os.environ.get("VOICEIDE_CODEX_BINARY", "/var/lib/voiceide/bin/codex")
CONTAINER_IMAGE = os.environ.get("VOICEIDE_CONTAINER_IMAGE", "docker.io/library/ubuntu:24.04")
CONTAINER_RUNTIME_DIR = os.environ.get("VOICEIDE_CONTAINER_RUNTIME_DIR", "/var/lib/voiceide/run")
HOST = os.environ.get("VOICEIDE_HOST", "127.0.0.1")
PORT = int(os.environ.get("VOICEIDE_PORT", "18996"))
BRIDGE_TOKEN_FILE = Path(os.environ.get("VOICEIDE_BRIDGE_TOKEN_FILE", "/etc/voiceide-bridge-token"))
BRIDGE_BASE = "http://127.0.0.1:18997"
WORKSPACES = Path(os.environ.get("VOICEIDE_WORKSPACES", "/etc/voiceide-workspaces.json"))
ALLOWED_ORIGIN = os.environ.get("VOICEIDE_ALLOWED_ORIGIN", "https://996.oridock.com")
OWNER_USER = "lipengwan267"
TASK_ID = re.compile(r"^[0-9a-f]{32}$")
RELAY_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,23}")
# Internal-network devices each machine last listed, {(login, machine id): [{"id", "label"}]}. A device is reached
# through its machine as "<machine>/<device>"; it joins the machine list once that machine has answered a list.
RELAYED: dict[tuple[str, str], list[dict]] = {}
RELAYED_LOCK = threading.Lock()
# Host machines whose older bridge returned 404 on POST /projects, {(host_user, host_machine): monotonic_ts}.
NO_CREATE_PROJECTS: dict[tuple[str, str], float] = {}
NO_CREATE_LOCK = threading.Lock()
_WORKSPACES_CACHE_LOCK = threading.Lock()
_WORKSPACES_CACHE: tuple[str, tuple[int, int], dict] | None = None
LAUNCH_LOCK = threading.Lock()


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "Redirects blocked", headers, fp)


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())
_STDLIB_URLOPEN = urllib.request.urlopen


def _urlopen(request, *, timeout):
    if urllib.request.urlopen is not _STDLIB_URLOPEN:
        return urllib.request.urlopen(request, timeout=timeout)
    return _NO_REDIRECT_OPENER.open(request, timeout=timeout)
MACHINE_ID = re.compile(r"[A-Za-z0-9_-]{1,16}")


def workspace_machines(entry: dict) -> list[dict]:
    """The bridges one account can reach, in config order.

    An entry is either {"machines": [{id, label, bridge_port, bridge_token_file}, ...]} or the older
    single-bridge form {bridge_port, bridge_token_file}, which counts as one machine called "default".
    Entries that do not validate are skipped; when an id repeats, the first one wins.
    """
    raw = entry.get("machines")
    if raw is None:
        raw = [{"id": "default", "bridge_port": entry.get("bridge_port"),
                "bridge_token_file": entry.get("bridge_token_file")}]
    machines, seen = [], set()
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        machine_id, port, token = item.get("id"), item.get("bridge_port"), item.get("bridge_token_file")
        if (not isinstance(machine_id, str) or not MACHINE_ID.fullmatch(machine_id) or machine_id in seen
                or type(port) is not int or not 1024 <= port <= 65535 or not isinstance(token, str)):
            continue
        seen.add(machine_id)
        label = item.get("label")
        machines.append({"id": machine_id, "label": label if isinstance(label, str) and label else machine_id,
                         "base": f"http://127.0.0.1:{port}", "token_file": Path(token)})
    return machines


def machine_listing(machines: list[dict]) -> list[dict]:
    """What the page may know about the machines: never ports or token paths."""
    return [{"id": machine["id"], "label": machine["label"]} for machine in machines]


_TOKEN_CACHE: dict[str, tuple[tuple[int, int], str]] = {}
_TOKEN_CACHE_LOCK = threading.Lock()
_BRIDGE_CIRCUIT: dict[str, float] = {}
_BRIDGE_CIRCUIT_LOCK = threading.Lock()
BRIDGE_GET_TIMEOUT = 12
BRIDGE_POST_TIMEOUT = 25
BRIDGE_CIRCUIT_COOLDOWN = 12.0


def _read_bridge_token(token_file: Path) -> str:
    key = str(token_file)
    st = token_file.stat()
    sig = (st.st_mtime_ns, st.st_size)
    with _TOKEN_CACHE_LOCK:
        cached = _TOKEN_CACHE.get(key)
        if cached and cached[0] == sig:
            return cached[1]
    token = token_file.read_text(encoding="ascii").strip()
    with _TOKEN_CACHE_LOCK:
        _TOKEN_CACHE[key] = (sig, token)
    return token


def bridge_request(path: str, payload: dict | None = None, *, base: str, token_file: Path) -> tuple[int, dict]:
    is_get = payload is None
    if is_get:
        now = time.monotonic()
        with _BRIDGE_CIRCUIT_LOCK:
            until = _BRIDGE_CIRCUIT.get(base, 0.0)
            if until > now:
                return 503, {"error": "本机 Codex 未连接", "online": False}
    attempts = 2 if is_get else 1
    timeout = BRIDGE_GET_TIMEOUT if is_get else BRIDGE_POST_TIMEOUT
    for attempt in range(attempts):
        started = time.monotonic()
        try:
            token = _read_bridge_token(token_file)
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
            headers = {"X-Voiceide-Bridge-Token": token, "Accept-Encoding": "gzip"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            request = urllib.request.Request(base + path, data=body, headers=headers)
            with _urlopen(request, timeout=timeout) as response:
                raw = response.read()
                if response.headers.get("Content-Encoding", "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                with _BRIDGE_CIRCUIT_LOCK:
                    _BRIDGE_CIRCUIT.pop(base, None)
                return response.status, json.loads(raw)
        except urllib.error.HTTPError as exc:
            with _BRIDGE_CIRCUIT_LOCK:
                _BRIDGE_CIRCUIT.pop(base, None)
            try:
                raw = exc.read()
                if exc.headers.get("Content-Encoding", "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                return exc.code, json.loads(raw)
            except (OSError, ValueError, http.client.HTTPException):
                return exc.code, {"error": f"桥接服务异常（HTTP {exc.code}）"}
        except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException) as exc:
            elapsed = time.monotonic() - started
            timed_out = isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)
            if is_get and (timed_out or elapsed >= 5.0):
                with _BRIDGE_CIRCUIT_LOCK:
                    now_c = time.monotonic()
                    if len(_BRIDGE_CIRCUIT) > 64:
                        for k, exp in list(_BRIDGE_CIRCUIT.items()):
                            if exp <= now_c:
                                _BRIDGE_CIRCUIT.pop(k, None)
                    _BRIDGE_CIRCUIT[base] = now_c + BRIDGE_CIRCUIT_COOLDOWN
                return 503, {"error": "本机 Codex 未连接", "online": False}
            if attempt + 1 < attempts and elapsed < 2.0:
                time.sleep(0.15)
                continue
            return 503, {"error": "本机 Codex 未连接", "online": False}


def new_attachment_spool():
    ATTACHMENT_SPOOL_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    return tempfile.TemporaryFile(mode='w+b', dir=ATTACHMENT_SPOOL_DIR)


def bridge_attachment(path: str, *, base: str, token_file: Path, spool=False):
    """Read a bounded, explicitly bound resource; never proxy active web content."""
    limit = 20 * 1024 * 1024
    temporary = None
    try:
        token = token_file.read_text(encoding="ascii").strip()
        request = urllib.request.Request(base + path, headers={"X-Voiceide-Bridge-Token": token})
        with _urlopen(request, timeout=25) as response:
            mime = response.headers.get_content_type()
            if mime not in {"image/png", "image/jpeg", "image/gif", "image/webp", "application/pdf", "application/octet-stream"} and not (mime == 'image/svg+xml' and urlsplit(path).path.endswith('/vector')):
                return 502, {"error": "附件服务返回了不支持的资源类型"}, None
            if response.headers.get("Content-Encoding") not in (None, "identity"):
                return 502, {"error": "附件服务返回了不支持的编码"}, None
            declared = response.headers.get('Content-Length')
            if declared is not None:
                if not declared.isascii() or not declared.isdecimal() or int(declared) > limit:
                    return 502, {'error': '附件资源大小无效或超过限制'}, None
                declared = int(declared)
            if spool:
                try:
                    temporary = new_attachment_spool()
                except OSError:
                    return 503, {'error': '附件临时传输存储不可用，请稍后重试'}, None
                size = 0
                while True:
                    chunk = response.read(min(65536, limit + 1 - size))
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > limit:
                        return 502, {"error": "附件资源超过大小限制"}, None
                    try:
                        temporary.write(chunk)
                    except OSError:
                        return 503, {'error': '附件临时传输存储不可用，请稍后重试'}, None
                if declared is not None and size != declared:
                    return 502, {'error': '附件来源传输不完整，请重试'}, None
                try:
                    temporary.seek(0)
                except OSError:
                    return 503, {'error': '附件临时传输存储不可用，请稍后重试'}, None
                raw = temporary
            else:
                raw = response.read(limit + 1)
                if len(raw) > limit:
                    return 502, {"error": "附件资源超过大小限制"}, None
            disposition = response.headers.get("Content-Disposition")
            status = response.status
        if spool:
            temporary = None  # transfer only after the upstream response has closed
        return status, raw, (mime, disposition)
    except urllib.error.HTTPError as exc:
        try:
            data = json.loads(exc.read(65536))
            error = data.get("error") if isinstance(data, dict) else None
            result = {"error": error if isinstance(error, str) else "附件读取失败"}
            if isinstance(data, dict) and isinstance(data.get("code"), str) and re.fullmatch(r"[a-z_]{1,64}", data["code"]):
                result["code"] = data["code"]
            return exc.code, result, None
        except (ValueError, OSError, http.client.HTTPException):
            return exc.code, {"error": "附件读取失败"}, None
    except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException):
        return 503, {"error": "附件所在机器未连接", "online": False}, None
    finally:
        if temporary is not None:
            temporary.close()


def known_task(task_id: str) -> bool:
    return bool(TASK_ID.fullmatch(task_id)) and (
        (RUNTIME / "requests" / f"{task_id}.txt").exists()
        or (RUNTIME / "artifacts" / task_id / "status.json").exists()
    )


class Handler(FeishuMixin, SectionMixin, PreferenceMixin, PlanMixin, SuperAgentMixin, TeamShareMixin, PushMixin, RewriteMixin, InboxMixin, MeetingMixin, WebAuthMixin, BaseHTTPRequestHandler):
    package_dispatch_supported = True
    session_store = SessionStore(os.environ.get("VOICEIDE_SESSIONS", "/var/lib/voiceide/auth-sessions.sqlite3"))
    allowed_origin = ALLOWED_ORIGIN
    archive_store = ArchiveStore(PREFERENCES)
    pin_store = PinStore(PREFERENCES / "pinned-threads")
    project_pin_store = PinStore(PREFERENCES / "pinned-projects", field="pinned_projects", newest_first=True)
    section_store = SectionStore(PREFERENCES / "sidebar-sections")
    allowed_sidebar_origin = ALLOWED_ORIGIN
    preference_store = PreferenceStore(PREFERENCES / "settings")
    machine_names = MachineNames(PREFERENCES)
    team_store = TeamShareStore(os.environ.get("VOICEIDE_TEAM_SHARES", str(PREFERENCES / "team-shares.sqlite3")))
    super_agent_store = SuperAgentStore(os.environ.get("VOICEIDE_SUPER_AGENT", str(PREFERENCES / "super-agent.sqlite3")))
    plan_store = PlanStore(os.environ.get("VOICEIDE_PLANS", str(PREFERENCES / "plan-mode.sqlite3")))
    feishu_service = FeishuService(
        os.environ.get("VOICEIDE_FEISHU_DIR", "/var/lib/voiceide/feishu"),
        os.environ.get("VOICEIDE_LARK_CLI_BIN", "/usr/local/bin/lark-cli"),
    )
    super_agent_bridge_request = staticmethod(bridge_request)
    super_agent_workspace_machines = staticmethod(workspace_machines)
    # Phone notifications: each login's devices, and the key the push services check (made on first use).
    push_store = PushStore(PREFERENCES / "push")
    push_key_path = PREFERENCES / "push" / "vapid.json"

    @staticmethod
    def _load_workspaces():
        global _WORKSPACES_CACHE
        path_str = str(WORKSPACES)
        st = WORKSPACES.stat()
        sig = (st.st_mtime_ns, st.st_size)
        with _WORKSPACES_CACHE_LOCK:
            if _WORKSPACES_CACHE is not None and _WORKSPACES_CACHE[0] == path_str and _WORKSPACES_CACHE[1] == sig:
                return _WORKSPACES_CACHE[2]
        entries = json.loads(WORKSPACES.read_text(encoding="utf-8"))
        with _WORKSPACES_CACHE_LOCK:
            _WORKSPACES_CACHE = (path_str, sig, entries)
        return entries

    @staticmethod
    def lookup_workspace(user):
        try:
            entries = Handler._load_workspaces()
            entry = entries.get(user) if isinstance(entries, dict) else None
            return entry if isinstance(entry, dict) else None
        except (OSError, ValueError):
            return None

    def workspace(self, *, for_login=False):
        # Nginx overwrites this header after authentication. The API stays loopback-only.
        raw = self.headers.get("X-WorkAnywhere-User", "")
        try:
            user = raw.encode("latin-1").decode("utf-8")
            if for_login:
                # Map a verified login name once. Cookies and permissions use the stable key.
                entries = self._load_workspaces()
                if not user or not isinstance(entries, dict):
                    return None
                matches = [(key, value) for key, value in entries.items()
                           if isinstance(value, dict) and value.get("login_name", key) == user]
                if len(matches) != 1 or (user in entries and matches[0][0] != user):
                    return None
                return matches[0]
            entry = self.lookup_workspace(user)
            if entry is None:
                return None
            return user, entry
        except (OSError, ValueError, UnicodeError):
            return None

    def own_machines(self):
        workspace = self.workspace()
        return workspace_machines(workspace[1]) if workspace else []

    def shared_machines(self):
        workspace = self.workspace()
        if not workspace:
            return []
        login = workspace[0]
        out = []
        for share in self.team_store.list_incoming(login):
            host_entry = self.lookup_workspace(share["host_user"])
            if not host_entry:
                continue
            host_m = next((m for m in workspace_machines(host_entry) if m["id"] == share["host_machine"]), None)
            if not host_m:
                continue
            out.append({
                **host_m,
                "id": share["machine_id"],
                "label": share["label"],
                "shared_share": share,
            })
        return out

    def machines(self):
        return self.own_machines() + self.shared_machines()

    def machine_target(self, wanted=None):
        """Pick the bridge for this request's ?machine= (the first machine when it is absent).

        "<machine>/<device>" is an internal-network device that machine relays: its requests go to that machine's
        bridge under /relay/<device>/, with that machine's token.
        "team-<share_id>" is a team-shared machine delegated by another user.
        Returns (machine, machines, None), or (None, machines, (status, body)) when it cannot.
        """
        machines = self.machines()
        if not machines:
            return None, machines, (503, {"error": "此工作区尚未绑定电脑", "online": False})
        if wanted is None: wanted = parse_qs(urlsplit(self.path).query).get("machine", [None])[0]
        host_id, relayed, device = (wanted or "").partition("/")
        machine = machines[0] if wanted is None else next((m for m in machines if m["id"] == (host_id if relayed else wanted)), None)
        if machine is not None and relayed:
            if machine.get("shared_share"):
                machine = None
            else:
                with RELAYED_LOCK:
                    known = {r["id"]: r for r in list(RELAYED.get((self.workspace()[0], host_id), []))}
                machine = None if not RELAY_ID.fullmatch(device) else {
                    **machine, "id": wanted, "label": known.get(device, {}).get("label", device),
                    "base": machine["base"] + "/relay/" + device, "relayed": True}
        if machine is None:
            return None, machines, (404, {"error": "没有这台机器", "machines": self.machine_list(machines)})
        return machine, machines, None

    def machine_list(self, machines):
        """The configured machines, the devices they relay, and incoming team-shared devices."""
        login = self.workspace()[0]
        own = [m for m in machines if not m.get("shared_share")]
        shared = [m for m in machines if m.get("shared_share")]
        listed = (
            machine_listing(own)
            + [{"id": m["id"] + "/" + r["id"], "label": r["label"]}
               for m in own for r in self._relayed_copy(login, m["id"])]
            + [{"id": m["id"], "label": m["label"], "shared": True,
                "host": m["shared_share"]["host_user"],
                "providers": list(m["shared_share"]["providers"])}
               for m in shared]
        )

        names = self.machine_names.get(login)
        for machine in listed:
            if machine["id"] in names:
                machine["default_label"] = machine["label"]
                machine["label"] = names[machine["id"]]
        return listed

    def codex_settings(self, tid, *, post=False):
        machine, _, error = self.machine_target()
        if error:
            return self.send_json(*error)
        if machine.get("shared_share") or tid in self.team_store.host_hidden_thread_ids(self.workspace()[0], machine["id"]):
            return self.send_json(403, {"error": "只有设备所有者可以修改自己的终端会话"})
        payload = None
        if post:
            if self.headers.get("Origin") not in (None, ALLOWED_ORIGIN):
                return self.send_json(403, {"error": "Invalid origin"})
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self.send_json(415, {"error": "JSON required"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= 4096:
                    raise ValueError
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError
                json.dumps(payload, ensure_ascii=False).encode("utf-8")
            except (TypeError, ValueError):
                return self.send_json(400, {"error": "无效的会话设置"})
        return self.send_json(*bridge_request("/threads/" + tid + "/settings", payload,
                                             base=machine["base"], token_file=machine["token_file"]))

    @staticmethod
    def _relayed_copy(login, machine_id):
        with RELAYED_LOCK:
            return list(RELAYED.get((login, machine_id), []))

    def _check_shared_thread(self, machine, thread_id):
        share = machine.get("shared_share") if isinstance(machine, dict) else None
        if not share:
            return None
        login = self.workspace()[0]
        provider = self.team_store.thread_provider(login, share["id"], thread_id)
        if not provider:
            return (403, {"error": "无权访问此会话"})
        if provider not in share["providers"]:
            return (403, {"error": "该会话对应的工具已不在共享授权范围内"})
        return None

    def _check_shared_job(self, machine, job_id):
        share = machine.get("shared_share") if isinstance(machine, dict) else None
        if not share:
            return None
        login = self.workspace()[0]
        if not self.team_store.owns_job(login, share["id"], job_id):
            return (403, {"error": "无权访问此任务"})
        provider = self.team_store.job_provider(login, share["id"], job_id)
        if provider and provider not in share["providers"]:
            return (403, {"error": "该任务对应的工具已不在共享授权范围内"})
        return None

    def _filter_host_projects(self, login, machine_id, data):
        if not isinstance(data, dict) or not isinstance(data.get("projects"), list):
            return data
        hidden_threads = self.team_store.host_hidden_thread_ids(login, machine_id)
        hidden_projects = self.team_store.host_hidden_project_names(login, machine_id)
        if not hidden_threads and not hidden_projects:
            return data
        kept_projects = []
        for proj in data["projects"]:
            if not isinstance(proj, dict):
                continue
            if self.team_store.is_hidden_host_project(proj.get("name", ""), hidden_projects):
                continue
            threads = proj.get("threads")
            if isinstance(threads, list) and hidden_threads:
                orig_len = len(threads)
                threads = [t for t in threads if not (isinstance(t, dict) and t.get("id") in hidden_threads)]
                if orig_len > 0 and not threads and (proj.get("plain_chat") or proj.get("name") == "普通对话"):
                    continue
                proj = {**proj, "threads": threads}
            kept_projects.append(proj)
        return {**data, "projects": kept_projects}

    def _prepare_guest_projects(self, login, machine, code, data, *, provision=True):
        share = machine["shared_share"]
        allowed_provs = set(share["providers"])
        sandbox = effective_project_name(share, login)
        host_key = (share["host_user"], share["host_machine"])
        if code == 200 and isinstance(data, dict):
            raw_provs0 = data.get("providers") if isinstance(data.get("providers"), list) else []
            orig_prov0 = data.get("provider") or "codex"
            ready_allowed0 = {
                pid for pid in allowed_provs
                if any(isinstance(p, dict) and p.get("id") == pid and p.get("ready") for p in raw_provs0)
                or (not raw_provs0 and orig_prov0 == pid)
            }
            existing = data.get("projects") if isinstance(data.get("projects"), list) else []
            sandbox_provs = {
                (p.get("provider") or (orig_prov0 if orig_prov0 != "multi" else "codex"))
                for p in existing
                if isinstance(p, dict) and is_exclusive_guest_sandbox_project(p.get("name", ""), sandbox, login, share["host_user"])
            }
            can_create = data.get("can_manage_projects") is True
            with NO_CREATE_LOCK:
                cached_no_create = (not can_create) and (time.monotonic() - NO_CREATE_PROJECTS.get(host_key, 0.0) < 300)
            if provision and (ready_allowed0 - sandbox_provs) and not cached_no_create:
                c_code, _ = bridge_request(
                    "/projects", {"action": "create", "name": sandbox},
                    base=machine["base"], token_file=machine["token_file"],
                )
                with NO_CREATE_LOCK:
                    if c_code == 404:
                        NO_CREATE_PROJECTS[host_key] = time.monotonic()
                    else:
                        NO_CREATE_PROJECTS.pop(host_key, None)
                if c_code != 404:
                    if c_code == 409:
                        c_code, _ = bridge_request(
                            "/projects", {"action": "add", "path": sandbox},
                            base=machine["base"], token_file=machine["token_file"],
                        )
                    if c_code in (200, 201):
                        code2, data2 = bridge_request("/projects", base=machine["base"], token_file=machine["token_file"])
                        if code2 == 200 and isinstance(data2, dict):
                            data = data2
        if not isinstance(data, dict):
            return code, data
        owned = self.team_store.guest_thread_ids(login, share["id"])
        raw_provs = data.get("providers") if isinstance(data.get("providers"), list) else []
        orig_provider = data.get("provider") or "codex"
        filtered_provs = []
        ready_allowed = set()
        for pid, pname in (("codex", "Codex"), ("gemini", "Gemini"), ("claude", "Claude Code")):
            src = next((p for p in raw_provs if isinstance(p, dict) and p.get("id") == pid), None)
            base_ready = bool(src.get("ready")) if src else (code == 200 and orig_provider == pid)
            is_ready = bool(base_ready and pid in allowed_provs)
            if is_ready:
                ready_allowed.add(pid)
            filtered_provs.append({
                "id": pid,
                "name": pname,
                "ready": is_ready,
                **({"status": src["status"]} if src and src.get("status") and pid in allowed_provs else {}),
            })
        kept_projects = []
        sandbox_by_prov: dict[str, dict] = {}
        fallback_threads_by_prov: dict[str, list[dict]] = {}
        for proj in data.get("projects") or []:
            if not isinstance(proj, dict):
                continue
            p_prov = proj.get("provider") or (orig_provider if orig_provider != "multi" else "codex")
            if p_prov not in allowed_provs:
                continue
            raw_threads = proj.get("threads") if isinstance(proj.get("threads"), list) else []
            # Only the owner can resume in a terminal or submit under local Codex settings.
            my_threads = [{k: v for k, v in t.items() if k not in ("cli_resume", "can_queue_codex", "codex_terminal", "codex_local_state", "can_check_codex_settings")}
                          for t in raw_threads if isinstance(t, dict) and t.get("id") in owned]
            if is_exclusive_guest_sandbox_project(proj.get("name", ""), sandbox, login, share["host_user"]):
                entry = {
                    **{key: value for key, value in proj.items() if key not in ("roots", "native_project_id")},
                    "name": display_guest_project_name(proj.get("name", ""), sandbox),
                    "provider": p_prov,
                    "threads": my_threads,
                    "root": "",
                }
                kept_projects.append(entry)
                if p_prov not in sandbox_by_prov or proj.get("name") == sandbox:
                    sandbox_by_prov[p_prov] = entry
            elif my_threads:
                fallback_threads_by_prov.setdefault(p_prov, []).extend(my_threads)
        for p_prov in share["providers"]:
            extra = fallback_threads_by_prov.get(p_prov) or []
            if p_prov in sandbox_by_prov:
                if extra:
                    target = sandbox_by_prov[p_prov]
                    seen_ids = {t.get("id") for t in target["threads"] if isinstance(t, dict)}
                    for t in extra:
                        if t.get("id") not in seen_ids:
                            target["threads"].append(t)
                            seen_ids.add(t.get("id"))
            elif p_prov in ready_allowed or extra:
                kept_projects.append({
                    "id": virtual_team_project_id(share["id"], p_prov),
                    "name": "团队工作区",
                    "provider": p_prov,
                    "threads": extra,
                    "root": "",
                    "virtual_team": True,
                })
        out = {
            **data,
            "provider": "multi",
            "providers": filtered_provs,
            "projects": kept_projects,
            "can_manage_projects": False,
            "can_create_team_project": bool(data.get("can_manage_projects") is True),
            "shared": True,
            "device": share["label"],
        }
        out.pop("relays", None)
        return code, out

    def rename_machine(self):
        if self.headers.get("Origin") not in (None, ALLOWED_ORIGIN):
            return self.send_json(403, {"error": "Invalid origin"})
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            return self.send_json(415, {"error": "JSON required"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= 2048:
                raise ValueError()
            label = json.loads(self.rfile.read(length))["label"]
            if not isinstance(label, str):
                raise ValueError()
            label = label.strip()
            if len(label) > 32 or (label and not label.isprintable()):
                raise ValueError()
        except (KeyError, ValueError, TypeError):
            return self.send_json(400, {"error": "名称最多 32 个字符，请使用单行文字"})

        machine, machines, error = self.machine_target()
        if error:
            return self.send_json(*error)
        login = self.workspace()[0]
        item = next((m for m in self.machine_list(machines) if m["id"] == machine["id"]), None)
        if item is None:
            return self.send_json(404, {"error": "设备列表已更新，请刷新后重新选择"})
        try:
            self.machine_names.set(login, item["id"], "" if label == item.get("default_label", item["label"]) else label)
        except (OSError, sqlite3.Error):
            return self.send_json(503, {"error": "名称暂时无法保存，请重试"})
        return self.send_json(200, {"machines": self.machine_list(machines)})

    def bridge_request(self, path, payload=None, *, with_machines=False):
        machine, machines, error = self.machine_target()
        if error:
            return error
        code, data = bridge_request(path, payload, base=machine["base"], token_file=machine["token_file"])
        if with_machines and isinstance(data, dict):
            if code == 200 and machine.get("relayed"):
                # It answered through its machine, so it exists there; after a restart RELAYED is empty until that
                # machine lists again, and without this the page would not find the device it is on.
                host_id, _, device = machine["id"].partition("/")
                with RELAYED_LOCK:
                    known = RELAYED.setdefault((self.workspace()[0], host_id), [])
                    if not any(r["id"] == device for r in known):
                        known.append({"id": device, "label": device})
            if code == 200 and not machine.get("relayed") and not machine.get("shared_share"):
                listed = data.get("relays") if isinstance(data.get("relays"), list) else []
                cleaned = [
                    {"id": r["id"], "label": r["label"]} for r in listed
                    if isinstance(r, dict) and isinstance(r.get("id"), str) and RELAY_ID.fullmatch(r["id"])
                    and isinstance(r.get("label"), str) and 0 < len(r["label"]) <= 20]
                with RELAYED_LOCK:
                    RELAYED[(self.workspace()[0], machine["id"])] = cleaned
            data = {**data, "machines": self.machine_list(machines), "machine": machine["id"]}
        return code, data

    def updates_request(self, post=False):
        machine, _, error = self.machine_target()
        if error:
            return self.send_json(*error)
        if machine.get('shared_share'):
            return self.send_json(403, {'error': '只有设备所有者可以管理版本更新'})
        payload = None
        if post:
            if self.headers.get_all('Origin') != [ALLOWED_ORIGIN]:
                return self.send_json(403, {'error': '更新设置来源无效'})
            try:
                if (self.headers.get_content_type() != 'application/json' or self.headers.get('Transfer-Encoding')
                        or len(self.headers.get_all('Content-Length', [])) != 1
                        or not 0 < int(self.headers['Content-Length']) <= 1024):
                    raise ValueError()
                payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                if not isinstance(payload, dict) or not payload or set(payload)-{'automatic','action'}:
                    raise ValueError()
                if 'automatic' in payload and type(payload['automatic']) is not bool:
                    raise ValueError()
                if 'action' in payload and payload['action'] not in ('check','install'):
                    raise ValueError()
            except (ValueError, TypeError, RecursionError):
                return self.send_json(400, {'error': '无效的更新设置'})
        return self.send_json(*bridge_request('/updates', payload, base=machine['base'], token_file=machine['token_file']))

    def account_login(self):
        """Only an authenticated owner can sign a CLI into an explicitly selected device."""
        if self.headers.get_all("Origin") != [ALLOWED_ORIGIN]:
            return self.send_json(403, {"error": "登录来源无效"})
        query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        if set(query) != {"machine"} or len(query["machine"]) != 1 or not query["machine"][0]:
            return self.send_json(400, {"error": "请先选择登录设备"})
        machine, _, error = self.machine_target(query["machine"][0])
        if error:
            return self.send_json(*error)
        if machine.get("shared_share"):
            return self.send_json(403, {"error": "只有设备所有者可以登录编程工具"})
        try:
            if (self.headers.get_content_type() != "application/json" or self.headers.get("Transfer-Encoding")
                    or len(self.headers.get_all("Content-Length", [])) != 1
                    or not 0 < int(self.headers["Content-Length"]) <= 2048):
                raise ValueError()
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if not isinstance(payload, dict) or not set(payload) <= {"action", "provider", "id", "code"}:
                raise ValueError()
        except (ValueError, TypeError, RecursionError):
            return self.send_json(400, {"error": "登录请求无效"})
        # Bind the attempt to this owner even if two workspaces route to the same bridge.
        key = json.dumps([self.workspace()[0], machine["id"]]).encode()
        payload["_owner"] = hashlib.sha256(key).hexdigest()
        return self.send_json(*bridge_request("/account-login", payload, base=machine["base"],
                                              token_file=machine["token_file"]))

    def agent_updates_request(self, post=False):
        """Read coding-agent version info or trigger a user-confirmed background upgrade on an owned device."""
        query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        if post:
            if self.headers.get_all("Origin") != [ALLOWED_ORIGIN]:
                return self.send_json(403, {"error": "升级请求来源无效"})
            if set(query) != {"machine"} or len(query["machine"]) != 1 or not query["machine"][0]:
                return self.send_json(400, {"error": "请先选择要升级的设备"})
            machine, _, error = self.machine_target(query["machine"][0])
        else:
            machine, _, error = self.machine_target()
        if error:
            return self.send_json(*error)
        if machine.get("shared_share"):
            if post:
                return self.send_json(403, {"error": "只有设备所有者可以升级编程工具"})
            return self.send_json(200, {"supported": False, "canUpgrade": False, "updateAvailable": False,
                                        "availableProviders": [], "providers": {}})
        if not post:
            suffix = "?refresh=1" if query.get("refresh") == ["1"] else ""
            return self.send_json(*bridge_request("/agent-updates" + suffix, base=machine["base"],
                                                  token_file=machine["token_file"]))
        try:
            if (self.headers.get_content_type() != "application/json" or self.headers.get("Transfer-Encoding")
                    or len(self.headers.get_all("Content-Length", [])) != 1
                    or not 0 < int(self.headers["Content-Length"]) <= 1024):
                raise ValueError()
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if not isinstance(payload, dict) or not set(payload) <= {"action", "provider", "confirmed", "id"}:
                raise ValueError()
        except (ValueError, TypeError, RecursionError):
            return self.send_json(400, {"error": "升级请求无效"})
        return self.send_json(*bridge_request("/agent-updates", payload, base=machine["base"],
                                              token_file=machine["token_file"]))

    def relay_settings(self, path):
        """Settings 「内网设备」: list, add or drop the devices a machine relays (?machine= picks the machine)."""
        machine, _, error = self.machine_target()
        if error:
            return self.send_json(*error)
        if machine.get("shared_share"):
            return self.send_json(403, {"error": "团队共享设备不支持内网中转设置"})
        if machine.get("relayed"):
            return self.send_json(400, {"error": "内网设备不能再做中转"})
        if self.command == "GET":
            return self.send_json(*self.bridge_request("/relays"))
        if self.headers.get("Origin") not in (None, ALLOWED_ORIGIN):
            return self.send_json(403, {"error": "Invalid origin"})
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            return self.send_json(415, {"error": "JSON required"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= 2048:
                raise ValueError("Invalid length")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("Invalid body")
        except (ValueError, TypeError):
            return self.send_json(400, {"error": "Invalid request"})
        if path == "/api/codex/relays":
            body = {"label": payload.get("label"), "address": payload.get("address")}
            return self.send_json(*self.bridge_request("/relays", body))
        return self.send_json(*self.bridge_request(path.removeprefix("/api/codex"), {}))

    def allow_request(self, path):
        workspace = self.workspace()
        if not workspace:
            self.send_json(401, {"error": "Authentication required"})
            return False
        if workspace[0] != OWNER_USER and (path.startswith('/api/tasks') or path.startswith('/api/projects') or path.startswith('/downloads/')):
            self.send_json(403, {"error": "Workspace access denied"})
            return False
        return True

    def _serve_bound_attachment(self, machine, thread_id, asset_id):
        return self._serve_bridge_attachment(machine, '/threads/' + thread_id + '/attachments/' + asset_id)

    def _serve_bridge_attachment(self, machine, path, *, raster_only=False, vector_only=False, inline_pdf=False, pdf_only=False, download=False):
        if not ATTACHMENT_TRANSFERS.acquire(timeout=1):
            return self.send_json(503, {'code': 'attachment_transfer_busy',
                'error': '附件下载较多，请稍后重试；附件原件未删除'})
        try:
            status, body, resource = bridge_attachment(
                path,
                base=machine['base'], token_file=machine['token_file'], spool=True)
            # A pre-upgrade bridge returns 404 for /download. Only explicitly
            # staged, short-lived files bound to this exact request qualify.
            if resource is None and status == 404 and download and not pdf_only and not body.get('code'):
                from urllib.parse import quote
                key = json.dumps([self.workspace()[0], machine['id'], machine['base'], path])
                staged = Path('/run/voiceide-downloads') / hashlib.sha256(key.encode()).hexdigest()
                try:
                    info = staged.stat()
                    if info.st_size <= 20*1024*1024 and 0 <= time.time()-info.st_mtime < 86400:
                        name = Path(parse_qs(urlsplit(path).query)['path'][0]).name
                        resource = ('application/octet-stream', "attachment; filename*=UTF-8''"+quote(name, safe=''))
                        body, status = staged.open('rb'), 200
                except OSError:
                    resource = None
            if resource is None:
                return self.send_json(status, body)
            mime, disposition = resource
            if download and not pdf_only:
                mime = 'application/octet-stream'
                if not disposition or not disposition.startswith("attachment; filename*=UTF-8''"):
                    disposition = 'attachment'
            if raster_only and mime not in {'image/png', 'image/jpeg', 'image/gif', 'image/webp'}:
                body.close()
                return self.send_json(502, {'error': '图片服务未返回可显示的栅格图片'})
            if vector_only and mime != 'image/svg+xml':
                body.close()
                return self.send_json(502, {'error': '图片服务未返回安全 SVG 图片'})
            if inline_pdf or pdf_only:
                signature = body.read(5)
                body.seek(0)
                if pdf_only and signature != b'%PDF-':
                    body.close()
                    return self.send_json(502, {'error': '目标文件不是有效的 PDF'})
                if signature == b'%PDF-':
                    mime = 'application/pdf'
                    disposition = 'attachment' if download else 'inline'
            if raster_only:
                disposition = disposition or 'inline'
            return self._write_attachment_file(status, mime, body, disposition)
        finally:
            ATTACHMENT_TRANSFERS.release()

    def _write_attachment_file(self, status, mime, source, disposition=None):
        """Own and close the bounded spool even if the client disconnects."""
        with source:
            source.seek(0, 2)
            size = source.tell()
            source.seek(0)
            self.send_response(status)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(size))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            if mime == 'image/svg+xml':
                self.send_header('Content-Security-Policy', "sandbox; default-src 'none'; style-src 'unsafe-inline'")
                self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
                self.send_header('X-Frame-Options', 'DENY')
            if disposition:
                self.send_header('Content-Disposition', disposition)
            self.end_headers()
            while True:
                chunk = source.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def _serve_shared_image(self, machine, thread_id, message_id, reference, directory):
        from shared_images import read
        from forward_store import ForwardError
        if not ATTACHMENT_TRANSFERS.acquire(timeout=1):
            return self.send_json(503, {'code': 'attachment_transfer_busy', 'error': '图片下载较多，请稍后重试'})
        try:
            try:
                metadata, source = read(self, machine, thread_id, message_id, reference, directory,
                                        spool_factory=new_attachment_spool)
            except ForwardError as error:
                return self.send_json(error.status, {'error': str(error)})
            except (OSError, sqlite3.Error, ValueError):
                return self.send_json(503, {'error': '图片快照或临时传输存储暂不可用，请重试'})
            return self._write_attachment_file(200, metadata['mime_type'], source, 'inline')
        finally:
            ATTACHMENT_TRANSFERS.release()

    _static_cache: dict[str, tuple[tuple[int, int], bytes, bytes | None, str]] = {}
    _static_cache_lock = threading.Lock()

    @classmethod
    def _load_static_cached(cls, path: Path, content_type: str) -> tuple[bytes, bytes | None, str]:
        st = path.stat()
        sig = (st.st_mtime_ns, st.st_size)
        key = str(path)
        if st.st_size <= 4 * 1024 * 1024:
            with cls._static_cache_lock:
                hit = cls._static_cache.get(key)
                if hit and hit[0] == sig:
                    return hit[1], hit[2], hit[3]
        body = path.read_bytes()
        etag = 'W/"' + hashlib.sha256(body).hexdigest() + '"'
        gz = (gzip.compress(body, compresslevel=5)
              if len(body) >= 512 and not content_type.startswith("application/zip") else None)
        if st.st_size <= 4 * 1024 * 1024:
            with cls._static_cache_lock:
                cls._static_cache[key] = (sig, body, gz, etag)
        return body, gz, etag

    def _write_body(self, status: int, content_type: str, body: bytes, cache_control: str = "no-store",
                    extra_headers: list[tuple[str, str]] | None = None, *,
                    precompressed_gzip: bytes | None = None) -> None:
        accept = self.headers.get("Accept-Encoding", "")
        compressed = False
        if "gzip" in accept.lower() and not content_type.startswith(("application/zip", "application/octet-stream")):
            if precompressed_gzip is not None:
                body = precompressed_gzip
                compressed = True
            elif len(body) >= 512:
                body = gzip.compress(body, compresslevel=4)
                compressed = True
        has_vary = any(k.lower() == "vary" for k, _ in (extra_headers or ()))
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            if compressed:
                self.send_header("Content-Encoding", "gzip")
                if not has_vary:
                    self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache_control)
            if extra_headers:
                for key, value in extra_headers:
                    self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_json(self, status: int, data: object) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._write_body(status, "application/json; charset=utf-8", body, "no-store")

    def send_file(self, path: Path, content_type: str, download_name: str | None = None,
                  cache_control: str = "no-store") -> None:
        body, gz, etag = self._load_static_cached(path, content_type)
        headers = [("X-Content-Type-Options", "nosniff")]
        if path == ROOT / "apps" / "mobile" / "index.html" and not download_name:
            # Private browser cache; every reuse still passes Nginx authentication
            # and checks the current file version. API/login data stays no-store.
            cache_control = "private, no-cache"
            headers.extend([("ETag", etag), ("Vary", "Cookie, Accept-Encoding")])
            supplied = self.headers.get("If-None-Match", "")
            validators = [value.strip().removeprefix("W/") for value in supplied.split(",")]
            if "*" in validators or etag.removeprefix("W/") in validators:
                try:
                    self.send_response(304)
                    self.send_header("Cache-Control", cache_control)
                    for key, value in headers:
                        self.send_header(key, value)
                    self.end_headers()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
        if download_name:
            headers.append(("Content-Disposition", f'attachment; filename="{download_name}"'))
        self._write_body(200, content_type, body, cache_control, headers, precompressed_gzip=gz)

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        path = url.path
        if path.startswith('/updates/'):
            from release_files import release_file
            try:
                _, _, kind, name = path.split('/')
                resource = release_file(os.environ.get('VOICEIDE_UPDATE_RELEASES', str(ROOT/'releases')), kind, name)
                if name == 'stable.json':
                    return self._write_body(200, 'application/json', resource.read_bytes(), 'no-store', [('X-Content-Type-Options', 'nosniff')])
                size = resource.stat().st_size
                with resource.open('rb') as stream:
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/octet-stream')
                    self.send_header('Content-Length', str(size))
                    self.send_header('Cache-Control', 'no-store')
                    self.send_header('X-Content-Type-Options', 'nosniff')
                    self.end_headers()
                    while True:
                        chunk = stream.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                return
            except (BrokenPipeError, ConnectionResetError):
                return
            except (ValueError, OSError):
                return self.send_json(404, {'error': '尚未发布此版本'})
        if path == '/sprout-resources':
            body=(ROOT / 'apps' / 'mobile' / 'sprout-resources.html').read_bytes()
            return self._write_body(200,'text/html; charset=utf-8',body,'no-store',[('Content-Security-Policy',"frame-ancestors https://research.oridock.com https://996.oridock.com 'self'")])
        if self.auth_get(path):
            return
        if not self.allow_request(path):
            return
        if hosted_encryption.get(self, url, ROOT):
            return
        if onboarding_handle(self,path):
            return
        if self.sections_request(path):
            return
        if self.preferences_request(path):
            return
        if path == '/api/codex/recovery':
            return self.queue_recovery_request(None, global_review=True)
        recovery = re.fullmatch(r'/api/codex/threads/([0-9a-f-]{36})/recovery', path)
        if recovery:
            return self.queue_recovery_request(recovery)
        if self.push_get(path):
            return
        if self.meeting_get(path, ROOT):
            return
        if self.inbox_get(path):
            return
        if self.team_get(path):
            return
        if sprout_monitor.handle(self,path):
            return
        if self.super_agent_get(path):
            return
        if self.plan_get(path, parse_qs(url.query)):
            return
        if self.feishu_get(path, parse_qs(url.query)):
            return
        if path == '/api/codex/events':
            machine, _, error = self.machine_target()
            if error:
                return self.send_json(*error)
            thread_id = parse_qs(url.query).get('thread', [''])[0]
            if thread_id and not re.fullmatch(r'[0-9a-f-]{36}', thread_id):
                return self.send_json(400, {'error': 'Invalid thread'})
            denied = self._check_shared_thread(machine, thread_id) if thread_id else None
            if denied:
                return self.send_json(*denied)
            share = machine.get("shared_share")
            login = self.workspace()[0]
            try:
                token = _read_bridge_token(machine["token_file"])
                request = urllib.request.Request(machine["base"] + '/events?' + urlencode({'thread': thread_id}),
                    headers={'X-Voiceide-Bridge-Token': token})
                upstream = _urlopen(request, timeout=25)
                if getattr(upstream, 'fp', None) and getattr(upstream.fp, 'raw', None) and getattr(upstream.fp.raw, '_sock', None):
                    upstream.fp.raw._sock.settimeout(45)
            except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException):
                return self.send_json(503, {'error': '本机 Codex 未连接'})
            try:
                with upstream:
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    self.send_header('Cache-Control', 'no-cache')
                    self.send_header('X-Accel-Buffering', 'no')
                    self.end_headers()
                    self.wfile.write(b': connected\n\n')
                    self.wfile.flush()
                    if not share:
                        while True:
                            line = upstream.readline(65536)
                            if not line:
                                break
                            if line.startswith(b': keepalive'):
                                self.wfile.write(b'event: ping\ndata: {}\n\n')
                            else:
                                self.wfile.write(line)
                            self.wfile.flush()
                    else:
                        buf = []
                        buf_bytes = 0
                        active_share = share
                        share_checked_at = 0.0
                        tprov_cache = {}
                        while True:
                            line = upstream.readline(65536)
                            if not line:
                                break
                            if line.startswith(b': keepalive'):
                                now_m = time.monotonic()
                                if now_m - share_checked_at >= 2.0:
                                    active_share = self.team_store.get_share_for_guest(login, share['id'])
                                    share_checked_at = now_m
                                    tprov_cache.clear()
                                    if not active_share:
                                        break
                                self.wfile.write(b'event: ping\ndata: {}\n\n')
                                self.wfile.flush()
                                continue
                            buf_bytes += len(line)
                            if buf_bytes > 262144:
                                buf.clear()
                                buf_bytes = 0
                                continue
                            buf.append(line)
                            if line in (b'\n', b'\r\n'):
                                raw_ev = b''.join(buf)
                                buf.clear()
                                buf_bytes = 0
                                now_m = time.monotonic()
                                if now_m - share_checked_at >= 2.0:
                                    active_share = self.team_store.get_share_for_guest(login, share['id'])
                                    share_checked_at = now_m
                                    tprov_cache.clear()
                                if not active_share:
                                    break
                                if b'event: stream' in raw_ev:
                                    allow_ev = False
                                    for ln in raw_ev.splitlines():
                                        if ln.startswith(b'data:'):
                                            try:
                                                ev_obj = json.loads(ln[5:].decode('utf-8'))
                                                ev_tid = ev_obj.get('thread_id') or ev_obj.get('threadId') or ''
                                                ev_prov = ev_obj.get('provider') or ''
                                                if ev_tid:
                                                    if ev_tid not in tprov_cache:
                                                        if len(tprov_cache) > 128:
                                                            tprov_cache.clear()
                                                        tprov_cache[ev_tid] = self.team_store.thread_provider(login, share['id'], ev_tid)
                                                    t_prov = tprov_cache[ev_tid]
                                                    if t_prov and t_prov in active_share['providers'] and (not ev_prov or ev_prov in active_share['providers']):
                                                        allow_ev = True
                                            except ValueError:
                                                pass
                                    if not allow_ev:
                                        continue
                                self.wfile.write(raw_ev)
                                self.wfile.flush()
            except (OSError, ConnectionError, http.client.HTTPException):
                pass
            finally:
                self.close_connection = True
            return
        if path == "/api/codex/relays":
            return self.relay_settings(path)
        if path == '/api/codex/updates':
            return self.updates_request()
        if path == "/api/codex/agent-updates":
            return self.agent_updates_request(post=False)
        if path == "/api/codex/usage":
            m_chk, _, m_err = self.machine_target()
            if m_err:
                return self.send_json(*m_err)
            if m_chk.get("shared_share"):
                return self.send_json(403, {"error": "团队共享设备不支持查看宿主用量"})
            code, data = self.bridge_request("/usage")
            return self.send_json(code, data)
        if path == "/api/codex/capabilities":
            m_chk, _, m_err = self.machine_target()
            if m_err:
                return self.send_json(*m_err)
            if m_chk.get("shared_share"):
                return self.send_json(403, {"error": "团队共享设备不支持查看宿主能力列表"})
            qs = parse_qs(url.query)
            suffix = "?refresh=1" if qs.get("refresh") == ["1"] else ""
            code, data = self.bridge_request("/capabilities" + suffix)
            return self.send_json(code, data)
        if path == "/api/codex/plugins/search":
            m_chk, _, m_err = self.machine_target()
            if m_err:
                return self.send_json(*m_err)
            if m_chk.get("shared_share"):
                return self.send_json(403, {"error": "团队共享设备不支持插件搜索"})
            qs = parse_qs(url.query)
            q = qs.get("q", [""])[0][:200]
            scope = qs.get("scope", [""])[0]
            limit = qs.get("limit", ["20"])[0]
            cwd_arg = qs.get("cwd", [""])[0][:4096]
            fwd = {"q": q, "limit": limit if limit.isdecimal() else "20"}
            thread = qs.get("thread", [""])[0][:200]
            if thread:
                fwd["thread"] = thread
            if scope in ("global", "workspace", "personal", "installed"):
                fwd["scope"] = scope
            if cwd_arg:
                fwd["cwd"] = cwd_arg
            code, data = self.bridge_request("/plugins/search?" + urlencode(fwd))
            return self.send_json(code, data)
        if path == "/api/codex/plugins/read":
            m_chk, _, m_err = self.machine_target()
            if m_err:
                return self.send_json(*m_err)
            if m_chk.get("shared_share"):
                return self.send_json(403, {"error": "团队共享设备不支持插件详情"})
            qs = parse_qs(url.query)
            name = qs.get("name", [""])[0][:200]
            if not name:
                return self.send_json(400, {"error": "缺少插件名称"})
            fwd = {"name": name}
            thread = qs.get("thread", [""])[0][:200]
            if thread:
                fwd["thread"] = thread
            mp_path = qs.get("marketplace_path", [""])[0][:4096]
            rm_name = qs.get("remote_marketplace", [""])[0][:200]
            if mp_path:
                fwd["marketplace_path"] = mp_path
            if rm_name:
                fwd["remote_marketplace"] = rm_name
            code, data = self.bridge_request("/plugins/read?" + urlencode(fwd))
            return self.send_json(code, data)
        if path == "/api/codex/models":
            m_chk, _, m_err = self.machine_target()
            if m_err:
                return self.send_json(*m_err)
            code, data = self.bridge_request("/models")
            share = m_chk.get("shared_share")
            if share and code == 200 and isinstance(data, dict) and isinstance(data.get("models"), list):
                allowed = set(share["providers"])
                data = {**data, "models": [m for m in data["models"] if isinstance(m, dict) and (m.get("provider") or "codex") in allowed]}
            return self.send_json(code, data)
        if path == "/api/codex/project-directories":
            m_chk, _, m_err = self.machine_target()
            if m_err:
                return self.send_json(*m_err)
            if m_chk.get("shared_share"):
                return self.send_json(403, {"error": "团队共享设备不支持浏览宿主机目录"})
            directory = parse_qs(url.query).get("path", [""])[0]
            if len(directory) > 4096:
                return self.send_json(400, {"error": "目录路径过长"})
            return self.send_json(*self.bridge_request("/project-directories?" + urlencode({"path": directory})))
        if path == "/api/codex/projects":
            machine, machines, m_err = self.machine_target()
            tasks = parse_qs(url.query).get("tasks") == ["1"]
            if m_err:
                code, data = m_err
            else:
                catalog = "/projects?tasks=1" if tasks else "/projects"
                code, data = self.bridge_request(catalog, with_machines=True)
                if tasks and code == 404:
                    # Older bridges matched the entire path, including the query.
                    code, data = self.bridge_request("/projects", with_machines=True)
            if isinstance(data, dict) and code != 404:
                user = self.workspace()[0]
                if machine and machine.get("shared_share"):
                    code, data = self._prepare_guest_projects(user, machine, code, data, provision=not tasks)
                    data["machines"] = self.machine_list(machines)
                    data["machine"] = machine["id"]
                elif machine:
                    data = self._filter_host_projects(user, machine["id"], data)
                data["archived_projects"] = self.archive_store.get(user)
                data["pinned_threads"] = self.pin_store.get(user)
                data["pinned_projects"] = self.project_pin_store.get(user)
                if user != "jontyhuang":
                    data["desktop_ui"] = True
                    orig_provider = data.get("provider") or "codex"
                    if orig_provider != "multi":
                        data["provider"] = "multi"
                        if not isinstance(data.get("providers"), list):
                            data["providers"] = [
                                {"id": "codex", "name": "Codex", "ready": code == 200 and orig_provider == "codex"},
                                {"id": "gemini", "name": "Gemini", "ready": code == 200 and orig_provider == "gemini"},
                                {"id": "claude", "name": "Claude Code", "ready": code == 200 and orig_provider == "claude"},
                            ]
                        for project in data.get("projects") or []:
                            if isinstance(project, dict):
                                project.setdefault("provider", orig_provider)
                                for thread in project.get("threads") or []:
                                    if isinstance(thread, dict):
                                        thread.setdefault("provider", project["provider"])
            return self.send_json(code, data)
        settings = re.fullmatch(r"/api/codex/threads/([0-9a-f-]{36})/settings", path)
        if settings:
            return self.codex_settings(settings[1])
        collaboration_get = re.fullmatch(r"/api/codex/threads/([0-9a-f-]{36})/collaboration-mode", path)
        if collaboration_get:
            m_chk, _, m_err = self.machine_target()
            if m_err:
                return self.send_json(*m_err)
            denied = self._check_shared_thread(m_chk, collaboration_get.group(1))
            if denied:
                return self.send_json(*denied)
            return self.send_json(*self.bridge_request('/threads/' + collaboration_get.group(1) + '/collaboration-mode'))
        goal_get = re.fullmatch(r"/api/codex/threads/([0-9a-f-]{36})/goal", path)
        if goal_get:
            m_chk, _, m_err = self.machine_target()
            if m_err:
                return self.send_json(*m_err)
            denied = self._check_shared_thread(m_chk, goal_get.group(1))
            if denied:
                return self.send_json(*denied)
            op = parse_qs(urlsplit(self.path).query).get('operation_id', [None])[0]
            if op is not None and not re.fullmatch(r'[0-9a-f]{32}', op):
                return self.send_json(400, {'error': '无效的目标操作标识'})
            code, data = self.bridge_request("/threads/" + goal_get.group(1) + "/goal" + ('?operation_id=' + op if op else ''))
            return self.send_json(code, data)
        attachment = re.fullmatch(r"/api/codex/threads/([0-9a-f-]{36})/attachments/([0-9a-f]{32})", path)
        if attachment:
            machine, _, error = self.machine_target()
            if error:
                return self.send_json(*error)
            denied = self._check_shared_thread(machine, attachment[1])
            if denied:
                return self.send_json(*denied)
            if parse_qs(url.query).get('inline', ['0'])[0] == '1':
                return self._serve_bridge_attachment(machine, '/threads/' + attachment[1] + '/attachments/' + attachment[2], inline_pdf=True)
            return self._serve_bound_attachment(machine, attachment[1], attachment[2])
        image_match = re.fullmatch(r'/api/codex/threads/([0-9a-f-]{36})/image', path)
        if image_match:
            machine, _, error = self.machine_target()
            if error: return self.send_json(*error)
            if machine.get('shared_share'):
                query = parse_qs(url.query)
                if 'path' in query or not query.get('message_id') or not (query.get('reference') or query.get('image_href')):
                    return self.send_json(403, {'error': '团队共享设备仅支持已关联的图片附件，不直接读取宿主机图片路径'})
                import hashlib
                reference = query.get('reference', [''])[0]
                if not reference:
                    href = query.get('image_href', [''])[0]
                    if not href or len(href) > 4096: return self.send_json(400, {'error': '无效的消息图片引用'})
                    reference = hashlib.sha256((query['message_id'][0] + '\0' + href).encode()).hexdigest()
                from inbox import INBOX_DIR
                return self._serve_shared_image(machine, image_match[1], query['message_id'][0],
                                                 reference, INBOX_DIR / 'shared-images')
            target = parse_qs(url.query).get('path', [''])[0]
            if not target or len(target) > 4096: return self.send_json(400, {'error': '无效图片路径'})
            return self._serve_bridge_attachment(machine,
                '/threads/' + image_match[1] + '/image?' + urlencode({'path': target}), raster_only=True)
        vector_match = re.fullmatch(r"/api/codex/threads/([0-9a-f-]{36})/vector", path)
        if vector_match:
            machine, _, error = self.machine_target()
            if error:
                return self.send_json(*error)
            if machine.get('shared_share'):
                return self.send_json(403, {'error': '共享会话尚未提供受消息绑定的 SVG 预览；请在来源会话打开'})
            target = parse_qs(url.query).get('path', [''])[0]
            if not target or len(target) > 4096:
                return self.send_json(400, {'error': '无效图片路径'})
            return self._serve_bridge_attachment(machine,
                '/threads/' + vector_match[1] + '/vector?' + urlencode({'path': target}), vector_only=True)
        download_match = re.fullmatch(r"/api/codex/threads/([0-9a-f-]{36})/download", path)
        if download_match:
            machine, _, error = self.machine_target()
            if error:
                return self.send_json(*error)
            if machine.get('shared_share'):
                return self.send_json(403, {'error': '团队共享设备不支持直接下载宿主机文件'})
            target = parse_qs(url.query).get('path', [''])[0]
            if not target or len(target)>4096:
                return self.send_json(400, {'error': '无效文件路径'})
            route = '/threads/' + download_match[1] + '/download?' + urlencode({'path': target})
            return self._serve_bridge_attachment(machine, route, download=True)
        pdf_match = re.fullmatch(r"/api/codex/threads/([0-9a-f-]{36})/pdf", path)
        if pdf_match:
            m_chk, _, m_err = self.machine_target()
            if m_err:
                return self.send_json(*m_err)
            if m_chk.get("shared_share"):
                return self.send_json(403, {"error": "团队共享设备不支持直接预览宿主机 PDF"})
            qs = parse_qs(url.query)
            target = qs.get("path", [""])[0]
            if not target or len(target) > 4096:
                return self.send_json(400, {"error": "无效文件路径"})
            return self._serve_bridge_attachment(m_chk,
                '/threads/' + pdf_match.group(1) + '/pdf?' + urlencode({'path': target}),
                pdf_only=True, download=qs.get('download', ['0'])[0] == '1')
        file_match = re.fullmatch(r"/api/codex/threads/([0-9a-f-]{36})/file", path)
        if file_match:
            m_chk, _, m_err = self.machine_target()
            if m_err:
                return self.send_json(*m_err)
            if m_chk.get("shared_share"):
                return self.send_json(403, {"error": "团队共享设备不支持直接预览宿主机文件"})
            target = parse_qs(url.query).get('path', [''])[0]
            if not target or len(target) > 4096:
                return self.send_json(400, {'error': '无效文件路径'})
            code, data = self.bridge_request('/threads/' + file_match.group(1) + '/file?' + urlencode({'path': target}))
            return self.send_json(code, data)
        match = re.fullmatch(r"/api/codex/threads/([0-9a-f-]{36})", path)
        if match:
            m_chk, _, m_err = self.machine_target()
            if m_err:
                return self.send_json(*m_err)
            denied = self._check_shared_thread(m_chk, match.group(1))
            if denied:
                return self.send_json(*denied)
            params = parse_qs(url.query)
            cursor = params.get("cursor", [None])[0]
            limit = params.get("limit", ["20"])[0]
            if not limit.isdecimal() or not 1 <= int(limit) <= 20:
                return self.send_json(400, {"error": "Invalid limit"})
            query = "?" + urlencode({"limit": limit, **({"cursor": cursor} if cursor else {})})
            if params.get("queue") == ["separate"]:
                query += "&queue=separate"
            if params.get("commands") == ["1"]:
                query += "&commands=1"
            code, data = self.bridge_request("/threads/" + match.group(1) + query)
            return self.send_json(code, data)
        match = re.fullmatch(r"/api/codex/jobs/([0-9a-f]{32})(/edit)?", path)
        if match:
            m_chk, _, m_err = self.machine_target()
            if m_err:
                return self.send_json(*m_err)
            denied = self._check_shared_job(m_chk, match.group(1))
            if denied:
                return self.send_json(*denied)
            after = parse_qs(url.query).get("after", ["0"])[0]
            if not after.isdecimal() or len(after) > 8:
                return self.send_json(400, {"error": "Invalid cursor"})
            suffix = "/edit" if match.group(2) else "?after=" + after
            code, data = self.bridge_request("/jobs/" + match.group(1) + suffix)
            share = m_chk.get("shared_share")
            if share and code == 200 and isinstance(data, dict) and data.get("thread_id"):
                caller = self.workspace()[0]
                try: provider = self.inbox_delivery_provider(match.group(1)) or self.team_store.job_provider(caller, share["id"], match.group(1)) or share['providers'][0]
                except (OSError, sqlite3.Error): return self.send_json(503, {'error': '无法确认共享任务来源，未更改会话归属'})
                if provider in share["providers"]:
                    self.team_store.record_thread(data["thread_id"], share, provider, guest_user=caller)
            return self.send_json(code, data)
        if path == "/assets/markdown-it.min.js":
            return self.send_file(ROOT / "apps" / "mobile" / "vendor" / "markdown-it.min.js",
                                  "application/javascript; charset=utf-8",
                                  cache_control="public, max-age=86400")
        if path == "/assets/redpanda.png":
            return self.send_file(ROOT / "apps" / "mobile" / "assets" / "redpanda.png",
                                  "image/png",
                                  cache_control="public, max-age=604800")
        if path == "/assets/redpanda-lie.png":
            return self.send_file(ROOT / "apps" / "mobile" / "assets" / "redpanda-lie.png",
                                  "image/png",
                                  cache_control="public, max-age=604800")
        if path == "/assets/redpanda-dusk.jpg":
            return self.send_file(ROOT / "apps" / "mobile" / "assets" / "redpanda-dusk.jpg",
                                  "image/jpeg",
                                  cache_control="public, max-age=604800")
        if path == "/assets/capybara-corner.png":
            return self.send_file(ROOT / "apps" / "mobile" / "assets" / "capybara-corner.png",
                                  "image/png",
                                  cache_control="public, max-age=604800")
        if path == "/assets/capybara-lie.png":
            return self.send_file(ROOT / "apps" / "mobile" / "assets" / "capybara-lie.png",
                                  "image/png",
                                  cache_control="public, max-age=604800")
        if path == "/assets/owl-corner.png":
            return self.send_file(ROOT / "apps" / "mobile" / "assets" / "owl-corner.png",
                                  "image/png",
                                  cache_control="public, max-age=604800")
        if path == "/assets/owl-perch.png":
            return self.send_file(ROOT / "apps" / "mobile" / "assets" / "owl-perch.png",
                                  "image/png",
                                  cache_control="public, max-age=604800")
        if path == "/assets/owl-hang.png":
            return self.send_file(ROOT / "apps" / "mobile" / "assets" / "owl-hang.png",
                                  "image/png",
                                  cache_control="public, max-age=604800")
        if path == "/assets/owl-night.jpg":
            return self.send_file(ROOT / "apps" / "mobile" / "assets" / "owl-night.jpg",
                                  "image/jpeg",
                                  cache_control="public, max-age=604800")
        if path == "/assets/santa-sleigh.png":
            return self.send_file(ROOT / "apps" / "mobile" / "assets" / "santa-sleigh.png",
                                  "image/png",
                                  cache_control="public, max-age=604800")
        if path == "/" and not self.machines():
            name = html.escape(self.workspace()[0])
            body = ('<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
                    '<meta name="viewport" content="width=device-width, initial-scale=1">'
                    '<title>Work Anywhere</title><body style="font-family:system-ui;padding:32px">'
                    '<h1>Work Anywhere</h1><h2>' + name + ' 的工作区</h2>'
                    '<p>账号已开通，等待绑定你的电脑。</p>'
                    '<p>绑定后，这里会显示你自己的项目和会话。</p>'
                    '<p><a href="/inbox">查看站内消息</a></p>'
                    + (LOGOUT_HTML if self.session_user() else '') + '</body></html>').encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)
            return
        if path in ("/", "/inbox"):
            return self.send_file(ROOT / "apps" / "mobile" / "index.html", "text/html; charset=utf-8")
        if path in ("/downloads/WorkAnywhere-iOS.zip", "/downloads/Working996-iOS.zip"):
            archive = Path("/var/lib/voiceide/downloads/WorkAnywhere-iOS.zip")
            return (self.send_file(archive, "application/zip", "WorkAnywhere-iOS.zip") if archive.is_file()
                    else self.send_json(404, {"error": "Not found"}))
        if path == "/api/health":
            return self.send_json(200, {"ok": True})
        if path == "/api/projects":
            projects = []
            for project_id in json.loads(REGISTRY.read_text(encoding="utf-8")):
                try:
                    repo = read_project(REGISTRY, project_id)
                    branch = subprocess.run(["git", "-C", str(repo), "branch", "--show-current"],
                                            capture_output=True, text=True, check=True, timeout=15).stdout.strip()
                    projects.append({"id": project_id, "name": project_id, "branch": branch})
                except (OSError, ValueError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
                    continue
            return self.send_json(200, {"projects": projects})
        match = re.fullmatch(r"/api/projects/([a-z0-9_-]{1,64})/files", path)
        if match:
            try:
                repo = read_project(REGISTRY, match.group(1))
                output = subprocess.run(["git", "-C", str(repo), "ls-tree", "-r", "--name-only", "HEAD"],
                                        capture_output=True, text=True, check=True, timeout=15).stdout
                return self.send_json(200, {"files": output.splitlines()[:500]})
            except (OSError, ValueError, KeyError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
                return self.send_json(404, {"error": "Project unavailable"})
        if path == "/api/tasks":
            tasks = []
            for status_file in sorted((RUNTIME / "artifacts").glob("*/status.json"),
                                      key=lambda p: p.stat().st_mtime, reverse=True)[:20]:
                try:
                    status = json.loads(status_file.read_text(encoding="utf-8"))
                    tasks.append({k: status.get(k) for k in ("task_id", "project_id", "status", "started_at")})
                except (OSError, ValueError):
                    continue
            return self.send_json(200, {"tasks": tasks})
        match = re.fullmatch(r"/api/tasks/([0-9a-f]{32})(?:/(events|diff))?", path)
        if not match or not known_task(match.group(1)):
            return self.send_json(404, {"error": "Not found"})
        task_id, detail = match.groups()
        artifact = RUNTIME / "artifacts" / task_id
        status_file = artifact / "status.json"
        if detail == "events":
            after = parse_qs(url.query).get("after", ["0"])[0]
            if not after.isdecimal() or len(after) > 8:
                return self.send_json(400, {"error": "Invalid cursor"})
            lines = (artifact / "events.jsonl").read_text(encoding="utf-8").splitlines() if (
                artifact / "events.jsonl").exists() else []
            offset = min(int(after), len(lines))
            parsed = []
            for line in lines[offset:offset + 100]:
                try:
                    parsed.append(json.loads(line))
                except ValueError:
                    continue
            return self.send_json(200, {"events": parsed,
                                        "next": offset + min(100, len(lines) - offset)})
        if not status_file.exists():
            request_file = RUNTIME / "requests" / f"{task_id}.txt"
            pending = time.time() - request_file.stat().st_mtime < 60
            return self.send_json(200, {"task_id": task_id,
                                        "status": "queued" if pending else "failed"})
        status = json.loads(status_file.read_text(encoding="utf-8"))
        if detail == "diff":
            worktree = Path(status["worktree"])
            if worktree.parent != RUNTIME / "workspaces" or not worktree.exists():
                return self.send_json(409, {"error": "Workspace unavailable"})
            try:
                files = subprocess.run(["git", "-C", str(worktree), "status", "--short"],
                                       capture_output=True, text=True, check=True, timeout=15).stdout
                diff = subprocess.run(["git", "-C", str(worktree), "diff", "--no-ext-diff", "--"],
                                      capture_output=True, text=True, check=True, timeout=15).stdout
            except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
                return self.send_json(503, {"error": "Workspace diff unavailable"})
            return self.send_json(200, {"files": files[:20000], "diff": diff[:200000]})
        return self.send_json(200, status)

    def dispatch_meeting(self, room):
        machine = next((m for m in self.own_machines() if m['id'] == room['machine']), None)
        if machine is None:
            raise ValueError('会议绑定的电脑不可用')
        return bridge_request('/projects/' + room['project'] + '/threads',
                              {'confirmed': True, 'mode': 'immediate',
                               'text': '执行以下经主持人确认的会议方案。遇到待确认问题先询问，不自行扩展范围。\n\n' + room['plan']},
                              base=machine['base'], token_file=machine['token_file'])

    def do_POST(self) -> None:
        if sprout_auth.handle(self, urlsplit(self.path).path):
            return
        if self.auth_post(urlsplit(self.path).path):
            return
        if not self.allow_request(urlsplit(self.path).path):
            return
        path = urlsplit(self.path).path
        if hosted_encryption.post(self, ALLOWED_ORIGIN):
            return
        if onboarding_handle(self,path,post=True):
            return
        if self.sections_request(path, post=True):
            return
        if self.preferences_request(path, post=True):
            return
        recovery = re.fullmatch(r'/api/codex/threads/([0-9a-f-]{36})/recovery/([0-9a-f]{32})', path)
        if recovery:
            return self.queue_recovery_request(recovery, post=True)
        if self.push_post(path):
            return
        if path == "/api/draft/rewrite":
            return self.rewrite_draft()
        if self.inbox_post(path):
            return
        if self.team_post(path):
            return
        if sprout_monitor.handle(self,path,post=True):
            return
        if self.super_agent_post(path):
            return
        if self.plan_post(path):
            return
        if self.feishu_post(path):
            return
        if self.meeting_post(path, self.dispatch_meeting):
            return
        if path == '/api/codex/updates':
            return self.updates_request(post=True)
        if path == "/api/codex/agent-updates":
            return self.agent_updates_request(post=True)
        if path == "/api/codex/account-login":
            return self.account_login()
        if path == "/api/codex/machine-name":
            return self.rename_machine()
        if path == "/api/codex/archive":
            return self.archive_project()
        if path == "/api/codex/projects/pin":
            return self.pin_thread(project=True)
        if path == "/api/codex/pin":
            return self.pin_thread()
        if path == "/api/codex/projects":
            m_chk, _, m_err = self.machine_target()
            if m_err:
                return self.send_json(*m_err)
            if self.headers.get("Origin") not in (None, ALLOWED_ORIGIN):
                return self.send_json(403, {"error": "Invalid origin"})
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self.send_json(415, {"error": "JSON required"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= 16384:
                    raise ValueError()
                payload = json.loads(self.rfile.read(length))
                action = payload["action"]
                key = {"create": "name", "add": "path"}[action]
                if not isinstance(payload[key], str):
                    raise ValueError()
            except (KeyError, ValueError, TypeError):
                return self.send_json(400, {"error": "请输入项目名称或选择目录"})
            share = m_chk.get("shared_share")
            if share:
                if action != "create":
                    return self.send_json(403, {"error": "团队共享设备不支持添加宿主机目录"})
                sandbox = effective_project_name(share, self.workspace()[0])
                try:
                    prefixed = guest_subproject_name(sandbox, payload[key])
                except ValueError as exc:
                    return self.send_json(400, {"error": str(exc)})
                if not is_exclusive_guest_sandbox_project(prefixed, sandbox, self.workspace()[0], share["host_user"]):
                    return self.send_json(409, {"error": "该项目名称与其他成员工作区冲突，请换一个名称"})
                c_code, c_data = self.bridge_request("/projects", {"action": "create", "name": prefixed})
                if c_code == 404:
                    return self.send_json(400, {"error": "对方电脑的桥接版本较旧，暂不支持新建独立项目；请直接在「团队工作区」中新建会话"})
                if c_code in (200, 201) and isinstance(c_data, dict):
                    allowed_provs = set(share["providers"])
                    rows = [
                        {
                            **p,
                            "name": display_guest_project_name(p.get("name", ""), sandbox),
                            "root": "",
                        }
                        for p in (c_data.get("projects") or [])
                        if isinstance(p, dict) and (p.get("provider") or "codex") in allowed_provs
                    ]
                    return self.send_json(c_code, {"root": "", "projects": rows})
                return self.send_json(c_code, c_data)
            return self.send_json(*self.bridge_request("/projects", {"action": action, key: payload[key]}))
        goal_clear = re.fullmatch(r"/api/codex/threads/([0-9a-f-]{36})/goal/clear", path)
        if goal_clear:
            if self.headers.get("Origin") not in (None, ALLOWED_ORIGIN):
                return self.send_json(403, {"error": "Invalid origin"})
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self.send_json(415, {"error": "JSON required"})
            m_chk, _, m_err = self.machine_target()
            if m_err:
                return self.send_json(*m_err)
            denied = self._check_shared_thread(m_chk, goal_clear.group(1))
            if denied:
                return self.send_json(*denied)
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 1 <= length <= 16384: raise ValueError('Invalid length')
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict): raise ValueError('Invalid payload')
                json.dumps(payload, ensure_ascii=False).encode('utf-8')
            except (ValueError, TypeError):
                return self.send_json(400, {'error': '无效的目标参数'})
            return self.send_json(*self.bridge_request("/threads/" + goal_clear.group(1) + "/goal/clear", payload))
        settings = re.fullmatch(r"/api/codex/threads/([0-9a-f-]{36})/settings", path)
        if settings:
            return self.codex_settings(settings[1], post=True)
        collaboration_set = re.fullmatch(r"/api/codex/threads/([0-9a-f-]{36})/collaboration-mode", path)
        if collaboration_set:
            if self.headers.get("Origin") not in (None, ALLOWED_ORIGIN):
                return self.send_json(403, {"error": "Invalid origin"})
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self.send_json(415, {"error": "JSON required"})
            m_chk, _, m_err = self.machine_target()
            if m_err:
                return self.send_json(*m_err)
            denied = self._check_shared_thread(m_chk, collaboration_set.group(1))
            if denied:
                return self.send_json(*denied)
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= 2048:
                    raise ValueError("Invalid length")
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError("Invalid payload")
                json.dumps(payload, ensure_ascii=False).encode("utf-8")
            except (ValueError, TypeError):
                return self.send_json(400, {"error": "无效的原生计划模式参数"})
            return self.send_json(*self.bridge_request("/threads/" + collaboration_set.group(1) + "/collaboration-mode", payload))
        goal_set = re.fullmatch(r"/api/codex/threads/([0-9a-f-]{36})/goal", path)
        if goal_set:
            if self.headers.get("Origin") not in (None, ALLOWED_ORIGIN):
                return self.send_json(403, {"error": "Invalid origin"})
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self.send_json(415, {"error": "JSON required"})
            m_chk, _, m_err = self.machine_target()
            if m_err:
                return self.send_json(*m_err)
            denied = self._check_shared_thread(m_chk, goal_set.group(1))
            if denied:
                return self.send_json(*denied)
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= 16384:
                    raise ValueError("Invalid length")
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError("Invalid payload")
                json.dumps(payload, ensure_ascii=False).encode("utf-8")
            except (ValueError, TypeError):
                return self.send_json(400, {"error": "无效的目标参数"})
            return self.send_json(*self.bridge_request("/threads/" + goal_set.group(1) + "/goal", payload))
        delete_match = re.fullmatch(r"/api/codex/threads/([0-9a-f-]{36})/delete", path)
        if delete_match:
            if self.headers.get('Origin') not in (None, ALLOWED_ORIGIN):
                return self.send_json(403, {'error': 'Invalid origin'})
            if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                return self.send_json(415, {'error': 'JSON required'})
            m_chk, _, m_err = self.machine_target()
            if m_err:
                return self.send_json(*m_err)
            tid = delete_match[1]
            denied = self._check_shared_thread(m_chk, tid)
            if denied:
                return self.send_json(*denied)
            if not m_chk.get('shared_share') and tid in self.team_store.host_hidden_thread_ids(self.workspace()[0], m_chk['id']):
                return self.send_json(403, {'error': '无权删除此会话'})
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 1 <= length <= 4096 or json.loads(self.rfile.read(length)) != {}:
                    raise ValueError
            except ValueError:
                return self.send_json(400, {'error': '无效的删除请求'})
            code, data = bridge_request('/threads/' + tid + '/delete', {},
                                        base=m_chk['base'], token_file=m_chk['token_file'])
            if m_chk.get("shared_share") and code == 200:
                self.team_store.forget_thread(delete_match.group(1), self.workspace()[0])
            return self.send_json(code, data)
        fork_match = re.fullmatch(r"/api/codex/threads/([0-9a-f-]{36})/(fork|rename)", path)
        if fork_match:
            if self.headers.get('Origin') not in (None, ALLOWED_ORIGIN):
                return self.send_json(403, {'error': 'Invalid origin'})
            if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                return self.send_json(415, {'error': 'JSON required'})
            m_chk, _, m_err = self.machine_target()
            if m_err:
                return self.send_json(*m_err)
            denied = self._check_shared_thread(m_chk, fork_match.group(1))
            if denied:
                return self.send_json(*denied)
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 1 <= length <= 4096:
                    raise ValueError()
                payload = json.loads(self.rfile.read(length))
                title = payload.get('title', '')
                if not isinstance(title, str) or not title.strip() or len(title) > 200:
                    raise ValueError()
            except (ValueError, TypeError, AttributeError):
                return self.send_json(400, {'error': '请输入 1 至 200 字的会话名称'})
            code, data = self.bridge_request('/threads/' + fork_match.group(1) + '/' + fork_match.group(2), {'title': title.strip()})
            share = m_chk.get("shared_share")
            if share and fork_match.group(2) == 'fork' and code == 200 and isinstance(data, dict) and data.get('thread_id'):
                caller = self.workspace()[0]
                parent_prov = self.team_store.thread_provider(caller, share['id'], fork_match.group(1)) or share['providers'][0]
                self.team_store.record_thread(data['thread_id'], share, parent_prov, guest_user=caller)
            return self.send_json(code, data)
        queue_action = re.fullmatch(r"/api/codex/jobs/([0-9a-f]{32})/(cancel|run|edit)", path)
        if queue_action:
            if self.headers.get("Origin") not in (None, ALLOWED_ORIGIN):
                return self.send_json(403, {"error": "Invalid origin"})
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self.send_json(415, {"error": "JSON required"})
            m_chk, _, m_err = self.machine_target()
            if m_err:
                return self.send_json(*m_err)
            denied = self._check_shared_job(m_chk, queue_action.group(1))
            if denied:
                return self.send_json(*denied)
            payload = {}
            if queue_action.group(2) == 'edit':
                try:
                    length = int(self.headers.get('Content-Length', '0'))
                    if not 1 <= length <= 200000:
                        raise ValueError()
                    payload = json.loads(self.rfile.read(length))
                    if not isinstance(payload, dict):
                        raise ValueError()
                    if not isinstance(payload.get('text'), str) or len(payload['text'].encode('utf-8')) > 32000:
                        raise ValueError()
                except (ValueError, UnicodeError):
                    return self.send_json(400, {'error': '无效的编辑内容或内容过长'})
            code, data = self.bridge_request("/jobs/" + queue_action.group(1) + "/" + queue_action.group(2), payload)
            return self.send_json(code, data)
        if path == "/api/codex/relays" or re.fullmatch(r"/api/codex/relays/[a-z0-9][a-z0-9-]{0,23}/remove", path):
            return self.relay_settings(path)
        if path.startswith("/api/codex/relays/"):
            return self.send_json(404, {"error": "没有这台内网设备"})
        approval = re.fullmatch(r"/api/codex/threads/([0-9a-f-]{36})/approvals/([A-Za-z0-9_-]{1,80})", path)
        if approval:
            # 允许 / 拒绝 a step the running turn waits on: it changes the machine, so the same guards as sending.
            if self.headers.get("Origin") not in (None, ALLOWED_ORIGIN):
                return self.send_json(403, {"error": "Invalid origin"})
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self.send_json(415, {"error": "JSON required"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= 1000:
                    raise ValueError("Invalid length")
                decision = json.loads(self.rfile.read(length)).get("decision")
                if decision not in ("allow", "allow_session", "deny"):
                    raise ValueError("Invalid decision")
            except (ValueError, TypeError, AttributeError):
                return self.send_json(400, {"error": "无效的批准结果"})
            m_chk, _, m_err = self.machine_target()
            if m_err:
                return self.send_json(*m_err)
            denied = self._check_shared_thread(m_chk, approval.group(1))
            if denied:
                return self.send_json(*denied)
            code, data = self.bridge_request("/threads/" + approval.group(1) + "/approvals/" + approval.group(2), {"decision": decision})
            return self.send_json(code, data)
        stop = re.fullmatch(r"/api/codex/threads/([0-9a-f-]{36})/(stop|interrupt)", path)
        if stop:
            # Stopping a task changes the machine like sending one does, so it gets the same guards.
            if self.headers.get("Origin") not in (None, ALLOWED_ORIGIN):
                return self.send_json(403, {"error": "Invalid origin"})
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self.send_json(415, {"error": "JSON required"})
            m_chk, _, m_err = self.machine_target()
            if m_err:
                return self.send_json(*m_err)
            denied = self._check_shared_thread(m_chk, stop.group(1))
            if denied:
                return self.send_json(*denied)
            payload = {}
            if stop.group(2) == 'interrupt':
                try:
                    length = int(self.headers.get('Content-Length', '0'))
                    if not 1 <= length <= 4096:
                        raise ValueError()
                    payload = json.loads(self.rfile.read(length))
                    if not isinstance(payload, dict):
                        raise ValueError()
                    json.dumps(payload, ensure_ascii=False).encode('utf-8')
                except (ValueError, UnicodeError):
                    return self.send_json(400, {'error': '无效的当前轮次请求'})
            code, data = self.bridge_request("/threads/" + stop.group(1) + "/" + stop.group(2), payload)
            return self.send_json(code, data)
        quick_chat = path == "/api/codex/quick-chat"
        new_match = re.fullmatch(r"/api/codex/projects/([0-9a-f-]{36})/threads", path)
        match = re.fullmatch(r"/api/codex/threads/([0-9a-f-]{36})/turns", path)
        if quick_chat or match or new_match:
            if self.headers.get("Origin") not in (None, ALLOWED_ORIGIN):
                return self.send_json(403, {"error": "Invalid origin"})
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self.send_json(415, {"error": "JSON required"})
            m_chk, _, m_err = self.machine_target()
            if m_err:
                return self.send_json(*m_err)
            upload_slot = False
            try:
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length > 32 * 1024 * 1024:
                        return self.send_json(413, {"error": "请求过大（上限 32 MiB）"})
                    if length < 1:
                        raise ValueError("Invalid length")
                    if length > 1024 * 1024:
                        if not LARGE_MESSAGE_UPLOADS.acquire(timeout=1):
                            self.close_connection = True  # This request body has not been consumed.
                            return self.send_json(503, {'code': 'attachment_upload_busy',
                                'error': '大消息上传较多，本次未提交，请稍后重试；草稿和附件保留'})
                        upload_slot = True
                    payload = json.loads(self.rfile.read(length))
                    # 新建会话 (CLI workspace): a name and no text creates an empty session; its first message starts the CLI.
                    if new_match and isinstance(payload, dict) and "text" not in payload and "title" in payload:
                        title = payload["title"]
                        if not isinstance(title, str) or len(title.strip()) > 80 or re.search(r"[\x00-\x1f\x7f]", title):
                            return self.send_json(400, {"error": "会话名称最多 80 字，且只能一行"})
                        payload = {"title": title.strip(), **{key: payload[key] for key in ("model", "permission") if key in payload}}
                    elif not isinstance(payload, dict) or payload.get("confirmed") is not True or not isinstance(payload.get("text"), str):
                        raise ValueError("Confirmation required")
                except (ValueError, TypeError):
                    return self.send_json(400, {"error": "Invalid task"})
                share = m_chk.get("shared_share")
                chosen_provider = share["providers"][0] if share else "codex"
                bridge_path = ("/quick-chat" if quick_chat else
                               "/threads/" + match.group(1) + "/turns" if match else
                               "/projects/" + new_match.group(1) + "/threads")
                if share:
                    if payload.get("codex_local") is True:
                        return self.send_json(403, {"error": "只有设备所有者可以从网页向本地 Codex 窗口发送消息"})
                    if match:
                        denied = self._check_shared_thread(m_chk, match.group(1))
                        if denied:
                            return self.send_json(*denied)
                    elif new_match:
                        req_pid = new_match.group(1)
                        sandbox = effective_project_name(share, self.workspace()[0])
                        virtual_prov = next(
                            (p for p in share["providers"] if virtual_team_project_id(share["id"], p) == req_pid),
                            None,
                        )
                        p_code, p_data = bridge_request("/projects", base=m_chk["base"], token_file=m_chk["token_file"])
                        proj_list = p_data.get("projects") if p_code == 200 and isinstance(p_data, dict) else []
                        orig_prov = (p_data.get("provider") if isinstance(p_data, dict) else None) or "codex"
                        if virtual_prov:
                            real_sandbox = next(
                                (
                                    p for p in proj_list
                                    if isinstance(p, dict)
                                    and p.get("name") == sandbox
                                    and (p.get("provider") or (orig_prov if orig_prov != "multi" else "codex")) == virtual_prov
                                ),
                                None,
                            )
                            chosen_provider = virtual_prov
                            if real_sandbox and real_sandbox.get("id"):
                                bridge_path = "/projects/" + real_sandbox["id"] + "/threads"
                            else:
                                bridge_path = "/quick-chat"
                                payload = {**payload, "provider": virtual_prov}
                        else:
                            target_proj = next((p for p in proj_list if isinstance(p, dict) and p.get("id") == req_pid), None)
                            p_prov = (
                                (target_proj.get("provider") if target_proj else None)
                                or (orig_prov if orig_prov != "multi" else "codex")
                            )
                            if not target_proj or not is_exclusive_guest_sandbox_project(target_proj.get("name", ""), sandbox, self.workspace()[0], share["host_user"]) or p_prov not in share["providers"]:
                                return self.send_json(403, {"error": "只能在团队共享工作区内新建会话"})
                            chosen_provider = p_prov
                    elif quick_chat:
                        req_prov = payload.get("provider") or share["providers"][0]
                        if req_prov not in share["providers"]:
                            return self.send_json(403, {"error": "该工具未在共享授权范围内"})
                        payload = {**payload, "provider": req_prov}
                        chosen_provider = req_prov
                    if match:
                        existing_prov = self.team_store.thread_provider(self.workspace()[0], share["id"], match.group(1))
                        if existing_prov:
                            chosen_provider = existing_prov
                code, data = self.bridge_request(bridge_path, payload)
                if share and code == 404 and bridge_path == "/quick-chat":
                    return self.send_json(400, {"error": "对方电脑的桥接版本较旧，请提醒对方更新并重启桥接后再新建团队会话"})
                if share and code in (200, 201, 202) and isinstance(data, dict):
                    caller = self.workspace()[0]
                    tid = data.get("thread_id") or (match.group(1) if match else "")
                    if tid:
                        self.team_store.record_thread(tid, share, chosen_provider, guest_user=caller)
                    if data.get("job_id"):
                        self.team_store.record_job(data["job_id"], share, tid, guest_user=caller, provider=chosen_provider)
                return self.send_json(code, data)
            finally:
                if upload_slot:
                    LARGE_MESSAGE_UPLOADS.release()
        if path != "/api/tasks":
            return self.send_json(404, {"error": "Not found"})
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            return self.send_json(415, {"error": "JSON required"})
        origin = self.headers.get("Origin")
        if origin and origin != ALLOWED_ORIGIN:
            return self.send_json(403, {"error": "Invalid origin"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self.send_json(400, {"error": "Invalid length"})
        if length < 1 or length > MAX_TASK_BYTES + 1000:
            return self.send_json(413, {"error": "Task too large"})
        try:
            payload = json.loads(self.rfile.read(length))
            project_id = payload["project_id"]
            task = payload["task"]
            if payload.get("confirmed") is not True or not isinstance(task, str):
                raise ValueError("Task must be confirmed")
            if not task.strip() or len(task.encode("utf-8")) > MAX_TASK_BYTES:
                raise ValueError("Invalid task length")
            read_project(REGISTRY, project_id)
        except (ValueError, KeyError, TypeError, OSError, subprocess.CalledProcessError):
            return self.send_json(400, {"error": "Invalid project or task"})
        with LAUNCH_LOCK:
            for request_file in (RUNTIME / "requests").glob("*.txt"):
                if (not (RUNTIME / "artifacts" / request_file.stem / "status.json").exists()
                    and time.time() - request_file.stat().st_mtime < 60):
                    return self.send_json(409, {"error": "Another task is starting"})
            for status_file in (RUNTIME / "artifacts").glob("*/status.json"):
                try:
                    if json.loads(status_file.read_text(encoding="utf-8")).get("status") == "running":
                        return self.send_json(409, {"error": "Another task is running"})
                except (OSError, ValueError):
                    continue
            task_id = uuid.uuid4().hex
            request_dir = RUNTIME / "requests"
            request_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            task_file = request_dir / f"{task_id}.txt"
            task_file.write_text(task, encoding="utf-8")
            task_file.chmod(0o600)
            log_file = request_dir / f"{task_id}.log"
            cmd = [sys.executable, str(RUNNER), "--registry", str(REGISTRY),
                   "--project", project_id, "--task-file", str(task_file),
                   "--task-id", task_id, "--runtime", str(RUNTIME),
                   "--codex-binary", CODEX_BINARY, "--container-image", CONTAINER_IMAGE,
                   "--container-runtime-dir", CONTAINER_RUNTIME_DIR, "--confirmed"]
            try:
                with log_file.open("w", encoding="utf-8") as log:
                    subprocess.Popen(cmd, cwd=ROOT, stdin=subprocess.DEVNULL,
                                     stdout=log, stderr=log, start_new_session=True)
            except OSError:
                task_file.unlink(missing_ok=True)
                return self.send_json(503, {"error": "Runner unavailable"})
            return self.send_json(202, {"task_id": task_id, "status": "queued"})

    def archive_project(self) -> None:
        if self.headers.get("Origin") not in (None, ALLOWED_ORIGIN):
            return self.send_json(403, {"error": "Invalid origin"})
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            return self.send_json(415, {"error": "JSON required"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= 2048:
                raise ValueError("Invalid length")
            payload = json.loads(self.rfile.read(length))
            key, archived = payload["project"], payload["archived"]
            if not isinstance(key, str) or not 1 <= len(key) <= 512 or type(archived) is not bool:
                raise ValueError("Invalid project")
        except (ValueError, TypeError, KeyError):
            return self.send_json(400, {"error": "Invalid request"})
        # The archive is per login, whichever machine is on screen; an unknown ?machine= is refused like elsewhere.
        error = self.machine_target()[2]
        if error and error[0] == 404:
            return self.send_json(*error)
        try:
            keys = self.archive_store.set(self.workspace()[0], key, archived)
        except ArchiveFull:
            return self.send_json(409, {"error": "归档的项目太多"})
        except (OSError, ValueError, KeyError, TypeError):
            return self.send_json(503, {"error": "归档暂时无法保存"})
        return self.send_json(200, {"archived_projects": keys})

    def queue_recovery_request(self, match, *, post=False, global_review=False):
        machine, _, error = self.machine_target()
        if error:
            return self.send_json(*error)
        if machine.get('shared_share'):
            return self.send_json(403, {'error': '仅设备所有者可核对和恢复保留队列'})
        # Use the same current project/privacy boundary as the normal catalog.
        login = self.workspace()[0]
        hidden = self.team_store.host_hidden_thread_ids(login, machine['id'])
        project_code, raw_projects = self.bridge_request('/projects')
        allowed = None
        if project_code == 200 and isinstance(raw_projects, dict):
            all_ids = {thread.get('id') for project in raw_projects.get('projects', [])
                       for thread in project.get('threads', []) if isinstance(thread, dict)}
            scoped = self._filter_host_projects(login, machine['id'], raw_projects)
            allowed = {thread.get('id') for project in scoped.get('projects', [])
                       for thread in project.get('threads', []) if isinstance(thread, dict)}
            hidden = hidden | (all_ids - allowed)
        if not global_review:
            if match[1] in hidden:
                return self.send_json(404, {'error': '原会话当前不可访问'})
            if allowed is None:
                return self.send_json(503, {'error': '当前项目权限暂不可核对，未恢复执行'})
            if match[1] not in allowed:
                return self.send_json(404, {'error': '原会话当前不可访问'})
        payload = None
        if post:
            if self.headers.get('Origin') not in (None, ALLOWED_ORIGIN):
                return self.send_json(403, {'error': 'Invalid origin'})
            if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                return self.send_json(415, {'error': 'JSON required'})
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if not 1 <= size <= 1024:
                    raise ValueError()
                payload = json.loads(self.rfile.read(size))
                if not isinstance(payload, dict):
                    raise ValueError()
                if payload.get('expected_user') not in (None, login):
                    return self.send_json(409, {'error': '登录账号已变化，请刷新后重新核对'})
            except (ValueError, TypeError):
                return self.send_json(400, {'error': 'Invalid recovery request'})
        suffix = '/' + match[2] if post else ''
        bridge_path = '/recovery' if global_review else '/threads/' + match[1] + '/recovery' + suffix
        provider = parse_qs(urlsplit(self.path).query).get('provider', [None])[0]
        if provider not in (None, 'codex', 'claude', 'gemini'):
            return self.send_json(400, {'error': 'Invalid provider'})
        if provider and not global_review:
            bridge_path += '?provider=' + provider
        code, data = self.bridge_request(bridge_path, payload)
        if global_review and code == 200 and isinstance(data, dict):
            rows = []
            for row in data.get('items', []):
                if not isinstance(row, dict) or row.get('thread_id') in hidden:
                    continue
                if allowed is None or row.get('thread_id') not in allowed:
                    row = {key: row.get(key) for key in ('id', 'thread_id', 'original_status')}
                    row.update(thread_title='原会话暂不可核对', text='', attachments=[], can_restore=False,
                               reason='当前会话或权限范围暂不可核对；记录已保留，不会自动执行')
                rows.append(row)
            data = {'items': rows, 'user': login}
        return self.send_json(code, data)

    def pin_thread(self, *, project=False) -> None:
        if self.headers.get("Origin") not in (None, ALLOWED_ORIGIN):
            return self.send_json(403, {"error": "Invalid origin"})
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            return self.send_json(415, {"error": "JSON required"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= 2048:
                raise ValueError("Invalid length")
            payload = json.loads(self.rfile.read(length))
            key, pinned = payload["project" if project else "thread"], payload["pinned"]
            if not isinstance(key, str) or not 1 <= len(key) <= 512 or not key.strip() or type(pinned) is not bool:
                raise ValueError("Invalid thread")
        except (ValueError, TypeError, KeyError):
            return self.send_json(400, {"error": "Invalid request"})
        if project and payload.get('expected_user') not in (None, self.workspace()[0]):
            return self.send_json(409, {'error': '登录账号已变化，请刷新后重试'})
        error = self.machine_target()[2]
        if error and error[0] == 404:
            return self.send_json(*error)
        try:
            store = self.project_pin_store if project else self.pin_store
            keys = store.set(self.workspace()[0], key, pinned)
        except PinFull:
            return self.send_json(409, {"error": "置顶的会话太多"})
        except OSError:
            return self.send_json(503, {"error": "置顶暂时无法保存"})
        return self.send_json(200, {"pinned_projects" if project else "pinned_threads": keys})


class ApiHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def push_machines(login):
    entry = Handler.lookup_workspace(login)
    return [{**m, "_owner": login} for m in workspace_machines(entry)] if entry else []


def push_fetch(machine, path):
    code, data = bridge_request(path, base=machine["base"], token_file=machine["token_file"])
    owner = machine.get("_owner")
    if owner and code == 200 and path == "/projects" and isinstance(data, dict) and isinstance(data.get("projects"), list):
        hidden_t = Handler.team_store.host_hidden_thread_ids(owner, machine["id"])
        hidden_p = Handler.team_store.host_hidden_project_names(owner, machine["id"])
        if hidden_t or hidden_p:
            kept = []
            for proj in data["projects"]:
                if not isinstance(proj, dict) or Handler.team_store.is_hidden_host_project(proj.get("name", ""), hidden_p):
                    continue
                if isinstance(proj.get("threads"), list) and hidden_t:
                    orig_len = len(proj["threads"])
                    kept_threads = [t for t in proj["threads"] if not (isinstance(t, dict) and t.get("id") in hidden_t)]
                    if orig_len > 0 and not kept_threads and (proj.get("plain_chat") or proj.get("name") == "普通对话"):
                        continue
                    proj = {**proj, "threads": kept_threads}
                kept.append(proj)
            data = {**data, "projects": kept}
    return code, data


if __name__ == "__main__":
    start_forward_cleanup()
    try:
        notifier = Notifier(Handler.push_store, Handler.push_vapid(), push_machines, push_fetch, names_for=Handler.machine_names.get)
        threading.Thread(target=notifier.run, daemon=True).start()
    except OSError as error:  # the API works on without phone notifications
        print("push notifications off:", error, file=sys.stderr)
    from forward_reply import reply_sender
    from forward_dispatch import package_dispatcher
    from forward_hosting import receive, start_recovery
    start_recovery(Handler)
    start_watch_loop(
        store=Handler.super_agent_store,
        lookup_workspace=Handler.lookup_workspace,
        workspace_machines_fn=workspace_machines,
        bridge_request_fn=bridge_request,
        team_store=Handler.team_store,
        machine_names=Handler.machine_names,
        archive_store=Handler.archive_store,
        reply_package_fn=reply_sender(Handler),
        package_dispatch_fn=package_dispatcher(Handler),
        spawn_route_fn=lambda user, message: receive(Handler, user, message),
    )
    sprout_monitor.start(Handler)
    start_plan_watch_loop(
        plan_store=Handler.plan_store,
        lookup_workspace=Handler.lookup_workspace,
        workspace_machines_fn=workspace_machines,
        bridge_request_fn=bridge_request,
        team_store=Handler.team_store,
    )
    prewarm_all_user_summaries(
        store=Handler.super_agent_store,
        lookup_workspace=Handler.lookup_workspace,
        workspace_machines_fn=workspace_machines,
        bridge_request_fn=bridge_request,
        team_store=Handler.team_store,
        machine_names=Handler.machine_names,
        archive_store=Handler.archive_store,
    )
    ApiHTTPServer((HOST, PORT), Handler).serve_forever()
