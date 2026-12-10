"""Read Claude's installed/marketplace metadata without loading or invoking plugins.

User records follow the CLI account. Project/local records additionally require
a matching installation-index scope and project path; unknown records stay hidden.
"""
import json
import os
from pathlib import Path
import re
import subprocess

PLUGIN_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:@-]{0,199}\Z')
SELECTION_REASON = '网页暂不支持显式引用 Claude 插件。'


def _project_scopes(directory):
    """Confirm scope from the CLI account index, never a browser-supplied path."""
    home = Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude')
    if not home.is_absolute():
        return {}, False
    index = home / 'plugins' / 'installed_plugins.json'
    try:
        if index.stat().st_size > 8 * 1024 * 1024:
            return {}, False
        raw = index.read_bytes()
        if len(raw) > 8 * 1024 * 1024:
            return {}, False
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get('version') != 2 or not isinstance(data.get('plugins'), dict):
            return {}, False
    except (OSError, ValueError):
        return {}, False
    candidates = []
    for ident, records in list(data['plugins'].items())[:10000]:
        if not isinstance(ident, str) or not PLUGIN_ID.fullmatch(ident) or not isinstance(records, list):
            continue
        for record in records[:100]:
            if not isinstance(record, dict) or record.get('scope') not in ('project', 'local') or not isinstance(record.get('projectPath'), str):
                continue
            root = Path(record['projectPath'])
            if not root.is_absolute():
                continue
            try:
                root = root.resolve()
                if not root.is_dir() or not directory.is_relative_to(root):
                    continue
                # A child directory belongs to this project only until a nearer
                # repository or settings boundary identifies a nested project.
                current = directory
                while current != root:
                    if (current / '.git').exists() or any((current / '.claude' / name).exists() for name in ('settings.json', 'settings.local.json')):
                        break
                    current = current.parent
                if current == root:
                    candidates.append((ident, record['scope'], root))
            except (OSError, RuntimeError):
                continue
    # Explicit nested installation roots identify distinct project contexts even
    # before a nested repository/settings directory is present.
    depth = max((len(root.parts) for _, _, root in candidates), default=0)
    allowed = {}
    for ident, scope, root in candidates:
        if len(root.parts) == depth:
            allowed.setdefault(ident, {}).setdefault(scope, set()).add(root)
    return allowed, True


def search_plugins(binary, cwd, query='', *, scope='installed', limit=25):
    if not cwd or not Path(cwd).is_absolute():
        raise ValueError('会话工作目录尚未确认')
    directory = Path(cwd).resolve()
    if not directory.is_dir():
        raise ValueError('会话工作目录不可用')
    if scope not in ('installed', 'personal', 'global', 'workspace'):
        raise ValueError('当前 Claude 插件目录不支持该搜索范围')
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
    project_scopes, index_known = _project_scopes(directory)
    known, hidden = {}, set()
    priority = {'user': 1, 'project': 2, 'local': 3}
    for row in installed[:10000]:
        if not isinstance(row, dict) or not isinstance(row.get('id'), str) or not PLUGIN_ID.fullmatch(row['id']):
            continue
        row_scope = row.get('scope')
        if row_scope not in ('user', 'project', 'local') or not isinstance(row.get('enabled'), bool):
            hidden.add(row['id'])
            continue
        if row_scope != 'user':
            # Native list can return several same-id records from different
            # projects. Correlate the native row, not only its plugin id/scope.
            path = row.get('projectPath')
            try:
                matches = isinstance(path, str) and Path(path).is_absolute() and Path(path).resolve() in project_scopes.get(row['id'], {}).get(row_scope, set())
            except (OSError, RuntimeError):
                matches = False
            if not matches:
                hidden.add(row['id'])
                continue
        previous = known.get(row['id'])
        if previous is None or priority.get(row.get('scope'), 0) > priority.get(previous.get('scope'), 0):
            known[row['id']] = row
    metadata = {}
    for row in available[:10000]:
        if not isinstance(row, dict) or not isinstance(row.get('pluginId'), str) or not PLUGIN_ID.fullmatch(row['pluginId']):
            continue
        if row['pluginId'] not in hidden or row['pluginId'] in known:
            metadata[row['pluginId']] = row
    ids = set(known) | (set(metadata) if scope == 'global' else set())
    q = str(query or '').strip().casefold()[:200]
    namespace_counts = {}
    for key in known:
        namespace = key.split('@', 1)[0]
        namespace_counts[namespace] = namespace_counts.get(namespace, 0) + 1
    plugins = []
    for ident in sorted(ids):
        record, meta = known.get(ident), metadata.get(ident, {})
        if scope == 'workspace' and (record or {}).get('scope') not in ('project', 'local'):
            continue
        if scope == 'personal' and (record or {}).get('scope') != 'user':
            continue
        name = str(meta.get('name') or ident.split('@', 1)[0])[:200]
        description = str(meta.get('description') or '')[:1200]
        if q and q not in (ident + ' ' + name + ' ' + description).casefold():
            continue
        enabled = bool(record and record.get('enabled') is True)
        native_error = bool(record and (record.get('errors') or record.get('errorDetails')))
        reason = ('未安装；请先在本机 Claude 管理插件。' if not record else
                  'Claude 目录报告插件异常，请在本机检查；当前不可引用。' if native_error else
                  '插件未启用；请先在本机 Claude 检查权限与设置。' if not enabled else SELECTION_REASON)
        plugins.append({'id': ident, 'name': ident, 'display_name': name,
                        'provider': 'claude', 'installed': record is not None,
                        'namespace_ambiguous': namespace_counts.get(ident.split('@', 1)[0], 0) > 1,
                        'enabled': enabled, 'native_error': native_error, 'invocable': False, 'unavailable_reason': reason,
                        'short_description': description, 'description': description,
                        'version': str((record or {}).get('version') or '')[:100],
                        'scope': record['scope'] if record else 'marketplace'})
    plugins.sort(key=lambda row: (row['id'].casefold() != q, row['id']))
    return {'provider': 'claude', 'catalog_state': 'ready', 'selection_supported': False,
            'installed_count': len(known), 'plugins': plugins[:max(1, min(int(limit), 50))],
            'search_warning': ('已核对当前项目的插件安装范围。' if index_known else '项目安装范围尚未确认，未展示项目级插件。') + SELECTION_REASON}


