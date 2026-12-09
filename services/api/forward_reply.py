"""Bounded final-reply selection and durable recipient-owned automatic replies."""
import hashlib
import uuid
from forward_dispatch import account_context
from forward_prepare import prepare
from forward_store import ForwardError


def _candidate(row):
    return (row.get('role') == 'assistant' and isinstance(row.get('id'), str) and bool(row['id'])
            and (isinstance(row.get('text'), str) and bool(row['text'].strip()) or bool(row.get('attachments'))))


def _final(rows):
    candidates = [row for row in rows if _candidate(row)]
    finals = [row for row in candidates if row.get('phase') == 'final_answer']
    if finals: return finals[-1]
    # Older transcripts can omit phase; explicit commentary is never an answer.
    unphased = [row for row in candidates if not row.get('phase')]
    if len(unphased) == 1: return unphased[0]
    raise ForwardError(409, '尚未确认此任务的最终回复消息，请保留原消息后重试')


def select_message(messages, watch, job=None, *, confirmed_export=False):
    rows = [row for row in (messages or []) if isinstance(row, dict)]
    job = job or {}
    if job.get('reply_identity_pending') is True:
        raise ForwardError(409, '尚未确认此任务的原生最终回复，未根据其他消息猜测')
    export_error = job.get('reply_export_error')
    if isinstance(export_error, dict) and export_error.get('status') in (409, 410, 413):
        raise ForwardError(export_error['status'], '最终回复正文过长或完整性未确认，未转发截断内容')
    explicit = job.get('assistant_message_id') or job.get('reply_message_id')
    if explicit:
        matches = [row for row in rows if row.get('id') == explicit and _candidate(row)]
        if len(matches) == 1: return _final(matches)
        # Only the authenticated executor's completed-task identity can select
        # an off-page reply. Its actual content/role still must be returned by
        # the scoped source export, never by a final_message/body fallback.
        if (confirmed_export and explicit == job.get('reply_message_id')
                and job.get('status') in ('completed', 'delivered')
                and isinstance(explicit, str) and 1 <= len(explicit) <= 256
                and not any(ord(char) < 32 for char in explicit)
                and not any(row.get('id') == explicit for row in rows)):
            return {'id': explicit}
        raise ForwardError(409, '任务回复尚未出现在可导出的历史中，请稍后重试')
    turn = job.get('reply_turn_id') or job.get('current_turn_id')
    if turn:
        matches = [row for row in rows if row.get('turn_id') == turn or str(row.get('id', '')).startswith(str(turn) + ':')]
        if matches: return _final(matches)
    job_id = watch.get('job_id') or ''
    anchors = {job_id + ':user', 'local:' + job_id} if job_id else set()
    if job_id:
        try: anchors.add(str(uuid.UUID(job_id)))
        except ValueError: pass
    positions = [i for i, row in enumerate(rows) if row.get('role') == 'user' and row.get('id') in anchors]
    # A truncated page can contain a later, identical prompt while omitting the
    # original. Text uniqueness on this page is not proof of task identity.
    if len(positions) != 1:
        raise ForwardError(409, '无法唯一确认回复对应的原消息，未猜测或转发其他轮次')
    start = positions[0] + 1
    end = next((i for i in range(start, len(rows)) if rows[i].get('role') == 'user'), len(rows))
    return _final(rows[start:end])


def reply_operation(watch, request_id=None):
    if request_id is not None: return request_id
    return hashlib.sha256(('automatic-reply\0' + watch['user'] + '\0' + watch['msg_id'] + '\0'
        + watch['reply_to'] + '\0' + (watch.get('job_id') or watch['id'])).encode()).hexdigest()[:32]


