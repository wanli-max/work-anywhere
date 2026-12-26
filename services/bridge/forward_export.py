"""Authoritative, read-only selected-message export with bounded attachment copies."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sqlite3
import sys
from urllib.parse import unquote, urlsplit
from attachment_store import AttachmentError
from file_preview import PreviewError, normalize_path, resolve_scoped_path, PRIVATE_PARTS, _is_sensitive_name
from image_attachments import MAX_FILE_BYTES, MAX_IMAGE_BYTES

ID = re.compile(r'^[0-9a-f]{32}$')
MAX_TEXT = 32000


def asset_reference(thread_id, asset_id):
    return hashlib.sha256((thread_id + '\0asset\0' + asset_id).encode('utf-8')).hexdigest()[:32]


class ExportError(ValueError):
    def __init__(self, status, message, issues=None):
        self.status, self.issues = status, issues or []
        super().__init__(message)


def shared_root(payload, thread, projects):
    """Validate the cloud-selected guest project before any native history/file read."""
    provider = thread.get('provider', 'claude')
    expected = payload.get('shared_source_provider')
    if expected is not None and (expected not in ('claude', 'codex', 'gemini') or provider != expected):
        raise ExportError(403, '共享来源工具已变化')
    scope = payload.get('shared_scope')
    if scope is None: return None
    if (not isinstance(scope, dict) or set(scope) != {'project_id', 'name', 'provider', 'root_fingerprint'}
            or any(not isinstance(scope.get(key), str) or not scope[key] or len(scope[key]) > 256 for key in scope)
            or not re.fullmatch(r'[0-9a-f]{64}', scope['root_fingerprint'])):
        raise ExportError(400, '共享来源项目证明无效')
    if scope['provider'] != provider: raise ExportError(403, '共享来源工具已变化')
    matches = [project for project in projects if project.get('id') == scope['project_id']
        and project.get('name') == scope['name'] and (project.get('provider') or provider) == provider
        and not project.get('plain_chat')]
    if len(matches) != 1: raise ExportError(409, '共享来源项目已变化，请重新准备')
    value = matches[0].get('root')
    if not isinstance(value, str) or hashlib.sha256(value.encode('utf-8')).hexdigest() != scope['root_fingerprint']:
        raise ExportError(409, '共享来源项目目录已变化，请重新准备')
    if not Path(value).is_absolute(): raise ExportError(403, '共享项目必须有明确的绝对目录')
    root = Path(value).resolve(strict=True)
    if not root.is_dir() or root != Path(os.path.abspath(value)):
        raise ExportError(403, '共享项目目录不能通过符号链接改变边界')
    cwd = thread.get('cwd')
    if not isinstance(cwd, str) or not cwd or not Path(cwd).resolve(strict=True).is_relative_to(root):
        raise ExportError(403, '共享会话已不在所选项目内')
    return str(root)


def selection(payload):
    if not isinstance(payload, dict): raise ExportError(400, '无效的转发选择')
    ids, omitted = payload.get('message_ids'), payload.get('omit_ids', [])
    if not isinstance(ids, list) or not 1 <= len(ids) <= 100: raise ExportError(400, '请选择 1—100 条消息')
    if any(not isinstance(mid, str) or not mid or len(mid) > 256 or any(ord(char) < 32 for char in mid) for mid in ids):
        raise ExportError(400, '消息标识无效')
    if len(set(ids)) != len(ids): raise ExportError(400, '不能重复选择同一条消息')
    if not isinstance(omitted, list) or any(not isinstance(aid, str) or not ID.fullmatch(aid) for aid in omitted):
        raise ExportError(400, '附件移除记录无效')
    return ids, set(omitted)


def local_links(text, images_only=False):
    """Extract explicit inline/file links, not code, bare paths or web destinations."""
    sections = re.split(r'(```[\s\S]*?(?:```|$)|~~~[\s\S]*?(?:~~~|$)|`[^`\n]*`)', text)
    sections = [section if index % 2 == 0 else re.sub(r'[^\r\n]', ' ', section) for index, section in enumerate(sections)]
    content = ''.join(sections)
    content = re.sub(r'(?m)^(?: {4}|\t)[^\r\n]*', '', content)
    definitions = {}
    def label(value): return re.sub(r'\s+', ' ', value.strip()).casefold()
    def definition(match):
        definitions.setdefault(label(match[1]), match[2] or match[3])
        return ' ' * len(match[0])
    content = re.sub(r'(?m)^ {0,3}\[([^\]\n]+)\]:\s*(?:<([^>\n]+)>|(\S+))(?:[^\r\n]*)$', definition, content)
    candidates = []
    inline_spans = []
    for section in [content]:
        section = re.sub(r'(?m)^(?: {4}|\t)[^\r\n]*', '', section)
        for match in re.finditer(r'!?\[(?:\\.|[^\]\\\n])*\]\(', section):
            start, index, depth = match.end(), match.end(), 1
            angle = index < len(section) and section[index] == '<'
            while index < len(section) and section[index] not in '\r\n':
                char = section[index]
                if char == '\\' and index + 1 < len(section) and section[index + 1] in '()': index += 2; continue
                if angle:
                    if char == '>': angle = False
                elif char == '(': depth += 1
                elif char == ')':
                    depth -= 1
                    if depth == 0: break
                index += 1
            if depth: continue
            href = section[start:index].strip()
            if href.startswith('<') and '>' in href: href = href[1:href.index('>')]
            else:
                href = re.sub(r'\s+["\'][^\r\n]*["\']\s*$', '', href)
                href = href.replace('\\(', '(').replace('\\)', ')')
            inline_spans.append((match.start(), index + 1))
            if not images_only or match[0].startswith('!'): candidates.append((match.start(), href))
    for match in re.finditer(r'!?\[([^\]\n]+)\](?:\[([^\]\n]*)\])?', content):
        if any(start <= match.start() < end for start, end in inline_spans): continue
        if content[match.end():match.end() + 1] == '(': continue
        href = definitions.get(label(match[2] or match[1]))
        if href and (not images_only or match[0].startswith('!')): candidates.append((match.start(), href))
    for match in re.finditer(r'<(file:[^<>\r\n]+)>', content, re.I):
        if not images_only and not any(start <= match.start() < end for start, end in inline_spans):
            candidates.append((match.start(), match[1]))
    for _, href in sorted(candidates, key=lambda item: item[0]):
        if not href or len(href) > 4096 or href.startswith('#'): continue
        decoded = unquote(href)
        if re.match(r'^[a-z][a-z0-9+.-]*:', decoded, re.I) and not re.match(r'^(?:[a-z]:[\\/]|file:)', decoded, re.I): continue
        yield href, decoded


def rewrite_local_links(text, replacements):
    """Rewrite explicit destinations in model input only; preserve code and bare paths."""
    destinations = dict.fromkeys(href for href, _ in local_links(text))
    patterns = []
    for href in destinations:
        variants = {href, href.replace('(', '\\(').replace(')', '\\)')}
        escaped = '(?:' + '|'.join(re.escape(value) for value in sorted(variants, key=len, reverse=True)) + ')'
        inline = re.compile(r'(!?\[(?:\\.|[^\]\\\r\n])*\]\([ \t]*<?)' + escaped + r'(?=>?(?:[ \t]+["\'][^\r\n]*["\'])?[ \t]*\))')
        definition = re.compile(r'(^ {0,3}\[[^\]\r\n]+\]:[ \t]*<?)' + escaped + r'(?=>?(?:[ \t]+["\'][^\r\n]*["\'])?[ \t]*(?:\r?\n|$))', re.M)
        patterns.append((href, replacements.get(href, 'about:blank#not-forwarded'), inline, definition))
    parts = re.split(r'(```[\s\S]*?(?:```|$)|~~~[\s\S]*?(?:~~~|$)|`[^`\n]*`)', text)
    for index in range(0, len(parts), 2):
        chunks = re.split(r'(?m)(^(?: {4}|\t)[^\r\n]*(?:\r?\n|$))', parts[index])
        for number in range(0, len(chunks), 2):
            line = chunks[number]
            for href, replacement, inline, definition in patterns:
                line = inline.sub(lambda match: match[1] + replacement, line)
                line = definition.sub(lambda match: match[1] + replacement, line)
                if href.lower().startswith('file:'): line = line.replace('<' + href + '>', '<' + replacement + '>')
            chunks[number] = line
        parts[index] = ''.join(chunks)
    return ''.join(parts)


def _descriptor_path(stream):
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        import msvcrt
        function = ctypes.windll.kernel32.GetFinalPathNameByHandleW
        function.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
        function.restype = wintypes.DWORD
        buffer = ctypes.create_unicode_buffer(32768)
        length = function(wintypes.HANDLE(msvcrt.get_osfhandle(stream.fileno())), buffer, len(buffer), 0)
        if not length or length >= len(buffer): raise PreviewError(503, '无法核对文件授权，请稍后重试')
        return Path(normalize_path(buffer.value)).resolve(strict=True)
    if sys.platform == 'darwin':
        import fcntl
        raw_path = fcntl.fcntl(stream.fileno(), fcntl.F_GETPATH, bytes(1024))
        text = os.fsdecode(raw_path.split(b'\x00', 1)[0])
        if not text: raise PreviewError(503, '无法核对文件授权，请稍后重试')
        return Path(text).resolve(strict=True)
    descriptors = Path('/proc/self/fd')
    if not descriptors.is_dir(): raise PreviewError(503, '此平台暂不支持安全的链接文件转发')
    return (descriptors / str(stream.fileno())).resolve(strict=True)


def read_link(href, cwd, root, remaining, allowed_roots=None, frozen_root=None, *, preview_request=False, extra_roots=None):
    path, grant = resolve_scoped_path(href, cwd, root, allowed_roots=allowed_roots, with_root=True,
                                      preview_request=preview_request, extra_roots=extra_roots)
    if frozen_root is not None and grant != Path(frozen_root):
        raise PreviewError(403, '共享项目边界已变化，请重新准备')
    if path.is_dir(): return None
    if _is_sensitive_name(path.name):
        raise PreviewError(403, '此文件不允许通过链接自动转发')
    before = path.stat()
    if len(path.name) > 255 or any(ord(char) < 32 for char in path.name): raise PreviewError(400, '附件文件名包含不支持的字符')
    if not stat.S_ISREG(before.st_mode): raise PreviewError(415, '仅支持普通文件转发')
    if before.st_size > remaining: raise PreviewError(413, '所选附件合计超过 20 MiB，请减少选择或明确移除此项')
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_NOFOLLOW', 0)
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        actual = _descriptor_path(stream)
        relative = actual.relative_to(grant) if actual.is_relative_to(grant) else None
        if relative is None or any(part.lower() in PRIVATE_PARTS for part in relative.parts) or actual != path:
            raise PreviewError(403, '文件授权已变化，请重新核对')
        current = os.fstat(stream.fileno())
        if not stat.S_ISREG(current.st_mode) or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns):
            raise PreviewError(409, '文件正在变化，请稍后重新准备')
        raw = stream.read(remaining + 1)
        after = path.stat()
        if len(raw) > remaining: raise PreviewError(413, '所选附件合计超过 20 MiB，请减少选择')
        if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != (current.st_dev, current.st_ino, len(raw), current.st_mtime_ns):
            raise PreviewError(409, '文件读取时已变化，请重新准备')
    mime, kind = 'application/octet-stream', 'file'
    for candidate, valid in (
        ('image/png', raw.startswith(b'\x89PNG\r\n\x1a\n')),
        ('image/jpeg', raw.startswith(b'\xff\xd8\xff')),
        ('image/gif', raw.startswith((b'GIF87a', b'GIF89a'))),
        ('image/webp', len(raw) >= 12 and raw[:4] == b'RIFF' and raw[8:12] == b'WEBP')):
        if valid:
            mime = candidate
            if len(raw) <= MAX_IMAGE_BYTES: kind = 'image'
            break
    if mime == 'application/octet-stream' and path.suffix.lower() == '.pdf': mime = 'application/pdf'
    return {'name': path.name, 'kind': kind, 'mime_type': mime, 'size': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}, raw


def build(thread_id, messages, payload, store, cwd, root=None, title='', allowed_roots=None, allow_local_links=True, frozen_root=None):
    wanted, omitted = selection(payload)
    lookup, ordered = {}, []
    for original in messages:
        if not isinstance(original, dict) or original.get('role') not in ('user', 'assistant'): continue
        mid = original.get('id')
        if not isinstance(mid, str) or not mid: continue
        if mid in lookup:
            prior = lookup[mid]
            if (prior.get('role'), prior.get('text'), [asset.get('id') for asset in prior.get('attachments', [])]) != (original.get('role'), original.get('text'), [asset.get('id') for asset in original.get('attachments', [])]):
                raise ExportError(409, '源消息正在变化，请刷新后重新准备')
            continue
        ordered.append(original); lookup[mid] = original
        for alias in original.get('_aliases', []): lookup.setdefault(alias, original)
    missing = [mid for mid in wanted if mid not in lookup or lookup[mid].get('streaming')]
    if missing: raise ExportError(409, '部分所选消息不可用或仍在输出，请刷新核对', [{'message_id': mid, 'error': '消息不可用'} for mid in missing])
    chosen = {id(lookup[mid]): mid for mid in wanted}
    if len(chosen) != len(wanted): raise ExportError(409, '同一条消息被重复选中，请刷新核对')
    rows = [row for row in ordered if id(row) in chosen]
    if sum(len(row.get('text', '')) for row in rows) > MAX_TEXT: raise ExportError(413, '所选消息正文合计超过 32000 字，请减少选择')
    image_reference = payload.get('image_reference')
    image_href = None
    if image_reference is not None:
        if (not isinstance(image_reference, str) or not re.fullmatch(r'[0-9a-f]{64}', image_reference)
                or len(wanted) != 1 or omitted):
            raise ExportError(400, '图片引用选择无效')
        row = rows[0]
        if row['role'] != 'assistant': raise ExportError(409, '图片必须关联实际助手消息')
        matches = {href for href, decoded in local_links(row.get('text', ''), images_only=True)
                   if hashlib.sha256((wanted[0] + '\0' + decoded).encode('utf-8')).hexdigest() == image_reference}
        if len(matches) != 1: raise ExportError(409, '消息图片引用已变化，请刷新核对')
        image_href = matches.pop()
    assets, failures, exported, known = {}, {}, [], set()
    budget = 0
    for row in rows:
        mid, refs, links = chosen[id(row)], [], []
        def add(ref, name, reader):
            nonlocal budget
            if ref in refs: return
            known.add(ref); refs.append(ref)
            if ref in assets or ref in failures: return
            if ref in omitted:
                failures[ref] = {'id': ref, 'message_id': mid, 'name': name, 'error': '你已明确移除此项'}; return
            try:
                result = reader(MAX_FILE_BYTES - budget)
                if result is None: refs.remove(ref); known.remove(ref); return
                meta, raw = result
                if image_reference is not None and meta.get('mime_type') not in {'image/png', 'image/jpeg', 'image/gif', 'image/webp'}:
                    raise PreviewError(415, '消息引用不是支持的光栅图片')
                if len(raw) > MAX_FILE_BYTES - budget: raise PreviewError(413, '所选附件合计超过 20 MiB，请减少选择或移除此项')
                meta = {**meta, 'id': ref}; budget += len(raw)
                assets[ref] = {**meta, 'data': base64.b64encode(raw).decode('ascii')}
            except (PreviewError, AttachmentError) as error:
                failures[ref] = {'id': ref, 'message_id': mid, 'name': name, 'error': str(error), 'status': error.status}
            except (FileNotFoundError, NotADirectoryError):
                failures[ref] = {'id': ref, 'message_id': mid, 'name': name, 'error': '文件不存在或已移动', 'status': 404}
            except PermissionError:
                failures[ref] = {'id': ref, 'message_id': mid, 'name': name, 'error': '没有权限读取此文件', 'status': 403}
            except (OSError, ValueError, RuntimeError):
                failures[ref] = {'id': ref, 'message_id': mid, 'name': name, 'error': '文件暂不可用，请重新准备', 'status': 503}
        for meta in ([] if image_reference is not None else row.get('attachments', [])):
            original_id = meta.get('id')
            if not isinstance(original_id, str) or not ID.fullmatch(original_id): raise ExportError(409, '消息附件关联无效，请刷新')
            ref = asset_reference(thread_id, original_id)
            add(ref, meta.get('name', '附件'), lambda remaining, aid=original_id: store.read(thread_id, aid, max_bytes=remaining))
        for href, decoded in local_links(row.get('text', ''), images_only=image_reference is not None):
            if image_reference is not None and href != image_href: continue
            resource = re.fullmatch(r'/api/codex/threads/([0-9a-f-]{36})/attachments/([0-9a-f]{32})', urlsplit(decoded).path) if decoded.startswith('/api/codex/') else None
            if resource:
                if resource[1] != thread_id:
                    ref = hashlib.sha256((thread_id + '\0link\0' + href).encode('utf-8')).hexdigest()[:32]
                    def denied(remaining): raise PreviewError(403, '不能从所选会话以外读取附件')
                    add(ref, '其他会话附件', denied)
                else:
                    ref = asset_reference(thread_id, resource[2])
                    add(ref, '消息附件', lambda remaining, aid=resource[2]: store.read(thread_id, aid, max_bytes=remaining))
            else:
                ref = hashlib.sha256((thread_id + '\0link\0' + decoded).encode('utf-8')).hexdigest()[:32]
                def file_reader(remaining, path=href if href.lower().startswith('file:') else decoded):
                    if not allow_local_links: raise PreviewError(403, '团队共享设备不支持直接转发宿主机文件，请使用已关联的上传附件')
                    return read_link(path, cwd, root, remaining, allowed_roots, frozen_root=frozen_root)
                add(ref, Path(decoded.replace('\\', '/')).name[:255] or '文件链接',
                    file_reader)
            if ref in refs: links.append({'href': href, 'attachment_id': ref})
        exported.append({'id': mid, 'role': row['role'], 'text': row.get('text', ''), 'attachments': refs, 'links': links})
    if not omitted <= known: raise ExportError(409, '附件选择已变化，请重新核对预览')
    result = {'version': 1, 'package': {'version': 1, 'source_thread_id': thread_id, 'source_title': title[:120],
            'messages': exported, 'issues': list(failures.values())}, 'assets': list(assets.values())}
    if image_reference is not None: result['image_reference_enforced'] = image_reference
    if frozen_root is not None and payload.get('shared_scope') is not None:
        result['shared_scope_enforced'] = hashlib.sha256(json.dumps(payload['shared_scope'], sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()
    return result


def handle(handler, path, loader):
    match = re.fullmatch(r'/threads/([0-9a-f-]{36})/forward', path)
    if not match: return False
    try:
        if handler.headers.get('Content-Type', '').split(';')[0] != 'application/json': raise ExportError(415, 'JSON required')
        length = int(handler.headers.get('Content-Length', '0'))
        if handler.headers.get('Transfer-Encoding') or not 1 <= length <= 65536: raise ExportError(400, '无效的转发请求长度')
        payload = json.loads(handler.rfile.read(length)); selection(payload)
        handler.send_json(200, loader(match[1], payload))
    except ExportError as error: handler.send_json(error.status, {'error': str(error), 'issues': error.issues})
    except KeyError: handler.send_json(404, {'error': '会话不存在'})
    except (ValueError, TypeError, UnicodeError): handler.send_json(400, {'error': '无效的转发选择'})
    except (OSError, RuntimeError, sqlite3.Error): handler.send_json(503, {'error': '源消息暂不可用，请稍后重新准备'})
    return True
