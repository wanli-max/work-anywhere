"""Explicit complete replies with account-owned, durable and replayable intents."""
import re
import sqlite3
import time
from forward_store import ForwardError, identifier
from forward_reply import reply_operation


def source_message(user, message_id):
    from inbox import STORE_LOCK, _load_inbox
    with STORE_LOCK:
        return next((message for message in _load_inbox(user) if message.get('id') == message_id), None)


def status(user, message_id, forward_store):
    """No bridge RPC, writes or sends while opening/reloading the dialog."""
    message = source_message(user, message_id)
    if not message: return 404, {'error': '消息不存在'}
    action = forward_store.reply_action(user, message_id)
    public = None
    if action:
        public = {key: action.get(key) for key in ('request_id', 'repeat_of', 'state', 'reply_msg_id')}
        public['to'] = action['watch']['reply_to']
        public['job_id'] = action['watch']['job_id']
    return 200, {'action': public, 'agent': message.get('agent') or {}}


def send(user, message_id, *, to_user='', request_id=None, repeat_of=None,
         store, bridge_request_fn, reply_package_fn, forward_store):
    from inbox import _known_users
    from super_agent import _update_inbox_agent_state
    try:
        identifier(request_id)
        if repeat_of is not None and (not isinstance(repeat_of, str) or not re.fullmatch(
                r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', repeat_of)):
            raise ForwardError(400, '再次发送依据无效')
        if reply_package_fn is None or forward_store is None:
            raise ForwardError(501, '完整回复转发尚未就绪，未降级为文字')
        message = source_message(user, message_id)
        if not message: return 404, {'error': '消息不存在'}
        agent = message.get('agent') if isinstance(message.get('agent'), dict) else {}
        target = (to_user or agent.get('reply_to') or message.get('from') or '').strip()
        if not target or target not in _known_users() or target == user:
            raise ForwardError(400, '请选择有效的转发接收用户')
        action = forward_store.reply_action(user, message_id, request_id)
        if action:
            if action['watch']['reply_to'] != target or action['repeat_of'] != repeat_of:
                raise ForwardError(409, '同一回复操作不能更改接收人或再次发送依据')
            watch = action['watch']
        else:
            latest = forward_store.reply_action(user, message_id)
            predecessor = latest['reply_msg_id'] if latest else agent.get('reply_msg_id') if agent.get('reply_status') == 'sent' else None
            if latest and not predecessor:
                raise ForwardError(409, '已有回复操作尚未确认，请核对原操作，不要另建一次发送')
            if predecessor != repeat_of:
                raise ForwardError(409, '回复记录已变化，请核对后明确选择再次发送')
            saved = store.get_latest_watch(user, message_id) or {}
            watch = {**saved, 'id': saved.get('id') or request_id, 'user': user, 'msg_id': message_id,
                'reply_to': target, 'machine_id': saved.get('machine_id') or agent.get('machine_id') or '',
                'thread_id': saved.get('thread_id') or agent.get('thread_id') or '',
                'job_id': saved.get('job_id') or agent.get('job_id') or '',
                'collab_id': saved.get('collab_id') or message.get('collab_id') or '',
                'collab_round': saved.get('collab_round') or message.get('collab_round') or 1,
                'project_name': saved.get('project_name') or agent.get('project_name') or '',
                'thread_title': saved.get('thread_title') or agent.get('thread_title') or '',
                'source_thread_id': saved.get('source_thread_id') or message.get('return_thread_id') or '',
                'source_machine_id': saved.get('source_machine_id') or message.get('return_machine_id') or ''}
        if not watch['machine_id'] or not watch['job_id']:
            raise ForwardError(409, '尚未确认原任务的回复身份，未选择其他轮次代替')
        operation = action['operation_id'] if action else request_id if repeat_of else reply_operation(watch)
        send_options = {'request_id': None if operation == reply_operation(watch) else operation}
        # Recover before source lookup: an accepted package may outlive the
        # source, or its receipt may precede a lost banner/watch acknowledgement.
        delivered = reply_package_fn(watch, [], None, resume_only=True, **send_options)
        if delivered is None:
            resolver = getattr(reply_package_fn, 'machine', None)
            if not callable(resolver): raise ForwardError(501, '回复源授权接口尚未就绪')
            machine = resolver(watch)
            code, job = bridge_request_fn('/jobs/' + watch['job_id'] + '?after=0',
                                         base=machine['base'], token_file=machine['token_file'])
            if code != 200 or not isinstance(job, dict): raise ForwardError(503, '无法核对原任务回复，请保留原操作重试')
            if job.get('id') != watch['job_id']: raise ForwardError(502, '原任务身份未匹配，未读取其他回复')
            if job.get('status') not in ('completed', 'delivered'):
                raise ForwardError(409, '原任务尚未确认完成，未转发其他轮次')
            actual = job.get('thread_id') or watch['thread_id']
            if actual != watch['thread_id']:
                if action: raise ForwardError(409, '已登记回复的来源会话发生变化，未重新选择')
            resolver({**watch, 'thread_id': actual}, job=job)
            watch = {**watch, 'thread_id': actual}
            if not watch['thread_id']: raise ForwardError(409, '原任务尚未确认实际回复会话')
            rows = []
            if not job.get('reply_message_id'):
                code, history = bridge_request_fn('/threads/' + watch['thread_id'] + '?limit=20',
                                                 base=machine['base'], token_file=machine['token_file'])
                if code != 200 or not isinstance(history, dict): raise ForwardError(503, '无法读取原任务回复')
                rows = history.get('messages') or []
            # Serialize competing browser intents before the first send. The
            # automatic and manual first reply share one source/send receipt.
            action = forward_store.begin_reply_action(user, message_id, request_id, watch, repeat_of=repeat_of,
                prior_reply=agent.get('reply_msg_id') if agent.get('reply_status') == 'sent' else None,
                operation_id=operation)
            watch = action['watch']
            delivered = reply_package_fn(watch, rows, job, **send_options)
        elif action is None:
            forward_store.begin_reply_action(user, message_id, request_id, watch, repeat_of=repeat_of,
                prior_reply=agent.get('reply_msg_id') if agent.get('reply_status') == 'sent' else None,
                operation_id=operation)
        text = '\n\n'.join(row.get('text', '') for row in delivered.get('forward_package', {}).get('messages', []))
        now = int(time.time())
        patch = {'reply_status': 'sent', 'reply_to': target, 'reply_msg_id': delivered['id'],
            'reply_request_id': request_id, 'reply_preview': re.sub(r'\s+', ' ', text).strip()[:160],
            'reply_at': now, 'reply_error': '', 'updated_at': now}
        latest = forward_store.reply_action(user, message_id)
        # Replaying an older accepted intent must not rewind a newer reply or
        # cancel a replacement task's watch for the same original inbox item.
        if latest and latest['request_id'] == request_id:
            store.update_watch(watch['id'], status='cancelled')
            _update_inbox_agent_state(user, message_id, patch, merge=True,
                expected_binding={'job_id': watch['job_id'], 'machine_id': watch['machine_id']})
        current = source_message(user, message_id) or {}
        return 200, {'ok': True, 'reply_msg_id': delivered['id'], 'request_id': request_id,
                     'deleted': bool(delivered.get('deleted')), 'agent': current.get('agent') or agent}
    except ForwardError as error:
        return error.status, {'error': str(error), 'request_id': request_id, 'issues': error.issues}
    except (OSError, sqlite3.Error):
        return 503, {'error': '回复操作暂未确认，请核对原操作后重试', 'request_id': request_id}
