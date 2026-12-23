"""Read Claude Code's supported models and subscription usage on the device."""
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime


def normalize_models(rows):
    names = {r.get('resolvedModel'): r['displayName'] for r in rows if r.get('value') != 'default'}
    return [{'id': r['value'], 'name': ('默认 · ' + names.get(r.get('resolvedModel'), r.get('resolvedModel', 'Claude Code'))
             if r['value'] == 'default' else r['displayName']), 'resolvedModel': r.get('resolvedModel'), 'provider': 'claude'}
            for r in rows if r.get('value') and r.get('displayName')]


def normalize_usage(data):
    result = {}
    rows = data.get('limits') or [
        {'kind': key, 'percent': value.get('utilization'), 'resets_at': value.get('resets_at')}
        for key, value in data.items() if key in ('five_hour', 'seven_day', 'seven_day_opus', 'seven_day_sonnet') and isinstance(value, dict)]
    for i, row in enumerate(rows):
        percent = row.get('percent')
        kind = row.get('kind', '')
        if percent is None and kind in ('session', 'five_hour', 'weekly_all', 'seven_day'):
            percent = 0  # a window with no use since it reset
        if not isinstance(percent, (int, float)):
            continue
        session = kind in ('session', 'five_hour')
        if not session and kind not in ('weekly_all', 'weekly_scoped', 'seven_day', 'seven_day_opus', 'seven_day_sonnet'):
            continue
        scope = row.get('scope') or {}
        model = (scope.get('model') or {}).get('display_name')
        label = 'Claude' + (' · ' + model if model else '')
        if kind in ('seven_day_opus', 'seven_day_sonnet'):
            label += ' · ' + kind.rsplit('_', 1)[1].title()
        reset = row.get('resets_at')
        reset_ts = None
        if isinstance(reset, str) and reset:
            try:
                reset_ts = datetime.fromisoformat(reset.replace('Z', '+00:00')).timestamp()
            except ValueError:
                reset_ts = None
        result[str(i)] = {'limitName': label, 'primary': {'usedPercent': percent,
            'windowDurationMins': 300 if session else 10080,
            'resetsAt': reset_ts}}
    return {'rateLimitsByLimitId': result}


