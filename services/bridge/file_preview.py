"""Bounded, project-scoped text previews for authenticated bridge handlers."""
import os
import json
from pathlib import Path
import re
import stat
from urllib.parse import quote, unquote, urlsplit

MAX_BYTES = 1024 * 1024
TEXT_SUFFIXES = {'.md', '.markdown', '.txt', '.rst', '.json', '.yaml', '.yml',
                 '.toml', '.ini', '.cfg', '.csv', '.tsv', '.py', '.js', '.ts',
                 '.tsx', '.jsx', '.css', '.html', '.sh', '.ps1', '.log'}
PRIVATE_PARTS = {'.git', '.ssh', '.codex', '.aws', '.config', '.azure', '.gnupg'}


def normalize_markdown_links(text):
    """Repair local Markdown links with spaces/backslashes; preserve code and web URLs."""
    suffixes = '|'.join(re.escape(suffix[1:]) for suffix in sorted(TEXT_SUFFIXES, key=len, reverse=True))
    pattern = re.compile(r'(\[[^\]\r\n]+\])\(([^<\r\n]*?\.(?:' + suffixes + r')(?::\d+(?::\d+)?)?(?:#L\d+(?:C\d+)?)?)\)', re.I)

    def replace(match):
        path = match[2].strip()
        if re.match(r'^[a-z][a-z0-9+.-]*:', path, re.I) and not re.match(r'^(?:[a-z]:[\\/]|file:)', path, re.I):
            return match[0]
        return match[1] + '(' + quote(path.replace('\\', '/'), safe='/:#%._~-') + ')'

    image_pattern = re.compile(r'(!\[[^\]\r\n]*\])\(([^<\r\n]*?\.(?:png|jpe?g|gif|webp))\)', re.I)
    parts = re.split(r'(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]*`)', text)
    return ''.join(part if index % 2 else image_pattern.sub(replace, pattern.sub(replace, part)) for index, part in enumerate(parts))


def normalize_message_links(value):
    if isinstance(value, list):
        return [normalize_message_links(item) for item in value]
    if isinstance(value, dict):
        result = {key: normalize_message_links(item) for key, item in value.items()}
        if result.get('role') == 'assistant' and isinstance(result.get('text'), str):
            result['text'] = normalize_markdown_links(result['text'])
        return result
    return value


class PreviewError(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def normalize_path(value):
    if not isinstance(value, str) or not value or len(value) > 4096 or '\x00' in value:
        raise PreviewError(400, '无效文件路径')
    if value.lower().startswith('file:'):
        parsed = urlsplit(value)
        if parsed.netloc not in ('', 'localhost'):
            raise PreviewError(403, '不支持网络文件路径')
        value = unquote(parsed.path)
    value = re.sub(r'#L\d+(?:C\d+)?$', '', value)
    value = re.sub(r':\d+(?::\d+)?$', '', value)
    if os.name == 'nt':
        value = re.sub(r'^/([a-z]:[\\/])', r'\1', value, flags=re.I)
        if value.startswith('\\\\?\\UNC\\'):
            value = '\\\\' + value[8:]
        elif value.startswith('\\\\?\\'):
            value = value[4:]
        if value.startswith(('\\\\', '//')):
            raise PreviewError(403, '不支持网络文件路径')
        if ':' in value[2:]:
            raise PreviewError(400, '无效文件路径')
    elif re.match(r'^[a-z]:', value, re.I):
        raise PreviewError(400, '此设备不能读取 Windows 文件路径，请切换到对应电脑')
    if re.match(r'^[a-z][a-z0-9+.-]*:', value, re.I) and not (os.name == 'nt' and re.match(r'^[a-z]:[\\/]', value, re.I)):
        raise PreviewError(400, '不支持此文件链接')
    return value


def configured_preview_roots():
    """Explicit per-device grants, separate from chat/project discovery."""
    config = Path.home() / '.config' / 'voice-ide' / 'file-preview-roots.json'
    try:
        data = json.loads(config.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        raise PreviewError(503, '文件预览授权配置不可用') from None
    roots = data.get('roots') if isinstance(data, dict) else None
    if not isinstance(roots, list) or not all(isinstance(root, str) and Path(root).is_absolute() for root in roots):
        raise PreviewError(503, '文件预览授权配置无效')
    return roots


def resolve_scoped_path(raw_path, cwd, project_root=None, *, allowed_roots=None, with_root=False):
    try:
        if not isinstance(cwd, (str, Path)) or not str(cwd) or not Path(normalize_path(str(cwd))).is_dir():
            raise PreviewError(409, '会话缺少有效的项目工作目录')
        base = Path(normalize_path(str(cwd))).resolve(strict=True)
        root = Path(normalize_path(str(project_root or cwd))).resolve(strict=True)
        if not base.is_dir() or not base.is_relative_to(root):
            raise PreviewError(403, '会话项目目录不可用')
        requested = Path(normalize_path(raw_path))
        path = (requested if requested.is_absolute() else base / requested).resolve(strict=True)
        if not path.is_relative_to(root):
            grants = configured_preview_roots() if allowed_roots is None else allowed_roots
            granted = None
            # Additional grants accept absolute links only; ../ never changes a relative link's scope.
            if requested.is_absolute():
                for entry in grants:
                    try:
                        candidate = Path(normalize_path(str(entry))).resolve(strict=True)
                    except (OSError, RuntimeError, ValueError):
                        continue
                    if candidate.is_dir() and path.is_relative_to(candidate):
                        granted = candidate
                        break
            if granted is None:
                raise PreviewError(403, '此文件不在当前会话项目或已授权的预览目录内')
            root = granted
        relative = path.relative_to(root)
        if any(part.lower() in PRIVATE_PARTS for part in relative.parts) or path.name.lower().endswith('.private.json'):
            raise PreviewError(403, '此文件不允许通过预览读取')
        return (path, root) if with_root else path
    except PreviewError:
        raise
    except (FileNotFoundError, NotADirectoryError):
        raise PreviewError(404, '文件不存在或已移动') from None
    except PermissionError:
        raise PreviewError(403, '没有权限读取此文件') from None
    except (OSError, ValueError, RuntimeError):
        raise PreviewError(400, '无法读取此文件路径') from None


def preview_file(raw_path, cwd, project_root=None, *, allowed_roots=None):
    try:
        path = resolve_scoped_path(raw_path, cwd, project_root, allowed_roots=allowed_roots)
        if path.suffix.lower() not in TEXT_SUFFIXES:
            raise PreviewError(415, '暂不支持此文件类型的文本预览')
        if not stat.S_ISREG(path.stat().st_mode):
            raise PreviewError(415, '仅支持普通文本文件')
        with path.open('rb') as handle:
            data = handle.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise PreviewError(413, '文件超过 1 MiB，请在电脑端打开')
        if b'\x00' in data:
            raise PreviewError(415, '此文件不是可预览的 UTF-8 文本')
        try:
            text = data.decode('utf-8-sig')
        except UnicodeDecodeError:
            raise PreviewError(415, '文件编码不是 UTF-8，请在电脑端打开') from None
        return {'name': path.name, 'text': text, 'markdown': path.suffix.lower() in {'.md', '.markdown'}}
    except PreviewError:
        raise
    except (FileNotFoundError, NotADirectoryError):
        raise PreviewError(404, '文件不存在或已移动') from None
    except PermissionError:
        raise PreviewError(403, '没有权限读取此文件') from None
    except (OSError, ValueError, RuntimeError):
        raise PreviewError(400, '无法读取此文件路径') from None