def send_reply(handler_type, watch, messages, job=None, *, store, eligible, request_id=None, resume_only=False):
    user, recipient = watch['user'], watch['reply_to']
    operation = reply_operation(watch, request_id)
    source = ' · '.join(str(watch.get(key) or '') for key in ('project_name', 'thread_title')).strip(' ·') or 'Super Agent'
    metadata = {'auto_reply': True, 'reply_to_msg_id': watch['msg_id'],
                'collab_id': watch.get('collab_id') or str(uuid.uuid5(uuid.NAMESPACE_URL, 'reply:' + user + ':' + watch['msg_id'])),
                'collab_round': max(1, int(watch.get('collab_round') or 1)) + 1,
                'return_thread_id': watch.get('source_thread_id') or '', 'return_machine_id': watch.get('source_machine_id') or ''}
    note = ('Super Agent 完成后自动转发 · 第 %d 轮（%s）' % (metadata['collab_round'], source))[:500]
    context = {'to': recipient, 'metadata': metadata, 'note': note,
               'machine': watch['machine_id'], 'thread': watch['thread_id'], 'job': watch.get('job_id') or ''}
    selection = store.reply_selection(user, operation, context, allow_saved_thread=True)
    sent = store.sent_message(user, operation)
    if sent:
        if selection is None: raise ForwardError(503, '已交付回复的关联记录暂不可用，未重新发送')
        store.clear_sent_reply_staging(user, operation)
        return {**sent, 'source_thread_id': selection['source_thread_id']}
    if selection is None and resume_only: return None
    if selection is None:
        chosen = select_message(messages, watch, job, confirmed_export=True)
        selection = store.reply_selection(user, operation, context, {'source_machine_id': watch['machine_id'],
            'source_thread_id': watch['thread_id'], 'message_ids': [chosen['id']]}, allow_saved_thread=True)
    try:
        draft = prepare(account_context(handler_type, user), {'request_id': operation, **selection}, store)
        exported = draft.get('package', {}).get('messages', [])
        if len(exported) != 1 or exported[0].get('role') != 'assistant':
            store.clear_failed_reply_staging(user, operation)
            raise ForwardError(409, '源消息不是已确认的助手回复，未转发其他角色内容')
        if draft['package'].get('issues'):
            store.clear_failed_reply_staging(user, operation)
            raise ForwardError(422, '回复中有不可用附件，请在原会话确认后重试；未仅转发正文', draft['package']['issues'])
        message, _ = store.send_draft(user, recipient, operation, draft['id'], note=note, eligible=eligible, automation=metadata)
    except (ForwardError, OSError):
        # A parallel sender may have committed and removed the preview. Resolve
        # only this bound operation's receipt, never construct another reply.
        message = store.sent_message(user, operation)
        if message is None: raise
    store.clear_sent_reply_staging(user, operation)
    return message


class ReplySender:
    def __init__(self, handler_type):
        self.handler_type = handler_type

    def machine(self, watch, *, job=None):
        if job is not None and (job.get('id') != watch.get('job_id') or job.get('thread_id') != watch.get('thread_id')):
            raise ForwardError(403, '原任务回复身份不匹配')
        context = account_context(self.handler_type, watch['user'])
        machine, _, error = context.machine_target(watch['machine_id'])
        if error: raise ForwardError(error[0], '回复源机器已不可用')
        share = machine.get('shared_share')
        if share and watch.get('job_id') and not context.team_store.owns_job(watch['user'], share['id'], watch['job_id']):
            raise ForwardError(403, '无权读取回复源任务')
        from inbox import _forward_store
        from forward_dispatch import reply_route
        reply_route(context, watch, _forward_store(), machine)
        if share and job is not None:
            bound = context.team_store.job_thread(watch['user'], share['id'], watch['job_id'])
            if bound != watch.get('thread_id'):
                if bound: raise ForwardError(403, '原任务已绑定其他回复会话')
                from forward_dispatch import confirm_shared_creation
                machine = confirm_shared_creation(context, watch, job, _forward_store())
        if watch.get('thread_id'):
            denied = context._check_shared_thread(machine, watch['thread_id'])
            if denied: raise ForwardError(denied[0], '无权读取回复源会话')
        return machine

    def __call__(self, watch, messages, job=None, **kwargs):
        from inbox import _forward_store, _known_users, _load_inbox, STORE_LOCK
        store = _forward_store()
        if kwargs.get('request_id') is None and store.receipt(watch['user'], reply_operation(watch)) is None:
            # Old send-then-mark watchers had no atomic receipt. A surviving old
            # reply is evidence of prior delivery, not permission to send again.
            with STORE_LOCK:
                legacy = any(message.get('auto_reply') and not message.get('_forward_store')
                    and message.get('from') == watch['user'] and message.get('reply_to_msg_id') == watch['msg_id']
                    and message.get('collab_round') == max(1, int(watch.get('collab_round') or 1)) + 1
                    for message in _load_inbox(watch['reply_to']))
            if legacy: raise ForwardError(428, '已有旧版回复记录但缺少完整附件回执，未自动重复发送；请确认后手动转发')
        return send_reply(self.handler_type, watch, messages, job, store=store,
                          eligible=set(_known_users()) - {watch['user']}, **kwargs)


def reply_sender(handler_type):
    return ReplySender(handler_type)
