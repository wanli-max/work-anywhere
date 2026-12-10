"""Native collaboration-mode reads and changes. Never starts a model turn.

Rollout reads are passive and accept only native state/settings records. The
caller must authorize the thread and supply its native id/profile/path.
"""
import hashlib
import json
import os
from pathlib import Path
import uuid
import codex_native

MAX_RECORD = 2 * 1024 * 1024
MAX_TAIL = 8 * 1024 * 1024

class ModeConflict(RuntimeError):
    pass


def normalize(raw):
    if not isinstance(raw, dict) or raw.get('mode') not in ('plan', 'default'):
        raise ValueError('原生计划模式状态未确认')
    settings = raw.get('settings')
    if not isinstance(settings, dict) or not isinstance(settings.get('model'), str) or not settings['model']:
        raise ValueError('原生计划模式模型未确认')
    effort, instructions = settings.get('reasoning_effort'), settings.get('developer_instructions')
    if effort is not None and not isinstance(effort, str):
        raise ValueError('原生推理设置未确认')
    if instructions is not None and not isinstance(instructions, str):
        raise ValueError('原生模式指令未确认')
    return {'mode': raw['mode'], 'settings': {'model': settings['model'],
            'reasoning_effort': effort, 'developer_instructions': instructions}}


def public(raw):
    value = normalize(raw)
    revision = hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    return {'known': True, 'mode': value['mode'], 'model': value['settings']['model'],
            'reasoning_effort': value['settings']['reasoning_effort'], 'revision': revision}


def unknown(reason):
    return {'known': False, 'mode': None, 'revision': None, 'reason': reason}


def canonical(path):
    value = str(Path(path).resolve())
    if os.name == 'nt':
        if value[:8].upper() == '\\\\?\\UNC\\':
            value = '\\\\' + value[8:]
        elif value.startswith('\\\\?\\') and len(value) > 6 and value[4].isascii() and value[4].isalpha() and value[5:7] == ':\\':
            value = value[4:]
    return Path(value)


def read_mode(path, thread_id, codex_home):
    """Read only a bounded tail; absence/corruption is unknown, never Default."""
    try:
        wanted = str(uuid.UUID(thread_id))
        target, home = canonical(path), canonical(codex_home)
        if not target.is_relative_to(home) or not target.is_file():
            return unknown('没有已确认来源的原生模式记录')
        before = target.stat()
        with target.open('rb') as file:
            header = file.readline(MAX_RECORD + 1)
            if len(header) > MAX_RECORD:
                return unknown('原生会话元数据过大，未读取')
            meta = json.loads(header)
            if meta.get('type') != 'session_meta' or str(uuid.UUID(meta.get('payload', {}).get('id', ''))) != wanted:
                return unknown('原生会话来源不匹配')
            offset = max(0, before.st_size - MAX_TAIL)
            file.seek(offset)
            if offset:
                file.readline(MAX_RECORD + 1)
            data = file.read(MAX_TAIL + 1)
        after = target.stat()
        if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns) or not data.endswith(b'\n'):
            return unknown('原生记录正在更新，请刷新确认')
        latest = None
        for line in data.splitlines():
            if not line.strip():
                continue
            if len(line) > MAX_RECORD:
                return unknown('记录过大，无法确认最新模式')
            record = json.loads(line)
            payload = record.get('payload') or {}
            if not isinstance(payload, dict):
                continue
            if record.get('type') == 'session_meta':
                if str(uuid.UUID(payload.get('id', ''))) != wanted:
                    return unknown('原生会话来源不匹配')
            elif record.get('type') == 'world_state':
                state = payload.get('state')
                if not isinstance(state, dict):
                    return unknown('原生状态快照不完整')
                if 'collaboration_mode' in state:
                    latest = ('world', state['collaboration_mode'])
            elif record.get('type') == 'event_msg' and payload.get('type') == 'thread_settings_applied':
                settings = payload.get('thread_settings')
                if not isinstance(settings, dict):
                    return unknown('原生线程设置记录不完整')
                if 'collaboration_mode' not in settings:
                    return unknown('原生线程模式记录不完整')
                latest = ('settings', settings['collaboration_mode'])
            elif record.get('type') == 'turn_context' and 'collaboration_mode' in payload:
                latest = ('settings', payload['collaboration_mode'])
        if latest is None:
            return unknown('尚未找到原生模式状态')
        source, raw = latest
        if source == 'world' and isinstance(raw, dict) and 'settings' not in raw:
            if raw.get('mode') not in ('plan', 'default'):
                return unknown('原生模式值未确认')
            # world_state stores effective mode/instructions, not the configured
            # collaboration Settings object. Do not invent a matching CAS revision.
            return {'known': True, 'mode': raw['mode'], 'model': raw.get('model') if isinstance(raw.get('model'), str) else None,
                    'reasoning_effort': None, 'revision': None, 'source': 'world_state'}
        return public(raw)
    except (OSError, ValueError, TypeError, AttributeError, UnicodeError):
        return unknown('原生模式记录不可读取或格式未确认')


def set_mode(binary, thread_id, requested, *, expected_revision=None, expected_mode=None):
    """Resume/read, update, and read back in one serialized native connection.

This primitive does not authorize a request. A bridge controller must check
thread ownership, provider, busy state and the user's explicit mode action.
"""
    if requested not in ('plan', 'default'):
        raise ValueError('无效的原生计划模式')
    if expected_mode is not None and expected_mode not in ('plan', 'default'):
        raise ValueError('无效的预期原生计划模式')
    native_id = str(uuid.UUID(thread_id))
    def prepare(results):
        response, error = results[0]
        if error:
            raise error
        current = normalize((response or {}).get('collaborationMode'))
        state = public(current)
        if expected_mode is not None and current['mode'] != expected_mode and current['mode'] != requested:
            raise ModeConflict('原生模式已在其他位置变化，请刷新后重试')
        if expected_revision and expected_revision != state['revision'] and current['mode'] != requested:
            raise ModeConflict('原生模式已在其他位置变化，请刷新后重试')
        if current['mode'] != requested:
            current['mode'] = requested
            current['settings']['developer_instructions'] = None  # native built-in instructions for the selected mode
        return {'threadId': native_id, 'collaborationMode': current}
    results = codex_native.rpc_batch(binary, [
        ('thread/resume', {'threadId': native_id}),
        ('thread/settings/update', prepare),
        ('thread/resume', {'threadId': native_id}),
    ], timeout=20)
    if len(results) != 3:
        raise RuntimeError('原生模式操作结果未确认，请回读后重试')
    for response, error in results:
        if error:
            raise error
    state = public((results[-1][0] or {}).get('collaborationMode'))
    if state['mode'] != requested:
        raise RuntimeError('原生接口未确认模式已生效，请刷新核对')
    return state
