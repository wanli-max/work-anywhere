"""Real cloud-to-desktop HTTP tests using independent temporary machine roots."""
import importlib.util
import json
from pathlib import Path
import sys
import unittest
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'services/bridge'), str(ROOT / 'services/api')]
from file_preview import preview_file

THREAD = '11111111-1111-1111-1111-111111111111'


class PreviewRoutingTests(unittest.TestCase):
    def setUp(self):
        from test_api_machines import MachineRoutingTests
        self.fixture = MachineRoutingTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.machines = {}
        for name in ('217', '218'):
            root = Path(self.fixture.tmp.name) / name / 'project 中文'
            root.mkdir(parents=True)
            (root / '.gitignore').write_text('ignore_docs/\n')
            notes = root / 'ignore_docs'
            notes.mkdir()
            (notes / 'report with space.txt').write_text('answer from machine ' + name, encoding='utf-8')
            extra = root.parent / 'authorized other project'
            extra.mkdir()
            (extra / 'different name.py').write_text('# authorized ' + name, encoding='utf-8')
            spec = importlib.util.spec_from_file_location('preview_machine_' + name, ROOT / 'services/bridge/desktop_bridge.py')
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            module.TOKEN_FILE = getattr(self.fixture, 'token' + name)
            module.visible_thread = lambda tid, root=root: {'cwd': str(root)} if tid == THREAD else None
            module.project_roots = lambda root=root: [{'id': 'project', 'root': str(root)}]
            # Supply the same trusted local grants that the config reader would
            # provide, without touching the user's real per-device config.
            module.preview_file = lambda path, cwd, project_root, extra=extra: preview_file(path, cwd, project_root, allowed_roots=[extra])
            getattr(self.fixture, 'b' + name).server.RequestHandlerClass = module.Handler
            self.machines[name] = (root, extra, module)

    def get(self, path, machine='217'):
        query = urlencode({'path': str(path), 'machine': machine})
        return self.fixture.call_json('/api/codex/threads/' + THREAD + '/file?' + query)

    def test_same_relative_path_reads_only_selected_machine(self):
        for machine in self.machines:
            code, data = self.get('ignore_docs/report with space.txt', machine)
            self.assertEqual(code, 200)
            self.assertEqual(data['text'], 'answer from machine ' + machine)

    def test_dynamic_authorized_roots_and_file_uris(self):
        for machine, (root, extra, module) in self.machines.items():
            target = extra / 'different name.py'
            for path in (target, target.as_uri(), str(target) + ':7', str(target) + '#L7'):
                with self.subTest(machine=machine, path=path):
                    code, data = self.get(path, machine)
                    self.assertEqual(code, 200)
                    self.assertEqual(data['text'], target.read_bytes().decode('utf-8'))
            # Grants belong to the target machine, not a path accepted elsewhere.
            other_machine = '218' if machine == '217' else '217'
            self.assertEqual(self.get(target, other_machine)[0], 403)
            self.assertEqual(self.get('../authorized other project/different name.py', machine)[0], 403)

    @unittest.skipUnless(__import__('shutil').which('node'), 'Node.js required for browser integration; run on browser test host')
    def test_browser_clicks_dynamic_paths_through_real_http(self):
        import os
        import subprocess
        for name, (root, extra, module) in self.machines.items():
            module.threads_snapshot = lambda name=name: {'projects': [{'id': 'project', 'name': 'Project', 'threads': [{'id': THREAD, 'title': 'Preview ' + name, 'status': {'type': 'idle'}, 'updated_at': 300}]}]}
            target = root / 'ignore_docs/report with space.txt'
            text = ('[relative](ignore_docs/report%20with%20space.txt) '
                    + '[cross](' + str(extra / 'different name.py') + ') '
                    + '[uri](' + target.as_uri() + ') '
                    + '[line](' + str(target) + ':7)')
            module.history = lambda thread_id, cursor, limit=20, text=text: {'messages': [{'id': 'assistant', 'role': 'assistant', 'text': text}], 'next_cursor': None}
            module.model_catalog = lambda: {'models': []}
            module.rpc = lambda method, params: {}
        env = {**os.environ, 'PREVIEW_API_URL': 'http://127.0.0.1:' + str(self.fixture.api.server_port)}
        result = subprocess.run(['node', str(ROOT / 'scripts/test_preview_browser.cjs')], cwd=ROOT, env=env, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout.decode(errors='replace') + result.stderr.decode(errors='replace'))
        print(result.stdout.decode(errors='replace'))

    def test_distinct_missing_denied_type_context_and_offline_errors(self):
        self.assertEqual(self.get('missing.txt')[0], 404)
        root, extra, module = self.machines['217']
        binary = root / 'unsupported.bin'
        binary.write_bytes(b'not supported')
        self.assertEqual(self.get(binary)[0], 415)
        outside = root.parent / 'unauthorized.txt'
        outside.write_text('not authorized')
        self.assertEqual(self.get(outside)[0], 403)
        module.visible_thread = lambda tid: {}
        # An empty record is an unknown thread, while an existing record lacking
        # a valid cwd must be reported as stale context, not a missing file.
        module.visible_thread = lambda tid: {'id': tid}
        code, data = self.get('anything.txt')
        self.assertEqual(code, 409)
        self.assertIn('工作目录', data['error'])
        from test_api_machines import closed_port
        self.fixture.use({'jontyhuang': {'machines': [self.fixture.machine('217', bridge_port=closed_port())]}})
        self.assertEqual(self.get('anything.txt')[0], 503)


if __name__ == '__main__':
    unittest.main()
