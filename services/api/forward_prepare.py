"""Bounded source-bridge export into a sender-private immutable forward preview."""
import base64
import binascii
import http.client
import json
import hashlib
import ntpath
import posixpath
from pathlib import PureWindowsPath, PurePosixPath
import re
import urllib.error
import urllib.request
from urllib.parse import urlencode
import zlib
from forward_store import ForwardError, MAX_BYTES, identifier
from team_share import effective_project_name, is_guest_sandbox_project, sandbox_project_name

PACKET_LIMIT = 32 * 1024 * 1024
THREAD = re.compile(r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, 'Redirects blocked', headers, fp)


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())
_STDLIB_URLOPEN = urllib.request.urlopen


def _urlopen(request, *, timeout):
    if urllib.request.urlopen is not _STDLIB_URLOPEN:
        return urllib.request.urlopen(request, timeout=timeout)
    return _NO_REDIRECT_OPENER.open(request, timeout=timeout)


def _read(response, limit=PACKET_LIMIT):
    raw = response.read(limit + 1)
    if len(raw) > limit: raise ForwardError(502, '源转发结果超过传输预算，请减少选择')
    encoding = response.headers.get('Content-Encoding', 'identity').lower()
    if encoding == 'gzip':
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
        raw = decoder.decompress(raw, limit + 1)
        if len(raw) > limit or not decoder.eof or decoder.unused_data:
            raise ForwardError(502, '源转发结果编码或大小无效')
    elif encoding != 'identity': raise ForwardError(502, '源转发结果编码不支持')
    result = json.loads(raw)
    if not isinstance(result, dict): raise ForwardError(502, '源转发结果格式无效')
    return result


def fetch_source(machine, thread_id, payload):
    try:
        token = machine['token_file'].read_text(encoding='ascii').strip()
        request = urllib.request.Request(machine['base'] + '/threads/' + thread_id + '/forward',
            data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
            headers={'Content-Type': 'application/json', 'X-Voiceide-Bridge-Token': token, 'Accept-Encoding': 'gzip'})
        with _urlopen(request, timeout=25) as response: return _read(response)
    except urllib.error.HTTPError as error:
        try: result = _read(error, 65536)
        except (ValueError, OSError, zlib.error, ForwardError): result = {}
        if error.code == 404 and result.get('error') in (None, 'Not found', 'Not Found'):
            return fetch_plain_source(machine, thread_id, payload)
        raise ForwardError(error.code, result.get('error') or '源消息导出失败', result.get('issues')) from None
    except ForwardError: raise
    except (OSError, urllib.error.URLError, http.client.HTTPException):
        raise ForwardError(503, '源机器暂未连接，尚未确认可用的转发预览，请稍后重试') from None
    except (ValueError, zlib.error):
        raise ForwardError(502, '源转发结果格式无效，请刷新后重试') from None


def fetch_plain_source(machine, thread_id, payload):
    """Compatibility for an owned legacy bridge: resolve selected IDs from history."""
    if machine.get('shared_share'):
        raise ForwardError(501, '此共享设备尚不支持消息导出，请升级桥接后重试')
    wanted = set(payload['message_ids'])
    selected, seen_cursors, cursor = {}, set(), None
    token = machine['token_file'].read_text(encoding='ascii').strip()
    for _ in range(8):
        # The Linux history endpoint rejects limits above 20, even for a single ID.
        query = {'limit': 20, **({'cursor': cursor} if cursor else {})}
        request = urllib.request.Request(machine['base'] + '/threads/' + thread_id + '?' + urlencode(query),
            headers={'X-Voiceide-Bridge-Token': token, 'Accept-Encoding': 'gzip'})
        try:
            with _urlopen(request, timeout=10) as response:
                history = _read(response)
        except urllib.error.HTTPError as exc:
            raise ForwardError(exc.code, '无法核对源会话正文，请刷新后重试') from None
        except (OSError, urllib.error.URLError, http.client.HTTPException):
            raise ForwardError(503, '源机器暂未连接，尚未确认可用的转发预览，请稍后重试') from None
        messages = history.get('messages')
        if not isinstance(messages, list):
            raise ForwardError(502, '源会话未返回可核对的消息记录')
        page = {}
        for message in messages:
            if not isinstance(message, dict) or message.get('id') not in wanted: continue
            text = message.get('text')
            if not isinstance(text, str) or message.get('role') not in ('user', 'assistant'):
                raise ForwardError(409, '所选消息不是可转发的文本消息')
            if (any(message.get(key) for key in ('attachments', 'images', 'files', 'assets', 'links', 'content'))
                    or re.search(r'!\[|<img\b|(?:file|sandbox):|(?<![a-z])[a-z]:[\\/]|\]\(\s*(?:/|\.\.?/)', text, re.I)):
                raise ForwardError(501, '此设备目前仅支持纯文本转发；所选消息含图片或文件引用，请升级桥接后转发完整内容')
            page[message['id']] = {'id': message['id'], 'role': message['role'], 'text': text,
                                   'attachments': [], 'links': []}
        # History pages arrive newest first, but each page is in conversation order.
        selected = {**page, **selected}
        if wanted.issubset(selected):
            return {'version': 1, 'package': {'version': 1, 'source_thread_id': thread_id,
                    'messages': list(selected.values()), 'issues': [], 'assets': []}, 'assets': []}
        cursor = history.get('next_cursor')
        if not cursor or cursor in seen_cursors: break
        seen_cursors.add(cursor)
    raise ForwardError(409, '未能在源会话核对全部所选消息，请减少选择或刷新后重试')


