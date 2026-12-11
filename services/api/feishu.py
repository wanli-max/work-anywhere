"""Cloud Feishu CLI (lark-cli) integration for Work Anywhere.

Provides strict per-user isolated lark-cli execution under /var/lib/voiceide/feishu/<user>/
so each Work Anywhere account has its own Feishu app config, master key, and OAuth tokens.
"""

from __future__ import annotations

import base64
import datetime
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

USER_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
APP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
SCOPE_RE = re.compile(r"^[A-Za-z0-9:._-]{2,128}$")
MISSING_SCOPES_RE = re.compile(r"missing required scope\(s\):\s*([A-Za-z0-9:._,\s-]+?)(?:\s*[（(]|$)", re.IGNORECASE)
CHAT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")
USER_OPEN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")
URL_RE = re.compile(r"https://[^\s\"'<>]+")
USER_CODE_RE = re.compile(r"(?:user_code=|code[:：\s]+)([A-Za-z0-9-]{4,32})", re.IGNORECASE)

ALLOWED_BRANDS = {"feishu", "lark"}
ALLOWED_DOMAINS = {
    "application", "approval", "apps", "attendance", "base", "calendar", "contact",
    "docs", "drive", "event", "im", "mail", "markdown", "mindnotes", "minutes",
    "note", "okr", "sheets", "slides", "task", "vc", "wiki", "all",
}
ALLOWED_CLI_ROOTS = {
    "auth", "calendar", "docs", "im", "task", "base", "drive", "wiki", "contact",
    "mail", "minutes", "approval", "attendance", "okr", "sheets", "slides", "vc",
    "event", "schema", "api", "config", "doctor",
}
BLOCKED_CLI_FLAGS = {
    "--file", "--image", "--video", "--video-cover", "--audio", "--attachment",
    "--download-resources", "--output", "-o", "--app-secret-stdin", "--force-init",
    "--config",
}
BLOCKED_SHELL_TOKENS = (";", "&&", "||", "|", "`", "$(", ">", "<", "\n", "\r")
NO_DRY_RUN_ROOTS = {"auth", "config", "schema", "doctor"}

MAX_OUTPUT_BYTES = 512 * 1024
MAX_DOC_CHARS = 48000
MAX_CLI_CMD_LEN = 1200
MAX_MESSAGE_LEN = 12000
BG_FLOW_TIMEOUT = 600


def _now() -> float:
    return time.time()


def _parse_json_maybe(text: str) -> Any:
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        pass
    # Sometimes lark-cli prints a warning line before or after a JSON object.
    start = raw.find("{")
    end = raw.rfind("}")
    if 0 <= start < end:
        try:
            return json.loads(raw[start : end + 1])
        except ValueError:
            pass
    start = raw.find("[")
    end = raw.rfind("]")
    if 0 <= start < end:
        try:
            return json.loads(raw[start : end + 1])
        except ValueError:
            pass
    return None


def _sanitize_text(text: str, user_root: Path | None = None, *, max_chars: int = 24000) -> str:
    out = text or ""
    if user_root is not None:
        out = out.replace(str(user_root), "<feishu-sandbox>")
    out = re.sub(r"/var/lib/voiceide/feishu/[^\s\"'<>]+", "<feishu-sandbox>", out)
    if max_chars > 0 and len(out) > max_chars:
        out = out[:max_chars] + "\n…（输出过长已截断）"
    return out.strip()


def _extract_missing_scopes(error_text: str) -> list[str]:
    if not error_text:
        return []
    m = MISSING_SCOPES_RE.search(error_text)
    if not m:
        return []
    raw = re.split(r"[\s,]+", m.group(1).strip())
    scopes: list[str] = []
    for tok in raw:
        if tok and SCOPE_RE.fullmatch(tok) and tok not in scopes:
            scopes.append(tok)
    return scopes[:20]


def _error_payload(res: dict[str, Any], fallback: str) -> dict[str, Any]:
    msg = res.get("error") or fallback
    payload: dict[str, Any] = {"error": msg}
    missing = _extract_missing_scopes(msg)
    if missing:
        payload["missing_scopes"] = missing
    return payload


def _extract_error_message(parsed: Any, stderr: str, stdout: str, fallback: str) -> str:
    if isinstance(parsed, dict):
        err = parsed.get("error")
        if isinstance(err, dict):
            msg = err.get("message") or ""
            hint = err.get("hint") or ""
            if msg and hint and hint not in msg:
                return f"{msg}（{hint}）"
            if msg:
                return str(msg)
        elif isinstance(err, str) and err:
            return err
        if isinstance(parsed.get("message"), str) and parsed["message"]:
            return parsed["message"]
    for chunk in (stderr, stdout):
        p = _parse_json_maybe(chunk)
        if isinstance(p, dict) and isinstance(p.get("error"), dict):
            msg = p["error"].get("message")
            if msg:
                hint = p["error"].get("hint")
                return f"{msg}（{hint}）" if hint and hint not in str(msg) else str(msg)
    for chunk in (stderr, stdout):
        lines = [ln.strip() for ln in (chunk or "").splitlines() if ln.strip()]
        if lines:
            return lines[-1][:400]
    return fallback