def _parse_reset_ts(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        ts = datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
        return ts if ts > 0 else None
    except ValueError:
        return None


def normalize_gemini_usage(data):
    """agy reports one group per model family. Gemini's own group is the main pair; another family (Claude/GPT through
    agy) is kept, marked extra, only once used: an unused group reports the 1970 placeholder as its reset time."""
    groups = (data or {}).get('command', {}).get('data', {}).get('groups') or []
    found = []
    for group in groups:
        name = (group.get('name') or '').strip()
        buckets = group.get('buckets') or []
        is_gemini = 'gemini' in name.lower()
        used = any(_parse_reset_ts(b.get('reset_time')) for b in buckets)
        if not is_gemini and not used:
            continue
        primary = None
        secondary = None
        for bucket in buckets:
            remaining = bucket.get('remaining_fraction')
            if not isinstance(remaining, (int, float)):
                continue
            used_percent = max(0, min(100, round((1.0 - float(remaining)) * 100)))
            window = (bucket.get('window') or '').lower()
            mins = 300 if window == '5h' else 10080 if window == 'weekly' else None
            entry = {'usedPercent': used_percent, 'windowDurationMins': mins, 'resetsAt': _parse_reset_ts(bucket.get('reset_time'))}
            if window == '5h' and primary is None:
                primary = entry
            elif window == 'weekly' and secondary is None:
                secondary = entry
            elif primary is None:
                primary = entry
            elif secondary is None:
                secondary = entry
        if primary is None and secondary is not None:
            primary, secondary = secondary, None
        if primary is not None:
            # 'Claude and GPT models' -> 'Claude/GPT'; keyed by name so a reordered list cannot swap the groups.
            label = re.sub(r'\s+models?$', '', name, flags=re.I).replace(' and ', '/') or '其他模型'
            item = {'limitName': 'Gemini' if is_gemini else label, 'group': name, 'primary': primary}
            if secondary is not None:
                item['secondary'] = secondary
            if not is_gemini:
                item['extra'] = True
            found.append((not is_gemini, re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-') or 'other', item))
    result = {}
    for _, key, item in sorted(found, key=lambda entry: entry[0]):
        result.setdefault(key, item)
    return {'rateLimitsByLimitId': result}


GEMINI_SIGNED_OUT = re.compile(r'authentication (?:failed|required)|\bplease (?:sign|log) ?in\b|\bnot (?:signed|logged) ?in\b|unauthenticated', re.I)


def gemini_signed_out(text):
    """True when agy's message says the device is not signed in (usage read or task run)."""
    return bool(GEMINI_SIGNED_OUT.search(str(text or '')))


def gemini_subprocess_env(home=None):
    """Bypass locked Linux DBus GNOME keyring when agy already has a file-based OAuth token.

    On headless Linux hosts where org.gnome.keyring runs locked, agy blocks waiting for a GUI unlock
    every hour before falling back to a legacy or unified OAuth file under ~/.gemini/antigravity-cli.
    Disabling DBus only when a file token already exists avoids that stall without breaking desktop keyrings.
    """
    if not sys.platform.startswith('linux'):
        return None
    base = Path(home) if home is not None else Path.home()
    store = base / '.gemini' / 'antigravity-cli'
    if not any((store / name).is_file() for name in
               ('antigravity-oauth-token', 'antigravity-oauth-token-unified')):
        return None
    env = os.environ.copy()
    env['DBUS_SESSION_BUS_ADDRESS'] = 'disabled:'
    # agy 1.6.1 selects its remote/file credential loader from SSH markers.
    # A headless systemd bridge has none and otherwise reads a different login
    # even with DBus disabled. Scope this selector to Gemini child processes,
    # only for an existing unified file and no graphical session. It does not
    # create an SSH connection or change the user's credentials.
    if ((store / 'antigravity-oauth-token-unified').is_file()
            and not any(env.get(key) for key in ('SSH_CONNECTION', 'SSH_CLIENT', 'DISPLAY', 'WAYLAND_DISPLAY'))):
        env['SSH_CONNECTION'] = '127.0.0.1 0 127.0.0.1 0'
    return env


GEMINI_MODEL_ROW = re.compile(r'^([A-Za-z0-9][\w.:-]*)\t+(\S.*?)\s*$')
# agy names the model a session uses in its own log; for `agy models` (no --model) that is the default.
GEMINI_DEFAULT_LOG = re.compile(r'Propagating selected model override to backend: label="([^"]+)"')


def parse_gemini_models(text):
    """`agy models` prints one "id<TAB>display name" row per model, in agy's order; other lines are progress."""
    models, seen = [], {'default'}  # 'default' is the bridge's own entry for agy's default
    for line in (text or '').splitlines():
        found = GEMINI_MODEL_ROW.match(line)
        if found and found.group(1) not in seen:
            seen.add(found.group(1))
            models.append({'id': found.group(1), 'name': found.group(2), 'provider': 'gemini'})
    return models


class GeminiAccount:
    def __init__(self, binary, cwd, home=None, state_file=None):
        self.binary, self.cwd = binary, cwd
        self.home = Path(home) if home is not None else Path.home()
        self.auth_signature = self._auth_signature()
        self.usage = {'rateLimitsByLimitId': {}, 'error': 'Gemini 额度正在读取'}
        self.usage_at = 0
        self.models, self.default_model, self.models_at = [], None, 0
        self.state_file = Path(state_file) if state_file else None
        self._restore_usage()

    def _restore_usage(self):
        if self.state_file is None:
            return
        try:
            saved = json.loads(self.state_file.read_text(encoding='utf-8'))
            usage = saved['usage']
            if not isinstance(usage, dict) or not isinstance(usage.get('rateLimitsByLimitId'), dict):
                raise ValueError('invalid usage record')
            saved_sig = saved.get('auth_signature')
            cur_sig = [list(x) if isinstance(x, tuple) else x for x in self.auth_signature]
            if saved_sig is not None and saved_sig != cur_sig:
                return
            self.usage = usage
            self.usage_at = float(saved.get('usage_at') or 0)
        except Exception:
            return

    def _save_usage(self):
        if self.state_file is None:
            return
        record = {
            'usage': self.usage,
            'usage_at': self.usage_at,
            'auth_signature': [list(x) if isinstance(x, tuple) else x for x in self.auth_signature],
        }
        try:
            temporary = self.state_file.with_suffix('.tmp')
            temporary.write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
            temporary.chmod(0o600)
            temporary.replace(self.state_file)
        except OSError:
            pass

    def _auth_signature(self):
        # Watch metadata only, never credentials. Terminal sign-ins happen
        # outside the web login callback and must invalidate old quota errors.
        result = []
        for name in ('antigravity-oauth-token', 'antigravity-oauth-token-unified'):
            try:
                record = (self.home / '.gemini/antigravity-cli' / name).stat()
                result.append((record.st_ino, record.st_size, record.st_mtime_ns))
            except OSError:
                result.append(None)
        return tuple(result)

    def refresh_soon(self):
        """Read the quota on the monitor's next round, e.g. once a Gemini task has used some."""
        self.usage_at = 0

    def refresh(self):
        signature = self._auth_signature()
        if signature != self.auth_signature:
            self.auth_signature = signature
            self.usage_at = self.models_at = 0
        now = time.time()
        if now - self.usage_at >= GEMINI_USAGE_INTERVAL:
            self.usage_at = now
            self._read_usage()
        if now - self.models_at >= USAGE_INTERVAL:
            self.models_at = now
            self._read_models(now)

    def _read_models(self, now):
        try:
            if self.usage.get('signedOut'):
                raise ValueError('agy is signed out')  # it cannot list models; skip the seconds-long call
            with tempfile.TemporaryDirectory() as folder:
                log = Path(folder) / 'agy.log'
                env = gemini_subprocess_env(self.home)
                run = subprocess.run([self.binary, '--log-file', str(log), 'models'], capture_output=True, text=True,
                                     encoding='utf-8', cwd=self.cwd, timeout=60, **({'env': env} if env is not None else {}))
                models = parse_gemini_models(run.stdout) if run.returncode == 0 else []
                if not models:
                    raise ValueError('agy models listed nothing')
                try:
                    found = GEMINI_DEFAULT_LOG.search(log.read_text(encoding='utf-8', errors='replace'))
                except OSError:
                    found = None
            label = found.group(1) if found else None
            self.models = models
            self.default_model = label if label in {m['name'] for m in models} else None
        except Exception:  # keep the last list (the bridge falls back to the configured one); retry in 5 minutes
            self.models_at = now - USAGE_INTERVAL + GEMINI_USAGE_INTERVAL

    def _read_usage(self):
        try:
            # Without --log-file each run leaves a log under ~/.gemini, and this read comes every five minutes.
            with tempfile.TemporaryDirectory() as folder:
                env = gemini_subprocess_env(self.home)
                run = subprocess.run([self.binary, '--log-file', str(Path(folder) / 'agy.log'), 'usage', '--json'],
                                     capture_output=True, text=True, encoding='utf-8', cwd=self.cwd, timeout=20,
                                     **({'env': env} if env is not None else {}))
            if run.returncode != 0:
                # agy explains itself on stderr (e.g. "Please sign in…"); its first line is the reason.
                raise ValueError(next((line.strip() for line in run.stderr.splitlines() if line.strip()),
                                      'agy usage 退出码 %d' % run.returncode))
            try:
                payload = json.loads(run.stdout)
            except ValueError:
                payload = None
            if not isinstance(payload, dict):
                raise ValueError('agy usage 输出无法识别')
            if payload.get('status') != 'SUCCESS':
                raise ValueError(str(payload.get('error') or 'agy usage 未成功'))
            self.usage = {**normalize_gemini_usage(payload), 'checkedAt': time.time(), 'stale': False}
            self._save_usage()
        except subprocess.TimeoutExpired:
            self._failed('agy usage 超时')
        except (ValueError, OSError) as exc:
            self._failed(str(exc))
        except Exception:  # any unexpected CLI output must leave a stale marker, not a frozen value
            self._failed('agy usage 输出无法识别')

    def _failed(self, reason):
        reason = reason.strip()[:200]
        signed_out = gemini_signed_out(reason)
        error = 'Gemini 未登录，请在「账号与订阅」中登录 Antigravity' if signed_out else \
            'Gemini 额度刷新失败：' + re.sub(r'^error:\s*', '', reason, flags=re.I)
        self.usage = {**self.usage, 'stale': True, 'signedOut': signed_out, 'error': error, 'reason': reason}
        self._save_usage()


class CodexAccount:
    def __init__(self, binary_fn, timeout=15, state_file=None):
        self.binary_fn, self.timeout = binary_fn, timeout
        self.usage = {'rateLimitsByLimitId': {}, 'error': 'Codex 额度正在读取'}
        self.usage_at = 0
        self.state_file = Path(state_file) if state_file else None
        self._restore_usage()

    def _restore_usage(self):
        if self.state_file is None:
            return
        try:
            saved = json.loads(self.state_file.read_text(encoding='utf-8'))
            usage = saved['usage']
            if not isinstance(usage, dict) or not isinstance(usage.get('rateLimitsByLimitId'), dict):
                raise ValueError('invalid usage record')
            self.usage = usage
            self.usage_at = float(saved.get('usage_at') or 0)
        except Exception:
            return

    def _save_usage(self):
        if self.state_file is None:
            return
        record = {'usage': self.usage, 'usage_at': self.usage_at}
        try:
            temporary = self.state_file.with_suffix('.tmp')
            temporary.write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
            temporary.chmod(0o600)
            temporary.replace(self.state_file)
        except OSError:
            pass

    def refresh(self):
        now = time.time()
        if now - self.usage_at < USAGE_INTERVAL:
            return
        self.usage_at = now
        process = None
        result = None
        try:
            binary = self.binary_fn()
            process = subprocess.Popen([binary, 'app-server', '--stdio'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, text=True, encoding='utf-8', errors='replace', bufsize=1)
            # Read on a helper thread so a silent server cannot block past the deadline.
            lines = queue.Queue()
            def read():
                for output in process.stdout:
                    lines.put(output)
                lines.put(None)
            threading.Thread(target=read, daemon=True).start()
            process.stdin.write(json.dumps({'id': 1, 'method': 'initialize', 'params': {'clientInfo': {
                'name': 'workanywhere', 'title': 'Work Anywhere', 'version': '0.1.0'}}}) + '\n')
            process.stdin.write(json.dumps({'method': 'initialized'}) + '\n')
            process.stdin.flush()
            deadline = time.monotonic() + self.timeout
            while True:
                line = lines.get(timeout=max(0, deadline - time.monotonic()))
                if line is None:
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get('id') == 1:
                    if 'error' in msg:
                        raise ValueError(str(msg['error']))
                    process.stdin.write(json.dumps({'id': 2, 'method': 'account/rateLimits/read', 'params': {}}) + '\n')
                    process.stdin.flush()
                elif msg.get('id') == 2:
                    if 'error' in msg:
                        raise ValueError(str(msg['error']))
                    result = msg.get('result') or {}
                    break
            if not result:
                raise ValueError('empty codex usage response')
            self.usage = {'rateLimits': result.get('rateLimits'),
                          'rateLimitsByLimitId': result.get('rateLimitsByLimitId') or {},
                          'checkedAt': time.time(), 'stale': False}
            self._save_usage()
        except Exception:  # includes queue.Empty at the deadline and malformed messages
            self.usage = {**self.usage, 'stale': True, 'error': 'Codex 额度刷新失败，请检查设备登录状态'}
            self._save_usage()
        finally:
            if process is not None:
                try:
                    if process.stdin:
                        process.stdin.close()
                except OSError:
                    pass
                if not result and process.poll() is None:
                    process.kill()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                try:
                    if process.stdout:
                        process.stdout.close()
                except OSError:
                    pass


# Claude and Codex quota changes slowly: read at most once an hour (also the Claude and Gemini model lists).
USAGE_INTERVAL = 3600
# agy usage is a local read that takes seconds and its 5-hour window moves fast: every 5 minutes, failures included.
GEMINI_USAGE_INTERVAL = 300
RATE_LIMIT_PAUSE = 300
RATE_LIMIT_MAX_PAUSE = 1800


def retry_after_seconds(headers):
    """Seconds from a numeric Retry-After header, capped at one hour; 0 when absent or unparsable."""
    try:
        return max(0, min(3600, int((headers or {}).get('Retry-After') or 0)))
    except (TypeError, ValueError):
        return 0


class ClaudeAccount:
    def __init__(self, binary, cwd, state_file=None):
        self.binary, self.cwd = binary, cwd
        self.models = []
        self.usage = {'rateLimitsByLimitId': {}, 'error': 'Claude 额度正在读取'}
        self.models_at = self.usage_at = 0
        self.usage_paused_until = 0
        self.rate_limit_pause = 0
        # The usage record lets a restarted bridge show the last numbers at once and
        # keep the previous process's polling schedule, including a rate-limit pause.
        self.state_file = Path(state_file) if state_file else None
        self._restore_usage()

    def _restore_usage(self):
        if self.state_file is None:
            return
        try:
            saved = json.loads(self.state_file.read_text(encoding='utf-8'))
            usage = saved['usage']
            if not isinstance(usage, dict) or not isinstance(usage.get('rateLimitsByLimitId'), dict):
                raise ValueError('invalid usage record')
            timing = [float(saved[key]) for key in ('usage_at', 'usage_paused_until', 'rate_limit_pause')]
        except Exception:  # missing or unreadable record: start fresh
            return
        self.usage = usage
        self.usage_at, self.usage_paused_until, self.rate_limit_pause = timing

    def _save_usage(self):
        if self.state_file is None:
            return
        record = {'usage': self.usage, 'usage_at': self.usage_at,
                  'usage_paused_until': self.usage_paused_until, 'rate_limit_pause': self.rate_limit_pause}
        try:
            temporary = self.state_file.with_suffix('.tmp')
            temporary.write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
            temporary.chmod(0o600)
            temporary.replace(self.state_file)
        except OSError:
            pass  # the record is a convenience; usage polling continues without it

    def refresh(self):
        now = time.time()
        if now - self.models_at >= USAGE_INTERVAL:
            self.models_at = now
            try:
                request = {'type': 'control_request', 'request_id': 'models', 'request': {'subtype': 'initialize'}}
                run = subprocess.run([self.binary, '-p', '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose'],
                    input=json.dumps(request) + '\n', capture_output=True, text=True, encoding='utf-8', cwd=self.cwd, timeout=20)
                for line in run.stdout.splitlines():
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if event.get('type') == 'control_response':
                        rows = event.get('response', {}).get('response', {}).get('models')
                        if rows:
                            self.models = normalize_models(rows)
            except Exception:  # keep the last model list; retry soon, then refresh usage below
                self.models_at = now - USAGE_INTERVAL + 300
        if now - self.usage_at >= USAGE_INTERVAL and now >= self.usage_paused_until:
            self.usage_at = now
            try:
                credentials = json.loads((Path.home() / '.claude/.credentials.json').read_text())
                token = credentials['claudeAiOauth']['accessToken']
                request = urllib.request.Request('https://api.anthropic.com/api/oauth/usage', headers={
                    'Authorization': 'Bearer ' + token, 'anthropic-beta': 'oauth-2025-04-20', 'User-Agent': 'workanywhere'})
                with urllib.request.urlopen(request, timeout=8) as response:
                    self.usage = {**normalize_usage(json.load(response)), 'checkedAt': time.time(), 'stale': False}
                self.rate_limit_pause = 0
            except urllib.error.HTTPError as exc:
                if exc.code == 429:
                    # Claude Code polls the same endpoint; when it throttles, wait longer each time.
                    self.rate_limit_pause = min(RATE_LIMIT_MAX_PAUSE, self.rate_limit_pause * 2 or RATE_LIMIT_PAUSE)
                    self.usage_paused_until = now + max(self.rate_limit_pause, retry_after_seconds(exc.headers))
                    self.usage_at = 0  # let usage_paused_until govern the 5m-30m retry instead of waiting a full USAGE_INTERVAL
                    self.usage = {**self.usage, 'stale': True,
                                  'error': 'Claude 额度接口限流，%d 分钟后重试' % round((self.usage_paused_until - now) / 60)}
                else:
                    self.usage = {**self.usage, 'stale': True, 'error': 'Claude 额度刷新失败，请检查设备登录状态'}
            except Exception:  # an unexpected response shape must not stop later refreshes
                self.usage = {**self.usage, 'stale': True, 'error': 'Claude 额度刷新失败，请检查设备登录状态'}
            self._save_usage()
