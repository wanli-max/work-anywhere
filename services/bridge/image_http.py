"""Project/grant-scoped raster image reads, separate from text and bound assets."""
import re
from urllib.parse import parse_qs, quote
from attachment_http import send_binary
from file_preview import PreviewError
from forward_export import read_link

ROUTE = re.compile(r'/threads/([0-9a-f-]{36})/image')
RASTER_TYPES = {'image/png', 'image/jpeg', 'image/gif', 'image/webp'}
MAX_BYTES = 20 * 1024 * 1024


def serve_image(handler, url, context):
    match = ROUTE.fullmatch(url.path)
    if not match: return False
    try:
        scope = context(match[1])
        if scope is None: raise PreviewError(404, '会话不存在或不可访问')
        requested = parse_qs(url.query).get('path', [''])[0]
        if not requested or len(requested) > 4096: raise PreviewError(400, '无效图片路径')
        result = read_link(requested, scope['cwd'], scope.get('root'), MAX_BYTES, scope.get('allowed_roots'))
        if result is None: raise PreviewError(415, '仅支持普通图片文件')
        metadata, raw = result
        if metadata['mime_type'] not in RASTER_TYPES:
            raise PreviewError(415, '仅支持 PNG、JPEG、GIF 和 WebP 图片，不支持可执行或矢量内容')
        send_binary(handler, raw, metadata['mime_type'], "inline; filename*=UTF-8''" + quote(metadata['name'], safe=''))
    except PreviewError as error: handler.send_json(error.status, {'error': str(error)})
    except (FileNotFoundError, NotADirectoryError): handler.send_json(404, {'error': '图片不存在或已移动'})
    except PermissionError: handler.send_json(403, {'error': '没有权限读取此图片'})
    except (OSError, ValueError, RuntimeError): handler.send_json(503, {'error': '图片暂不可读取，请稍后重试'})
    return True
