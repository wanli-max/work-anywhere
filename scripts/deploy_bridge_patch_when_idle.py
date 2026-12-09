"""Apply a staged, hash-checked bridge patch after its web tasks become idle.

Run outside the bridge cgroup (systemd-run --user). The stage contains manifest.json
with release, files, expected (live dependency hashes), and the files to install.
Only the named bridge modules are replaced; tokens, configuration and state are
never restored from a backup. A failed health check rolls back code.
"""
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import urllib.request


def main(stage):
    os.umask(0o077)
    destination = Path.home() / '.local/share/workanywhere'
    config = json.loads((Path.home() / '.config/workanywhere/config.json').read_text())
    state_path = Path(config['state_file'])
    manifest = json.loads((stage / 'manifest.json').read_text())
    label = manifest.get('label', 'cli-controls')
    if not re.fullmatch(r'[a-z0-9-]+', label):
        raise ValueError('Invalid release label')
    names = manifest['files']
    if not names or any(Path(name).name != name or not name.endswith('.py') for name in names):
        raise ValueError('Only staged Python modules may be installed')
    for name in names:
        compile((stage / name).read_text(), name, 'exec')

    def verify_base():
        for name, expected in manifest['expected'].items():
            if Path(name).name != name:
                raise ValueError('Invalid dependency path')
            path = destination / name
            actual = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None
            if actual != expected:
                raise RuntimeError('Live code changed; refusing to overwrite: ' + name)

    def pending_jobs():
        return sum(job.get('status') in ('running', 'waiting')
                   for job in json.loads(state_path.read_text()).get('jobs', {}).values())

    def install(source, target):
        temporary = target.with_name(target.name + '.bridge-staged')
        shutil.copyfile(source, temporary)
        temporary.chmod(0o600)
        os.replace(temporary, target)

    def health():
        request = urllib.request.Request('http://127.0.0.1:%s/projects' % config.get('port', 18998),
            headers={'X-Voiceide-Bridge-Token': Path(config['token_file']).read_text().strip()})
        with urllib.request.urlopen(request, timeout=3) as response:
            listing = json.load(response)
        threads = [t for project in listing['projects'] for t in project['threads']]
        if not listing.get('online') or not all(t.get('can_rename') and t.get('can_cancel_queued') for t in threads):
            raise RuntimeError('The bridge did not report the new controls')
        details = {'threads': len(threads), 'native_import_available': sum(bool(t.get('native_import_available')) for t in threads)}
        if manifest.get('require_codex_fast'):
            request.full_url = 'http://127.0.0.1:%s/models' % config.get('port', 18998)
            with urllib.request.urlopen(request, timeout=10) as response:
                models = json.load(response)['models']
            details['codex_fast_models'] = sum(m.get('provider') == 'codex' and bool(m.get('fast_tier')) for m in models)
            if not details['codex_fast_models']:
                raise RuntimeError('The bridge did not report Codex Fast support')
        if manifest.get('account_providers'):
            request.full_url = 'http://127.0.0.1:%s/usage' % config.get('port', 18998)
            with urllib.request.urlopen(request, timeout=10) as response:
                accounts = json.load(response).get('accounts', {}).get('providers', {})
            expected = manifest['account_providers']
            if any(accounts.get(p, {}).get('state') not in ('ready', 'unknown', 'signed_out') for p in expected):
                raise RuntimeError('Account readers are not ready')
            details['account_states'] = {p: accounts[p]['state'] for p in expected}
        return details

    verify_base()
    idle = 0
    for attempt in range(2160):
        pending = pending_jobs()
        idle = 0 if pending else idle + 1
        if attempt % 60 == 0:
            print('Waiting for idle; pending web jobs:', pending, flush=True)
        if idle >= 2:
            verify_base()
            if not pending_jobs():
                break
            idle = 0
        time.sleep(5)
    else:
        raise RuntimeError('Still busy after three hours; no live files changed')

    stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    backup = destination / ('backup-' + stamp + '-' + label + '-' + manifest['release'][:8])
    backup.mkdir(mode=0o700)
    for name in names:
        if (destination / name).exists():
            shutil.copy2(destination / name, backup / name)
    shutil.copy2(state_path, backup / 'state.json')
    (backup / 'state.json').chmod(0o600)
    # A last check after copying the backup avoids restarting over a newly queued request.
    if pending_jobs():
        raise RuntimeError('A new task arrived during staging; no live files changed; retry when idle')
    verify_base()
    print('Backup:', backup, flush=True)
    try:
        for name in names:
            install(stage / name, destination / name)
        subprocess.run(['systemctl', '--user', 'restart', 'workanywhere-claude.service'], check=True, timeout=30)
        for attempt in range(30):
            try:
                details = health()
                break
            except (OSError, ValueError, RuntimeError):
                if attempt == 29:
                    raise
                time.sleep(1)
    except Exception:
        for name in names:
            if (backup / name).exists():
                install(backup / name, destination / name)
            else:
                (destination / name).unlink(missing_ok=True)
        subprocess.run(['systemctl', '--user', 'restart', 'workanywhere-claude.service'], check=True, timeout=30)
        print('Restored original code; current state retained.', flush=True)
        raise
    result = {'result': 'deployed', 'release': manifest['release'], 'backup': str(backup), **details}
    (stage / 'result.json').write_text(json.dumps(result, indent=2))
    print(json.dumps(result), flush=True)


if __name__ == '__main__':
    main(Path(sys.argv[1]).resolve())
