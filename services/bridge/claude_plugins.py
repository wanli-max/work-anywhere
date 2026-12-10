"""Read Claude's installed/marketplace metadata without loading or invoking plugins.

Only explicit user-scope installation records are exposed. Project/local records
are omitted until their project authorization can be verified independently.
"""
import json
from pathlib import Path
import re
import subprocess

PLUGIN_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:@-]{0,199}\Z')
SELECTION_REASON = '当前桥接尚未支持显式引用 Claude 插件；未安装、启用或运行插件。'


def search_plugins(binary, cwd, query='', *, scope='installed', limit=25):
    if not cwd or not Path(cwd).is_absolute():
        raise ValueError('会话工作目录尚未确认')
    directory = Path(cwd).resolve()
    if not directory.is_dir():
        raise ValueError('会话工作目录不可用')
    if scope not in ('installed', 'personal', 'global'):
        raise ValueError('当前 Claude 插件目录不支持该搜索范围；项目插件权限尚未确认')
    args = [str(binary), 'plugin', 'list', '--json']
    if scope == 'global':
        args.append('--available')
    try:
        run = subprocess.run(args, cwd=str(directory), capture_output=True, text=True,
                             encoding='utf-8', errors='replace', timeout=20,
                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError('读取 Claude 插件目录超时，请重试') from exc
    except OSError as exc:
        raise RuntimeError('无法启动 Claude 插件目录读取，请检查本机 CLI') from exc
    if run.returncode != 0:
        raise RuntimeError('Claude 插件目录读取失败，请检查本机版本和登录状态后重试')
    if len(run.stdout) > 8 * 1024 * 1024:
        raise RuntimeError('Claude 插件目录响应过大')
    try:
        data = json.loads(run.stdout)
    except ValueError as exc:
        raise RuntimeError('Claude 未返回可识别的插件目录，请检查本机版本') from exc
    if isinstance(data, list):
        installed, available = data, []
    elif isinstance(data, dict) and isinstance(data.get('installed'), list) and isinstance(data.get('available'), list):
        installed, available = data['installed'], data['available']
    else:
        raise RuntimeError('Claude 插件目录格式不受支持')
    known, hidden = {}, set()
    for row in installed[:10000]:
        if not isinstance(row, dict) or not isinstance(row.get('id'), str) or not PLUGIN_ID.fullmatch(row['id']):
            continue
        if row.get('scope') != 'user':
            hidden.add(row['id'])
            continue
        known[row['id']] = row
    metadata = {}
    for row in available[:10000]:
        if not isinstance(row, dict) or not isinstance(row.get('pluginId'), str) or not PLUGIN_ID.fullmatch(row['pluginId']):
            continue
        if row['pluginId'] not in hidden or row['pluginId'] in known:
            metadata[row['pluginId']] = row
    ids = set(known) | (set(metadata) if scope == 'global' else set())
    q = str(query or '').strip().casefold()[:200]
    plugins = []
    for ident in sorted(ids):
        record, meta = known.get(ident), metadata.get(ident, {})
        name = str(meta.get('name') or ident.split('@', 1)[0])[:200]
        description = str(meta.get('description') or '')[:1200]
        if q and q not in (ident + ' ' + name + ' ' + description).casefold():
            continue
        enabled = bool(record and record.get('enabled') is True)
        reason = ('未安装；请先在本机 Claude 管理插件。' if not record else
                  '插件未启用；请先在本机 Claude 检查权限与设置。' if not enabled else SELECTION_REASON)
        plugins.append({'id': ident, 'name': ident, 'display_name': name,
                        'provider': 'claude', 'installed': record is not None,
                        'enabled': enabled, 'invocable': False, 'unavailable_reason': reason,
                        'short_description': description, 'description': description,
                        'version': str((record or {}).get('version') or '')[:100],
                        'scope': 'user' if record else 'marketplace'})
    return {'provider': 'claude', 'catalog_state': 'ready', 'selection_supported': False,
            'installed_count': len(known), 'plugins': plugins[:max(1, min(int(limit), 50))],
            'search_warning': '仅确认用户级插件；项目范围插件暂不展示。' + SELECTION_REASON}


def read_plugin(binary, cwd, ident):
    if not isinstance(ident, str) or not PLUGIN_ID.fullmatch(ident):
        raise ValueError('无效插件标识')
    data = search_plugins(binary, cwd, ident, scope='global', limit=50)
    plugin = next((row for row in data['plugins'] if row['id'] == ident), None)
    if plugin is None:
        raise KeyError('当前会话可见的 Claude 插件目录中没有该项')
    return {'provider': 'claude', 'plugin': plugin}


def handle_request(handler, path, query, lookup, binary):
    """Only thread-scoped requests can select the Claude catalog."""
    if path not in ('/plugins/search', '/plugins/read') or not query.get('thread'):
        return False
    item = lookup(query['thread'][0])
    if not item:
        handler.send_json(404, {'error': '会话不可用，未读取插件目录'})
        return True
    provider = item.get('provider')
    if provider == 'codex':
        return False
    if provider != 'claude':
        handler.send_json(501, {'error': '当前后端尚未提供插件目录接口；未读取 Codex 插件'})
        return True
    try:
        if path == '/plugins/read':
            data = read_plugin(binary, item.get('cwd') or '', query.get('name', [''])[0])
        else:
            data = search_plugins(binary, item.get('cwd') or '', query.get('q', [''])[0],
                                  scope=query.get('scope', ['installed'])[0],
                                  limit=query.get('limit', ['25'])[0])
        handler.send_json(200, data)
    except ValueError as exc:
        handler.send_json(400, {'error': str(exc)})
    except KeyError:
        handler.send_json(404, {'error': '当前会话不可见该插件'})
    except RuntimeError as exc:
        handler.send_json(503, {'error': str(exc)})
    return True
