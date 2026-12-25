"""Shared native Codex protocol adapter for Work Anywhere bridges (Windows & Linux).

Provides capability probing, native Goal management (thread/goal/*), native Plugin
search/details (plugin/search, plugin/installed, plugin/read), MentionUserInput
formatting, and fast read-only SQLite goal snapshots.
"""
from __future__ import annotations

from contextlib import closing
from functools import lru_cache
import json
import os
from pathlib import Path
import platform
import sqlite3
import subprocess
import threading
import time
from typing import Callable

@lru_cache(maxsize=2048)
def _rollout_creator(path, thread_id, inode, modified):
    # Only the first metadata record is authoritative. Later resumes may use another client.
    with path.open('rb') as stream:
        record = json.loads(stream.readline(128 * 1024))
    if not isinstance(record, dict) or record.get('type') != 'session_meta':
        return None
    meta = record.get('payload')
    if isinstance(meta, dict) and meta.get('id') == thread_id:
        return meta.get('originator')
    return None


def session_origin(thread_id, source, path=None, originator=None):
    # Several app-server clients all report "vscode" in the SQLite source column.
    if isinstance(path, (str, Path)) and path and str(path).endswith('.jsonl'):
        try:
            file = Path(path)
            if file.is_absolute() and file.is_file():
                stat = file.stat()
                originator = _rollout_creator(file, thread_id, stat.st_ino, stat.st_mtime_ns) or originator
        except (OSError, ValueError, RecursionError):
            pass
    client = str(originator or '').lower().replace('-', '_').replace(' ', '_')
    if client in ('codex_vscode', 'vscode', 'vs_code', 'visual_studio_code'):
        return 'plugin'
    if client in ('codex_desktop', 'codex_app', 'desktop'):
        return 'desktop'
    if client in ('codex_cli_rs', 'codex_cli', 'codex_exec', 'workanywhere', 'work_anywhere'):
        return 'cli'
    return {'cli': 'cli', 'exec': 'cli', 'vscode': 'editor', 'desktop': 'desktop'}.get(str(source).lower())


UNSET = object()

VALID_GOAL_STATUSES = {
    "active",
    "paused",
    "blocked",
    "usageLimited",
    "budgetLimited",
    "complete",
}

SQLITE_STATUS_MAP = {
    "active": "active",
    "paused": "paused",
    "blocked": "blocked",
    "usage_limited": "usageLimited",
    "budget_limited": "budgetLimited",
    "complete": "complete",
}

DISABLED_REASON_LABELS = {
    "disabled_by_admin": "已被管理员禁用",
    "plan_not_eligible": "当前账号套餐不支持该插件",
    "required_app_unavailable": "依赖的关联应用暂不可用",
    "unknown": "当前不可用（受平台策略限制）",
}

_CAP_LOCK = threading.Lock()
_CAP_CACHE: dict[str, tuple[float, dict]] = {}
_CAP_REFRESHING: set[str] = set()
_CAP_TTL = 300.0


class CodexRpcError(RuntimeError):
    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


class CodexStartupError(CodexRpcError):
    """The executable could not be found or started."""


def installed_store_binary():
    """Read the current user's registered Codex package, without scanning directories."""
    if os.name != 'nt':
        return None
    shell = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    try:
        result = subprocess.run(
            [str(shell), '-NoProfile', '-NonInteractive', '-Command',
             "Get-AppxPackage -Name OpenAI.Codex | Sort-Object Version -Descending | Select-Object -ExpandProperty InstallLocation"],
            capture_output=True, text=True, timeout=8, creationflags=_creationflags(), check=True)
        for location in result.stdout.splitlines():
            package = Path(location.strip())
            if not package.is_absolute() or not package.name.startswith('OpenAI.Codex_'):
                continue
            binary = package / 'app/resources/codex.exe'
            if binary.is_file():
                return str(binary)
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def resolve_binary(configured: str) -> str:
    """Respect custom paths and recover a removed Store build from its registration."""
    from shutil import which
    value = str(configured or 'codex')
    if Path(value).is_file():
        return value
    normalized = value.replace(chr(92), '/').lower()
    command = '/' not in normalized
    store_path = '/windowsapps/openai.codex_' in normalized and normalized.endswith('/codex.exe')
    if command or store_path:
        current = which(value if command else 'codex')
        if current and Path(current).is_file():
            return current
        if store_path or value.lower() in ('codex', 'codex.exe'):
            current = installed_store_binary()
            if current:
                return current
    raise CodexStartupError('Codex executable is unavailable; check the configured installation')


