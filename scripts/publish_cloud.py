"""Publish only Work Anywhere through the restricted SSH deployment gate."""
import argparse
import base64
import json
import hashlib
import zipfile
from pathlib import Path
import subprocess
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
HOME = Path.home()
STATE = HOME / '.config/workanywhere/publish-baseline.json'
SSH = ['ssh', '-i', str(HOME / '.ssh/workanywhere_publish'), '-o', 'BatchMode=yes',
       '-o', 'StrictHostKeyChecking=yes', '-o', 'UserKnownHostsFile=' + str(HOME / '.ssh/workanywhere_publish_known_hosts'),
       '-o', 'ConnectTimeout=10', 'workanywhere-publisher@47.250.220.160']
SITE = 'https://996.oridock.com/login'


def login_mode():
    """What an anonymous visitor gets at /login: the login form (200) or a Basic-auth realm (401).

    Every deploy also rewrites the live Nginx from the publisher's template when they differ, so a deploy can
    silently switch the site's login. Compare this before and after."""
    try:
        with urllib.request.urlopen(SITE, timeout=10) as response:  # the API answers HEAD with 501
            return str(response.status)
    except urllib.error.HTTPError as error:
        return '%s %s' % (error.code, error.headers.get('WWW-Authenticate', ''))
    except OSError as error:
        return 'unreachable: %s' % error


def call(payload):
    result = subprocess.run(SSH, input=json.dumps(payload), capture_output=True, text=True, timeout=150)
    try:
        response = json.loads(result.stdout)
    except ValueError:
        raise SystemExit('Publishing connection failed: ' + result.stderr[-400:])
    if result.returncode or response.get('error'):
        raise SystemExit(response.get('error', 'Publishing failed'))
    return response


def status(paths):
    """Read inventories in gate-sized batches; never split a write/restart."""
    hashes = {}
    scope = None
    for offset in range(0, len(paths), 30):
        batch = paths[offset:offset + 30]
        result = call({'action': 'status', 'paths': batch})
        if set(result.get('hashes', {})) != set(batch):
            raise SystemExit('Incomplete online inventory; no baseline accepted')
        hashes.update(result['hashes'])
        scope = result.get('scope', scope)
    return {'hashes': hashes, 'scope': scope}



def verified_main_commit():
    git = ['git', '-c', 'core.fsmonitor=false', '-C', str(ROOT)]
    try:
        if subprocess.check_output(git + ['status', '--porcelain'], text=True, timeout=30).strip():
            raise SystemExit('Publish requires a clean worktree; commit and merge into main first')
        head = subprocess.check_output(git + ['rev-parse', 'HEAD'], text=True, timeout=30).strip()
        remote = subprocess.check_output(git + ['ls-remote', 'origin', 'refs/heads/main'], text=True, timeout=30).strip()
    except (OSError, subprocess.SubprocessError) as error:
        raise SystemExit('Cannot verify remote main; no publication performed') from error
    if remote != head + '\trefs/heads/main':
        raise SystemExit('HEAD must equal current remote main; merge and push before publishing')
    return head


def validate_backup(manifest_path, baseline, paths):
    try:
        manifest = json.loads(Path(manifest_path).read_text(encoding='utf-8'))
        archive = Path(manifest['path'])
        if hashlib.sha256(archive.read_bytes()).hexdigest() != manifest['sha256']:
            raise ValueError('backup archive digest mismatch')
        with zipfile.ZipFile(archive) as bundle:
            recorded = json.loads(bundle.read('BACKUP-MANIFEST.json'))['files']
            for name, item in recorded.items():
                if hashlib.sha256(bundle.read(name)).hexdigest() != item['sha256']:
                    raise ValueError('backup member digest mismatch')
            if any(name not in recorded or recorded[name]['sha256'] != baseline.get(name) for name in paths):
                raise ValueError('backup does not cover the reviewed online baseline')
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as error:
        raise SystemExit('Verified product backup required before publishing: ' + str(error)) from error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument('--deploy', action='store_true', help='Publish files against the saved online baseline')
    actions.add_argument('--prepare', action='store_true', help='Accept current online hashes after reviewing/merging other changes')
    parser.add_argument('--from-head', action='store_true', help='Publish committed HEAD rather than working files')
    parser.add_argument('--only', nargs='+', metavar='PATH', help='With --deploy: publish just these files and leave the others online as they are')
    parser.add_argument('--backup-manifest', help='Verified local ZIP backup manifest covering the reviewed online files')
    args = parser.parse_args()
    paths = ['apps/mobile/index.html', 'apps/mobile/vendor/markdown-it.min.js']
    for folder in ['services/api', 'services/runner']:
        paths += [p.relative_to(ROOT).as_posix() for p in sorted((ROOT / folder).glob('*.py')) if not p.name.startswith('test_')]
    if not args.deploy:
        result = status(paths)
        if args.prepare:
            STATE.parent.mkdir(parents=True, exist_ok=True)
            STATE.write_text(json.dumps(result['hashes']))
            STATE.chmod(0o600)
        print(json.dumps(result, indent=2))
        return
    if not STATE.exists():
        raise SystemExit('Run --prepare after reviewing the current online version first')
    if args.only:
        unknown = sorted(set(args.only) - set(paths))
        if unknown:
            raise SystemExit('Not a published file: ' + ', '.join(unknown))
        paths = args.only
    if len(paths) > 30:
        raise SystemExit('Select at most 30 reviewed files with --only; writes are not split automatically')
    if not args.from_head or not args.backup_manifest:
        raise SystemExit('Deploy requires --from-head and --backup-manifest; working files cannot be published')
    source_commit = verified_main_commit()
    baseline = json.loads(STATE.read_text())
    validate_backup(args.backup_manifest, baseline, paths)
    files = {}
    expected_hashes = {}
    for name in paths:
        raw = subprocess.check_output(['git', '-C', str(ROOT), 'show', source_commit + ':' + name])
        expected_hashes[name] = hashlib.sha256(raw).hexdigest()
        files[name] = base64.b64encode(raw).decode()
    before = login_mode()
    baseline = json.loads(STATE.read_text())
    result = call({'action': 'deploy', 'expected': {name: baseline[name] for name in paths}, 'files': files})
    if result.get('hashes') != expected_hashes:
        raise SystemExit('Published hashes differ from main; inspect the server backup before further changes')
    readback = status(paths)
    if readback.get('hashes') != expected_hashes:
        raise SystemExit('Online files changed after deployment; re-review before publishing again')
    result['source_commit'] = source_commit
    result['verified_readback'] = True
    STATE.write_text(json.dumps({**baseline, **result['hashes']}))
    STATE.chmod(0o600)
    print(json.dumps(result, indent=2))
    after = login_mode()
    print('Login page before: %s, after: %s' % (before, after))
    if after != before:
        raise SystemExit('WARNING: the login changed with this deploy (the live Nginx was probably replaced by the '
                         'publisher template). The previous Nginx is nginx.conf in cloud backup %s; the cloud admin '
                         'has to restore it and copy it to the template too.' % result['backup'])


if __name__ == '__main__':
    main()
