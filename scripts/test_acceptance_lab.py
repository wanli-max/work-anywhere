"""Smoke a running serve_acceptance_lab instance; never accepts a production URL."""
import argparse
import base64
import hashlib
import http.cookiejar
import json
from pathlib import Path
import re
import urllib.error
import urllib.parse
import urllib.request


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--environment', required=True)
    args = parser.parse_args()
    info = json.loads(Path(args.environment).read_text(encoding='utf-8'))
    assert info['modelWorker'] == 'disabled' and info['status'] == 'ready'
    parsed = urllib.parse.urlsplit(info['url'])
    assert parsed.hostname == '127.0.0.1' and parsed.path == '/lab/'
    base = info['url'].removesuffix('/lab/')
    directory = Path(info['data'])
    tid = info['thread']
    evidence = []

    def client(user):
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        page = opener.open(base + '/lab/login?' + urllib.parse.urlencode({'user': user})).read().decode()
        assert 'labBanner' in page and '不调用模型' in page
        return opener

    def call(opener, path, payload=None):
        headers = {}
        body = None
        if payload is not None:
            body = json.dumps(payload).encode()
            headers['Content-Type'] = 'application/json'
        request = urllib.request.Request(base + path, data=body, headers=headers)
        try:
            with opener.open(request, timeout=12) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            return error.code, json.load(error)

    a, b = client('lab-a'), client('lab-b')
    code, listing = call(a, '/api/codex/projects?machine=a')
    assert code == 200 and len(listing['machines']) == 2
    thread = next(t for project in listing['projects'] for t in project['threads'] if t['id'] == tid)
    old_title = thread['title']
    assert call(a, '/api/codex/threads/' + tid + '/rename?machine=a', {'title': '冒烟中文重命名'})[0] == 200
    state_path = directory / 'lab-machine-a/state.json'
    assert json.loads(state_path.read_text(encoding='utf-8'))['threads'][tid]['title'] == '冒烟中文重命名'
    assert call(a, '/api/codex/threads/' + tid + '/rename?machine=a', {'title': old_title})[0] == 200
    evidence.append('gateway → real API → real bridge rename persisted and restored')
    texts = []
    for machine in ('a', 'b'):
        query = urllib.parse.urlencode({'machine': machine, 'path': '中文 notes.md'})
        code, preview = call(a, '/api/codex/threads/' + tid + '/file?' + query)
        assert code == 200 and 'lab-machine-' + machine in preview['text']
        texts.append(preview['text'])
    assert texts[0] != texts[1]
    evidence.append('real file preview selects distinct per-machine disk files')
    assert call(a, '/api/codex/jobs/' + '1' * 32 + '/cancel?machine=a', {})[0] == 200
    assert json.loads(state_path.read_text(encoding='utf-8'))['jobs']['1' * 32]['status'] == 'cancelled'
    panel = a.open(base + '/lab/').read().decode()
    nonce = re.search(r'name="nonce" value="([^"]+)"', panel).group(1)
    def control(action):
        request = urllib.request.Request(base + '/lab/' + action, data=urllib.parse.urlencode({'nonce': nonce}).encode())
        return a.open(request).read().decode()
    control('reset-queue')
    control('claim')
    assert call(a, '/api/codex/jobs/' + '1' * 32 + '/cancel?machine=a', {})[0] == 409
    control('reset-queue')
    evidence.append('real cancel persisted; actual claim transition makes cancellation conflict; seed queue restored')
    raw = b'\x00\xffsynthetic acceptance upload\x80'
    payload = {'text': '', 'confirmed': True, 'mode': 'queue', 'files': [{'name': 'smoke.binary', 'type': 'application/octet-stream',
               'data': 'data:application/octet-stream;base64,' + base64.b64encode(raw).decode()}]}
    code, submitted = call(a, '/api/codex/threads/' + tid + '/turns?machine=b', payload)
    assert code == 202
    state_b = json.loads((directory / 'lab-machine-b/state.json').read_text(encoding='utf-8'))
    entry = next(json.loads(line) for line in state_b['jobs'][submitted['job_id']]['input_text'].splitlines() if line.startswith('{'))
    saved = Path(entry['path']).resolve()
    assert saved.is_relative_to((directory / 'lab-machine-b').resolve())
    assert hashlib.sha256(saved.read_bytes()).digest() == hashlib.sha256(raw).digest()
    assert state_b['jobs'][submitted['job_id']]['status'] == 'waiting'
    call(a, '/api/codex/jobs/' + submitted['job_id'] + '/cancel?machine=b', {})
    evidence.append('binary attachment crosses gateway/API/selected bridge and preserves exact bytes; no execution')
    assert call(a, '/api/preferences', {'settings': {'theme': 'orange', 'sendMode': 'confirm'}})[0] == 200
    assert call(a, '/api/preferences')[1]['settings']['theme'] == 'orange'
    assert call(b, '/api/preferences')[1]['settings']['theme'] != 'orange'
    assert list((directory / 'api/preferences/settings').glob('*.json'))
    call(a, '/api/preferences', {'settings': {'theme': 'gemini-light', 'sendMode': 'confirm', 'runningSend': 'queued', 'fastDelivery': 'queue'}})
    evidence.append('real account preferences persisted and synthetic users isolated; A defaults restored')
    result = {'status': 'passed', 'url': info['url'], 'evidence': evidence, 'modelCalls': 0}
    (directory / 'smoke-http.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(result, ensure_ascii=True))


if __name__ == '__main__':
    main()