def _creationflags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def normalize_goal(raw: dict | None) -> dict | None:
    if not isinstance(raw, dict):
        return None
    status = raw.get("status") or "active"
    status = SQLITE_STATUS_MAP.get(status, status)
    if status not in VALID_GOAL_STATUSES:
        status = "active"
    created = raw.get("createdAt")
    if created is None and raw.get("created_at_ms") is not None:
        created = int(raw["created_at_ms"]) // 1000
    elif created is None:
        created = int(raw.get("created_at") or 0)
    updated = raw.get("updatedAt")
    if updated is None and raw.get("updated_at_ms") is not None:
        updated = int(raw["updated_at_ms"]) // 1000
    elif updated is None:
        updated = int(raw.get("updated_at") or 0)
    budget = raw.get("tokenBudget") if "tokenBudget" in raw else raw.get("token_budget")
    used = raw.get("tokensUsed") if "tokensUsed" in raw else raw.get("tokens_used")
    elapsed = raw.get("timeUsedSeconds") if "timeUsedSeconds" in raw else raw.get("time_used_seconds", 0)
    return {
        "thread_id": raw.get("threadId") or raw.get("thread_id") or "",
        "objective": str(raw.get("objective") or ""),
        "status": status,
        "token_budget": int(budget) if budget is not None else None,
        "tokens_used": int(used) if used is not None else None,
        "time_used_seconds": int(elapsed or 0),
        "created_at": int(created or 0),
        "updated_at": int(updated or 0),
    }


def with_task_times(catalog, identities, codex_home=None):
    """Add native timings to an opt-in catalog, leaving the normal workspace snapshot untouched."""
    db = Path(codex_home or os.environ.get('CODEX_HOME') or Path.home() / '.codex') / 'thread_history_1.sqlite'
    if not identities or not db.is_file():
        return catalog

    def seconds(value):
        if not isinstance(value, (float, int)) or value <= 0:
            return 0
        return value / 1000 if value > 1e12 else value

    def enrich(thread, conn):
        native_id = identities.get(thread['id'])
        if not native_id or thread.get('task') or thread.get('runtime_phase') == 'waiting':
            return thread
        active = (thread.get('status') or {}).get('type') == 'active'
        message = seconds(thread.get('last_message_at'))
        if not active and max(message, seconds(thread.get('updated_at'))) < cutoff:
            return thread
        row = conn.execute('SELECT status,started_at,completed_at FROM thread_turns '
                           'WHERE thread_id=? ORDER BY rollout_ordinal DESC LIMIT 1', (native_id,)).fetchone()
        if not row:
            return thread
        status, start, end = row
        start, end = seconds(start), seconds(end)
        if active and status == 'inProgress' and start and not end:
            return {**thread, 'task': {'started_at': start}}
        if not active and end >= max(message, cutoff) and status in ('completed', 'failed', 'interrupted'):
            return {**thread, 'task': {'started_at': start, 'ended_at': end,
                                      'outcome': 'cancelled' if status == 'interrupted' else status}}
        return thread

    cutoff = time.time() - 86400
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True, timeout=0.5)) as conn:
            conn.execute('BEGIN')
            return {**catalog, 'projects': [
                {**p, 'threads': [enrich(t, conn) if (t.get('provider') or p.get('provider')) == 'codex' else t
                                  for t in p.get('threads', [])]} for p in catalog['projects']]}
    except (OSError, sqlite3.Error):
        # Older stores may lack turn timestamps. Never infer a result from idle or elapsed time.
        return catalog