def exclusive_guest_project(project, projects, user, host):
    # Existing namespace names may overlap after slugging or truncation. A
    # project label alone must not turn another account's root into our subproject.
    from inbox import _known_users
    users = _known_users()
    if user not in users: return False
    others = [sandbox_project_name(name).casefold() for name in users if name not in (user, host)]
    name = project['name'].casefold()
    if any(is_guest_sandbox_project(name, other) for other in others): return False
    def location(value):
        return PureWindowsPath(ntpath.normpath(value)) if re.match(r'^(?:[a-z]:|\\\\)', value, re.I) else PurePosixPath(posixpath.normpath(value))
    root = location(project['root'])
    for other in projects:
        if not isinstance(other, dict) or not isinstance(other.get('name'), str) or not isinstance(other.get('root'), str): continue
        if any(is_guest_sandbox_project(other['name'].casefold(), namespace) for namespace in others):
            if location(other['root']).is_relative_to(root): return False
    return True


def shared_project_scope(handler, machine, thread_id, provider, require_images=False):
    share = machine.get('shared_share')
    if not share: return None
    user = handler.workspace()[0]
    if provider not in share['providers']:
        raise ForwardError(403, '源会话工具已不在当前共享授权范围内')
    try:
        token = machine['token_file'].read_text(encoding='ascii').strip()
        request = urllib.request.Request(machine['base'] + '/projects', headers={'X-Voiceide-Bridge-Token': token})
        with _urlopen(request, timeout=25) as response: data = _read(response)
    except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException, zlib.error):
        raise ForwardError(503, '无法核对共享来源项目，请稍后重试') from None
    if type(data.get('shared_project_exports')) is not int or data['shared_project_exports'] != 1: return None
    if require_images and (type(data.get('message_image_exports')) is not int or data['message_image_exports'] != 1):
        raise ForwardError(409, '源桥接不支持消息图片引用，请升级后重试')
    projects = data.get('projects')
    if not isinstance(projects, list): raise ForwardError(502, '共享来源项目列表格式无效')
    actual = set()
    for project in projects:
        if not isinstance(project, dict) or not isinstance(project.get('threads'), list): continue
        for thread in project['threads']:
            if isinstance(thread, dict) and thread.get('id') == thread_id:
                value = thread.get('provider') or project.get('provider') or data.get('provider')
                if isinstance(value, str): actual.add(value)
    if actual and actual != {provider}: raise ForwardError(403, '共享来源会话的工具身份已变化')
    sandbox = effective_project_name(share, user)
    candidates = []
    for project in projects:
        if not isinstance(project, dict) or project.get('plain_chat'): continue
        actual_provider = project.get('provider') or data.get('provider')
        if actual_provider != provider or not isinstance(project.get('name'), str) or not is_guest_sandbox_project(project['name'], sandbox): continue
        threads = project.get('threads')
        if not isinstance(threads, list) or not any(isinstance(thread, dict) and thread.get('id') == thread_id
                and (thread.get('provider') or actual_provider) == provider for thread in threads): continue
        root, ident = project.get('root'), project.get('id')
        if not isinstance(root, str) or not root or not isinstance(ident, str) or not ident: continue
        if not exclusive_guest_project(project, projects, user, share['host_user']): continue
        candidates.append({'project_id': ident, 'name': project['name'], 'provider': provider,
                           'root_fingerprint': hashlib.sha256(root.encode('utf-8')).hexdigest()})
    # Ambiguous or common quick-chat directories never confer filesystem access.
    return candidates[0] if len(candidates) == 1 else None


def checked_packet(packet, thread_id, ids):
    if not isinstance(packet, dict): raise ForwardError(502, '源转发结果格式无效')
    package, incoming = packet.get('package'), packet.get('assets')
    if type(packet.get('version')) is not int or packet['version'] != 1 or not isinstance(package, dict) or not isinstance(incoming, list):
        raise ForwardError(502, '源桥接不支持此消息包格式，请升级后重试')
    messages = package.get('messages')
    if (package.get('source_thread_id') != thread_id or not isinstance(messages, list) or len(messages) != len(ids)
            or any(not isinstance(message, dict) or not isinstance(message.get('id'), str) for message in messages)
            or {message.get('id') for message in messages} != set(ids)):
        raise ForwardError(502, '源消息关联已变化，请刷新后重新准备')
    return package, incoming


