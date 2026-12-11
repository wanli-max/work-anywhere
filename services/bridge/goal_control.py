"""Goal mutations with writer feedback and durable, at-most-once kickoff attempts."""
import hashlib
import json
from pathlib import Path
import re
import threading
import time
import uuid
from queue_edit import atomic_json

_LOCKS = {}
_LOCKS_GUARD = threading.Lock()


def revision(goal):
    value = {key: goal.get(key) for key in ('objective', 'status', 'token_budget')} if isinstance(goal, dict) else None
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def parse(payload, clear=False):
    if not isinstance(payload, dict): raise ValueError('无效的目标参数')
    op = payload.get('operation_id', uuid.uuid4().hex)
    if not isinstance(op, str) or not re.fullmatch(r'[0-9a-f]{32}', op): raise ValueError('无效的目标操作标识')
    expected = payload.get('expected_revision')
    if expected is not None and (not isinstance(expected, str) or not re.fullmatch(r'[0-9a-f]{64}', expected)): raise ValueError('无效的目标版本')
    start = payload.get('start', False)
    if type(start) is not bool: raise ValueError('无效的启动选项')
    fields = {}
    if not clear:
        if 'objective' in payload:
            text = payload['objective']
            if not isinstance(text, str) or not text.strip() or len(text) > 4000: raise ValueError('目标描述需为 1-4000 字')
            text.encode('utf-8'); fields['objective'] = text.strip()
        if 'status' in payload:
            status = payload['status']
            if status not in ('active', 'paused', 'blocked', 'complete', 'usageLimited', 'budgetLimited'): raise ValueError('无效的目标状态')
            fields['status'] = status
        if 'token_budget' in payload:
            budget = payload['token_budget']
            if budget in (None, ''): fields['token_budget'] = None
            elif type(budget) is int or (isinstance(budget, str) and budget.isdecimal()):
                budget = int(budget)
                if budget <= 0: raise ValueError('Token 预算必须是正整数')
                fields['token_budget'] = budget
            else: raise ValueError('Token 预算必须是正整数')
        if not fields: raise ValueError('请指定要修改的目标内容或状态')
    model = payload.get('model')
    if model is not None and (not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9._:-]{1,100}', model)): raise ValueError('无效模型')
    return {'id': op, 'expected': expected, 'action': 'clear' if clear else 'set', 'fields': fields, 'start': start and not clear, 'model': model}


