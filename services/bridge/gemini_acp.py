"""Persistent shared `agy acp --stdio` client for Gemini sessions.

Runs one long-lived Antigravity ACP server process and multiplexes all Gemini
conversations over JSON-RPC stdio (`session/new`, `session/resume`,
`session/set_model`, `session/prompt`, `session/cancel`), eliminating repeated
per-turn/per-session cold starts and `[Notice] ... due to server restart`.
"""
from collections import deque
import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import tempfile
import threading
import time


class AcpError(RuntimeError):
    """Base error raised by GeminiAcpClient."""


class AcpUnavailableError(AcpError):
    """Raised when `agy acp` cannot start or initialize (caller may fall back)."""


class AcpDisconnectedError(AcpError):
    """Raised when the shared `agy acp` process exits unexpectedly mid-call."""


class AcpSessionNotFoundError(AcpError):
    """Raised when `session/resume` cannot find a previous conversation."""


_NOT_FOUND_HINTS = (
    'not found',
    'does not exist',
    'no such',
    'unknown session',
    'unknown conversation',
    'conversation not found',
)


def _extract_error_message(error_obj):
    if isinstance(error_obj, dict):
        msg = error_obj.get('message') or error_obj.get('data') or ''
        return str(msg).strip() or json.dumps(error_obj, ensure_ascii=False)
    return str(error_obj or 'ACP error').strip()


def _is_not_found_error(error_obj):
    text = _extract_error_message(error_obj).lower()
    return any(hint in text for hint in _NOT_FOUND_HINTS)


