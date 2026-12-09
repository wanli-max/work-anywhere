"""Run real browser acceptance in a new short-lived lab, always stop just that lab."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def main():
    directory = Path(tempfile.mkdtemp(prefix='goal-real-e2e-', dir=ROOT / 'artifacts'))
    data = directory / 'lab'
    info = None
    log = (directory / 'launcher.log').open('w', encoding='utf-8')
    process = subprocess.Popen([sys.executable, str(ROOT / 'scripts/serve_acceptance_lab.py'), '--data', str(data), '--hours', '.1'],
        stdout=subprocess.PIPE, stderr=log, text=True, encoding='utf-8',
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    code = 1
    try:
        line = process.stdout.readline()
        if not line:
            raise RuntimeError('Lab startup failed; inspect ' + str(directory / 'launcher.log'))
        info = json.loads(line)
        print(json.dumps({'lab': str(data), 'url': info['url'], 'modelWorker': info['modelWorker']}), flush=True)
        env = {**os.environ, 'ACCEPTANCE_DEEP': '1', 'TEST_SCREENSHOTS': str(directory / 'screenshots')}
        result = subprocess.run(['node', str(ROOT / 'scripts/test_acceptance_browser.cjs'), str(data / 'environment.json')],
            cwd=ROOT, env=env, capture_output=True, timeout=150)
        (directory / 'browser.stdout.log').write_bytes(result.stdout)
        (directory / 'browser.stderr.log').write_bytes(result.stderr)
        print(result.stdout.decode('utf-8', errors='replace'), end='', flush=True)
        if result.returncode:
            print(result.stderr.decode('utf-8', errors='replace'), file=sys.stderr, flush=True)
        code = result.returncode
    finally:
        if process.poll() is None:
            data.mkdir(parents=True, exist_ok=True)
            (data / 'STOP').touch()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        process.stdout.close()
        log.close()
        stopped = (data / 'STOPPED').exists()
        ports_closed = True
        for port in (info or {}).get('ports', {}).values():
            with socket.socket() as sock:
                sock.settimeout(.5)
                ports_closed = ports_closed and sock.connect_ex(('127.0.0.1', port)) != 0
        summary = {'browserPassed': code == 0, 'stopped': stopped, 'portsClosed': ports_closed,
                   'data': str(data), 'modelCalls': 0}
        (directory / 'result.json').write_text(json.dumps(summary, indent=2), encoding='utf-8')
        print(json.dumps(summary), flush=True)
        if not stopped or not ports_closed:
            code = 1
    return code


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
    raise SystemExit(main())
