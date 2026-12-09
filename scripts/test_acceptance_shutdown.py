"""A separate short-lived lab proves Stop closes gateway/API/bridge ports."""
import http.cookiejar
import json
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]


def main():
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary) / 'stop-test'
        process = subprocess.Popen([sys.executable, str(ROOT / 'scripts/serve_acceptance_lab.py'), '--data', str(directory), '--hours', '.02'],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        try:
            # The launcher only prints this line after all components have bound their ports.
            info = json.loads(process.stdout.readline())
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
            opener.open(info['appUrl']).read()
            panel = opener.open(info['url']).read().decode()
            nonce = re.search(r'name="nonce" value="([^"]+)"', panel).group(1)
            request = urllib.request.Request(info['url'] + 'stop', data=urllib.parse.urlencode({'nonce': nonce}).encode())
            assert opener.open(request).status == 200
            process.wait(timeout=15)
            assert process.returncode == 0, process.stderr.read()
            assert (directory / 'STOPPED').exists()
            assert json.loads((directory / 'environment.json').read_text())['status'] == 'stopped'
            for port in info['ports'].values():
                with socket.socket() as sock:
                    sock.settimeout(.5)
                    assert sock.connect_ex(('127.0.0.1', port)) != 0, ('port still open', port)
            print(json.dumps({'status': 'passed', 'stopButton': True, 'allFourPortsClosed': True, 'separateFixture': True}))
        finally:
            if process.poll() is None:
                (directory / 'STOP').touch()
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            process.stdout.close()
            process.stderr.close()


if __name__ == '__main__':
    main()
