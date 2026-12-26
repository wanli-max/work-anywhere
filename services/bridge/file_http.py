"""Authenticated-handler entry for project-scoped original downloads and PDF reads."""
import re
from urllib.parse import parse_qs, quote
from attachment_http import send_binary
from file_preview import PreviewError
from forward_export import read_link

ROUTE = re.compile(r'/threads/([0-9a-f-]{36})/(download|pdf)')
MAX_BYTES = 20 * 1024 * 1024


def serve_file(handler, url, context):
    match = ROUTE.fullmatch(url.path)
    if not match:
        return False
    try:
        scope = context(match[1])
        if not scope:
            raise PreviewError(404, '会话不存在或不可访问')
        requested = parse_qs(url.query).get('path', [''])[0]
        if not requested or len(requested) > 4096:
            raise PreviewError(400, '无效文件路径')
        result = read_link(requested, scope.get('cwd'), scope.get('root'), MAX_BYTES, scope.get('allowed_roots'),
                           preview_request=True, extra_roots=scope.get('extra_roots'))
        if result is None:
            raise PreviewError(415, '仅支持下载普通文件，不支持目录')
        metadata, raw = result
        pdf = match[2] == 'pdf'
        if pdf and not raw.startswith(b'%PDF-'):
            raise PreviewError(415, '此文件不是有效的 PDF')
        disposition = 'inline' if pdf and parse_qs(url.query).get('download', ['0'])[0] != '1' else 'attachment'
        send_binary(handler, raw, 'application/pdf' if pdf else 'application/octet-stream',
                    disposition + "; filename*=UTF-8''" + quote(metadata['name'], safe=''))
    except PreviewError as error:
        code = {403:'file_forbidden',404:'file_not_found',409:'file_context_changed',413:'file_too_large',415:'file_type_unsupported',503:'file_read_unavailable'}.get(error.status,'invalid_file_request')
        message = '原文件超过当前 20 MiB 下载上限，请在源设备打开' if error.status == 413 else str(error)
        if message == '此文件不允许通过链接自动转发':
            message = '此文件不允许通过网页下载'
        handler.send_json(error.status, {'code':code,'error':message})
    except (FileNotFoundError, NotADirectoryError):
        handler.send_json(404, {'code':'file_not_found','error':'文件不存在或已移动'})
    except PermissionError:
        handler.send_json(403, {'code':'file_forbidden','error':'没有权限下载此文件'})
    except (OSError, ValueError, RuntimeError):
        handler.send_json(503, {'code':'file_read_unavailable','error':'文件暂不可读取，请稍后重试'})
    return True