def read_plugin(binary, cwd, ident):
    if not isinstance(ident, str) or not PLUGIN_ID.fullmatch(ident):
        raise ValueError('无效插件标识')
    data = search_plugins(binary, cwd, ident, scope='global', limit=50)
    plugin = next((row for row in data['plugins'] if row['id'] == ident), None)
    if plugin is None:
        raise KeyError('当前会话可见的 Claude 插件目录中没有该项')
    return {'provider': 'claude', 'plugin': plugin}


def component_choices(plugin, surface):
    """Only exact, user-visible native command names may be offered as choices."""
    import claude_commands
    if not isinstance(surface, dict) or surface.get('state') != 'ready':
        return []
    if (not plugin.get('installed') or not plugin.get('enabled') or plugin.get('native_error')
            or plugin.get('namespace_ambiguous')):
        return []
    prefix = plugin['id'].split('@', 1)[0] + ':'
    result, seen = [], set()
    rows = surface.get('commands')
    if not isinstance(rows, list): return []
    for row in rows[:500]:
        if not isinstance(row, dict): continue
        name = row.get('name')
        if (not isinstance(name, str) or not claude_commands.NAME.fullmatch(name)
                or not name.startswith(prefix) or row.get('builtin') or row.get('disabled')
                or name in seen): continue
        seen.add(name)
        result.append({'name': name, 'description': str(row.get('description') or '')[:300],
                       'argumentHint': str(row.get('argumentHint') or '')[:160]})
    return result[:50]


def handle_request(handler, path, query, lookup, binary, command_catalog=None):
    """Only thread-scoped requests can select the Claude catalog."""
    if path not in ('/plugins/search', '/plugins/read') or not query.get('thread'):
        return False
    item = lookup(query['thread'][0])
    if not item:
        handler.send_json(404, {'error': '会话不可用，未读取插件目录'})
        return True
    item = dict(item)
    provider = item.get('provider')
    context_cwd = item.get('cwd') or ''
    if provider == 'codex':
        return False
    if provider != 'claude':
        handler.send_json(501, {'error': '当前后端尚未提供插件目录接口；未读取 Codex 插件'})
        return True
    try:
        if path == '/plugins/read':
            data = read_plugin(binary, context_cwd, query.get('name', [''])[0])
        else:
            data = search_plugins(binary, context_cwd, query.get('q', [''])[0],
                                  scope=query.get('scope', ['installed'])[0],
                                  limit=query.get('limit', ['25'])[0])
        if path == '/plugins/read' and command_catalog is not None:
            surface = command_catalog(binary, context_cwd)
            data['plugin']['components'] = component_choices(data['plugin'], surface)
            if data['plugin']['components']: data['plugin']['unavailable_reason'] = '请选择具体插件指令；带入草稿后由用户确认发送。'
            data['plugin']['component_state'] = surface.get('state', 'error') if isinstance(surface, dict) else 'error'
        current = lookup(query['thread'][0])
        if not current or current.get('provider') != provider or (current.get('cwd') or '') != context_cwd:
            handler.send_json(409, {'error': '会话项目或后端已变化，请重新打开插件目录'})
            return True
        data['context'] = {'thread': query['thread'][0], 'cwd': context_cwd}
        handler.send_json(200, data)
    except ValueError as exc:
        handler.send_json(400, {'error': str(exc)})
    except KeyError:
        handler.send_json(404, {'error': '当前会话不可见该插件'})
    except RuntimeError as exc:
        handler.send_json(503, {'error': str(exc)})
    return True