def validate_cli_command(raw_command: str, *, dry_run: bool = False) -> tuple[list[str] | None, str | None]:
    """Parse and validate a user-entered lark-cli command string into safe argv tokens."""
    if not isinstance(raw_command, str):
        return None, "请输入命令"
    text = raw_command.strip()
    if not text or len(text) > MAX_CLI_CMD_LEN:
        return None, "命令为空或超过长度限制"
    for bad in BLOCKED_SHELL_TOKENS:
        if bad in text:
            return None, f"命令不允许包含 shell 控制符：{bad.strip() or '换行'}"
    try:
        tokens = shlex.split(text)
    except ValueError:
        return None, "命令引号未闭合或格式无效"
    if not tokens:
        return None, "请输入命令"
    if tokens[0] in ("lark-cli", "lark"):
        tokens = tokens[1:]
    if not tokens:
        return None, "请提供具体的 lark-cli 子命令，例如 calendar +agenda"
    root = tokens[0]
    if root not in ALLOWED_CLI_ROOTS:
        return None, f"不支持或不允许的子命令：{root}"
    if root == "config":
        if len(tokens) < 2 or tokens[1] not in ("show", "default-as"):
            return None, "config 仅允许在命令台执行 show / default-as，配置变更请使用上方设置按钮"
    if root == "auth":
        if len(tokens) < 2 or tokens[1] not in ("status", "list", "scopes", "check"):
            return None, "auth 登录与退出请使用上方授权按钮"
    for tok in tokens[1:]:
        if tok == "-" or tok.startswith("@"):
            return None, "出于安全限制，命令台不允许从本地文件或标准输入读取（@file / -）"
        flag_name = tok.split("=", 1)[0]
        if flag_name in BLOCKED_CLI_FLAGS:
            return None, f"出于安全限制，命令台不允许使用参数：{flag_name}"
        if "/etc/" in tok or "/var/lib/" in tok or ".." in tok.split("/"):
            return None, "出于安全限制，命令台不允许引用服务器路径"
    if dry_run and root not in NO_DRY_RUN_ROOTS and "--dry-run" not in tokens:
        tokens.append("--dry-run")
    return tokens, None


