"""Scoped assistant raster reads over actual API, relay and bridge; no models."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from urllib.parse import urlencode
from unittest.mock import patch
import test_attachment_http as fixture
PNG = fixture.PNG
from file_preview import normalize_markdown_links

class LocalImageHTTPTests(unittest.TestCase):
    def setUp(self):
        self.case = fixture.AttachmentHTTPTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.root = Path(self.case.b.STATE['threads'][self.case.thread]['cwd'])
        self.image = self.root / '测试 image.png'
        self.image.write_bytes(PNG)

    def read(self, path=None, **kw):
        return self.case.call(self.case.base + '/image?' + urlencode({'machine':'host/device', 'path':str(path or self.image)}), **kw)

    def test_exact_bytes_mime_relative_absolute_and_file_uri(self):
        for path in (self.image.name, str(self.image), self.image.as_uri()):
            code, raw, headers = self.read(path)
            self.assertEqual((code, raw), (200, PNG))
            self.assertEqual(headers['Content-Type'], 'image/png')
            self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
            self.assertIn('no-store', headers['Cache-Control'])

    def test_no_login_or_other_account(self):
        self.assertEqual(self.read(user=None)[0], 401)
        self.assertEqual(self.read(user='bob')[0], 503)

    def test_missing_directory_spoof_and_private(self):
        self.assertEqual(self.read(self.root / 'missing.png')[0], 404)
        self.assertEqual(self.read(self.root)[0], 415)
        self.image.write_text('<svg xmlns="http://www.w3.org/2000/svg"></svg>')
        self.assertEqual(self.read()[0], 415)
        secret = self.root / '.ssh' / 'private.png'
        secret.parent.mkdir(exist_ok=True);secret.write_bytes(PNG)
        self.assertEqual(self.read(secret)[0], 403)

    def test_grant_and_revocation_no_relative_escape(self):
        with tempfile.TemporaryDirectory() as other:
            image = Path(other) / 'outside.png';image.write_bytes(PNG)
            with patch('file_preview._preview_config', return_value={'roots': [], 'project_files': []}):
                self.assertEqual(self.read(image)[0], 403)
            with patch('file_preview._preview_config', return_value={'roots': [other], 'project_files': []}):
                self.assertEqual(self.read(image)[0], 200)
                self.assertEqual(self.read(os.path.relpath(image, self.root))[0], 403)
            with patch('file_preview._preview_config', return_value={'roots': [], 'project_files': []}):
                self.assertEqual(self.read(image)[0], 403)

    def test_text_channel_stays_text_only(self):
        code, _, _ = self.case.call(self.case.base + '/file?' + urlencode({'machine':'host/device','path':str(self.image)}))
        self.assertEqual(code, 415)

    def test_shared_raw_paths_stay_denied_but_bound_assets_work(self):
        self.case.submit_image()
        store=self.case.api_module.Handler.team_store
        share=store.upsert_share('alice','host','bob',['claude'])
        store.record_thread(self.case.thread,share,'claude')
        query=urlencode({'machine':share['machine_id'],'path':str(self.image)})
        self.assertEqual(self.case.call(self.case.base+'/image?'+query,user='bob')[0],403)
        self.assertEqual(self.case.call(self.case.base+'/attachments/'+fixture.AID+'?machine='+share['machine_id'],user='bob')[:2],(200,PNG))

    def test_raster_mime_sniff_ignores_filename_and_rejects_html(self):
        for raw,mime in ((b'GIF89a synthetic','image/gif'),(b'\xff\xd8\xff synthetic','image/jpeg'),(b'RIFF1234WEBP synthetic','image/webp')):
            self.image.write_bytes(raw)
            code,body,headers=self.read()
            self.assertEqual((code,body,headers.get('Content-Type')),(200,raw,mime))
        self.image.write_bytes(b'<html>not a PNG</html>')
        self.assertEqual(self.read()[0],415)

    def test_same_thread_uuid_on_two_machines_keeps_source_bytes(self):
        other=fixture.fixture.BridgeTests();other.setUp();self.addCleanup(other.doCleanups)
        bridge=other.bridge
        root=bridge.STATE_FILE.parent
        (root/self.image.name).write_bytes(PNG+b'second-device')
        bridge.STATE['threads'][self.case.thread]={'id':self.case.thread,'cwd':str(root)}
        server=self.case.start(bridge.Handler)
        self.case.relays.items['second']={'id':'second','label':'second','local_port':server.server_port,'token':bridge.TOKEN}
        query=urlencode({'machine':'host/second','path':self.image.name})
        self.assertEqual(self.case.call(self.case.base+'/image?'+query)[:2],(200,PNG+b'second-device'))
        self.assertEqual(self.read(self.image.name)[:2],(200,PNG))
        self.case.relays.items['second']['token']='wrong'
        self.assertEqual(self.case.call(self.case.base+'/image?'+query)[0],502)
        self.assertEqual(self.read(self.image.name)[:2],(200,PNG))

    def test_bound_maximum(self):
        with self.image.open('wb') as stream:
            stream.write(PNG);stream.truncate(20 * 1024 * 1024 + 1)
        self.assertEqual(self.read()[0], 413)

    def test_other_thread_cannot_use_same_path(self):
        original = self.case.base
        self.case.base = original[:-36] + '00000000-0000-0000-0000-000000000000'
        self.assertEqual(self.read()[0], 404)

    def test_gemini_thread_reads_own_brain_image_only(self):
        b = self.case.b
        fake_home = Path(self.case.root) / 'home-brain'
        own_id = '498b5bc7-a242-490b-9ae2-b23dd5772f9c'
        other_id = '99999999-9999-4999-8999-999999999999'
        own_brain = fake_home / '.gemini' / b.native_sessions.GEMINI_CLI_STORE / 'brain' / own_id
        other_brain = fake_home / '.gemini' / b.native_sessions.GEMINI_CLI_STORE / 'brain' / other_id
        sys_dir = own_brain / '.system_generated'
        sys_dir.mkdir(parents=True)
        other_brain.mkdir(parents=True)
        own_img = own_brain / 'diagram.png'
        own_img.write_bytes(PNG)
        other_img = other_brain / 'other.png'
        other_img.write_bytes(PNG)
        sys_img = sys_dir / 'internal.png'
        sys_img.write_bytes(PNG)
        thread = b.STATE['threads'][self.case.thread]
        orig_provider, orig_native = thread.get('provider'), thread.get('native_id')
        try:
            with patch.object(b.native_sessions, 'HOME', fake_home):
                # Non-Gemini thread cannot read Gemini brain image.
                thread['provider'] = 'codex'
                thread['native_id'] = own_id
                self.assertEqual(self.read(str(own_img))[0], 403)
                # Gemini thread can read its own brain image, but NOT another thread's or .system_generated.
                thread['provider'] = 'gemini'
                self.assertEqual(self.read(str(own_img))[:2], (200, PNG))
                self.assertEqual(self.read(str(other_img))[0], 403)
                self.assertEqual(self.read(str(sys_img))[0], 403)
        finally:
            thread['provider'] = orig_provider
            if orig_native is None:
                thread.pop('native_id', None)
            else:
                thread['native_id'] = orig_native

    def test_only_explicit_markdown_images_repaired_outside_code(self):
        text = '![图](测试 image.png) `![图](测试 image.png)` ordinary 测试 image.png'
        self.assertEqual(normalize_markdown_links('[下载](测试 image.PNG) `[代码](测试 image.PNG)`'),
                         '[下载](%E6%B5%8B%E8%AF%95%20image.PNG) `[代码](测试 image.PNG)`')
        self.assertEqual(normalize_markdown_links('[网页](https://example.com) [图](x [1].png)'),
                         '[网页](https://example.com) [图](x%20%5B1%5D.png)')
        result = normalize_markdown_links(text)
        self.assertIn('![图](%E6%B5%8B%E8%AF%95%20image.png)', result)
        self.assertIn('`![图](测试 image.png)` ordinary 测试 image.png', result)

class OtherBridgeImageTests(unittest.TestCase):
    def test_desktop_codex_project_scope(self):
        import test_desktop_structured_attachments as desktop
        case=desktop.DesktopAssetTests();case.setUp();self.addCleanup(case.doCleanups)
        picture=case.root/'image.png';picture.write_bytes(PNG)
        with patch.object(desktop.bridge,'project_roots',return_value=[{'root':str(case.root)}]):
            code,raw,_=case.call('/threads/'+desktop.THREAD+'/image?'+urlencode({'path':str(picture)}))
            self.assertEqual((code,raw),(200,PNG))
            self.assertEqual(case.call('/threads/'+desktop.THREAD+'/image?path=image.png',token='wrong')[0],403)

    def test_desktop_gemini_scope(self):
        import test_gemini_queue_edit as gemini
        case=gemini.GeminiQueueEditTests();case.setUp();self.addCleanup(case.doCleanups)
        picture=case.root/'image.png';picture.write_bytes(PNG)
        import urllib.request
        request=urllib.request.Request('http://127.0.0.1:%d/threads/%s/image?path=image.png'%(case.fixture.server.server_port,gemini.fixture.THREAD),headers={'X-Voiceide-Bridge-Token':'test-token'})
        with urllib.request.urlopen(request,timeout=5) as response:self.assertEqual((response.status,response.read()),(200,PNG))
        vector=case.root/'diagram.svg';vector.write_text('<svg xmlns="http://www.w3.org/2000/svg"><text>desktop Gemini</text></svg>')
        request=urllib.request.Request('http://127.0.0.1:%d/threads/%s/vector?path=diagram.svg'%(case.fixture.server.server_port,gemini.fixture.THREAD),headers={'X-Voiceide-Bridge-Token':'test-token'})
        with urllib.request.urlopen(request,timeout=5) as response:
            self.assertEqual(response.status,200);self.assertEqual(response.headers['Content-Type'],'image/svg+xml');self.assertIn(b'desktop Gemini',response.read())

    def test_standalone_gemini_scope(self):
        import importlib.util,threading,urllib.request
        from http.server import ThreadingHTTPServer
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);(root/'image.png').write_bytes(PNG);(root/'token').write_text('synthetic-token')
            with patch('pathlib.Path.home',return_value=root),patch.dict(fixture.os.environ,VOICEIDE_BRIDGE_TOKEN_FILE=str(root/'token')):
                spec=importlib.util.spec_from_file_location('local_image_standalone',fixture.ROOT/'services/bridge/gemini_standalone_bridge.py')
                module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
            tid='11111111-1111-4111-8111-111111111111'
            module.BRIDGE.state['threads'][tid]={'cwd':str(root)}
            server=ThreadingHTTPServer(('127.0.0.1',0),module.Handler)
            worker=threading.Thread(target=server.serve_forever,daemon=True);worker.start()
            try:
                request=urllib.request.Request('http://127.0.0.1:%d/threads/%s/image?path=image.png'%(server.server_port,tid),headers={'X-Voiceide-Bridge-Token':'synthetic-token'})
                with urllib.request.urlopen(request,timeout=5) as response:self.assertEqual((response.status,response.read()),(200,PNG))
                (root/'diagram.svg').write_text('<svg xmlns="http://www.w3.org/2000/svg"><text>standalone Gemini</text></svg>')
                request=urllib.request.Request('http://127.0.0.1:%d/threads/%s/vector?path=diagram.svg'%(server.server_port,tid),headers={'X-Voiceide-Bridge-Token':'synthetic-token'})
                with urllib.request.urlopen(request,timeout=5) as response:
                    self.assertEqual(response.status,200);self.assertEqual(response.headers['Content-Type'],'image/svg+xml');self.assertIn(b'standalone Gemini',response.read())
            finally:server.shutdown();server.server_close();worker.join()

def browser_fixture(long_history=False):
    import sys
    case = fixture.AttachmentHTTPTests()
    try:
        case.setUp()
        root = Path(case.b.STATE['threads'][case.thread]['cwd'])
        picture = root / '测试 image.png';picture.write_bytes(fixture.checkerboard_png())
        (root / '原图 01.PNG').write_bytes(fixture.checkerboard_png())
        native = root / 'local-image-native.jsonl'
        rows = [
            {'uuid': 'image-user', 'type':'user', 'message':{'content':'ordinary 测试 image.png'}},
            {'uuid': 'image-assistant', 'parentUuid':'image-user', 'type':'assistant', 'message':{'content':[
                {'type':'text','text':'![合成图](测试 image.png)\n![缺失](missing.png)\n[查看原图](原图 01.PNG) [已移走的图](gone.webp)\n`![代码](code.png)`'}]}}]
        if long_history:
            rows = []
            for index in range(80):
                user_id, assistant_id = 'history-user-' + str(index), 'history-assistant-' + str(index)
                rows.append({'uuid': user_id, 'parentUuid': 'history-assistant-' + str(index - 1) if index else None,
                             'type': 'user', 'message': {'content': 'History user ' + str(index)}})
                rows.append({'uuid': assistant_id, 'parentUuid': user_id, 'type': 'assistant', 'message': {
                    'content': [{'type': 'text', 'text': 'History image ' + str(index) + '\n![合成图](测试 image.png)'}]}})
        native.write_text('\n'.join(json.dumps(row, ensure_ascii=False) for row in rows) + '\n', encoding='utf-8')
        other_thread = None
        if long_history:
            other_thread = case.fixture.submit(text='Synthetic empty recovery history')['thread_id']
            case.b.STATE['threads'][other_thread]['title'] = 'Other recovery thread'
        for job in case.b.STATE['jobs'].values(): job['status']='completed'
        case.b.STATE['threads'][case.thread]['native_path']=str(native)
        with case.b.LOCK: case.b.save({})
        import hashlib
        print(json.dumps({'port':case.api.server_address[1], 'thread':case.thread,
            'history_pairs': 80 if long_history else 1,
            'other_thread': other_thread,
            'image_sha256': hashlib.sha256((root / '测试 image.png').read_bytes()).hexdigest(),
            'session':case.api_module.Handler.session_store.create('alice',False)}),flush=True)
        for line in sys.stdin:
            op=json.loads(line)['op']
            if op=='repair':
                (root / 'missing.png').write_bytes(fixture.checkerboard_png())
                print(json.dumps({'ok':True}),flush=True)
            elif op=='offline':
                case.relays.items['device']['local_port'] = 1
                print(json.dumps({'ok':True}),flush=True)
            elif op=='online':
                case.relays.items['device']['local_port'] = case.bridge.server_port
                print(json.dumps({'ok':True}),flush=True)
            elif op=='stop': break
    finally: case.doCleanups()

if __name__ == '__main__':
    import sys
    if '--long-browser-fixture' in sys.argv: browser_fixture(long_history=True)
    elif '--browser-fixture' in sys.argv: browser_fixture()
    else: unittest.main()