class GoalControl:
    def __init__(self, directory, thread_id, reader, runtime, write, clear, starter):
        if not re.fullmatch(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}', thread_id): raise ValueError('无效会话标识')
        self.path = Path(directory) / (thread_id + '.json')
        self.reader, self.runtime, self.write, self.clear, self.starter = reader, runtime, write, clear, starter
        with _LOCKS_GUARD: self.lock = _LOCKS.setdefault(str(self.path.resolve()), threading.Lock())

    def _load(self):
        if not self.path.exists(): return {}
        data = json.loads(self.path.read_text(encoding='utf-8'))
        if not isinstance(data, dict): raise ValueError('目标操作记录损坏，请先核对实际状态')
        return data

    def _save(self, records):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Keep operation identities across restarts; eviction could replay an old kickoff.
        atomic_json(self.path, records)

    def snapshot(self, operation_id=None):
        try:
            raw = self.reader()
            if not isinstance(raw, dict) or 'goal' not in raw or (raw['goal'] is not None and not isinstance(raw['goal'], dict)):
                raise ValueError('Invalid native goal receipt')
            state = {'goal': raw.get('goal'), 'goal_known': True, 'verified': not bool(raw.get('warning')),
                     'goal_source': 'cache' if raw.get('warning') else 'native'}
            if raw.get('warning'): state['warning'] = '原生读取未确认，当前显示缓存目标；请刷新后再操作'
        except Exception:
            state = {'goal': None, 'goal_known': False, 'verified': False, 'goal_source': 'unknown', 'warning': '暂时无法确认原生目标，请刷新后重试'}
        state['control_version'] = 1
        try: state['runtime'] = self.runtime()
        except Exception: state['runtime'] = {'state': 'unknown', 'pending': False}
        state['revision'] = revision(state['goal']) if state['goal_known'] else None
        if operation_id:
            if not re.fullmatch(r'[0-9a-f]{32}', operation_id): raise ValueError('无效的目标操作标识')
            record = self._load().get(operation_id)
            if record:
                state['operation'] = {'id': operation_id, 'phase': record['phase'], 'in_progress': self.lock.locked(),
                                      'code': record.get('code'), 'result': record.get('result')}
        return state

    @staticmethod
    def _matches(request, state):
        if not state.get('verified') or not state.get('goal_known'): return False
        goal = state.get('goal')
        if request['action'] == 'clear': return goal is None
        return isinstance(goal, dict) and all(goal.get(key) == value for key, value in request['fields'].items())

    def mutate(self, payload, clear=False):
        request = parse(payload, clear)
        if not self.lock.acquire(blocking=False):
            return 409, {**self.snapshot(), 'error': '这条会话已有目标操作正在处理，请刷新核对后重试', 'code': 'goal_operation_busy'}
        try:
            records = self._load()
            fingerprint = hashlib.sha256(json.dumps({k: request[k] for k in ('action', 'fields', 'start', 'model')}, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            previous = records.get(request['id'])
            state = self.snapshot()
            def finish(code, data, phase='done'):
                record.update(phase=phase, code=code, result=data)
                records[request['id']] = record
                self._save(records)
                return code, {**data, 'operation': {'id': request['id'], 'phase': phase, 'in_progress': False}}
            if previous:
                if previous['fingerprint'] != fingerprint:
                    return 409, {**state, 'code': 'goal_operation_mismatch', 'error': '操作标识对应的内容已变化，未覆盖原请求'}
                record = previous
                if previous['phase'] == 'done':
                    result = previous['result']
                    return previous['code'], {**result, **state, 'started': False, 'replayed': True,
                        'operation': {'id': request['id'], 'phase': 'done', 'in_progress': False}}
                if self._matches(request, state) or previous['phase'] == 'starting':
                    return finish(200, {**state, 'cleared': request['action'] == 'clear', 'started': False, 'reconciled': True,
                        'needs_start_confirmation': request['start'], 'note': '已回读实际目标；原请求结果曾不确定，未重复启动。请核对状态后再明确选择继续推进。'})
                return finish(503, {**state, 'started': False, 'code': 'goal_operation_uncertain',
                    'error': '原操作结果仍未确认，未重复写入或启动；请刷新核对实际目标，编辑内容已保留'}, 'uncertain')
            record = {'fingerprint': fingerprint, 'at': time.time(), 'phase': 'preparing'}
            runtime = state['runtime']
            if (runtime.get('state') == 'running' or runtime.get('writer_busy')) and runtime.get('controllable') is not True:
                return finish(409, {**state, 'code': 'goal_writer_busy', 'started': False,
                    'error': 'Goal状态与当前回合独立；本会话仍有执行或写入占用。请等待当前回合结束后刷新重试，任务和队列未取消。'})
            if not state['verified']:
                return finish(503, {**state, 'code': 'goal_unverified', 'started': False, 'error': '尚未确认原生目标，请刷新后重试；没有修改或启动任务'})
            if request['expected'] is not None and request['expected'] != state['revision']:
                return finish(409, {**state, 'code': 'goal_revision_conflict', 'started': False, 'error': '目标已在其他页面更新，请核对最新内容；你的编辑已保留'})
            if request['action'] == 'set' and state['goal'] is None and 'objective' not in request['fields']:
                return finish(400, {**state, 'started': False, 'error': '当前没有可恢复的目标，请先创建目标'})
            if not self._matches(request, state):
                record['phase'] = 'writing'; records[request['id']] = record; self._save(records)
                try:
                    result = self.clear() if clear else self.write(request['fields'])
                except Exception as exc:
                    actual = self.snapshot()
                    if 'active writer' in str(exc).lower() or 'thread-store conflict' in str(exc).lower():
                        actual['runtime'] = {**actual['runtime'], 'writer_busy': True}
                        return finish(409, {**actual, 'started': False, 'code': 'goal_writer_busy',
                            'error': '原生接口报告写入冲突，占用来源未确认；已回读可用状态，未额外启动。请先在原生客户端核对该会话；若回合已空闲，可手动切离该会话后回到这里刷新并重试，是否释放需以实际结果为准。任务和队列未取消。'})
                    if self._matches(request, actual):
                        return finish(200, {**actual, 'started': False, 'reconciled': True, 'needs_start_confirmation': request['start'],
                            'note': '原生响应未确认，但回读目标已符合请求；未额外启动，请核对后明确选择继续。'})
                    return finish(503, {**actual, 'started': False, 'code': 'goal_operation_uncertain',
                        'error': '原生操作结果未确认，已回读状态；未重复写入或启动，编辑内容已保留'}, 'uncertain')
                record['phase'] = 'written'; self._save(records)
                actual = self.snapshot()
                if actual['goal_known'] and actual['verified']:
                    state = actual
                    if not self._matches(request, state):
                        return finish(409, {**state, 'started': False, 'code': 'goal_revision_conflict', 'error': '目标在保存后再次变化，未启动；请核对最新内容'})
                else:
                    if not isinstance(result, dict) or (clear and result.get('cleared') is not True) or (not clear and not isinstance(result.get('goal'), dict)):
                        return finish(503, {**actual, 'started': False, 'code': 'goal_operation_uncertain', 'error': '原生回执尚未确认，未启动；请刷新核对'}, 'uncertain')
                    state = {**actual, 'goal': None if clear else result.get('goal'), 'goal_known': True,
                             'verified': True, 'goal_source': 'write_receipt'}
                    state['revision'] = revision(state['goal'])
            if not self._matches(request, state):
                return finish(503, {**state, 'started': False, 'code': 'goal_operation_uncertain', 'error': '原生回执未确认所请求的目标，未启动；请刷新核对'}, 'uncertain')
            data = {**state, 'cleared': clear, 'started': False}
            goal = state.get('goal')
            if request['start'] and goal and goal.get('status') == 'active':
                try: runtime = self.runtime()
                except Exception: runtime = {'state': 'unknown', 'pending': False}
                data['runtime'] = runtime
                if runtime.get('state') == 'running' or runtime.get('pending') or runtime.get('writer_busy'):
                    data['note'] = '目标已保存，当前已有执行或等待任务，未重复启动。'
                elif runtime.get('state') != 'idle':
                    data.update(needs_start_confirmation=True, note='目标已保存，但无法确认当前回合空闲，未启动；请刷新核对。')
                else:
                    record['phase'] = 'starting'; self._save(records)
                    try:
                        started = self.starter(goal, request['model'], request['id'])
                        data.update(started=bool(started), note='已提交推进请求，实际运行状态以同步结果为准。')
                    except Exception:
                        data.update(start_unknown=True, needs_start_confirmation=True,
                                    note='目标已保存，启动结果未确认；未重复发送，请先核对会话实际状态。')
            return finish(200, data)
        finally:
            self.lock.release()


def handle(handler, path, factory, post=False, operation_id=None):
    match = re.fullmatch(r'/threads/([0-9a-f-]{36})/goal(/clear)?', path)
    if not match or (match[2] and not post): return False
    try:
        control = factory(match[1])
        if post:
            if handler.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                handler.send_json(415, {'error': 'JSON required'}); return True
            length = int(handler.headers.get('Content-Length', '0'))
            if not 1 <= length <= 16384: raise ValueError('Invalid length')
            payload = json.loads(handler.rfile.read(length))
            code, data = control.mutate(payload, clear=bool(match[2]))
        else:
            code, data = 200, control.snapshot(operation_id)
        handler.send_json(code, data)
    except KeyError:
        handler.send_json(404, {'error': '会话不存在'})
    except (ValueError, TypeError, UnicodeError):
        handler.send_json(400, {'error': '无效的目标参数或操作记录；请刷新核对实际目标'})
    except Exception:
        handler.send_json(503, {'error': '目标操作暂不可确认，请刷新核对；未重复启动任务'})
    return True
