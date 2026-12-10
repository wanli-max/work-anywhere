"""Actor-private snapshots of proven native assistant image references."""
import base64
from contextlib import closing
import binascii
import hashlib
import json
import re
import sqlite3
import time
from urllib.parse import unquote
from forward_prepare import checked_packet, fetch_source, shared_project_scope
from forward_store import ForwardError, MAX_BYTES

RASTER = {'image/png', 'image/jpeg', 'image/gif', 'image/webp'}


def snapshot(directory, key, value=None, *, spool_factory=None):
    # Immutable historical resources. Authorization is checked before every read.
    database = directory / 'images.sqlite3'
    if value is None and not database.is_file():
        return None
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    source = None
    try:
        with closing(sqlite3.connect(database, timeout=10)) as db, db:
            database.chmod(0o600)
            db.execute('CREATE TABLE IF NOT EXISTS images (key TEXT PRIMARY KEY, actor TEXT NOT NULL, '
                       'metadata TEXT NOT NULL, body BLOB NOT NULL, created REAL NOT NULL)')
            if value is not None:
                actor, metadata, raw = value
                db.execute('INSERT OR IGNORE INTO images VALUES (?,?,?,?,?)',
                           (key, actor, json.dumps(metadata), raw, time.time()))
            if spool_factory is None:
                row = db.execute('SELECT metadata,body FROM images WHERE key=?', (key,)).fetchone()
                result = (json.loads(row[0]), row[1]) if row else None
            else:
                row = db.execute('SELECT metadata,length(body),rowid FROM images WHERE key=?', (key,)).fetchone()
                result = None
                if row is not None:
                    metadata, size, rowid = json.loads(row[0]), row[1], row[2]
                    if not isinstance(metadata, dict) or metadata.get('mime_type') not in RASTER or not 0 < size <= MAX_BYTES:
                        raise ForwardError(502, '图片快照格式或大小无效')
                    source = spool_factory()
                    if hasattr(db, 'blobopen'):
                        with db.blobopen('images', 'body', rowid, readonly=True) as blob:
                            remaining = size
                            while remaining:
                                chunk = blob.read(min(65536, remaining))
                                if not chunk:
                                    raise ForwardError(502, '图片快照读取不完整')
                                source.write(chunk)
                                remaining -= len(chunk)
                    else:
                        # Python <=3.10 lacks incremental blob I/O. One bounded
                        # read avoids repeatedly copying the whole SQLite BLOB.
                        binary = db.execute('SELECT body FROM images WHERE key=?', (key,)).fetchone()[0]
                        if len(binary) != size:
                            raise ForwardError(502, '图片快照读取不完整')
                        view = memoryview(binary)
                        try:
                            for offset in range(0, size, 65536):
                                source.write(view[offset:offset + 65536])
                        finally:
                            view.release()
                        del binary
                    source.seek(0)
                    result = (metadata, source)
        # Transfer ownership only once transaction completion and DB close succeed.
        return result
    except Exception:
        if source is not None:
            source.close()
        raise


def read(handler, machine, thread_id, message_id, reference, directory, *, spool_factory=None):
    if (not isinstance(message_id, str) or not 1 <= len(message_id) <= 256
            or any(ord(char) < 32 for char in message_id)
            or not isinstance(reference, str) or not re.fullmatch(r'[0-9a-f]{64}', reference)):
        raise ForwardError(400, '无效的消息图片引用')
    denied = handler._check_shared_thread(machine, thread_id)
    if denied: raise ForwardError(denied[0], denied[1].get('error', '无权读取图片'))
    share = machine['shared_share']
    actor = handler.workspace()[0]
    provider = handler.team_store.thread_provider(actor, share['id'], thread_id)
    if provider not in share['providers']: raise ForwardError(403, '图片来源工具不在当前共享授权内')
    key = hashlib.sha256(json.dumps([actor, machine['id'], thread_id, message_id, reference, provider],
                                  ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    cached = snapshot(directory, key, spool_factory=spool_factory)
    if cached: return cached
    scope = shared_project_scope(handler, machine, thread_id, provider, require_images=True)
    if scope is None: raise ForwardError(403, '图片来源尚无独立共享项目授权，请使用已关联的图片附件')
    packet = fetch_source(machine, thread_id, {'message_ids': [message_id], 'image_reference': reference,
                          'shared_source_provider': provider, 'shared_scope': scope, 'allow_local_links': True})
    expected = hashlib.sha256(json.dumps(scope, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    if packet.get('shared_scope_enforced') != expected or packet.get('image_reference_enforced') != reference:
        raise ForwardError(502, '源桥接未确认消息图片隔离，请升级后重试')
    package, assets = checked_packet(packet, thread_id, [message_id])
    row = package['messages'][0]
    if row.get('role') != 'assistant': raise ForwardError(502, '源图片消息关联无效')
    issues = package.get('issues')
    if issues:
        issue = issues[0] if isinstance(issues, list) and isinstance(issues[0], dict) else {}
        code = issue.get('status')
        raise ForwardError(code if type(code) is int and code in (400,403,404,409,413,415,503) else 502,
                           issue.get('error', '图片暂不可读取'))
    links = row.get('links')
    if (len(assets) != 1 or not isinstance(links, list) or len(links) != 1
            or not isinstance(links[0], dict) or not isinstance(links[0].get('href'), str)
            or hashlib.sha256((message_id + '\0' + unquote(links[0]['href'])).encode()).hexdigest() != reference):
        raise ForwardError(502, '图片引用与源消息不一致')
    asset = assets[0]
    if not isinstance(asset, dict): raise ForwardError(502, '源图片记录无效')
    size, encoded = asset.get('size'), asset.get('data')
    if (type(size) is not int or not 0 < size <= MAX_BYTES or not isinstance(encoded, str)
            or len(encoded) != (size + 2) // 3 * 4 or asset.get('mime_type') not in RASTER
            or asset.get('id') != links[0].get('attachment_id') or row.get('attachments') != [asset.get('id')]):
        raise ForwardError(502, '源图片资源或大小无效')
    try: raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error): raise ForwardError(502, '源图片编码无效') from None
    valid_magic = {'image/png': raw.startswith(b'\x89PNG\r\n\x1a\n'),
                   'image/jpeg': raw.startswith(b'\xff\xd8\xff'),
                   'image/gif': raw.startswith((b'GIF87a', b'GIF89a')),
                   'image/webp': len(raw) >= 12 and raw[:4] == b'RIFF' and raw[8:12] == b'WEBP'}
    if not valid_magic[asset['mime_type']]: raise ForwardError(502, '源图片类型与字节不一致')
    if len(raw) != size or hashlib.sha256(raw).hexdigest() != asset.get('sha256'):
        raise ForwardError(502, '源图片字节校验失败')
    # Recheck permissions after the potentially slow source read, before saving.
    denied = handler._check_shared_thread(machine, thread_id)
    current, _, error = handler.machine_target(machine['id'])
    if (denied or error or not current or provider not in current.get('shared_share', {}).get('providers', [])
            or handler.team_store.thread_provider(actor, share['id'], thread_id) != provider):
        raise ForwardError(403, '图片共享授权已变化')
    return snapshot(directory, key, (actor, {'mime_type': asset['mime_type'], 'name': asset.get('name', 'image')}, raw),
                    spool_factory=spool_factory)
