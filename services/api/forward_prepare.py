"""Bounded source-bridge export into a sender-private immutable forward preview."""
import base64
import binascii
import json
import re
import urllib.error
import urllib.request
import zlib
from forward_store import ForwardError, MAX_BYTES, identifier

PACKET_LIMIT = 32 * 1024 * 1024
THREAD = re.compile(r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')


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
        with urllib.request.urlopen(request, timeout=25) as response: return _read(response)
    except urllib.error.HTTPError as error:
        try: result = _read(error, 65536)
        except (ValueError, OSError, zlib.error, ForwardError): result = {}
        if error.code == 404 and result.get('error') in (None, 'Not found', 'Not Found'):
            raise ForwardError(501, '此设备的桥接尚不支持完整附件转发，请升级桥接后重试') from None
        raise ForwardError(error.code, result.get('error') or '源消息导出失败', result.get('issues')) from None
    except ForwardError: raise
    except (OSError, urllib.error.URLError):
        raise ForwardError(503, '源机器暂未连接，尚未确认可用的转发预览，请稍后重试') from None
    except (ValueError, zlib.error):
        raise ForwardError(502, '源转发结果格式无效，请刷新后重试') from None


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
    packet = fetch_source(machine, thread_id, {'message_ids': ids, 'omit_ids': omitted,
                                               'allow_local_links': not bool(machine.get('shared_share'))})
    package, incoming = packet.get('package'), packet.get('assets')
    if type(packet.get('version')) is not int or packet['version'] != 1 or not isinstance(package, dict) or not isinstance(incoming, list):
        raise ForwardError(502, '源桥接不支持此消息包格式，请升级后重试')
    messages = package.get('messages')
    if (package.get('source_thread_id') != thread_id or not isinstance(messages, list) or len(messages) != len(ids)
            or any(not isinstance(message, dict) or not isinstance(message.get('id'), str) for message in messages)
            or {message.get('id') for message in messages} != set(ids)):
        raise ForwardError(502, '源消息关联已变化，请刷新后重新准备')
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