def read_goals_sqlite(codex_home: Path | None = None) -> dict[str, dict]:
    home = codex_home or Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    db = home / "goals_1.sqlite"
    if not db.is_file():
        return {}
    result: dict[str, dict] = {}
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.5)) as con:
            rows = con.execute(
                "SELECT thread_id, objective, status, token_budget, tokens_used, "
                "time_used_seconds, created_at_ms, updated_at_ms FROM thread_goals"
            ).fetchall()
            for row in rows:
                g = normalize_goal({
                    "thread_id": row[0],
                    "objective": row[1],
                    "status": row[2],
                    "token_budget": row[3],
                    "tokens_used": row[4],
                    "time_used_seconds": row[5],
                    "created_at_ms": row[6],
                    "updated_at_ms": row[7],
                })
                if g and g["thread_id"]:
                    result[g["thread_id"]] = g
    except (sqlite3.Error, OSError):
        return {}
    return result


def rpc_batch(codex_bin: str, calls: list[tuple[str, dict | Callable[[list], dict]]], timeout: float = 15.0) -> list[tuple[dict | None, CodexRpcError | None]]:
    """Run one or more JSON-RPC calls over a single short-lived `codex app-server --stdio`
    session initialized with `experimentalApi: True`. Internal parameter resolvers
    may inspect earlier replies and abort before a dependent write.
    """
    if not codex_bin:
        err = CodexStartupError("未找到本机 Codex 可执行文件")
        return [(None, err) for _ in calls]
    try:
        proc = subprocess.Popen(
            [resolve_binary(codex_bin), "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_creationflags(),
        )
    except (CodexRpcError, OSError) as exc:
        err = exc if isinstance(exc, CodexRpcError) else CodexStartupError("Codex app-server could not start")
        return [(None, err) for _ in calls]
    timer = threading.Timer(timeout, lambda: _kill_quiet(proc))
    timer.start()
    req_id = 0

    def send(msg: dict) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        proc.stdin.flush()

    def call_one(method: str, params: dict) -> tuple[dict | None, CodexRpcError | None]:
        nonlocal req_id
        req_id += 1
        target_id = req_id
        send({"jsonrpc": "2.0", "id": target_id, "method": method, "params": params})
        assert proc.stdout is not None
        while True:
            line = proc.stdout.readline()
            if not line:
                return None, CodexRpcError(f"Codex app-server 连接中断或超时（{method}）")
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") != target_id:
                continue
            if "error" in msg:
                err = msg["error"]
                if isinstance(err, dict):
                    return None, CodexRpcError(str(err.get("message") or err), err.get("code"))
                return None, CodexRpcError(str(err))
            return msg.get("result"), None

    try:
        _, init_err = call_one("initialize", {
            "clientInfo": {"name": "work-anywhere", "title": "Work Anywhere", "version": "1.0.0"},
            "capabilities": {"experimentalApi": True},
        })
        if init_err:
            # Retry without capabilities for older Codex builds so we can report accurate capabilities.
            _, init_err2 = call_one("initialize", {
                "clientInfo": {"name": "work-anywhere", "title": "Work Anywhere", "version": "1.0.0"},
            })
            if init_err2:
                return [(None, init_err2) for _ in calls]
        send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        results = []
        for method, params in calls:
            resolved = params(results) if callable(params) else params
            results.append(call_one(method, resolved))
        return results
    except OSError:
        err = CodexRpcError("Codex app-server protocol connection failed")
        return [(None, err) for _ in calls]
    finally:
        timer.cancel()
        _kill_quiet(proc)


def _kill_quiet(proc: subprocess.Popen) -> None:
    try:
        if proc.stdin:
            proc.stdin.close()
    except OSError:
        pass
    try:
        if proc.poll() is None:
            try:
                proc.wait(timeout=2)  # EOF lets native state writes and actor cleanup finish.
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.wait(timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        try:
            proc.kill()
            proc.wait(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            pass
    try:
        if proc.stdout:
            proc.stdout.close()
    except OSError:
        pass


def rpc_call(codex_bin: str, method: str, params: dict, timeout: float = 15.0) -> dict:
    res, err = rpc_batch(codex_bin, [(method, params)], timeout=timeout)[0]
    if err is not None:
        raise err
    return res if isinstance(res, dict) else {}


def codex_version(codex_bin: str) -> str:
    if not codex_bin:
        return ""
    try:
        out = subprocess.run(
            [resolve_binary(codex_bin), "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=_creationflags(),
        )
        return (out.stdout or out.stderr or "").strip().splitlines()[0] if (out.stdout or out.stderr) else ""
    except (CodexRpcError, OSError, subprocess.TimeoutExpired):
        return ""


def _compute_capabilities(codex_bin: str | None) -> dict:
    plat = "windows" if os.name == "nt" else platform.system().lower()
    if not codex_bin:
        return {
            "codex": {
                "available": False,
                "version": "",
                "platform": plat,
                "features": {
                    "goals": {"supported": False, "reason": "当前设备未检测到 Codex"},
                    "plugins_search": {"supported": False, "reason": "当前设备未检测到 Codex"},
                    "plugins_read": {"supported": False, "reason": "当前设备未检测到 Codex"},
                    "plugins_mention": {"supported": False, "reason": "当前设备未检测到 Codex"},
                },
            }
        }
    ver = codex_version(codex_bin)
    (ef_res, ef_err), (pi_res, pi_err) = rpc_batch(
        codex_bin,
        [("experimentalFeature/list", {}), ("plugin/installed", {})],
        timeout=12.0,
    )
    flags: dict[str, dict] = {}
    if isinstance(ef_res, dict):
        for f in ef_res.get("data") or []:
            if isinstance(f, dict) and f.get("name"):
                flags[f["name"]] = f

    goals_flag = flags.get("goals")
    if ef_err:
        goals_ok, goals_reason = False, f"当前 Codex 版本不支持能力探测或 Goal 协议（{ef_err}）"
    elif goals_flag is None:
        goals_ok, goals_reason = False, "当前 Codex 版本未包含原生 /goal 协议，请升级 Codex"
    elif not goals_flag.get("enabled"):
        goals_ok, goals_reason = False, "当前设备的 Codex 未启用 goals 功能开关"
    else:
        goals_ok, goals_reason = True, ""

    plugins_flag = flags.get("plugins")
    remote_flag = flags.get("remote_plugin")
    if pi_err:
        p_ok, p_reason = False, f"当前 Codex 不支持插件协议（{pi_err}）"
    elif plugins_flag is not None and not plugins_flag.get("enabled"):
        p_ok, p_reason = False, "当前设备的 Codex 未启用 plugins 功能开关"
    else:
        p_ok = True
        p_reason = "" if (remote_flag is None or remote_flag.get("enabled")) else "仅支持搜索本地已安装插件（远程插件目录未开启）"

    return {
        "codex": {
            "available": True,
            "version": ver,
            "platform": plat,
            "remote_plugins_enabled": bool(remote_flag.get("enabled")) if remote_flag else False,
            "features": {
                "goals": {"supported": goals_ok, "reason": goals_reason},
                "plugins_search": {"supported": p_ok, "reason": p_reason},
                "plugins_read": {"supported": p_ok, "reason": p_reason},
                "plugins_mention": {"supported": p_ok, "reason": p_reason},
            },
        }
    }


def probe_capabilities(codex_bin: str | None, force: bool = False) -> dict:
    key = str(codex_bin or "")
    now = time.monotonic()
    start_bg = False
    with _CAP_LOCK:
        cached = _CAP_CACHE.get(key)
        if not force and cached:
            if now - cached[0] < _CAP_TTL:
                return cached[1]
            # Stale-while-revalidate: never stall an HTTP handler on a subprocess probe.
            if key not in _CAP_REFRESHING:
                _CAP_REFRESHING.add(key)
                start_bg = True
    if start_bg:
        def _refresh():
            try:
                fresh = _compute_capabilities(codex_bin)
                with _CAP_LOCK:
                    _CAP_CACHE[key] = (time.monotonic(), fresh)
            except Exception:
                pass
            finally:
                with _CAP_LOCK:
                    _CAP_REFRESHING.discard(key)
        threading.Thread(target=_refresh, daemon=True).start()
        return cached[1]
    if not force and cached:
        return cached[1]
    data = _compute_capabilities(codex_bin)
    with _CAP_LOCK:
        _CAP_CACHE[key] = (time.monotonic(), data)
    return data


def get_goal(codex_bin: str, thread_id: str, codex_home: Path | None = None) -> dict:
    try:
        res = rpc_call(codex_bin, "thread/goal/get", {"threadId": thread_id}, timeout=10.0)
        return {"goal": normalize_goal(res.get("goal"))}
    except CodexRpcError as exc:
        # Fallback to read-only SQLite if RPC failed transiently while DB has the goal.
        cached = read_goals_sqlite(codex_home).get(thread_id)
        if cached is not None:
            return {"goal": cached, "warning": str(exc)}
        raise


def set_goal(
    codex_bin: str,
    thread_id: str,
    *,
    objective: str | None = None,
    token_budget=UNSET,
    status: str | None = None,
) -> dict:
    params: dict = {"threadId": thread_id, "origin": "user"}
    if objective is not None:
        params["objective"] = objective
    if token_budget is not UNSET:
        params["tokenBudget"] = token_budget
    if status is not None:
        if status not in VALID_GOAL_STATUSES:
            raise ValueError(f"无效的目标状态：{status}")
        params["status"] = status
    res = rpc_call(codex_bin, "thread/goal/set", params, timeout=12.0)
    return {"goal": normalize_goal(res.get("goal"))}


def clear_goal(codex_bin: str, thread_id: str) -> dict:
    res = rpc_call(codex_bin, "thread/goal/clear", {"threadId": thread_id, "origin": "user"}, timeout=12.0)
    return {"cleared": bool(res.get("cleared", True))}


def _source_info(source: dict | None, marketplace_name: str, marketplace_path: str | None) -> tuple[str, str]:
    src = source if isinstance(source, dict) else {}
    stype = src.get("type") or ("local" if marketplace_path else "remote")
    labels = {
        "local": f"本地 · {marketplace_name}" if marketplace_name else "本地插件",
        "remote": f"远程目录 · {marketplace_name}" if marketplace_name else "官方远程目录",
        "git": f"Git · {src.get('url') or marketplace_name}",
        "npm": f"NPM · {src.get('package') or marketplace_name}",
    }
    return stype, labels.get(stype, marketplace_name or stype)


def normalize_plugin_summary(summary: dict, marketplace_name: str = "", marketplace_path: str | None = None) -> dict:
    iface = summary.get("interface") if isinstance(summary.get("interface"), dict) else {}
    pid = str(summary.get("id") or "")
    name = str(summary.get("name") or pid.split("@", 1)[0])
    installed = bool(summary.get("installed"))
    enabled = bool(summary.get("enabled"))
    availability = str(summary.get("availability") or "AVAILABLE")
    disabled_reason = summary.get("disabledReason")
    install_policy = str(summary.get("installPolicy") or "AVAILABLE")
    auth_policy = str(summary.get("authPolicy") or "ON_USE")
    source_type, source_label = _source_info(summary.get("source"), marketplace_name, marketplace_path)

    # Distinct auth status label
    if installed and enabled and auth_policy == "ON_USE":
        auth_status, auth_label = "ready_on_use", "使用时按需授权"
    elif installed and enabled and auth_policy == "ON_INSTALL":
        auth_status, auth_label = "authorized", "已完成安装授权"
    elif auth_policy == "ON_INSTALL":
        auth_status, auth_label = "requires_install_auth", "安装时需授权"
    else:
        auth_status, auth_label = "on_use", "使用时按需授权"

    # Distinct invocability + explicit unavailable reason
    unavailable_reason = ""
    if availability != "AVAILABLE":
        unavailable_reason = DISABLED_REASON_LABELS.get(str(disabled_reason or ""), "插件当前不可用")
    elif not installed:
        if install_policy == "NOT_AVAILABLE":
            unavailable_reason = "未安装且当前策略不允许安装"
        else:
            unavailable_reason = "未安装（当前阶段支持搜索查看，请先在 Codex 客户端安装后再引用）"
    elif not enabled:
        unavailable_reason = "已安装但处于禁用状态，请先在 Codex 启用"
    invocable = installed and enabled and availability == "AVAILABLE"

    return {
        "id": pid or (f"{name}@{marketplace_name}" if marketplace_name else name),
        "name": name,
        "display_name": str(iface.get("displayName") or name),
        "short_description": str(iface.get("shortDescription") or ""),
        "long_description": str(iface.get("longDescription") or ""),
        "developer_name": str(iface.get("developerName") or ""),
        "category": str(iface.get("category") or ""),
        "capabilities": list(iface.get("capabilities") or []),
        "default_prompts": list(iface.get("defaultPrompt") or []),
        "website_url": iface.get("websiteUrl") or "",
        "version": summary.get("localVersion") or summary.get("version") or "",
        "source_type": source_type,
        "source_label": source_label,
        "marketplace_name": marketplace_name,
        "marketplace_path": marketplace_path,
        "remote_marketplace_name": None if marketplace_path else (marketplace_name or None),
        "installed": installed,
        "enabled": enabled,
        "install_policy": install_policy,
        "auth_policy": auth_policy,
        "auth_status": auth_status,
        "auth_label": auth_label,
        "availability": availability,
        "disabled_reason": disabled_reason,
        "invocable": invocable,
        "unavailable_reason": unavailable_reason,
        "mention_path": f"plugin://{pid}" if pid else f"plugin://{name}",
    }


def search_plugins(
    codex_bin: str,
    query: str = "",
    scope: str | None = None,
    limit: int = 20,
    cwds: list[str] | None = None,
) -> dict:
    q = (query or "").strip()
    limit = max(1, min(int(limit or 20), 50))
    calls: list[tuple[str, dict]] = [("plugin/installed", {"cwds": cwds} if cwds else {})]
    do_remote = bool(q) and scope != "installed"
    if do_remote:
        sp: dict = {"searchTerm": q, "limit": limit}
        if scope in ("global", "workspace", "personal"):
            sp["scope"] = scope
        if cwds:
            sp["cwds"] = cwds
        calls.append(("plugin/search", sp))

    results = rpc_batch(codex_bin, calls, timeout=15.0)
    installed_res, installed_err = results[0]
    search_res, search_err = results[1] if do_remote else (None, None)

    installed_map: dict[str, dict] = {}
    if isinstance(installed_res, dict):
        for mp in installed_res.get("marketplaces") or []:
            mp_name = mp.get("name") or ""
            mp_path = mp.get("path")
            for p in mp.get("plugins") or []:
                norm = normalize_plugin_summary(p, mp_name, mp_path)
                installed_map[norm["id"]] = norm

    items: list[dict] = []
    seen: set[str] = set()
    search_warning = ""
    search_status = "ok"

    if do_remote:
        if search_err is not None:
            search_status = "fallback_installed"
            search_warning = f"远程插件搜索受限或暂不可用，已回退为本地已安装插件过滤（{search_err}）"
        elif isinstance(search_res, dict):
            for row in search_res.get("data") or []:
                plugin = row.get("plugin")
                if not isinstance(plugin, dict):
                    continue
                norm = normalize_plugin_summary(plugin, row.get("marketplaceName") or "", row.get("marketplacePath"))
                if norm["id"] in installed_map:
                    # Prefer local installed record for authoritative local path/enabled state.
                    norm = {**norm, **{k: v for k, v in installed_map[norm["id"]].items() if k in (
                        "installed", "enabled", "invocable", "unavailable_reason", "marketplace_path", "version", "auth_status", "auth_label"
                    )}}
                if norm["id"] not in seen:
                    seen.add(norm["id"])
                    items.append(norm)

    # Include matching installed plugins (either when q is empty, scope=='installed', or matching query).
    ql = q.lower()
    for pid, norm in installed_map.items():
        if pid in seen:
            continue
        if not ql or any(ql in (norm.get(f) or "").lower() for f in ("name", "display_name", "short_description", "long_description", "category", "marketplace_name")):
            seen.add(pid)
            items.append(norm)

    if installed_err and not items and not search_warning:
        raise installed_err

    # Sort invocable installed plugins first when query is empty; preserve remote relevance otherwise.
    if not do_remote:
        items.sort(key=lambda x: (not x["invocable"], not x["installed"], x["display_name"].lower()))

    return {
        "query": q,
        "scope": scope or ("installed" if not q else "global"),
        "search_status": search_status,
        "search_warning": search_warning,
        "installed_count": len(installed_map),
        "plugins": items[:limit],
    }


def read_plugin(
    codex_bin: str,
    plugin_name: str,
    marketplace_path: str | None = None,
    remote_marketplace: str | None = None,
) -> dict:
    if not (plugin_name or "").strip():
        raise ValueError("缺少插件名称")
    params: dict = {"pluginName": plugin_name.strip()}
    if marketplace_path:
        params["marketplacePath"] = marketplace_path
    elif remote_marketplace:
        params["remoteMarketplaceName"] = remote_marketplace
    res = rpc_call(codex_bin, "plugin/read", params, timeout=12.0)
    detail = res.get("plugin") if isinstance(res, dict) else None
    if not isinstance(detail, dict):
        raise CodexRpcError("未找到插件详情")
    summary = detail.get("summary") if isinstance(detail.get("summary"), dict) else {}
    norm = normalize_plugin_summary(
        summary,
        detail.get("marketplaceName") or remote_marketplace or "",
        detail.get("marketplacePath") or marketplace_path,
    )
    skills = [
        {"name": s.get("name") or "", "description": s.get("shortDescription") or s.get("description") or ""}
        for s in (detail.get("skills") or [])
        if isinstance(s, dict)
    ]
    apps = [
        {
            "id": a.get("id") or "",
            "name": a.get("name") or "",
            "description": a.get("description") or "",
            "install_url": a.get("installUrl") or "",
        }
        for a in (detail.get("apps") or [])
        if isinstance(a, dict)
    ]
    templates = [
        {
            "name": t.get("name") or "",
            "description": t.get("description") or "",
            "reason": t.get("reason") or "",
        }
        for t in (detail.get("appTemplates") or [])
        if isinstance(t, dict)
    ]
    return {
        "plugin": {
            **norm,
            "description": detail.get("description") or norm["long_description"] or norm["short_description"],
            "skills": skills,
            "apps": apps,
            "app_templates": templates,
            "mcp_servers": list(detail.get("mcpServers") or []),
            "share_url": detail.get("shareUrl") or "",
        }
    }


def validate_mentions(raw) -> list[dict]:
    if not raw:
        return []
    if not isinstance(raw, list):
        raise ValueError("mentions 必须是列表")
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw[:8]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()[:80]
        path = str(item.get("path") or "").strip()[:240]
        if not name or not (path.startswith("plugin://") or path.startswith("app://")):
            continue
        if path in seen:
            continue
        seen.add(path)
        out.append({"name": name, "path": path})
    return out


def format_prompt_with_mentions(text: str, mentions: list[dict]) -> str:
    if not mentions:
        return text
    tags = []
    for m in mentions:
        tag = f"[@{m['name']}]({m['path']})"
        if tag not in text:
            tags.append(tag)
    if not tags:
        return text
    return " ".join(tags) + "\n\n" + text


def build_codex_input(text: str, mentions: list[dict], *, image_paths=None) -> list[dict]:
    items: list[dict] = [{"type": "text", "text": format_prompt_with_mentions(text, mentions)}]
    for m in mentions:
        items.append({"type": "mention", "name": m["name"], "path": m["path"]})
    items.extend({"type": "localImage", "path": path} for path in image_paths or [])
    return items