def prepare(handler, body, store):
    request_id = identifier(body.get('request_id'))
    machine_id, thread_id = body.get('source_machine_id'), body.get('source_thread_id')
    ids, omitted = body.get('message_ids'), body.get('omit_ids', [])
    if (not isinstance(machine_id, str) or not machine_id or len(machine_id) > 128
            or any(ord(char) < 32 for char in machine_id) or not isinstance(thread_id, str) or not THREAD.fullmatch(thread_id)):
        raise ForwardError(400, '请明确选择源机器和会话')
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 100 or any(not isinstance(mid, str) or not mid
            or len(mid) > 256 or any(ord(char) < 32 for char in mid) for mid in ids) or len(set(ids)) != len(ids)):
        raise ForwardError(400, '请选择有效且不重复的源消息')
    if not isinstance(omitted, list): raise ForwardError(400, '附件移除记录无效')
    omitted = sorted({identifier(aid) for aid in omitted})
    selection = {'source_machine_id': machine_id, 'source_thread_id': thread_id,
                 'message_ids': sorted(ids), 'omit_ids': omitted}
    sender = handler.workspace()[0]
    prior = store.draft_for_request(sender, request_id, selection)
    if prior: return prior
    machine, _, error = handler.machine_target(machine_id)
    if error: raise ForwardError(error[0], error[1].get('error', '源机器不可用'))
    denied = handler._check_shared_thread(machine, thread_id)
    if denied: raise ForwardError(denied[0], denied[1].get('error', '无权读取源会话'))
    share = machine.get('shared_share')
    provider = handler.team_store.thread_provider(sender, share['id'], thread_id) if share else None
    if share and provider not in share['providers']:
        raise ForwardError(403, '源会话工具已不在当前共享授权范围内')
    source_request = {'message_ids': ids, 'omit_ids': omitted, 'allow_local_links': not bool(share),
                      **({'shared_source_provider': provider} if share else {})}
    packet = fetch_source(machine, thread_id, source_request)
    # Bound uploads/replies do not depend on project discovery. Only unresolved
    # explicit links need a second, project-scoped export; nothing is staged yet.
    package, incoming = checked_packet(packet, thread_id, ids)
    rows = package['messages']
    issues = package.get('issues', []) if isinstance(package, dict) else []
    unresolved = {issue.get('id') for issue in issues if isinstance(issue, dict)
                  and isinstance(issue.get('id'), str) and issue['id'] not in omitted} if isinstance(issues, list) else set()
    if share and unresolved and isinstance(rows, list) and any(
            isinstance(row, dict) and isinstance(row.get('links'), list) and any(
                isinstance(link, dict) and isinstance(link.get('attachment_id'), str) and link['attachment_id'] in unresolved for link in row['links']) for row in rows):
        scope = shared_project_scope(handler, machine, thread_id, provider)
        if scope is not None:
            packet = fetch_source(machine, thread_id, {**source_request, 'allow_local_links': True, 'shared_scope': scope})
            expected = hashlib.sha256(json.dumps(scope, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()
            if packet.get('shared_scope_enforced') != expected:
                raise ForwardError(502, '源桥接未确认共享项目隔离，请升级桥接后重试')
            package, incoming = checked_packet(packet, thread_id, ids)
    decoded, budget = [], 0
    for asset in incoming:
        if not isinstance(asset, dict): raise ForwardError(502, '源附件记录无效')
        encoded, size = asset.get('data'), asset.get('size')
        if type(size) is not int or size < 0 or size > MAX_BYTES - budget:
            raise ForwardError(413, '转发附件合计超过 20 MiB，请减少选择')
        if not isinstance(encoded, str) or len(encoded) != (size + 2) // 3 * 4:
            raise ForwardError(502, '附件传输不完整，请重新准备')
        try: raw = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error): raise ForwardError(502, '附件传输编码无效，请重新准备') from None
        if len(raw) != size: raise ForwardError(502, '附件传输不完整，请重新准备')
        budget += size
        decoded.append(({key: asset.get(key) for key in ('id', 'name', 'kind', 'mime_type', 'size', 'sha256')}, raw))
    package = {**package, 'source_thread_id': thread_id, 'source_machine_id': machine['id']}
    try: return store.create_draft(sender, request_id, selection, package, decoded)
    except ForwardError: raise
    except (ValueError, TypeError, KeyError): raise ForwardError(502, '源消息或附件格式无效，请刷新后重试') from None
