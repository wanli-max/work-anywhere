"""Versioned edits to waiting jobs, without claiming or recreating them."""
import json
import os
import re
import sqlite3
from pathlib import Path
import uuid


class EditError(ValueError):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def snapshot(job, user_text):
    if job is None:
        raise EditError(404, '排队指令不存在或跟踪记录已失效')
    if job.get('status') != 'waiting':
        raise EditError(409, '指令已开始投递、被取消或已移出队列，未修改')
    if job.get('draft_text') is None and any(marker in job.get('input_text', '') for marker in ('[用户上传的图片]', '[用户上传的文件]', '[Work Anywhere 图片附件]')):
        raise EditError(409, '这条旧版附件消息没有独立原文，不能安全编辑')
    return {'job_id': job['id'], 'thread_id': job['thread_id'], 'status': 'waiting',
            'text': user_text(job), 'version': job.get('edit_version', 0),
            'attachments': job.get('attachments', [])}


def candidate(job, payload, user_text):
    current = snapshot(job, user_text)
    if not isinstance(payload, dict):
        raise EditError(400, '无效的编辑内容')
    if payload.get('thread_id') != current['thread_id']:
        raise EditError(409, '目标会话已变化，未修改排队消息')
    if type(payload.get('version')) is not int or payload['version'] != current['version']:
        raise EditError(409, '这条排队消息已在其他页面更新，请核对最新内容后重试')
    text = payload.get('text')
    try:
        invalid = not isinstance(text, str) or len(text.encode('utf-8')) > 32000 or (not text.strip() and not current['attachments'])
    except UnicodeError:
        invalid = True
    if invalid:
        raise EditError(400, '消息正文为空或超过 32000 字节；纯附件消息可保留空正文')
    previous = current['text']
    model_text = job.get('input_text', '')
    if not model_text.startswith(previous):
        raise EditError(409, '这条旧版排队消息不支持安全编辑，请保留草稿并升级桥接')
    # Retain the exact internal attachment adapter suffix; it never enters the public editor.
    return {**job, 'draft_text': text, 'input_text': text + model_text[len(previous):],
            'edit_version': current['version'] + 1}


def atomic_json(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temporary.open('x', encoding='utf-8') as handle:
            handle.write(json.dumps(value, ensure_ascii=False))
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(0o600)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def read_payload(handler):
    if handler.headers.get('Content-Type', '').split(';')[0] != 'application/json':
        raise EditError(415, 'JSON required')
    try:
        length = int(handler.headers.get('Content-Length', '0'))
        if not 1 <= length <= 200000:
            raise ValueError()
        payload = json.loads(handler.rfile.read(length))
        if not isinstance(payload, dict):
            raise ValueError()
        return payload
    except (ValueError, UnicodeError):
        raise EditError(400, '无效的编辑内容或内容过长') from None


def handle(handler, path, edit, post=False):
    match = re.fullmatch(r'/jobs/([0-9a-f]{32})/edit', path)
    if not match:
        return False
    try:
        result = edit(match[1], read_payload(handler) if post else None)
        handler.send_json(200, result)
    except EditError as exc:
        handler.send_json(exc.status, {'error': str(exc)})
    except (OSError, sqlite3.Error):
        handler.send_json(503, {'error': '排队消息保存或读取失败，未确认保存，请保留文字并重试'})
    return True
