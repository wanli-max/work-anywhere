"""Authorized native Plan controls. No queue, turn, or model-start operations.

The bridge supplies an authorization callback and passive reader. Authorization
is rechecked on every operation; it must reject missing or non-Codex threads.
"""
import re
import threading
import json

from codex_plan import ModeConflict

_LOCKS = {}
_GUARD = threading.Lock()


class PlanControl:
    def __init__(self, identity, authorize, reader, runtime, writer):
        self.authorize, self.reader = authorize, reader
        self.runtime, self.writer = runtime, writer
        with _GUARD:
            self.lock = _LOCKS.setdefault(identity, threading.Lock())

    def snapshot(self):
        self.authorize()
        try:
            raw = self.reader()
            known = isinstance(raw, dict) and raw.get('known') is True and raw.get('mode') in ('plan', 'default')
            state = {key: raw.get(key) for key in ('mode', 'revision', 'model', 'reasoning_effort')} if known else {'mode': None, 'revision': None}
            state['known'] = known
        except Exception:
            state = {'known': False, 'mode': None, 'revision': None}
        try:
            runtime = self.runtime()
            idle = isinstance(runtime, dict) and runtime.get('state') == 'idle' and not runtime.get('pending') and not runtime.get('writer_busy')
        except Exception:
            idle = False
        state.update(control_version=1, can_change=bool(state['known'] and idle))
        return state

    def mutate(self, payload):
        self.authorize()
        if not isinstance(payload, dict) or set(payload) - {'mode', 'expected_mode', 'expected_revision'}:
            raise ValueError('无效的计划模式参数')
        target, expected, revision = (payload.get(key) for key in ('mode', 'expected_mode', 'expected_revision'))
        if target not in ('plan', 'default') or expected not in ('plan', 'default'):
            raise ValueError('需要指定当前及目标计划模式')
        if revision is not None and (not isinstance(revision, str) or not re.fullmatch('[0-9a-f]{64}', revision)):
            raise ValueError('无效的计划模式版本')
        if not self.lock.acquire(blocking=False):
            return 409, {'error': '这条会话已有计划模式操作，请刷新核对', 'code': 'plan_busy'}
        try:
            state = self.snapshot()
            if not state['known']:
                return 503, {**state, 'error': '暂时无法确认原生计划模式，请刷新核对'}
            if state['mode'] == target:
                return 200, {**state, 'changed': False}
            if state['mode'] != expected or (revision and state['revision'] and revision != state['revision']):
                return 409, {**state, 'error': '原生模式已变化，请刷新后重试', 'code': 'plan_conflict'}
            if not state['can_change']:
                return 409, {**state, 'error': '当前有执行、排队或原生占用，或运行状态未确认；未修改计划模式', 'code': 'plan_busy'}
            self.authorize()
            try:
                result = self.writer(target, expected_mode=expected, expected_revision=revision)
            except ModeConflict:
                return 409, {**self.snapshot(), 'error': '原生模式已变化，请刷新后重试', 'code': 'plan_conflict'}
            except Exception:
                return 409, {**self.snapshot(), 'error': '原生写入未确认，可能存在写入占用；请刷新核对，未启动或取消任务', 'code': 'plan_write_unconfirmed'}
            # A writer must return its native readback, not echo request fields.
            if not isinstance(result, dict) or result.get('known') is not True or result.get('mode') != target:
                return 503, {**self.snapshot(), 'error': '原生回读未确认目标模式，请刷新核对'}
            state = self.snapshot()
            if not state['known'] or state['mode'] != target:
                return 503, {**state, 'error': '模式写入后持久状态尚未确认，请刷新核对'}
            return 200, {**state, 'changed': True}
        finally:
            self.lock.release()


def handle(handler, path, factory, post=False):
    match = re.fullmatch(r'/threads/([0-9a-f-]{36})/collaboration-mode', path)
    if not match:
        return False
    try:
        control = factory(match[1])
        if post:
            if handler.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                handler.send_json(415, {'error': 'JSON required'})
                return True
            length = int(handler.headers.get('Content-Length', '0'))
            if not 1 <= length <= 2048:
                raise ValueError('Invalid length')
            code, data = control.mutate(json.loads(handler.rfile.read(length)))
        else:
            code, data = 200, control.snapshot()
        handler.send_json(code, data)
    except KeyError:
        handler.send_json(404, {'error': '会话不存在'})
    except PermissionError:
        handler.send_json(403, {'error': '当前会话不允许修改原生计划模式'})
    except (ValueError, TypeError, UnicodeError):
        handler.send_json(400, {'error': '无效的原生计划模式参数'})
    except Exception:
        handler.send_json(503, {'error': '原生计划模式暂不可确认，请刷新核对'})
    return True