class FeishuService:
    """Manages per-user isolated lark-cli state, async OAuth/init flows, and API calls."""

    def __init__(
        self,
        base_dir: Path | str = "/var/lib/voiceide/feishu",
        binary: str = "/usr/local/bin/lark-cli",
    ):
        self.base_dir = Path(base_dir)
        self.binary = str(binary)
        self._lock = threading.RLock()
        self._init_jobs: dict[str, dict[str, Any]] = {}
        self._login_jobs: dict[str, dict[str, Any]] = {}
        self._version_cache: tuple[float, bool, str] | None = None

    def _user_root(self, user: str) -> Path:
        if not isinstance(user, str) or not USER_RE.fullmatch(user):
            raise ValueError("无效的用户名")
        root = self.base_dir / user
        for sub in ("home", "xdg-config", "xdg-data", "xdg-cache", "config"):
            p = root / sub
            p.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(p, 0o700)
            except OSError:
                pass
        try:
            os.chmod(root, 0o700)
        except OSError:
            pass
        return root

    def _user_env(self, user: str) -> tuple[Path, dict[str, str]]:
        root = self._user_root(user)
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "TZ": "Asia/Shanghai",
            "NO_COLOR": "1",
            "TERM": "dumb",
            "HOME": str(root / "home"),
            "XDG_CONFIG_HOME": str(root / "xdg-config"),
            "XDG_DATA_HOME": str(root / "xdg-data"),
            "XDG_CACHE_HOME": str(root / "xdg-cache"),
            "LARKSUITE_CLI_CONFIG_DIR": str(root / "config"),
        }
        return root, env

    def binary_info(self) -> tuple[bool, str]:
        now = time.monotonic()
        with self._lock:
            if self._version_cache and now - self._version_cache[0] < 60:
                return self._version_cache[1], self._version_cache[2]
        if not shutil.which(self.binary) and not Path(self.binary).is_file():
            with self._lock:
                self._version_cache = (now, False, "")
            return False, ""
        try:
            proc = subprocess.run(
                [self.binary, "--version"],
                capture_output=True,
                text=True,
                timeout=8,
                stdin=subprocess.DEVNULL,
            )
            ver = (proc.stdout or proc.stderr or "").strip().splitlines()[0] if (proc.stdout or proc.stderr) else ""
            ok = proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            ok, ver = False, ""
        with self._lock:
            self._version_cache = (now, ok, ver)
        return ok, ver

    def _run(
        self,
        user: str,
        args: list[str],
        *,
        stdin_text: str | None = None,
        timeout: int = 25,
        max_stdout_chars: int = 24000,
    ) -> dict[str, Any]:
        installed, _ = self.binary_info()
        if not installed:
            return {
                "ok": False,
                "exit_code": 127,
                "stdout": "",
                "stderr": "云端尚未安装 lark-cli",
                "parsed": None,
                "error": "云端尚未安装 lark-cli",
                "duration_ms": 0,
            }
        root, env = self._user_env(user)
        started = time.monotonic()
        try:
            proc = subprocess.run(
                [self.binary, *args],
                input=stdin_text.encode("utf-8") if stdin_text is not None else None,
                stdin=None if stdin_text is not None else subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
                cwd=str(root / "home"),
                env=env,
            )
            raw_out = proc.stdout[:MAX_OUTPUT_BYTES].decode("utf-8", errors="replace")
            raw_err = proc.stderr[:MAX_OUTPUT_BYTES].decode("utf-8", errors="replace")
            parsed = _parse_json_maybe(raw_out)
            if parsed is None:
                parsed = _parse_json_maybe(raw_err)
            clean_out = _sanitize_text(raw_out, root, max_chars=max_stdout_chars)
            clean_err = _sanitize_text(raw_err, root)
            ok = proc.returncode == 0 and not (isinstance(parsed, dict) and parsed.get("ok") is False)
            error = "" if ok else _sanitize_text(_extract_error_message(parsed, raw_err, raw_out, "飞书命令执行失败"), root)
            return {
                "ok": ok,
                "exit_code": proc.returncode,
                "stdout": clean_out,
                "stderr": clean_err,
                "parsed": parsed,
                "error": error,
                "duration_ms": int((time.monotonic() - started) * 1000),
            }
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "exit_code": 124,
                "stdout": "",
                "stderr": "请求飞书超时",
                "parsed": None,
                "error": "请求飞书超时，请稍后重试",
                "duration_ms": int((time.monotonic() - started) * 1000),
            }
        except OSError as exc:
            return {
                "ok": False,
                "exit_code": 1,
                "stdout": "",
                "stderr": str(exc),
                "parsed": None,
                "error": f"执行 lark-cli 失败：{exc}",
                "duration_ms": int((time.monotonic() - started) * 1000),
            }

    def _make_qr_data_uri(self, user: str, url: str) -> str:
        if not url or not url.startswith("https://"):
            return ""
        root, env = self._user_env(user)
        qr_path = root / "home" / f".qr-{uuid.uuid4().hex}.png"
        try:
            proc = subprocess.run(
                [self.binary, "auth", "qrcode", url, "--output", str(qr_path), "--size", "220"],
                capture_output=True,
                timeout=8,
                cwd=str(root / "home"),
                env=env,
                stdin=subprocess.DEVNULL,
            )
            if proc.returncode == 0 and qr_path.is_file() and qr_path.stat().st_size <= 200_000:
                encoded = base64.b64encode(qr_path.read_bytes()).decode("ascii")
                return f"data:image/png;base64,{encoded}"
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            try:
                qr_path.unlink(missing_ok=True)
            except OSError:
                pass
        return ""

    def _public_job(self, job: dict[str, Any] | None) -> dict[str, Any] | None:
        if not job:
            return None
        return {
            "id": job.get("id", ""),
            "status": job.get("status", ""),
            "url": job.get("url", ""),
            "user_code": job.get("user_code", ""),
            "qr_data_uri": job.get("qr_data_uri", ""),
            "message": job.get("message", ""),
            "brand": job.get("brand", ""),
            "domains": job.get("domains", []),
            "started_at": job.get("started_at", 0),
            "expires_at": job.get("expires_at", 0),
            "finished_at": job.get("finished_at", 0),
        }

    def _cancel_job(self, store: dict[str, dict[str, Any]], user: str) -> None:
        with self._lock:
            old = store.pop(user, None)
        if old:
            proc = old.get("_proc")
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass

    def status(self, user: str, *, verify: bool = False) -> dict[str, Any]:
        installed, version = self.binary_info()
        with self._lock:
            pending_init = self._public_job(self._init_jobs.get(user))
            pending_login = self._public_job(self._login_jobs.get(user))

        if not installed:
            return {
                "installed": False,
                "version": "",
                "configured": False,
                "user_logged_in": False,
                "bot_ready": False,
                "app_id": "",
                "brand": "feishu",
                "identity": "",
                "pending_init": pending_init,
                "pending_login": pending_login,
            }

        cfg_res = self._run(user, ["config", "show"], timeout=10)
        cfg = cfg_res["parsed"] if cfg_res["ok"] and isinstance(cfg_res["parsed"], dict) else {}
        configured = bool(cfg.get("appId"))

        auth_args = ["auth", "status", "--json"]
        if verify:
            auth_args.append("--verify")
        auth_res = self._run(user, auth_args, timeout=15 if verify else 10) if configured else {"ok": False, "parsed": None}
        auth_data = auth_res["parsed"] if isinstance(auth_res.get("parsed"), dict) else {}
        identities = auth_data.get("identities") if isinstance(auth_data.get("identities"), dict) else {}
        user_ident = identities.get("user") if isinstance(identities.get("user"), dict) else {}
        bot_ident = identities.get("bot") if isinstance(identities.get("bot"), dict) else {}
        user_logged_in = bool(user_ident.get("available"))
        bot_ready = bool(bot_ident.get("available"))

        return {
            "installed": True,
            "version": version,
            "configured": configured,
            "app_id": str(cfg.get("appId") or auth_data.get("appId") or ""),
            "brand": str(cfg.get("brand") or auth_data.get("brand") or "feishu"),
            "default_as": str(auth_data.get("defaultAs") or "auto"),
            "identity": str(auth_data.get("identity") or ("user" if user_logged_in else ("bot" if bot_ready else ""))),
            "user_logged_in": user_logged_in,
            "user_name": str(user_ident.get("userName") or ""),
            "bot_ready": bot_ready,
            "user_status": user_ident,
            "bot_status": bot_ident,
            "users_summary": str(cfg.get("users") or ""),
            "note": str(auth_data.get("note") or ""),
            "pending_init": pending_init,
            "pending_login": pending_login,
        }

    def config_init_manual(self, user: str, *, app_id: str, app_secret: str, brand: str = "feishu") -> tuple[int, dict[str, Any]]:
        app_id = (app_id or "").strip()
        app_secret = (app_secret or "").strip()
        brand = (brand or "feishu").strip().lower()
        if not APP_ID_RE.fullmatch(app_id):
            return 400, {"error": "App ID 格式无效（通常以 cli_ 开头）"}
        if not app_secret or len(app_secret) > 256:
            return 400, {"error": "请输入有效的 App Secret"}
        if brand not in ALLOWED_BRANDS:
            return 400, {"error": "品牌仅支持 feishu 或 lark"}

        self._cancel_job(self._init_jobs, user)
        self._cancel_job(self._login_jobs, user)
        res = self._run(
            user,
            ["config", "init", "--app-id", app_id, "--app-secret-stdin", "--brand", brand],
            stdin_text=app_secret + "\n",
            timeout=25,
        )
        if not res["ok"]:
            # Avoid leaving broken credentials behind when verification failed.
            self._run(user, ["config", "remove"], timeout=10)
            return 400, {"error": res["error"] or "飞书应用凭据校验失败，请检查 App ID / App Secret"}
        return 200, {"ok": True, "status": self.status(user)}

    def config_init_new(self, user: str, *, brand: str = "feishu") -> tuple[int, dict[str, Any]]:
        brand = (brand or "feishu").strip().lower()
        if brand not in ALLOWED_BRANDS:
            return 400, {"error": "品牌仅支持 feishu 或 lark"}
        installed, _ = self.binary_info()
        if not installed:
            return 503, {"error": "云端尚未安装 lark-cli"}

        self._cancel_job(self._init_jobs, user)
        self._cancel_job(self._login_jobs, user)
        root, env = self._user_env(user)

        job_id = uuid.uuid4().hex
        now = _now()
        url_ready = threading.Event()
        job: dict[str, Any] = {
            "id": job_id,
            "status": "starting",
            "url": "",
            "user_code": "",
            "qr_data_uri": "",
            "message": "正在向飞书申请配置链接…",
            "brand": brand,
            "started_at": now,
            "expires_at": now + BG_FLOW_TIMEOUT,
            "finished_at": 0,
            "_proc": None,
        }
        with self._lock:
            self._init_jobs[user] = job

        def _worker() -> None:
            output_lines: list[str] = []
            try:
                proc = subprocess.Popen(
                    [self.binary, "config", "init", "--new", "--brand", brand],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    cwd=str(root / "home"),
                    env=env,
                    bufsize=1,
                )
                with self._lock:
                    job["_proc"] = proc
                    job["status"] = "running"

                def _kill_on_timeout() -> None:
                    if proc.poll() is None:
                        try:
                            proc.terminate()
                        except OSError:
                            pass

                timer = threading.Timer(BG_FLOW_TIMEOUT, _kill_on_timeout)
                timer.daemon = True
                timer.start()
                try:
                    assert proc.stdout is not None
                    for line in proc.stdout:
                        output_lines.append(line)
                        if len(output_lines) > 400:
                            output_lines = output_lines[-200:]
                        if not job["url"]:
                            m_url = URL_RE.search(line)
                            if m_url:
                                found_url = m_url.group(0).rstrip(".,)")
                                m_code = USER_CODE_RE.search(found_url) or USER_CODE_RE.search(line)
                                code = m_code.group(1) if m_code else ""
                                qr_uri = self._make_qr_data_uri(user, found_url)
                                with self._lock:
                                    job["url"] = found_url
                                    job["user_code"] = code
                                    job["qr_data_uri"] = qr_uri
                                    job["message"] = "请在飞书或浏览器中打开链接并确认创建应用"
                                url_ready.set()
                    rc = proc.wait(timeout=10)
                finally:
                    timer.cancel()

                joined = "".join(output_lines)
                with self._lock:
                    job["finished_at"] = _now()
                    if rc == 0:
                        job["status"] = "done"
                        job["message"] = "飞书应用配置完成，接下来请进行飞书账号授权登录"
                    else:
                        if self._init_jobs.get(user) is not job:
                            return
                        job["status"] = "failed"
                        job["message"] = _sanitize_text(
                            _extract_error_message(_parse_json_maybe(joined), joined, "", "配置已取消或超时，请重试"),
                            root,
                        )
            except Exception as exc:
                with self._lock:
                    job["finished_at"] = _now()
                    job["status"] = "failed"
                    job["message"] = f"启动配置流程失败：{exc}"
            finally:
                url_ready.set()

        threading.Thread(target=_worker, daemon=True, name=f"feishu-init-{user}").start()
        url_ready.wait(timeout=8.0)
        with self._lock:
            snapshot = self._public_job(job)
        if snapshot and snapshot["status"] == "failed":
            return 502, {"error": snapshot["message"] or "无法获取飞书配置链接", "job": snapshot}
        return 200, {"ok": True, "job": snapshot, "status": self.status(user)}

    def config_remove(self, user: str) -> tuple[int, dict[str, Any]]:
        self._cancel_job(self._init_jobs, user)
        self._cancel_job(self._login_jobs, user)
        self._run(user, ["config", "remove"], timeout=10)
        root = self._user_root(user)
        for sub in ("config", "xdg-data", "xdg-cache"):
            p = root / sub
            if p.exists():
                shutil.rmtree(p, ignore_errors=True)
                p.mkdir(parents=True, exist_ok=True)
        local_lark = root / "home" / ".local" / "share" / "lark-cli"
        if local_lark.exists():
            shutil.rmtree(local_lark, ignore_errors=True)
        return 200, {"ok": True, "status": self.status(user)}

    def auth_login_start(
        self,
        user: str,
        *,
        domains: list[str] | None = None,
        scopes: list[str] | None = None,
        recommend: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        clean_domains: list[str] = []
        if isinstance(domains, list):
            for d in domains:
                if isinstance(d, str) and d.strip().lower() in ALLOWED_DOMAINS:
                    clean_domains.append(d.strip().lower())
        clean_scopes: list[str] = []
        if isinstance(scopes, list):
            for s in scopes:
                if isinstance(s, str):
                    tok = s.strip()
                    if SCOPE_RE.fullmatch(tok) and tok not in clean_scopes:
                        clean_scopes.append(tok)
        args = ["auth", "login", "--no-wait", "--json"]
        if clean_scopes:
            args.extend(["--scope", " ".join(clean_scopes[:30])])
        if clean_domains:
            args.extend(["--domain", ",".join(dict.fromkeys(clean_domains))])
        elif not clean_scopes and recommend:
            args.append("--recommend")

        self._cancel_job(self._login_jobs, user)
        res = self._run(user, args, timeout=20)
        parsed = res.get("parsed") if isinstance(res.get("parsed"), dict) else {}
        if not res["ok"]:
            return 400, {"error": res["error"] or "发起飞书登录失败，请先确认应用已配置"}

        data = parsed.get("data") if isinstance(parsed.get("data"), dict) else parsed
        url = str(
            data.get("verification_uri_complete")
            or data.get("verificationUriComplete")
            or data.get("verification_uri")
            or data.get("verificationUri")
            or data.get("url")
            or ""
        )
        if not url:
            m = URL_RE.search(res["stdout"] + "\n" + res["stderr"])
            if m:
                url = m.group(0).rstrip(".,)")
        device_code = str(data.get("device_code") or data.get("deviceCode") or "")
        user_code = str(data.get("user_code") or data.get("userCode") or "")
        if not user_code and url:
            mc = USER_CODE_RE.search(url)
            if mc:
                user_code = mc.group(1)
        expires_in = int(data.get("expires_in") or data.get("expiresIn") or 300)
        expires_in = max(60, min(expires_in, BG_FLOW_TIMEOUT))

        if not url or not device_code:
            return 502, {"error": "飞书未返回有效的授权链接或设备码，请检查应用权限配置"}

        qr_uri = self._make_qr_data_uri(user, url)
        now = _now()
        job: dict[str, Any] = {
            "id": uuid.uuid4().hex,
            "status": "running",
            "url": url,
            "user_code": user_code,
            "qr_data_uri": qr_uri,
            "domains": clean_domains or ["recommend"],
            "message": "请在飞书或浏览器中打开链接并同意授权",
            "started_at": now,
            "expires_at": now + expires_in,
            "finished_at": 0,
            "_proc": None,
        }
        with self._lock:
            self._login_jobs[user] = job

        root, env = self._user_env(user)

        def _poll_worker() -> None:
            try:
                proc = subprocess.Popen(
                    [self.binary, "auth", "login", "--device-code", device_code, "--json"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    cwd=str(root / "home"),
                    env=env,
                )
                with self._lock:
                    job["_proc"] = proc
                try:
                    out, err = proc.communicate(timeout=expires_in + 15)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    out, err = proc.communicate(timeout=5)
                parsed_done = _parse_json_maybe(out) or _parse_json_maybe(err)
                with self._lock:
                    if self._login_jobs.get(user) is not job:
                        return
                    job["finished_at"] = _now()
                    if proc.returncode == 0 and not (isinstance(parsed_done, dict) and parsed_done.get("ok") is False):
                        job["status"] = "done"
                        job["message"] = "飞书账号授权成功"
                    else:
                        job["status"] = "failed"
                        job["message"] = _sanitize_text(
                            _extract_error_message(parsed_done, err, out, "授权未完成或已过期，请重新发起"),
                            root,
                        )
            except Exception as exc:
                with self._lock:
                    if self._login_jobs.get(user) is job:
                        job["finished_at"] = _now()
                        job["status"] = "failed"
                        job["message"] = f"轮询授权失败：{exc}"

        threading.Thread(target=_poll_worker, daemon=True, name=f"feishu-login-{user}").start()
        return 200, {"ok": True, "job": self._public_job(job)}

    def auth_logout(self, user: str) -> tuple[int, dict[str, Any]]:
        self._cancel_job(self._login_jobs, user)
        res = self._run(user, ["auth", "logout", "--json"], timeout=15)
        if not res["ok"]:
            return 400, {"error": res["error"] or "退出登录失败"}
        return 200, {"ok": True, "status": self.status(user)}

    def auth_scopes(self, user: str) -> tuple[int, dict[str, Any]]:
        res = self._run(user, ["auth", "scopes", "--json"], timeout=15)
        if not res["ok"]:
            return 400, {"error": res["error"] or "获取应用权限列表失败"}
        return 200, {"ok": True, "data": res["parsed"] if res["parsed"] is not None else res["stdout"]}

    def calendar_agenda(self, user: str, *, range_key: str = "today") -> tuple[int, dict[str, Any]]:
        tz = datetime.timezone(datetime.timedelta(hours=8))
        now = datetime.datetime.now(tz)
        start_dt = now.replace(hour=0, minute=0, second=0, microsecond=0)
        days = {"today": 1, "3d": 3, "week": 7}.get(range_key, 1)
        end_dt = start_dt + datetime.timedelta(days=days) - datetime.timedelta(seconds=1)
        res = self._run(
            user,
            ["calendar", "+agenda", "--start", start_dt.isoformat(), "--end", end_dt.isoformat(), "--format", "json"],
            timeout=25,
        )
        if not res["ok"]:
            return 400, _error_payload(res, "读取飞书日程失败")
        return 200, {
            "ok": True,
            "range": range_key,
            "start": start_dt.isoformat(),
            "end": end_dt.isoformat(),
            "data": res["parsed"] if res["parsed"] is not None else res["stdout"],
        }

    def docs_search(self, user: str, *, query: str, page_size: int = 15) -> tuple[int, dict[str, Any]]:
        q = (query or "").strip()
        if not q or len(q) > 200:
            return 400, {"error": "请输入 1-200 字的文档搜索关键词"}
        size = max(1, min(int(page_size or 15), 20))
        res = self._run(
            user,
            ["docs", "+search", "--query", q, "--page-size", str(size), "--format", "json"],
            timeout=25,
        )
        if not res["ok"]:
            return 400, _error_payload(res, "搜索飞书文档失败")
        return 200, {"ok": True, "query": q, "data": res["parsed"] if res["parsed"] is not None else res["stdout"]}

    def docs_fetch(self, user: str, *, doc: str, scope: str = "full") -> tuple[int, dict[str, Any]]:
        ref = (doc or "").strip()
        if not ref or len(ref) > 500:
            return 400, {"error": "请提供有效的飞书文档链接或 token"}
        if scope not in ("full", "outline"):
            scope = "full"
        res = self._run(
            user,
            ["docs", "+fetch", "--doc", ref, "--doc-format", "markdown", "--scope", scope],
            timeout=30,
            max_stdout_chars=0,
        )
        if not res["ok"]:
            return 400, _error_payload(res, "读取飞书文档失败")
        content = res["stdout"]
        parsed = res["parsed"]
        if isinstance(parsed, dict):
            # Some versions return structured JSON wrapping markdown content.
            data_obj = parsed.get("data") if isinstance(parsed.get("data"), dict) else parsed
            md = data_obj.get("markdown") or data_obj.get("content") or ""
            if isinstance(md, str) and md:
                content = md
        truncated = len(content) > MAX_DOC_CHARS
        if truncated:
            content = content[:MAX_DOC_CHARS] + "\n\n…（文档过长，已截断展示）"
        return 200, {
            "ok": True,
            "doc": ref,
            "scope": scope,
            "content": content,
            "truncated": truncated,
            "meta": parsed if isinstance(parsed, dict) else None,
        }

    def im_chats(self, user: str, *, query: str = "", include_p2p: bool = True) -> tuple[int, dict[str, Any]]:
        q = (query or "").strip()
        if q:
            if len(q) > 120:
                return 400, {"error": "搜索关键词过长"}
            args = ["im", "+chat-search", "--query", q, "--page-size", "25", "--format", "json"]
        else:
            args = ["im", "+chat-list", "--sort", "active_time", "--page-size", "30", "--format", "json"]
            if include_p2p:
                args.extend(["--types", "p2p,group"])
        res = self._run(user, args, timeout=25)
        if not res["ok"] and include_p2p and not q:
            # Fallback to groups-only when running with bot identity (p2p requires user identity).
            res = self._run(user, ["im", "+chat-list", "--sort", "active_time", "--page-size", "30", "--format", "json"], timeout=25)
        if not res["ok"]:
            return 400, _error_payload(res, "获取飞书会话列表失败")
        return 200, {"ok": True, "query": q, "data": res["parsed"] if res["parsed"] is not None else res["stdout"]}

    def im_messages(self, user: str, *, chat_id: str, page_size: int = 25) -> tuple[int, dict[str, Any]]:
        cid = (chat_id or "").strip()
        if not CHAT_ID_RE.fullmatch(cid):
            return 400, {"error": "无效的会话 chat_id"}
        size = max(1, min(int(page_size or 25), 50))
        res = self._run(
            user,
            ["im", "+chat-messages-list", "--chat-id", cid, "--order", "desc", "--page-size", str(size), "--no-reactions", "--format", "json"],
            timeout=25,
        )
        if not res["ok"]:
            return 400, _error_payload(res, "读取飞书消息失败")
        return 200, {"ok": True, "chat_id": cid, "data": res["parsed"] if res["parsed"] is not None else res["stdout"]}

    def im_send(
        self,
        user: str,
        *,
        chat_id: str = "",
        user_id: str = "",
        text: str = "",
        markdown: str = "",
        as_identity: str = "",
        dry_run: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        cid = (chat_id or "").strip()
        uid = (user_id or "").strip()
        if bool(cid) == bool(uid):
            return 400, {"error": "请指定唯一的接收会话 chat_id 或用户 user_id"}
        if cid and not CHAT_ID_RE.fullmatch(cid):
            return 400, {"error": "无效的 chat_id"}
        if uid and not USER_OPEN_ID_RE.fullmatch(uid):
            return 400, {"error": "无效的 user_id"}

        use_md = bool((markdown or "").strip())
        body = (markdown if use_md else text) or ""
        if not body.strip() or len(body) > MAX_MESSAGE_LEN:
            return 400, {"error": "消息内容不能为空且不能超过 12000 字"}

        # Pass message body through stdin ("-") so values starting with "@" can never be interpreted as local files.
        args = ["im", "+messages-send"]
        if cid:
            args.extend(["--chat-id", cid])
        else:
            args.extend(["--user-id", uid])
        args.extend(["--markdown" if use_md else "--text", "-"])
        if as_identity in ("user", "bot"):
            args.extend(["--as", as_identity])
        args.extend(["--idempotency-key", uuid.uuid4().hex])
        if dry_run:
            args.append("--dry-run")
        args.extend(["--format", "json"])

        res = self._run(user, args, stdin_text=body, timeout=25)
        if not res["ok"]:
            return 400, _error_payload(res, "发送飞书消息失败")
        return 200, {
            "ok": True,
            "dry_run": bool(dry_run),
            "data": res["parsed"] if res["parsed"] is not None else res["stdout"],
        }

    def tasks_list(self, user: str, *, state: str = "open", query: str = "") -> tuple[int, dict[str, Any]]:
        args = ["task", "+get-my-tasks", "--format", "json"]
        if state == "open":
            args.append("--complete=false")
        elif state == "done":
            args.append("--complete=true")
        q = (query or "").strip()
        if q:
            if len(q) > 120:
                return 400, {"error": "任务搜索关键词过长"}
            args.extend(["--query", q])
        res = self._run(user, args, timeout=25)
        if not res["ok"]:
            return 400, _error_payload(res, "获取飞书任务失败")
        return 200, {"ok": True, "state": state, "data": res["parsed"] if res["parsed"] is not None else res["stdout"]}

    def task_create(
        self,
        user: str,
        *,
        summary: str,
        description: str = "",
        due: str = "",
        dry_run: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        title = (summary or "").strip()
        if not title or len(title) > 300:
            return 400, {"error": "请输入 1-300 字的任务标题"}
        desc = (description or "").strip()
        if len(desc) > 3000:
            return 400, {"error": "任务描述不能超过 3000 字"}
        due_str = (due or "").strip()
        if due_str and len(due_str) > 64:
            return 400, {"error": "截止时间格式无效"}

        args = ["task", "+create", "--summary", title, "--idempotency-key", uuid.uuid4().hex, "--format", "json"]
        if desc:
            args.extend(["--description", desc])
        if due_str:
            args.extend(["--due", due_str])
        if dry_run:
            args.append("--dry-run")
        res = self._run(user, args, timeout=25)
        if not res["ok"]:
            return 400, _error_payload(res, "创建飞书任务失败")
        return 200, {"ok": True, "dry_run": bool(dry_run), "data": res["parsed"] if res["parsed"] is not None else res["stdout"]}

    def run_cli(self, user: str, *, command: str, dry_run: bool = False) -> tuple[int, dict[str, Any]]:
        tokens, err = validate_cli_command(command, dry_run=bool(dry_run))
        if err or not tokens:
            return 400, {"error": err or "无效命令"}
        res = self._run(user, tokens, timeout=30)
        missing = _extract_missing_scopes(res["error"]) if not res["ok"] else []
        return (200 if res["ok"] else 400), {
            "ok": res["ok"],
            "args": tokens,
            "exit_code": res["exit_code"],
            "duration_ms": res["duration_ms"],
            "parsed": res["parsed"],
            "stdout": res["stdout"],
            "stderr": res["stderr"],
            "error": res["error"],
            **({"missing_scopes": missing} if missing else {}),
        }


class FeishuMixin:
    """HTTP handler mixin exposing /api/feishu/* endpoints to Work Anywhere."""

    feishu_service: FeishuService

    def _feishu_post_json(self, max_len: int = 32768) -> dict[str, Any] | None:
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

    def feishu_get(self, path: str, query: dict[str, list[str]]) -> bool:
        if not path.startswith("/api/feishu"):
            return False
        me = self.workspace()[0]
        svc = self.feishu_service
        if path == "/api/feishu/status":
            verify = (query.get("verify") or ["0"])[0] == "1"
            self.send_json(200, svc.status(me, verify=verify))
            return True
        if path == "/api/feishu/auth/scopes":
            self.send_json(*svc.auth_scopes(me))
            return True
        if path == "/api/feishu/calendar/agenda":
            rng = (query.get("range") or ["today"])[0]
            self.send_json(*svc.calendar_agenda(me, range_key=rng))
            return True
        if path == "/api/feishu/docs/search":
            q = (query.get("q") or [""])[0]
            try:
                size = int((query.get("page_size") or ["15"])[0])
            except ValueError:
                size = 15
            self.send_json(*svc.docs_search(me, query=q, page_size=size))
            return True
        if path == "/api/feishu/docs/fetch":
            doc = (query.get("doc") or [""])[0]
            scope = (query.get("scope") or ["full"])[0]
            self.send_json(*svc.docs_fetch(me, doc=doc, scope=scope))
            return True
        if path == "/api/feishu/im/chats":
            q = (query.get("q") or [""])[0]
            p2p = (query.get("p2p") or ["1"])[0] != "0"
            self.send_json(*svc.im_chats(me, query=q, include_p2p=p2p))
            return True
        if path == "/api/feishu/im/messages":
            chat_id = (query.get("chat_id") or [""])[0]
            try:
                size = int((query.get("limit") or ["25"])[0])
            except ValueError:
                size = 25
            self.send_json(*svc.im_messages(me, chat_id=chat_id, page_size=size))
            return True
        if path == "/api/feishu/tasks":
            state = (query.get("state") or ["open"])[0]
            q = (query.get("q") or [""])[0]
            self.send_json(*svc.tasks_list(me, state=state, query=q))
            return True
        self.send_json(404, {"error": "未知飞书接口"})
        return True

    def feishu_post(self, path: str) -> bool:
        if not path.startswith("/api/feishu"):
            return False
        body = self._feishu_post_json()
        if body is None:
            return True
        me = self.workspace()[0]
        svc = self.feishu_service
        if path == "/api/feishu/config/init":
            self.send_json(
                *svc.config_init_manual(
                    me,
                    app_id=str(body.get("app_id") or ""),
                    app_secret=str(body.get("app_secret") or ""),
                    brand=str(body.get("brand") or "feishu"),
                )
            )
            return True
        if path == "/api/feishu/config/init-new":
            self.send_json(*svc.config_init_new(me, brand=str(body.get("brand") or "feishu")))
            return True
        if path == "/api/feishu/config/remove":
            self.send_json(*svc.config_remove(me))
            return True
        if path == "/api/feishu/auth/login":
            domains = body.get("domains") if isinstance(body.get("domains"), list) else None
            scopes = body.get("scopes") if isinstance(body.get("scopes"), list) else None
            recommend = body.get("recommend") is not False
            self.send_json(*svc.auth_login_start(me, domains=domains, scopes=scopes, recommend=recommend))
            return True
        if path == "/api/feishu/auth/logout":
            self.send_json(*svc.auth_logout(me))
            return True
        if path == "/api/feishu/im/send":
            self.send_json(
                *svc.im_send(
                    me,
                    chat_id=str(body.get("chat_id") or ""),
                    user_id=str(body.get("user_id") or ""),
                    text=str(body.get("text") or ""),
                    markdown=str(body.get("markdown") or ""),
                    as_identity=str(body.get("as") or ""),
                    dry_run=bool(body.get("dry_run")),
                )
            )
            return True
        if path == "/api/feishu/tasks":
            self.send_json(
                *svc.task_create(
                    me,
                    summary=str(body.get("summary") or ""),
                    description=str(body.get("description") or ""),
                    due=str(body.get("due") or ""),
                    dry_run=bool(body.get("dry_run")),
                )
            )
            return True
        if path == "/api/feishu/cli":
            self.send_json(
                *svc.run_cli(
                    me,
                    command=str(body.get("command") or ""),
                    dry_run=bool(body.get("dry_run")),
                )
            )
            return True
        self.send_json(404, {"error": "未知飞书接口"})
        return True
