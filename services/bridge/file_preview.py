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
PRIVATE_PARTS = {'.git', '.ssh', '.codex', '.claude', '.gemini', '.local', '.kube', '.docker', '.aws', '.config', '.azure', '.gnupg', '.system_generated'}
SENSITIVE_FILES = {'.env', '.netrc', '.npmrc', '.pypirc', '.git-credentials', '.credentials.json',
                   'oauth_creds.json', 'google_accounts.json', 'id_rsa', 'id_ed25519', 'id_ecdsa', 'id_dsa'}


def _is_sensitive_name(name):
    low = name.lower()
    return low in SENSITIVE_FILES or low.startswith('.env.') or low.endswith('.private.json')


_LINK_SUFFIXES = '|'.join(re.escape(suffix[1:]) for suffix in sorted(TEXT_SUFFIXES, key=len, reverse=True))
_MARKDOWN_LINK_RE = re.compile(
    r'(\[[^\]\r\n]*\])\(((?:(?!\]\()[^<\r\n])*?\.(?:png|jpe?g|gif|webp|' + _LINK_SUFFIXES + r')(?::\d+(?::\d+)?)?(?:#L\d+(?:C\d+)?)?)\)',
    re.I,
)
_CODE_SPAN_RE = re.compile(r'(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]*`)')
_SCHEME_RE = re.compile(r'^[a-z][a-z0-9+.-]*:', re.I)
_LOCAL_SCHEME_RE = re.compile(r'^(?:[a-z]:[\\/]|file:)', re.I)


def normalize_markdown_links(text):
    """Repair local Markdown links with spaces/backslashes; preserve code and web URLs."""
    if not text or '](' not in text:
        return text

    def replace(match):
        path = match[2].strip()
        if _SCHEME_RE.match(path) and not _LOCAL_SCHEME_RE.match(path):
            return match[0]
        return match[1] + '(' + quote(path.replace('\\', '/'), safe='/:#%._~-') + ')'

    parts = _CODE_SPAN_RE.split(text)
    return ''.join(part if index % 2 else _MARKDOWN_LINK_RE.sub(replace, part) for index, part in enumerate(parts))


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


def _preview_config():
    """Explicit per-device grants, separate from chat/project discovery."""
    config = Path.home() / '.config' / 'voice-ide' / 'file-preview-roots.json'
    try:
        data = json.loads(config.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {"roots": []}
    except (OSError, ValueError):
        raise PreviewError(503, '文件预览授权配置不可用') from None
    if not isinstance(data, dict):
        raise PreviewError(503, '文件预览授权配置无效')
    roots = data.get('roots', [])
    if not isinstance(roots, list) or not all(isinstance(root, str) and Path(root).is_absolute() for root in roots):
        raise PreviewError(503, '文件预览授权配置无效')
    return {**data, 'roots': roots}


def configured_preview_roots():
    return _preview_config()['roots']


_UUID_RE = re.compile(r'^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$')


def gemini_artifact_roots(native_id, *, home=None, store='antigravity-cli'):
    """Return the exact per-conversation Antigravity brain directory for one Gemini thread.

    Only artifacts inside that conversation's own brain/<native_id> directory are eligible;
    `.system_generated` logs/transcripts remain blocked via PRIVATE_PARTS, and symlinks
    or sibling conversation directories are never granted.
    """
    if not isinstance(native_id, str) or not _UUID_RE.fullmatch(native_id):
        return ()
    if store not in ('antigravity-cli', 'antigravity'):
        return ()
    base = Path(home) if home is not None else Path.home()
    brain_parent = base / '.gemini' / store / 'brain'
    candidate = brain_parent / native_id
    try:
        if not candidate.is_dir() or candidate.is_symlink():
            return ()
        resolved = candidate.resolve(strict=True)
        if resolved.parent != brain_parent.resolve(strict=True):
            return ()
        return (str(resolved),)
    except (OSError, RuntimeError, ValueError):
        return ()


def _project_file_allowed(base, resolved_base, root, request, target, config=None):
    """Opt-in grants pin a project, a visible relative path and one resolved file."""
    if '..' in request.parts or any(part.lower() in PRIVATE_PARTS for part in target.parts) or _is_sensitive_name(target.name):
        return False
    if request.is_absolute():
        if request.is_relative_to(base):
            request = request.relative_to(base)
        elif request.is_relative_to(resolved_base):
            request = request.relative_to(resolved_base)
        else:
            return False
    if any(part.lower() in PRIVATE_PARTS for part in request.parts):
        return False
    entries = (config if config is not None else _preview_config()).get('project_files', [])
    if not isinstance(entries, list):
        raise PreviewError(503, '文件预览授权配置无效')
    # Compare canonical locations literally. Re-resolving a configured symlink
    # here would silently transfer the grant after it is retargeted.
    return any(entry == {'project': str(root), 'path': request.as_posix(), 'target': str(target)}
               for entry in entries)


def resolve_scoped_path(raw_path, cwd, project_root=None, *, allowed_roots=None, with_root=False,
                        preview_request=False, extra_roots=None):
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
            if callable(grants):
                grants = grants()
            if preview_request and allowed_roots is None and extra_roots:
                extras = extra_roots() if callable(extra_roots) else extra_roots
                grants = [*grants, *extras]
            granted = None
            # Additional grants accept absolute links only; ../ never changes a relative link's scope.
            if requested.is_absolute():
                for entry in grants:
                    try:
                        candidate = Path(normalize_path(str(entry))).resolve(strict=True)
                    except (OSError, RuntimeError, ValueError, PreviewError):
                        continue
                    if candidate.is_dir() and path.is_relative_to(candidate):
                        granted = candidate
                        break
            if (granted is None and preview_request and allowed_roots is None and root == base
                    and _project_file_allowed(Path(normalize_path(str(cwd))), base, root, requested, path)):
                granted = path.parent
            if granted is None:
                raise PreviewError(403, '此文件不在当前会话项目或已授权的预览目录内')
            root = granted
        elif preview_request and allowed_roots is None and extra_roots and requested.is_absolute():
            rel_check = path.relative_to(root)
            if any(part.lower() in PRIVATE_PARTS for part in rel_check.parts):
                extras = extra_roots() if callable(extra_roots) else extra_roots
                for entry in extras:
                    try:
                        candidate = Path(normalize_path(str(entry))).resolve(strict=True)
                    except (OSError, RuntimeError, ValueError, PreviewError):
                        continue
                    if candidate.is_dir() and path.is_relative_to(candidate):
                        root = candidate
                        break
        relative = path.relative_to(root)
        if any(part.lower() in PRIVATE_PARTS for part in relative.parts) or _is_sensitive_name(path.name):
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


def preview_file(raw_path, cwd, project_root=None, *, allowed_roots=None, extra_roots=None):
    try:
        path = resolve_scoped_path(raw_path, cwd, project_root, allowed_roots=allowed_roots,
                                   preview_request=True, extra_roots=extra_roots)
        if path.suffix.lower() not in TEXT_SUFFIXES:
            raise PreviewError(415, '暂不支持此文件类型的文本预览')
        flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_NOFOLLOW', 0)
        try:
            fd = os.open(path, flags)
        except OSError as exc:
            if getattr(exc, 'errno', None) in (getattr(os, 'ELOOP', 40),):
                raise PreviewError(403, '此文件不允许通过预览读取') from None
            raise
        with os.fdopen(fd, 'rb') as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise PreviewError(415, '仅支持普通文本文件')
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