class GeminiAcpClient:
    """Thread-safe persistent JSON-RPC client for a single shared `agy acp` process."""

    MAX_OPEN_SESSIONS = 32
    INIT_TIMEOUT = 30.0
    SESSION_TIMEOUT = 30.0

    def __init__(self, binary, cwd=None, env_fn=None, log_file=None, popen_fn=None):
        self.binary = binary
        self.cwd = str(cwd) if cwd else str(Path.home())
        self._env_fn = env_fn
        self._log_file = Path(log_file) if log_file else Path(tempfile.gettempdir()) / f'workanywhere-agy-acp-{os.getuid() if hasattr(os, "getuid") else 0}.log'
        self._popen_fn = popen_fn or subprocess.Popen

        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._start_lock = threading.Lock()

        self._proc = None
        self._initialized = False
        self._capabilities = {}
        self._next_id = 0
        self._pending = {}       # req_id -> {'event': Event, 'response': None, 'error': None}
        self._listeners = {}     # session_id -> queue.Queue
        self._sessions = {}      # session_id -> {'cwd': str, 'model': str|None, 'last_used': float}
        self._active_turns = {}  # session_id -> int count
        self._turn_states = {}   # session_id -> active run_prompt state for mid-turn steering
        self._stderr_tail = deque(maxlen=30)
        self._closed = False
        self._unsupported_reason = None

    @property
    def pid(self):
        with self._lock:
            return getattr(self._proc, 'pid', None)

    def is_running(self):
        with self._lock:
            return self._proc is not None and self._initialized and self._proc.poll() is None

    def stderr_summary(self):
        with self._lock:
            return '\n'.join(self._stderr_tail)

    def _build_command(self):
        return [
            self.binary,
            'acp',
            '--stdio',
            '--dangerously-skip-permissions',
            '--log-file',
            str(self._log_file),
        ]

    def ensure_started(self):
        """Ensure the shared `agy acp` process is running and initialized."""
        if self.is_running():
            return
        with self._start_lock:
            if self._closed:
                raise AcpUnavailableError('Gemini ACP client is closed')
            if self._unsupported_reason:
                raise AcpUnavailableError(self._unsupported_reason)
            if self.is_running():
                return
            self._cleanup_dead_process()
            try:
                if self._log_file.exists() and self._log_file.stat().st_size > 10 * 1024 * 1024:
                    self._log_file.write_text('', encoding='utf-8')
            except OSError:
                pass
            cmd = self._build_command()
            env = self._env_fn() if callable(self._env_fn) else None
            try:
                proc = self._popen_fn(
                    cmd,
                    cwd=self.cwd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding='utf-8',
                    errors='replace',
                    bufsize=1,
                    start_new_session=(os.name != 'nt'),
                    creationflags=(subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0),
                    **({'env': env} if env is not None else {}),
                )
            except OSError as exc:
                raise AcpUnavailableError(f'Failed to start agy acp: {exc}') from exc

            with self._lock:
                self._proc = proc
                self._initialized = False
                self._capabilities = {}
                self._sessions.clear()
                self._stderr_tail.clear()

            threading.Thread(target=self._stderr_loop, args=(proc,), daemon=True).start()
            threading.Thread(target=self._reader_loop, args=(proc,), daemon=True).start()

            try:
                resp = self._rpc(
                    'initialize',
                    {
                        'protocolVersion': 1,
                        'clientCapabilities': {},
                        'clientInfo': {'name': 'workanywhere', 'version': '1.0.0'},
                    },
                    timeout=self.INIT_TIMEOUT,
                    require_init=False,
                )
            except Exception as exc:
                tail = self.stderr_summary()
                self._terminate_process(proc)
                if 'unknown command' in tail.lower() or 'flag provided but not defined' in tail.lower():
                    self._unsupported_reason = f'agy binary does not support acp: {tail[:200]}'
                    raise AcpUnavailableError(self._unsupported_reason) from exc
                raise AcpUnavailableError(f'agy acp initialize failed: {exc}') from exc

            if 'error' in resp:
                msg = _extract_error_message(resp['error'])
                self._terminate_process(proc)
                raise AcpUnavailableError(f'agy acp initialize error: {msg}')

            with self._lock:
                if self._proc is proc:
                    self._capabilities = (resp.get('result') or {}).get('agentCapabilities') or {}
                    self._initialized = True

    def _stderr_loop(self, proc):
        stream = getattr(proc, 'stderr', None)
        if stream is None:
            return
        try:
            for line in stream:
                text = line.strip()
                if text:
                    with self._lock:
                        self._stderr_tail.append(text)
        except (OSError, ValueError):
            pass

    def _reader_loop(self, proc):
        stream = getattr(proc, 'stdout', None)
        if stream is None:
            self._on_process_exit(proc)
            return
        try:
            for raw in stream:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                self._handle_message(proc, msg)
        except (OSError, ValueError):
            pass
        finally:
            self._on_process_exit(proc)

    def _handle_message(self, proc, msg):
        # 1. Response to one of our JSON-RPC requests
        if 'id' in msg and 'method' not in msg:
            rid = msg['id']
            with self._lock:
                waiter = self._pending.pop(rid, None)
            if waiter is not None:
                waiter['response'] = msg
                waiter['event'].set()
                q = waiter.get('queue')
                if q is not None:
                    q.put(('done', waiter))
            return

        # 2. Server-to-client JSON-RPC request (must reply so server never deadlocks)
        if 'id' in msg and 'method' in msg:
            self._handle_server_request(proc, msg)
            return

        # 3. Server notification (`session/update`, etc.)
        if msg.get('method') == 'session/update':
            params = msg.get('params') or {}
            sid = params.get('sessionId')
            update = params.get('update') or {}
            if sid:
                with self._lock:
                    q = self._listeners.get(sid)
                if q is not None:
                    q.put(('update', update))

    def _handle_server_request(self, proc, msg):
        rid = msg['id']
        method = msg.get('method') or ''
        params = msg.get('params') or {}
        if method == 'session/request_permission':
            options = params.get('options') or []
            picked = None
            for opt in options:
                kind = str(opt.get('kind') or '').lower()
                if kind in ('allow_once', 'allow_always', 'allow'):
                    picked = opt.get('optionId')
                    break
            if picked is None and options:
                picked = options[0].get('optionId')
            reply = {
                'jsonrpc': '2.0',
                'id': rid,
                'result': {'outcome': {'outcome': 'selected', 'optionId': picked}} if picked else {'outcome': {'outcome': 'cancelled'}},
            }
        else:
            reply = {
                'jsonrpc': '2.0',
                'id': rid,
                'error': {'code': -32601, 'message': f'Unsupported client method: {method}'},
            }
        try:
            self._write_json(proc, reply)
        except (OSError, AcpDisconnectedError):
            pass

    def _fail_waiters(self, pending, listeners, err):
        notified_queues = set()
        for waiter in pending:
            waiter['error'] = err
            waiter['event'].set()
            q = waiter.get('queue')
            if q is not None and id(q) not in notified_queues:
                notified_queues.add(id(q))
                q.put(('eof', err))
        for q in listeners:
            if id(q) not in notified_queues:
                notified_queues.add(id(q))
                q.put(('eof', err))

    def _on_process_exit(self, proc):
        with self._lock:
            if self._proc is not proc:
                return
            self._proc = None
            self._initialized = False
            self._sessions.clear()
            for st in self._turn_states.values():
                st['open'] = False
            self._turn_states.clear()
            pending = list(self._pending.values())
            self._pending.clear()
            listeners = list(self._listeners.values())
        self._fail_waiters(pending, listeners, AcpDisconnectedError('Gemini ACP process exited unexpectedly'))

    def _cleanup_dead_process(self):
        with self._lock:
            proc = self._proc
            if proc is not None and proc.poll() is None:
                return
            self._proc = None
            self._initialized = False
            self._sessions.clear()
            for st in self._turn_states.values():
                st['open'] = False
            self._turn_states.clear()

    def _terminate_process(self, proc):
        if proc is None:
            return
        pending, listeners = [], []
        with self._lock:
            if self._proc is proc:
                self._proc = None
                self._initialized = False
                self._sessions.clear()
                for st in self._turn_states.values():
                    st['open'] = False
                self._turn_states.clear()
                pending = list(self._pending.values())
                self._pending.clear()
                listeners = list(self._listeners.values())
        if pending or listeners:
            self._fail_waiters(pending, listeners, AcpDisconnectedError('Gemini ACP process closed'))
        try:
            if getattr(proc, 'stdin', None) and not getattr(proc.stdin, 'closed', False):
                proc.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            proc.wait(timeout=2)
            return
        except Exception:
            pass
        try:
            if os.name != 'nt' and isinstance(getattr(proc, 'pid', None), int) and proc.pid > 1:
                os.killpg(proc.pid, signal.SIGTERM)
            else:
                proc.terminate()
        except (OSError, ProcessLookupError):
            pass
        try:
            proc.wait(timeout=2)
        except Exception:
            try:
                if os.name != 'nt' and isinstance(getattr(proc, 'pid', None), int) and proc.pid > 1:
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except (OSError, ProcessLookupError):
                pass
            try:
                proc.wait(timeout=1)
            except Exception:
                pass

    def _write_json(self, proc, payload):
        line = json.dumps(payload, ensure_ascii=False) + '\n'
        with self._write_lock:
            stdin = getattr(proc, 'stdin', None)
            if stdin is None or getattr(stdin, 'closed', False):
                raise AcpDisconnectedError('Gemini ACP stdin is closed')
            try:
                stdin.write(line)
                stdin.flush()
            except (OSError, ValueError) as exc:
                raise AcpDisconnectedError(f'Gemini ACP write failed: {exc}') from exc

    def _rpc(self, method, params, timeout=None, require_init=True):
        if require_init:
            self.ensure_started()
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None or (require_init and not self._initialized):
                raise AcpDisconnectedError('Gemini ACP process is not running')
            self._next_id += 1
            rid = self._next_id
            waiter = {'event': threading.Event(), 'response': None, 'error': None}
            self._pending[rid] = waiter
        try:
            self._write_json(proc, {'jsonrpc': '2.0', 'id': rid, 'method': method, 'params': params})
        except Exception:
            with self._lock:
                self._pending.pop(rid, None)
            raise
        if not waiter['event'].wait(timeout=timeout):
            with self._lock:
                self._pending.pop(rid, None)
            raise TimeoutError(f'ACP {method} timed out after {timeout}s')
        if waiter['error'] is not None:
            raise waiter['error']
        return waiter['response']

    def _evict_idle_sessions_if_needed(self, keep_sid=None):
        to_close = []
        with self._lock:
            if len(self._sessions) <= self.MAX_OPEN_SESSIONS:
                return
            idle = [
                (info['last_used'], sid)
                for sid, info in self._sessions.items()
                if sid != keep_sid and self._active_turns.get(sid, 0) == 0
            ]
            idle.sort()
            excess = len(self._sessions) - self.MAX_OPEN_SESSIONS
            for _, sid in idle[:excess]:
                self._sessions.pop(sid, None)
                to_close.append(sid)
        for sid in to_close:
            try:
                self._rpc('session/close', {'sessionId': sid}, timeout=5.0)
            except Exception:
                pass

    def open_session(self, *, native_id=None, cwd=None, model=None):
        """Open or resume a session inside the shared `agy acp` process."""
        self.ensure_started()
        target_cwd = str(cwd or self.cwd)
        sid = None
        current_model = None

        if native_id:
            stale_cwd = False
            with self._lock:
                cached = self._sessions.get(native_id)
                if cached and cached.get('cwd') == target_cwd:
                    cached['last_used'] = time.monotonic()
                    sid = native_id
                    current_model = cached.get('model')
                    default_model = cached.get('default_model')
                elif cached:
                    stale_cwd = True
                    self._sessions.pop(native_id, None)
            if stale_cwd:
                try:
                    self._rpc('session/close', {'sessionId': native_id}, timeout=5.0)
                except Exception:
                    pass
            if sid is None:
                resp = self._rpc(
                    'session/resume',
                    {'sessionId': native_id, 'cwd': target_cwd, 'mcpServers': []},
                    timeout=self.SESSION_TIMEOUT,
                )
                if 'error' in resp:
                    if _is_not_found_error(resp['error']):
                        raise AcpSessionNotFoundError(_extract_error_message(resp['error']))
                    raise AcpError(_extract_error_message(resp['error']))
                res = resp.get('result') or {}
                sid = res.get('sessionId') or native_id
                current_model = ((res.get('models') or {}).get('currentModelId')) or None
                default_model = current_model
                with self._lock:
                    self._sessions[sid] = {'cwd': target_cwd, 'model': current_model, 'default_model': default_model, 'last_used': time.monotonic()}
        else:
            resp = self._rpc(
                'session/new',
                {'cwd': target_cwd, 'mcpServers': []},
                timeout=self.SESSION_TIMEOUT,
            )
            if 'error' in resp:
                raise AcpError(_extract_error_message(resp['error']))
            res = resp.get('result') or {}
            sid = res.get('sessionId')
            if not sid:
                raise AcpError('ACP session/new returned no sessionId')
            current_model = ((res.get('models') or {}).get('currentModelId')) or None
            default_model = current_model
            with self._lock:
                self._sessions[sid] = {'cwd': target_cwd, 'model': current_model, 'default_model': default_model, 'last_used': time.monotonic()}

        desired_model = default_model if (not model or model == 'default') else model
        if desired_model and current_model != desired_model:
            sm_resp = self._rpc(
                'session/set_model',
                {'sessionId': sid, 'modelId': desired_model},
                timeout=self.SESSION_TIMEOUT,
            )
            if 'error' in sm_resp:
                raise AcpError(f'ACP set_model failed: {_extract_error_message(sm_resp["error"])}')
            with self._lock:
                if sid in self._sessions:
                    self._sessions[sid]['model'] = desired_model
                    self._sessions[sid]['last_used'] = time.monotonic()

        self._evict_idle_sessions_if_needed(keep_sid=sid)
        return sid

    def cancel_session(self, session_id):
        """Send non-destructive `session/cancel` for one session without stopping the shared daemon."""
        if not session_id:
            return False
        with self._lock:
            proc = self._proc
        if proc is None or proc.poll() is not None:
            return False
        try:
            self._write_json(proc, {'jsonrpc': '2.0', 'method': 'session/cancel', 'params': {'sessionId': session_id}})
            return True
        except (OSError, AcpDisconnectedError):
            return False

    def drop_session(self, session_id):
        """Close and forget one session (e.g. if deleted) without affecting other sessions."""
        if not session_id:
            return
        with self._lock:
            existed = self._sessions.pop(session_id, None) is not None
        if existed and self.is_running():
            try:
                self._rpc('session/close', {'sessionId': session_id}, timeout=5.0)
            except Exception:
                pass

    def steer_prompt(self, session_id, text, steer_id=None):
        """Inject a follow-up prompt into an active ACP turn on `session_id`.

        Antigravity ACP performs non-destructive step-boundary steering: any in-flight
        tool call finishes cleanly, the prior `session/prompt` hands off with `end_turn`,
        and the new prompt is injected before the next model invocation.

        Returns True once written to the live ACP stream, or False if no turn is
        currently accepting steers (caller should queue the message instead).
        """
        if not session_id:
            return False
        with self._lock:
            proc = self._proc
            state = self._turn_states.get(session_id)
            if (proc is None or proc.poll() is not None or not self._initialized
                    or state is None or not state['open'] or state['proc'] is not proc):
                return False
            self._next_id += 1
            rid = self._next_id
            waiter = {
                'id': rid,
                'event': threading.Event(),
                'response': None,
                'error': None,
                'queue': state['queue'],
                'steer_id': steer_id,
            }
            self._pending[rid] = waiter
            prev_latest = state['latest_rid']
            state['rids'].add(rid)
            if steer_id is not None:
                state['steer_ids'][rid] = steer_id
            state['latest_rid'] = rid
            if session_id in self._sessions:
                self._sessions[session_id]['last_used'] = time.monotonic()
            turn_queue = state['queue']
        try:
            self._write_json(
                proc,
                {
                    'jsonrpc': '2.0',
                    'id': rid,
                    'method': 'session/prompt',
                    'params': {
                        'sessionId': session_id,
                        'prompt': [{'type': 'text', 'text': text}],
                    },
                },
            )
            turn_queue.put(('steered', steer_id))
            return True
        except (OSError, AcpDisconnectedError):
            with self._lock:
                self._pending.pop(rid, None)
                state['rids'].discard(rid)
                state['steer_ids'].pop(rid, None)
                if state['latest_rid'] == rid:
                    state['latest_rid'] = prev_latest
                state['open'] = False
            return False

    def run_prompt(self, session_id, text, on_update=None, on_started=None,
                   on_steered=None, on_steer_accepted=None, on_steer_rejected=None):
        """Run one turn on `session_id`, streaming updates via `on_update(update_dict)` on the caller thread."""
        self.ensure_started()
        turn_queue = queue.Queue()
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None or not self._initialized:
                raise AcpDisconnectedError('Gemini ACP process is not running')
            if session_id not in self._sessions:
                raise AcpDisconnectedError('Gemini ACP session is no longer loaded; re-open required')
            self._next_id += 1
            rid = self._next_id
            waiter = {'id': rid, 'event': threading.Event(), 'response': None, 'error': None, 'queue': turn_queue, 'steer_id': None}
            turn_state = {
                'proc': proc,
                'queue': turn_queue,
                'latest_rid': rid,
                'rids': {rid},
                'steer_ids': {},
                'accepted_steers': set(),
                'open': True,
            }
            self._pending[rid] = waiter
            self._listeners[session_id] = turn_queue
            self._turn_states[session_id] = turn_state
            self._active_turns[session_id] = self._active_turns.get(session_id, 0) + 1
            self._sessions[session_id]['last_used'] = time.monotonic()

        try:
            self._write_json(
                proc,
                {
                    'jsonrpc': '2.0',
                    'id': rid,
                    'method': 'session/prompt',
                    'params': {
                        'sessionId': session_id,
                        'prompt': [{'type': 'text', 'text': text}],
                    },
                },
            )
            if callable(on_started):
                on_started()

            while True:
                try:
                    kind, payload = turn_queue.get(timeout=5.0)
                except queue.Empty:
                    with self._lock:
                        alive = (self._proc is proc and proc.poll() is None)
                    if not alive:
                        raise AcpDisconnectedError('Gemini ACP process exited during prompt')
                    continue
                if kind == 'update':
                    if callable(on_update):
                        on_update(payload)
                    continue
                if kind == 'steered':
                    if callable(on_steered):
                        on_steered(payload)
                    continue
                if kind == 'eof':
                    raise payload
                if kind == 'done':
                    done_rid = payload.get('id')
                    done_resp = payload.get('response')
                    done_err = payload.get('error')
                    done_steer_id = payload.get('steer_id')
                    rejected_err = None
                    newly_accepted = []
                    with self._lock:
                        turn_state['rids'].discard(done_rid)
                        is_rpc_error = (done_err is not None) or (isinstance(done_resp, dict) and 'error' in done_resp)
                        if done_steer_id is not None and is_rpc_error and turn_state['rids']:
                            # Steered prompt was rejected while an earlier prompt is still running: keep earlier turn alive.
                            turn_state['steer_ids'].pop(done_rid, None)
                            turn_state['latest_rid'] = max(turn_state['rids'])
                            rejected_err = done_err if done_err is not None else _extract_error_message(done_resp.get('error'))
                            still_waiting = True
                        else:
                            still_waiting = (done_rid != turn_state['latest_rid']) or bool(turn_state['rids'])
                            if still_waiting:
                                for active_rid in list(turn_state['rids']):
                                    sid_val = turn_state['steer_ids'].get(active_rid)
                                    if sid_val is not None and sid_val not in turn_state['accepted_steers']:
                                        turn_state['accepted_steers'].add(sid_val)
                                        newly_accepted.append(sid_val)
                            else:
                                turn_state['open'] = False
                                if not is_rpc_error:
                                    stop_reason = str(((done_resp or {}).get('result') or {}).get('stopReason') or '').lower()
                                    if stop_reason != 'cancelled':
                                        for sid_val in turn_state['steer_ids'].values():
                                            if sid_val is not None and sid_val not in turn_state['accepted_steers']:
                                                turn_state['accepted_steers'].add(sid_val)
                                                newly_accepted.append(sid_val)
                    if rejected_err is not None:
                        if callable(on_steer_rejected):
                            on_steer_rejected(done_steer_id, rejected_err)
                        continue
                    for sid_val in newly_accepted:
                        if callable(on_steer_accepted):
                            on_steer_accepted(sid_val)
                    if still_waiting:
                        continue
                    # Drain any updates that arrived before the final response
                    while True:
                        try:
                            k2, p2 = turn_queue.get_nowait()
                        except queue.Empty:
                            break
                        if k2 == 'update' and callable(on_update):
                            on_update(p2)
                    if done_err is not None:
                        raise done_err
                    return done_resp
        finally:
            with self._lock:
                turn_state['open'] = False
                for pending_rid in list(turn_state['rids']):
                    self._pending.pop(pending_rid, None)
                self._pending.pop(rid, None)
                if self._turn_states.get(session_id) is turn_state:
                    self._turn_states.pop(session_id, None)
                if self._listeners.get(session_id) is turn_queue:
                    self._listeners.pop(session_id, None)
                rem = self._active_turns.get(session_id, 1) - 1
                if rem <= 0:
                    self._active_turns.pop(session_id, None)
                else:
                    self._active_turns[session_id] = rem
                if session_id in self._sessions:
                    self._sessions[session_id]['last_used'] = time.monotonic()

    def reset(self):
        """Restart the shared daemon lazily on next call (e.g. after re-login)."""
        with self._lock:
            self._unsupported_reason = None
            proc = self._proc
        self._terminate_process(proc)

    def close(self):
        """Shut down the shared `agy acp` process cleanly."""
        with self._lock:
            self._closed = True
            proc = self._proc
        self._terminate_process(proc)
