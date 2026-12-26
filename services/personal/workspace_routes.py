import re

# Exclude relay, export and delivery APIs. Never pass a client-selected destination through to the bridge.
FILE_READ = re.compile(r'/threads/[0-9a-f-]{36}/(?:download|pdf|vector)')
ROUTES = re.compile(
    r'/(?:projects(?:/[0-9a-f-]{36}/threads)?|project-directories|quick-chat|usage|models|events|updates|'
    r'capabilities|plugins/(?:search|read)|recovery|jobs/[0-9a-f]{32}(?:/(?:cancel|edit|run))?|'
    r'threads/[0-9a-f-]{36}(?:/(?:turns|settings|goal(?:/clear)?|collaboration-mode|stop|interrupt|'
    r'file|image|recovery(?:/[0-9a-f]{32})?|attachments/[0-9a-f]{32}|approvals/[a-zA-Z0-9_-]{1,80}|fork|rename))?)')


def allowed_route(method, path):
    if path == '/account-login' or re.fullmatch(r'/threads/[0-9a-f-]{36}/delete', path):
        return method == 'POST'
    if path == '/agent-updates':
        return method in ('GET', 'POST')
    return bool(ROUTES.fullmatch(path) or (method == 'GET' and FILE_READ.fullmatch(path)))
