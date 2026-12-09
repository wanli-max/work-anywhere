"""Short-lived synthetic HTTP + Chromium fixture for remote Linux browser tests.

Only temporary queues, projects and browser profiles are created. No native
conversation, production API or model is used. Stops itself after 180 seconds.
"""
import argparse
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_preview_routing import PreviewRoutingTests, THREAD


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--chromium', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    case = PreviewRoutingTests()
    chrome = None
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        case.setUp()
        for name, (root, extra, module) in case.machines.items():
            module.threads_snapshot = lambda name=name: {'projects': [{'id': 'project', 'name': 'Project', 'threads': [{'id': THREAD, 'title': 'Preview ' + name, 'status': {'type': 'idle'}, 'updated_at': 300}]}]}
            target = root / 'ignore_docs/report with space.txt'
            text = ('[relative](ignore_docs/report%20with%20space.txt) '
                    + '[cross](' + str(extra / 'different name.py') + ') '
                    + '[uri](' + target.as_uri() + ') '
                    + '[line](' + str(target) + ':7)')
            module.history = lambda thread_id, cursor, limit=20, text=text: {'messages': [{'id': 'assistant', 'role': 'assistant', 'text': text}], 'next_cursor': None}
            module.model_catalog = lambda: {'models': []}
            module.rpc = lambda method, params: {}
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        log = (output / 'chromium.log').open('wb')
        chrome = subprocess.Popen([args.chromium, '--headless', '--no-sandbox', '--disable-dev-shm-usage',
                                   '--disable-background-networking', '--no-first-run',
                                   '--remote-debugging-address=127.0.0.1', '--remote-debugging-port=' + str(port),
                                   '--user-data-dir=' + str(output / 'browser-profile'), 'about:blank'],
                                  stdout=log, stderr=log)
        deadline = time.monotonic() + 15
        while True:
            if chrome.poll() is not None:
                raise RuntimeError('Chromium exited; inspect temporary chromium.log')
            try:
                with urllib.request.urlopen('http://127.0.0.1:' + str(port) + '/json/version', timeout=1) as response:
                    version = json.load(response)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise RuntimeError('Chromium startup timed out')
                time.sleep(.1)
        info = {'pid': os.getpid(), 'apiPort': case.fixture.api.server_port, 'cdpPort': port,
                'webSocket': version['webSocketDebuggerUrl'], 'browser': version.get('Browser'),
                'expiresAfterSeconds': 180}
        (output / 'fixture-info.json').write_text(json.dumps(info), encoding='utf-8')
        print(json.dumps(info), flush=True)
        stop.wait(180)
    finally:
        if chrome is not None and chrome.poll() is None:
            chrome.terminate()
            try:
                chrome.wait(timeout=5)
            except subprocess.TimeoutExpired:
                chrome.kill()
                chrome.wait(timeout=5)
        case.doCleanups()
        (output / 'FIXTURE_STOPPED').write_text('temporary servers and browser stopped', encoding='utf-8')


if __name__ == '__main__':
    main()
