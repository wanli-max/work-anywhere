"""Current-turn interruption protocol; never a queue deletion or Goal status operation."""
import json
import re
import sqlite3


class TurnError(ValueError):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def target(payload):
    if not isinstance(payload, dict):
        raise TurnError(400, '缺少当前任务和轮次标识')
    job, turn = payload.get('job_id'), payload.get('turn_id')
    if not isinstance(job, str) or not re.fullmatch(r'[0-9a-f]{32}', job) or not isinstance(turn, str) or not 1 <= len(turn) <= 256 or any(ord(c) < 32 for c in turn):
        raise TurnError(400, '当前任务或轮次标识无效，请刷新状态')
    try:
        turn.encode('utf-8')
    except UnicodeError:
        raise TurnError(400, '当前轮次标识编码无效') from None
    return job, turn


def result(job, turn, status='interrupt_requested'):
    return {'job_id': job, 'turn_id': turn, 'status': status, 'queue_preserved': True}


def handle(handler, path, interrupt):
    match = re.fullmatch(r'/threads/([0-9a-f-]{36})/interrupt', path)
    if not match:
        return False
    try:
        if handler.headers.get('Content-Type', '').split(';')[0] != 'application/json':
            raise TurnError(415, 'JSON required')
        try:
            length = int(handler.headers.get('Content-Length', '0'))
            if not 1 <= length <= 4096:
                raise ValueError()
            payload = json.loads(handler.rfile.read(length))
        except (ValueError, UnicodeError):
            raise TurnError(400, '无效的当前轮次请求') from None
        target(payload)
        handler.send_json(200, interrupt(match[1], payload))
    except TurnError as exc:
        handler.send_json(exc.status, {'error': str(exc)})
    except (OSError, sqlite3.Error):
        handler.send_json(503, {'error': '暂时无法确认中断请求，请等待状态同步；队列未取消'})
    return True
