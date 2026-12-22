"""Real cloud-to-desktop HTTP tests using independent temporary machine roots."""
import importlib.util
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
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
        home = patch('file_preview.Path.home', return_value=Path(self.fixture.tmp.name))
        home.start()
        self.addCleanup(home.stop)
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
            module.project_roots = lambda root=root, extra=extra: [
                {'id': 'project', 'native_project_id': 'project', 'root': str(root)},
                {'id': 'project', 'native_project_id': 'project', 'root': str(extra)},
            ]
            # Supply the same trusted local grants that the config reader would
            # provide, without touching the user's real per-device config.
            module.preview_file = preview_file
            getattr(self.fixture, 'b' + name).server.RequestHandlerClass = module.Handler
            self.machines[name] = (root, extra, module)

    def get(self, path, machine='217'):
        query = urlencode({'path': str(path), 'machine': machine})
        return self.fixture.call_json('/api/codex/threads/' + THREAD + '/file?' + query)

    def binary(self, path):
        import urllib.request, urllib.error
        request=urllib.request.Request('http://127.0.0.1:'+str(self.fixture.api.server_port)+path,headers={'X-WorkAnywhere-User':'jontyhuang'})
        try:response=urllib.request.urlopen(request,timeout=15)
        except urllib.error.HTTPError as error:response=error
        with response:return response.status,dict(response.headers),response.read()

    def test_registered_sibling_roots_are_scoped_and_revocable(self):
        for machine, (root, extra, module) in self.machines.items():
            target = extra / 'different name.py'
            self.assertEqual(self.get(target,machine)[0],200)
            module.project_roots = lambda root=root, extra=extra: [
                {'id': 'project', 'native_project_id': 'project', 'root': str(root)},
                {'id': 'project', 'native_project_id': 'unrelated', 'root': str(extra)},
            ]
            self.assertEqual(self.get(target,machine)[0],403)
            self.assertEqual(self.get('ignore_docs/report with space.txt',machine)[0],200)
            module.project_roots = lambda root=root: [{'id':'project','root':str(root)}]
            self.assertEqual(self.get(target,machine)[0],403)

    def test_twenty_mib_download_is_bounded_and_exact(self):
        import hashlib,tracemalloc
        _,extra,_=self.machines['217'];target=extra/'boundary.bin';chunk=b'z'*(1024*1024);digest=hashlib.sha256()
        with target.open('wb') as out:
            for _ in range(20):out.write(chunk);digest.update(chunk)
        tracemalloc.start()
        try:
            code,headers,raw=self.binary('/api/codex/threads/'+THREAD+'/download?'+urlencode({'path':str(target),'machine':'217'}))
            _,peak=tracemalloc.get_traced_memory()
        finally:tracemalloc.stop()
        self.assertEqual(code,200);self.assertEqual(len(raw),20*1024*1024);self.assertEqual(hashlib.sha256(raw).hexdigest(),digest.hexdigest())
        self.assertLess(peak,96*1024*1024,'single transfer remains bounded; cloud uses a spool')

    def test_original_binary_downloads_pdf_and_error_classification(self):
        for machine, (root, extra, module) in self.machines.items():
            for name, raw in [('产物 notes.docx',b'PK-original-docx'),('表格.xlsx',b'PK-original-xlsx'),('report.pdf',b'%PDF-1.4 synthetic'),('archive.zip',bytes(range(256))*4096),('readme.md',b'# original markdown')]:
                target=extra/name;target.write_bytes(raw)
                url='/api/codex/threads/'+THREAD+'/download?'+urlencode({'path':str(target),'machine':machine})
                code,headers,body=self.binary(url)
                self.assertEqual(code,200,body[:200]);self.assertEqual(body,raw)
                self.assertEqual(headers['Content-Type'],'application/octet-stream')
                self.assertTrue(headers['Content-Disposition'].startswith('attachment; filename*='))
                if name.endswith('.pdf'):
                    code,headers,body=self.binary('/api/codex/threads/'+THREAD+'/pdf?'+urlencode({'path':str(target),'machine':machine}))
                    self.assertEqual(code,200);self.assertEqual(body,raw);self.assertEqual(headers['Content-Type'],'application/pdf')
            for path,status in [(extra/'missing.docx',404),(root.parent/'denied.docx',403)]:
                if status==403:path.write_bytes(b'private outside file')
                code,_,body=self.binary('/api/codex/threads/'+THREAD+'/download?'+urlencode({'path':str(path),'machine':machine}))
                self.assertEqual(code,status,body);self.assertEqual(__import__('json').loads(body)['code'],'file_not_found' if status==404 else 'file_forbidden')
            invalid=extra/'invalid.pdf';invalid.write_bytes(b'not PDF')
            self.assertEqual(self.binary('/api/codex/threads/'+THREAD+'/pdf?'+urlencode({'path':str(invalid),'machine':machine}))[0],415)
            big=extra/'too-big.bin'
            with big.open('wb') as out:out.truncate(20*1024*1024+1)
            self.assertEqual(self.binary('/api/codex/threads/'+THREAD+'/download?'+urlencode({'path':str(big),'machine':machine}))[0],413)
            secret=extra/'.env';secret.write_bytes(b'synthetic secret')
            self.assertEqual(self.binary('/api/codex/threads/'+THREAD+'/download?'+urlencode({'path':str(secret),'machine':machine}))[0],403)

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
