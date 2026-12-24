"""Recipient-authorized, stable forwarding from owned copies to a bound target bridge."""
import base64
import hashlib
import http.client
import json
import re
import time
import urllib.error
import urllib.request
import zlib
from forward_prepare import _read, _urlopen
from forward_store import ForwardError, MAX_BYTES, fingerprint, identifier
from team_share import effective_project_name, is_exclusive_guest_sandbox_project, is_guest_sandbox_project, virtual_team_project_id

UUID = re.compile(r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')


def account_context(handler_type, user):
    """Resolve one account without retaining an HTTP request or another login's headers."""
    from types import MethodType, SimpleNamespace
    def workspace():
        entry = handler_type.lookup_workspace(user)
        if entry is None: raise DispatchError(403, '账号已不可用')
        return user, entry
    context = SimpleNamespace(workspace=workspace, lookup_workspace=handler_type.lookup_workspace,
                              team_store=handler_type.team_store, machine_names=handler_type.machine_names, path='/')
    for name in ('own_machines', 'shared_machines', 'machines', 'machine_target', 'machine_list', '_check_shared_thread'):
        setattr(context, name, MethodType(getattr(handler_type, name), context))
    return context


def package_dispatcher(handler_type):
    def send(user, msg, target=None, kind=None):
        from inbox import _forward_store
        return automatic(account_context(handler_type, user), msg['id'], target, kind, _forward_store())
    return send


class DispatchError(ForwardError):
    def __init__(self, status, message, *, uncertain=False, retryable=False):
        super().__init__(status, message)
        self.uncertain = uncertain
        self.retryable = retryable


class Route:
    def __init__(self, machine):
        self.base = machine['base']
        self.token = machine['token_file'].read_text(encoding='ascii').strip()
        self.binding = hashlib.sha256((self.base + '\0' + self.token).encode()).hexdigest()

    def request(self, path, packet=None, *, limit=65536):
        headers = {'X-Voiceide-Bridge-Token': self.token, 'Accept-Encoding': 'gzip', 'Cache-Control': 'no-cache'}
        if packet is not None: headers['Content-Type'] = 'application/json'
        request = urllib.request.Request(self.base + path, data=packet, headers=headers)
        try:
            try: response = _urlopen(request, timeout=25)
            except urllib.error.HTTPError as error: response = error
            with response: return response.status, _read(response, limit)
        except (ForwardError, ValueError, zlib.error):
            raise DispatchError(502, '目标桥接响应格式或大小无效，尚未确认交付', uncertain=packet is not None) from None
        except (OSError, urllib.error.URLError, http.client.HTTPException):
            raise DispatchError(503, '目标机器暂未连接，尚未确认交付', uncertain=packet is not None) from None

    def capabilities(self):
        code, result = self.request('/forward-deliveries')
        cap = result.get('forward_delivery')
        if code == 404 or (code == 200 and not isinstance(cap, dict)):
            raise DispatchError(501, '目标桥接尚不支持完整附件续投，请更新桥接；未降级为文字')
        if code != 200: raise DispatchError(code, result.get('error') or '无法核对目标桥接能力')
        if (type(cap.get('version')) is not int or cap['version'] != 1 or cap.get('message_context') is not True
                or cap.get('max_attachment_bytes') != MAX_BYTES):
            raise DispatchError(501, '目标桥接不支持本次完整消息包协议，请更新后重试')
        try: return identifier(cap.get('instance_id'))
        except ForwardError: raise DispatchError(502, '目标交付身份未确认') from None


def selection(message_id, body):
    if not isinstance(body, dict) or set(body) - {'request_id', 'target_machine_id', 'target', 'model', 'repeat_of'}:
        raise DispatchError(400, '续投参数无效，文件只能从收到的副本读取')
    operation = identifier(body.get('request_id'))
    machine, target, model = body.get('target_machine_id'), body.get('target'), body.get('model')
    if not isinstance(message_id, str) or not UUID.fullmatch(message_id): raise DispatchError(400, '收到的消息标识无效')
    if not isinstance(machine, str) or not machine or len(machine) > 128 or any(ord(c) < 32 for c in machine):
        raise DispatchError(400, '请明确选择目标机器')
    if not isinstance(target, dict) or target.get('kind') not in ('thread', 'project', 'quick'): raise DispatchError(400, '请选择目标会话或项目')
    key = {'thread': 'thread_id', 'project': 'project_id', 'quick': 'provider'}[target['kind']]
    if set(target) != {'kind', key}: raise DispatchError(400, '目标参数无效')
    value = target[key]
    if key == 'provider':
        if value not in ('claude', 'codex', 'gemini'): raise DispatchError(400, '目标工具无效')
    elif not isinstance(value, str) or not UUID.fullmatch(value): raise DispatchError(400, '目标标识无效')
    if model is not None and (not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9._:-]{1,100}', model)):
        raise DispatchError(400, '目标模型无效')
    wanted = {'message_id': message_id, 'machine_id': machine, 'target': target, 'model': model}
    if 'repeat_of' in body: wanted['repeat_of'] = identifier(body['repeat_of'])
    return operation, wanted


def authorized_target(handler, machine, target, route):
    share, user = machine.get('shared_share'), handler.workspace()[0]
    if not share: return dict(target), target.get('provider')
    if target['kind'] == 'thread':
        denied = handler._check_shared_thread(machine, target['thread_id'])
        if denied: raise DispatchError(denied[0], denied[1].get('error', '无权访问目标会话'))
        provider = handler.team_store.thread_provider(user, share['id'], target['thread_id'])
        if provider not in share['providers']:
            raise DispatchError(403, '目标会话工具已不在共享授权范围内')
        return dict(target), provider
    if target['kind'] == 'quick':
        if target['provider'] not in share['providers']: raise DispatchError(403, '该工具未在共享授权范围内')
        return dict(target), target['provider']
    code, data = route.request('/projects', limit=32 * 1024 * 1024)
    if code != 200: raise DispatchError(code, '无法核对共享项目权限，未交付附件')
    projects = data.get('projects') or []; default = data.get('provider') or 'codex'
    default = 'codex' if default == 'multi' else default
    sandbox = effective_project_name(share, user)
    virtual = next((provider for provider in share['providers'] if virtual_team_project_id(share['id'], provider) == target['project_id']), None)
    if virtual:
        found = next((project for project in projects if isinstance(project, dict) and project.get('name') == sandbox
                      and (project.get('provider') or default) == virtual), None)
        return ({'kind': 'project', 'project_id': found['id']} if found and found.get('id')
                else {'kind': 'quick', 'provider': virtual}), virtual
    found = next((project for project in projects if isinstance(project, dict) and project.get('id') == target['project_id']), None)
    provider = (found or {}).get('provider') or default
    if not found or provider not in share['providers'] or not is_exclusive_guest_sandbox_project(found.get('name', ''), sandbox, user, share['host_user']):
        raise DispatchError(403, '只能向团队共享工作区内的新会话交付附件')
    return dict(target), provider


def build_packet(message, assets, delivery_id, target, instance, model=None):
    package = message['forward_package']; images, files, expected = [], [], []
    remap = {meta['id']: hashlib.sha256((delivery_id + '\0' + meta['id']).encode()).hexdigest()[:32] for meta, _ in assets}
    for metadata, raw in assets:
        aid = remap[metadata['id']]; expected.append({**metadata, 'id': aid})
        item = {'id': aid, 'name': metadata['name'], 'type': metadata['mime_type'],
                'data': 'data:' + metadata['mime_type'] + ';base64,' + base64.b64encode(raw).decode('ascii')}
        (images if metadata['kind'] == 'image' else files).append(item)
    text = '【来自 ' + message['from'] + ' 的转发】\n' + (message.get('note', '') + '\n\n' if message.get('note') else '') + message['text']
    if package.get('omitted_count'): text += '\n\n（发送者已明确不携带部分原文附件；未列出的附件没有随此包交付。）'
    if len(text.encode('utf-8')) > 32000: raise DispatchError(413, '完整转发正文超过目标单轮长度限制，请减少所选消息')
    context = {'messages': [{'id': row['id'], 'role': row['role'], 'attachments': [remap[aid] for aid in row.get('attachments', [])],
                            'links': [{'href': link['href'], 'attachment_id': remap[link['attachment_id']]} for link in row.get('links', [])]}
                            for row in package['messages']]}
    if message.get('auto_reply') is True and all(row['role'] == 'assistant' for row in package['messages']):
        context['source'] = {'kind': 'agent_report', 'sender': message['from']}
    turn = {'text': text, 'images': images, 'files': files, 'forward_context': context}
    if model is not None: turn['model'] = model
    packet = {'version': 1, 'instance_id': instance, 'target': target, 'turn': turn}
    return json.dumps(packet, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8'), expected


def public(attempt, *, replayed=False):
    return {'ok': True, **(attempt['result'] or {}), 'request_id': attempt['request_id'],
            'machine_id': attempt['target']['machine_id'], 'delivery_state': 'accepted', 'replayed': replayed}


def bound_target(handler, attempt):
    record = attempt['target']; machine, _, error = handler.machine_target(record['machine_id'])
    if error: raise DispatchError(error[0], error[1].get('error', '目标机器不可用'), uncertain=True)
    route = Route(machine)
    if route.binding != attempt['route_binding']: raise DispatchError(409, '目标连接身份已变化，未向另一连接重新交付', uncertain=True)
    instance = route.capabilities()
    if instance != record['instance_id']: raise DispatchError(409, '目标设备已更换或重装，未重复交付', uncertain=True)
    resolved, _ = authorized_target(handler, machine, record['logical'], route)
    if resolved != record['resolved']: raise DispatchError(409, '共享目标已变化，未改投另一项目', uncertain=True)
    return machine, route


def accepted(handler, store, attempt, machine, result):
    if result.get('instance_id') != attempt['target']['instance_id'] or result.get('job_id') != attempt['delivery_id']:
        raise DispatchError(502, '目标尚未确认同一交付任务，未重新生成任务', uncertain=True)
    tid = result.get('thread_id')
    logical = attempt['target']['resolved']
    if logical['kind'] == 'thread' and tid != logical['thread_id']:
        raise DispatchError(502, '目标确认的会话不一致', uncertain=True)
    if tid is not None and (not isinstance(tid, str) or not UUID.fullmatch(tid)):
        raise DispatchError(502, '目标确认的会话标识无效', uncertain=True)
    attachments = result.get('attachments')
    if not isinstance(attachments, list) or len(attachments) != len(attempt['expected']):
        raise DispatchError(502, '目标未确认完整附件清单，未仅报告正文成功', uncertain=True)
    expected = {meta['id']: meta for meta in attempt['expected']}; seen = set()
    for meta in attachments:
        if not isinstance(meta, dict) or meta.get('id') in seen or meta.get('id') not in expected:
            raise DispatchError(502, '目标附件身份未确认', uncertain=True)
        seen.add(meta['id'])
        if any(meta.get(key) != expected[meta['id']].get(key) for key in ('name', 'kind', 'size', 'mime_type', 'sha256')):
            raise DispatchError(502, '目标附件字节或名称未确认', uncertain=True)
    share = machine.get('shared_share')
    if share:
        user, provider = handler.workspace()[0], attempt['target'].get('provider')
        try:
            handler.team_store.record_forward_delivery(attempt['delivery_id'], share, tid, provider, user,
                creating=logical['kind'] != 'thread')
        except PermissionError:
            raise DispatchError(403, '共享会话或任务归属不一致，未授予其他会话权限', uncertain=True) from None
        except ValueError:
            raise DispatchError(409, '共享任务已有不同会话记录，未改绑', uncertain=True) from None
    clean = {key: result[key] for key in ('job_id', 'thread_id', 'status', 'attachments', 'attachment_schema') if key in result}
    clean['attachments'] = [{**expected[meta['id']], **({'delivery': 'file_tool'} if meta.get('delivery') == 'file_tool' else {})}
                            for meta in attachments]
    saved = store.finish_dispatch(handler.workspace()[0], attempt['request_id'], 'accepted', result=clean, code=202)
    if tid and logical['kind'] != 'thread' and saved['result'].get('thread_id') is None:
        store.confirm_dispatch_thread(handler.workspace()[0], attempt['request_id'], tid)
        saved = store.dispatch_attempt(handler.workspace()[0], attempt['request_id'])
    return public(saved, replayed=result.get('replayed', False))


def reply_route(handler, watch, store, machine):
    """Validate a known package source before any native job/history read."""
    ident = watch.get('job_id')
    if not isinstance(ident, str) or not re.fullmatch(r'[0-9a-f]{32}', ident): return None
    attempt = store.delivery_attempt(handler.workspace()[0], watch['job_id'])
    if attempt is None: return None  # Ordinary legacy jobs retain their existing ACL.
    if attempt['state'] != 'accepted' or attempt['target']['machine_id'] != watch['machine_id']:
        raise DispatchError(403, '原回复任务尚未确认属于此设备')
    share = machine.get('shared_share')
    if share:
        provider = attempt['target'].get('provider')
        tid = (attempt['result'] or {}).get('thread_id') or attempt['target']['resolved'].get('thread_id')
        if provider is None and tid:
            provider = handler.team_store.thread_provider(handler.workspace()[0], share['id'], tid)
        if provider not in share['providers']:
            raise DispatchError(403, '原回复工具已不在共享授权内')
    route = Route(machine)
    if route.binding != attempt['route_binding'] or route.capabilities() != attempt['target']['instance_id']:
        raise DispatchError(409, '原回复设备身份已变化，未读取另一设备任务')
    return route


def confirm_shared_creation(handler, watch, job, store):
    """A /jobs ID alone never grants thread access; recheck its bound private receipt."""
    user = handler.workspace()[0]
    ident, thread_id = watch.get('job_id'), watch.get('thread_id')
    if job.get('id') != ident or job.get('thread_id') != thread_id:
        raise DispatchError(403, '原任务和实际会话身份不匹配')
    attempt = store.delivery_attempt(user, ident)
    if (not attempt or attempt['state'] != 'accepted' or attempt['target']['machine_id'] != watch['machine_id']
            or attempt['target']['resolved']['kind'] == 'thread'
            or attempt['result'].get('thread_id') not in (None, thread_id)):
        raise DispatchError(403, '没有此创建任务的已受理记录，未授予会话权限')
    machine, _, error = handler.machine_target(watch['machine_id'])
    if error: raise DispatchError(error[0], '共享创建任务已不可用')
    share = machine.get('shared_share')
    if not share or attempt['target'].get('provider') not in share['providers']:
        raise DispatchError(403, '创建任务工具已不在共享授权内')
    if not handler.team_store.owns_job(user, share['id'], ident):
        raise DispatchError(403, '创建任务不属于当前共享用户')
    route = Route(machine)
    if route.binding != attempt['route_binding'] or route.capabilities() != attempt['target']['instance_id']:
        raise DispatchError(409, '创建任务设备身份已变化，未读取另一设备会话')
    code, receipt = route.request('/forward-deliveries/' + ident)
    if code not in (200, 202):
        raise DispatchError(code, '创建任务尚未确认原交付回执', retryable=code == 409 or code >= 500)
    if not receipt.get('thread_id'):
        raise DispatchError(409, '创建任务尚未持久确认同一实际会话', retryable=True)
    if receipt['thread_id'] != thread_id:
        raise DispatchError(403, '创建任务回执与实际会话不一致，未授予其他会话权限')
    accepted(handler, store, attempt, machine, receipt)
    return machine


def execute(handler, store, attempt, *, post=False):
    user, operation = handler.workspace()[0], attempt['request_id']
    if attempt['state'] == 'accepted': return public(attempt, replayed=True)
    try:
        try: machine, route = bound_target(handler, attempt)
        except DispatchError as error:
            error.uncertain = True
            raise
        path = '/forward-deliveries/' + attempt['delivery_id']
        code, result = route.request(path)
        if result.get('instance_id') != attempt['target']['instance_id']:
            raise DispatchError(409, '目标回执的设备身份未确认，未向另一设备投递', uncertain=True)
        if code in (200, 202): return accepted(handler, store, attempt, machine, result)
        state = result.get('delivery_state')
        if not post or state not in ('absent', 'rejected'):
            raise DispatchError(code if code != 404 else 409, result.get('error') or '目标尚未确认交付',
                                uncertain=state != 'rejected')
        packet = None
        if post:
            if attempt['expires'] <= time.time(): raise DispatchError(410, '待交付副本已过期；请先核对目标回执，再重新准备', uncertain=state != 'rejected')
            snapshot = store.dispatch_attempt(user, operation, packet=True)
            packet = snapshot.get('packet') if snapshot else None
            if packet is None: raise DispatchError(410, '收到的消息已删除或待交付副本已清理，未重新发送', uncertain=state != 'rejected')
            if hashlib.sha256(packet).hexdigest() != attempt['target'].get('packet_sha256'):
                raise DispatchError(409, '待交付副本校验失败，未改变目标或仅发送正文', uncertain=True)
        code, result = route.request(path, packet)
        if code in (200, 202): return accepted(handler, store, attempt, machine, result)
        uncertain = result.get('delivery_state') != 'rejected' or result.get('instance_id') != attempt['target']['instance_id']
        raise DispatchError(code if code != 404 or post else 409, result.get('error') or '目标尚未确认交付', uncertain=uncertain)
    except DispatchError as error:
        saved = store.finish_dispatch(user, operation, 'uncertain' if error.uncertain else 'rejected', error=str(error), code=error.status)
        if saved['state'] == 'accepted': return public(saved, replayed=True)
        raise


def dispatch(handler, body, message_id, store, *, origin='manual', agent_target=None):
    operation, wanted = selection(message_id, body); user = handler.workspace()[0]
    prior = store.dispatch_attempt(user, operation)
    if prior:
        if prior['fingerprint'] != fingerprint(wanted): raise DispatchError(409, '同一续投操作不能更改消息、机器或目标', uncertain=prior['state'] == 'uncertain')
        # Reclaim a known rejection atomically before it can compete with a new
        # operation. Accepted receipts remain immutable replay-only records.
        if prior['state'] == 'rejected':
            prior = store.begin_dispatch(user, operation, message_id, wanted, prior['target'], prior['route_binding'],
                                         lambda *_: (_ for _ in ()).throw(AssertionError('existing operation must not rebuild')))
        return execute(handler, store, prior, post=True)
    machine, _, error = handler.machine_target(wanted['machine_id'])
    if error: raise DispatchError(error[0], error[1].get('error', '目标机器不可用'))
    route = Route(machine); instance = route.capabilities()
    resolved, provider = authorized_target(handler, machine, wanted['target'], route)
    record = {'machine_id': wanted['machine_id'], 'logical': wanted['target'], 'resolved': resolved,
              'instance_id': instance, 'provider': provider, 'model': wanted['model'],
              'origin': origin, 'repeat_of': wanted.get('repeat_of')}
    if agent_target is not None:
        record['agent_target'] = {key: agent_target[key] for key in (
            'machine_id', 'machine_label', 'project_id', 'project_name', 'thread_id', 'title',
            'provider', 'prior_assistant_id') if key in agent_target}
        record['provider'] = provider or record['agent_target'].get('provider')
    attempt = store.begin_dispatch(user, operation, message_id, wanted, record, route.binding,
        lambda message, assets, delivery: build_packet(message, assets, delivery, resolved, instance, wanted['model']))
    return execute(handler, store, attempt, post=True)


def automatic(handler, message_id, target, kind, store):
    """Use one durable operation across router retries; never trust a new model decision on resume."""
    user = handler.workspace()[0]
    operation = hashlib.sha256(('automatic-forward\0' + user + '\0' + message_id).encode()).hexdigest()[:32]
    prior = store.dispatch_attempt(user, operation)
    if prior:
        record = prior['target']
        if record.get('origin') != 'auto':
            raise DispatchError(409, '此消息的操作身份已有其他用途，未重复自动分派', uncertain=True)
        body = {'request_id': operation, 'target_machine_id': record['machine_id'], 'target': record['logical']}
        if record.get('model') is not None: body['model'] = record['model']
        data = dispatch(handler, body, message_id, store, origin='auto')
        return {'result': data, 'target': record.get('agent_target') or {'machine_id': record['machine_id']},
                'action': 'routed' if record['logical']['kind'] == 'thread' else 'new_thread'}
    if target is None:
        if any(row['state'] != 'rejected' for row in store.message_dispatches(user, message_id)):
            raise DispatchError(409, '此消息已有其他交付操作，未重复自动分派', uncertain=True)
        return None
    machine_id = target['machine_id']
    if kind == 'thread': logical = {'kind': 'thread', 'thread_id': target['thread_id']}
    elif kind == 'project' and not target.get('virtual_team'):
        logical = {'kind': 'project', 'project_id': target['project_id']}
    else:
        provider = target.get('provider')
        if provider not in ('codex', 'claude', 'gemini'):
            machine, _, error = handler.machine_target(machine_id)
            if error: raise DispatchError(error[0], '目标机器不可用')
            code, catalog = Route(machine).request('/projects', limit=32 * 1024 * 1024)
            if code != 200: raise DispatchError(code, '无法确认目标工具，未仅交付正文')
            provider = catalog.get('provider')
            if provider == 'multi':
                ready = [item.get('id') for item in catalog.get('providers', [])
                         if isinstance(item, dict) and item.get('ready') is True and item.get('id') in ('codex', 'claude', 'gemini')]
                provider = 'codex' if 'codex' in ready else next(iter(ready), None)
            if provider not in ('codex', 'claude', 'gemini'): raise DispatchError(501, '目标工具未就绪，未仅交付正文')
        target = {**target, 'provider': provider}
        logical = {'kind': 'quick', 'provider': provider}
    body = {'request_id': operation, 'target_machine_id': machine_id, 'target': logical}
    if isinstance(target.get('model'), str) and target['model']: body['model'] = target['model']
    data = dispatch(handler, body, message_id, store, origin='auto', agent_target=target)
    return {'result': data, 'target': target, 'action': 'routed' if kind == 'thread' else 'new_thread'}


def history(handler, message_id, store):
    attempts = store.message_dispatches(handler.workspace()[0], message_id)
    return {'attempts': [
        {'request_id': row['request_id'], 'target_machine_id': row['target']['machine_id'],
         'target': row['target']['logical'], 'model': row['target'].get('model'),
         'delivery_state': row['state'], 'created_at': row['created'],
         'repeat_of': row['target'].get('repeat_of'), 'origin': row['target'].get('origin', 'manual'),
         'code': row['code'],
         # Bridge error text may contain private paths; recovery uses a neutral label.
         'error': '' if row['state'] == 'accepted' else 'Delivery is not yet confirmed',
         'result': public(row, replayed=True) if row['state'] == 'accepted' else None}
        for row in attempts]}


def receipt(handler, operation, store):
    attempt = store.dispatch_attempt(handler.workspace()[0], operation)
    if attempt is None: raise DispatchError(404, '此续投操作尚无受理记录')
    return execute(handler, store, attempt)
