"""Real loopback HTTP for the Windows adapter; synthetic state, no workers/models."""
import base64
import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import sys
import sqlite3
from types import SimpleNamespace
import threading
import time
import unittest
from unittest.mock import patch
from http.server import ThreadingHTTPServer
import test_claude_bridge

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'services/bridge'),str(ROOT/'services/api')]
import desktop_bridge as desktop
import native_sessions
from image_attachments import MAX_REQUEST_BYTES
CODEX='11111111-1111-1111-1111-111111111111'

class WindowsAdapterTests(unittest.TestCase):
    def setUp(self):
        self.fixture=test_claude_bridge.BridgeTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.root=Path(self.fixture.tmp.name);self.claude=self.fixture.bridge
        self.addCleanup(patch.stopall)
        patch.object(native_sessions,'CONFIGURED_PROJECT_ROOTS',list(native_sessions.CONFIGURED_PROJECT_ROOTS)).start()
        patch.object(desktop,'PORT',desktop.PORT).start()
        patch.object(desktop,'THREAD_METADATA_READER',desktop.THREAD_METADATA_READER).start()
        with patch.dict(os.environ,WORKANYWHERE_CONFIG=str(self.root/'config.json')),patch.dict(sys.modules,claude_bridge=self.claude):
            spec=importlib.util.spec_from_file_location('windows_adapter_test',ROOT/'services/bridge/windows_multi_bridge.py')
            self.adapter=importlib.util.module_from_spec(spec);spec.loader.exec_module(self.adapter)
        for name,value in [('HOME',self.root),('TOKEN_FILE',self.root/'token'),('CHAT_ROOT',self.root/'quick'),('QUEUE_DIR',self.root/'pending'),('JOBS',{}),('QUEUE_WORKERS',set()),('THREAD_CACHE',{CODEX:{'id':CODEX,'cwd':str(self.root)}}),('THREAD_CACHE_AT',time.monotonic())]:
            patch.object(desktop,name,value).start()
        patch.object(desktop,'run_turn',lambda *args:None).start()
        patch.object(desktop,'queue_worker',lambda *args:None).start()
        self.server=ThreadingHTTPServer(('127.0.0.1',0),self.adapter.Handler)
        threading.Thread(target=self.server.serve_forever,daemon=True).start()
        self.addCleanup(self.server.server_close);self.addCleanup(self.server.shutdown)

    def post(self,path,payload,token='test-token',length=None):
        conn=http.client.HTTPConnection('127.0.0.1',self.server.server_port,timeout=20)
        self.addCleanup(conn.close)
        body=json.dumps(payload,ensure_ascii=False).encode()
        headers={'Content-Type':'application/json','X-Voiceide-Bridge-Token':token}
        if length is not None:headers['Content-Length']=str(length)
        conn.request('POST',path,body=body,headers=headers);response=conn.getresponse()
        return response.status,json.loads(response.read())

    def attachment(self,raw,name='文件 notes.bin'):
        return {'name':name,'type':'application/octet-stream','data':'data:application/octet-stream;base64,'+base64.b64encode(raw).decode()}

    def test_forward_export_routes_to_the_selected_provider_without_starting_turns(self):
        accepted = self.fixture.submit(text='Claude original')
        path = '/threads/' + accepted['thread_id'] + '/forward'
        code, packet = self.post(path, {'message_ids': ['local:' + accepted['job_id']]})
        self.assertEqual(code, 200, packet)
        self.assertEqual(packet['package']['messages'][0]['text'], 'Claude original')
        with patch.object(desktop, 'history', return_value={'messages': [
                {'id': 'native', 'role': 'assistant', 'text': 'Codex original'}]}), \
                patch.object(desktop.GEMINI, 'has_thread', return_value=False), \
                patch.object(desktop, 'project_roots', return_value=[{'root': str(self.root)}]):
            code, packet = self.post('/threads/' + CODEX + '/forward', {'message_ids': ['native']})
        self.assertEqual(code, 200, packet)
        self.assertEqual(packet['package']['messages'][0]['text'], 'Codex original')
        self.assertEqual(self.post(path, {'message_ids': ['local:' + accepted['job_id']]}, token='wrong')[0], 403)

    def test_delivery_journal_routes_claude_and_codex_and_rejects_changed_target(self):
        import uuid
        thread = self.fixture.submit()['thread_id']
        first, second = uuid.uuid4().hex, uuid.uuid4().hex
        file = {'id': 'c' * 32, **self.attachment(b'exact target bytes')}
        packet = {'version': 1, 'target': {'kind': 'thread', 'thread_id': thread},
                  'turn': {'text': 'forwarded body', 'files': [file]}}
        code, accepted = self.post('/forward-deliveries/' + first, packet)
        self.assertEqual(code, 202, accepted); self.assertIn(first, self.claude.STATE['jobs'])
        self.assertNotIn(first, desktop.JOBS)
        packet['target']['thread_id'] = CODEX
        with patch.object(desktop.GEMINI, 'has_thread', return_value=False):
            code, accepted = self.post('/forward-deliveries/' + second, packet)
            self.assertEqual(code, 202, accepted); self.assertIn(second, desktop.JOBS)
            self.assertEqual(self.post('/forward-deliveries/' + second, packet)[0], 202)
        self.assertEqual(desktop.asset_store().read(CODEX, 'c' * 32)[1], b'exact target bytes')
        self.assertEqual(self.claude.asset_store().read(thread, 'c' * 32)[1], b'exact target bytes')
        self.assertEqual(self.post('/forward-deliveries/' + first, packet)[0], 409)
        self.assertEqual(self.post('/forward-deliveries/' + second, packet, token='wrong')[0], 403)

    def test_quick_claude_twenty_mib_saved_without_model_or_old_proxy_limit(self):
        raw=bytes(range(256))*(20*1024*1024//256)
        from test_api_machines import MachineRoutingTests
        cloud=MachineRoutingTests();cloud.setUp();self.addCleanup(cloud.tearDown)
        cloud.use({'jontyhuang':{'machines':[{'id':'217','label':'Windows test','bridge_port':self.server.server_port,'bridge_token_file':str(self.root/'token')}]}})
        code,result=cloud.call_json('/api/codex/quick-chat?machine=217',{'provider':'claude','text':'','confirmed':True,'mode':'queue','files':[self.attachment(raw)]})
        self.assertEqual(code,202,result);self.assertEqual(result['status'],'waiting')
        job=self.claude.STATE['jobs'][result['job_id']]
        metadata=next(json.loads(line) for line in job['input_text'].splitlines() if line.startswith('{'))
        target=Path(metadata['path']);self.assertTrue(target.is_relative_to(self.root))
        self.assertEqual(hashlib.sha256(target.read_bytes()).digest(),hashlib.sha256(raw).digest())
        self.assertEqual(metadata['name'],'文件 notes.bin')

    def test_codex_quick_and_existing_queue_preserve_files(self):
        for path in ['/quick-chat','/threads/'+CODEX+'/turns']:
            raw=b'codex attachment '*4000
            code,result=self.post(path,{'provider':'codex','text':'inspect','confirmed':True,'mode':'queue','files':[self.attachment(raw)]})
            self.assertEqual(code,202,result)
            job=desktop.JOBS[result['job_id']]
            metadata=next(json.loads(line) for line in job['input_text'].splitlines() if line.startswith('{'))
            self.assertEqual(Path(metadata['path']).read_bytes(),raw)
            if path!='/quick-chat':
                record=json.loads((desktop.QUEUE_DIR/(result['job_id']+'.json')).read_text(encoding='utf-8'))
                self.assertEqual(record['thread_id'],CODEX)

    def test_provider_validation_authorization_and_wire_limit(self):
        for value in [[],{'provider':'unknown'}]:self.assertEqual(self.post('/quick-chat',value)[0],400)
        self.assertEqual(self.post('/quick-chat',{},token='wrong')[0],403)
        self.assertEqual(self.post('/quick-chat',{},length=MAX_REQUEST_BYTES+1)[0],413)
        self.assertFalse(self.claude.STATE['jobs']);self.assertFalse(desktop.JOBS)

    def test_project_merge_does_not_mutate_cache_or_relabel_gemini(self):
        cached={'projects':[{'id':'g','provider':'gemini','threads':[]}],'providers':[{'id':'codex','ready':True},{'id':'gemini','ready':True}], 'image_paste':True,'file_attachments':True}
        with patch.object(desktop,'get_projects_snapshot',return_value=cached):
            one=self.adapter.projects();two=self.adapter.projects()
        self.assertEqual(len(cached['projects']),1)
        self.assertEqual(one['projects'][0]['provider'],'gemini')
        self.assertEqual(len(one['projects']),len(two['projects']))
        self.assertTrue(one['image_paste']);self.assertTrue(one['file_attachments'])
        self.assertEqual(one.get('shared_project_exports'),1)
        self.assertEqual(one.get('message_image_exports'),1)
        self.assertEqual(desktop.PORT,19000)

    def test_explicit_external_project_grant_preserves_resolved_boundary(self):
        home=self.root/'home';extra=self.root/'extra';outside=self.root/'denied'
        for path in (home,extra,outside):path.mkdir()
        with patch.object(native_sessions,'HOME',home),patch.object(native_sessions,'CONFIGURED_PROJECT_ROOTS',[str(extra)]):
            self.assertEqual(native_sessions.allowed_root(str((extra/'child').resolve())),str((extra/'child').resolve()))
            self.assertEqual(native_sessions.allowed_root(str((home/'child').resolve())),str((home/'child').resolve()))
            self.assertIsNone(native_sessions.allowed_root(str(outside)))
            try:(extra/'escape').symlink_to(outside,target_is_directory=True)
            except OSError:pass
            else:self.assertIsNone(native_sessions.allowed_root(str(extra/'escape')))
        with patch.object(native_sessions,'HOME',home),patch.object(native_sessions,'CONFIGURED_PROJECT_ROOTS',['relative']):
            self.assertIsNone(native_sessions.allowed_root(str(extra)))

    def test_sqlite_account_filter_is_not_bypassed_by_supplemental_index(self):
        home=self.root/'codex-home# space';home.mkdir()
        (home/'auth.json').write_text(json.dumps({'tokens':{'account_id':'account-a'}}))
        with sqlite3.connect(home/'state_5.sqlite') as db:
            db.execute('CREATE TABLE threads(id,cwd,name,preview,title,updated_at,model,archived,creator_account_id,source)')
            db.executemany('INSERT INTO threads VALUES(?,?,?,?,?,?,?,?,?,?)',[
                ('mine',str(self.root),'Mine','','Old',100,'default',0,'account-a','appServer'),
                ('other',str(self.root),'Other','','Other',100,'default',0,'account-b','appServer'),
                ('legacy',str(self.root),'Legacy','','Legacy',100,'default',0,None,'cli'),
                ('archived',str(self.root),'Archived','','Archived',100,'default',1,'account-a','cli')])
        with patch.object(desktop,'CODEX_HOME',home),patch.object(desktop,'project_roots',return_value=[{'id':'p','name':'P','root':str(self.root)}]),patch.object(desktop,'gemini_ready',return_value=False),patch.object(desktop,'rpc',side_effect=AssertionError('metadata must not hydrate app-server')),patch.object(desktop.subprocess,'run',return_value=SimpleNamespace(stdout=b'{"threads":[]}')):
            result=desktop.threads_snapshot()
            self.assertEqual({t['id'] for p in result['projects'] for t in p['threads']},{'mine','legacy'})
            (home/'auth.json').write_text('{}')
            with self.assertRaises(RuntimeError):self.adapter.cached_account_threads()

    def test_registered_quick_chat_roots_keep_existing_project_identity(self):
        home=self.root/'profile';home.mkdir();index=home/'codex';index.mkdir()
        quick=self.root/'old quick chats';quick.mkdir();registry=home/'.config/voice-ide/quick-chat-roots.json';registry.parent.mkdir(parents=True)
        registry.write_text(json.dumps([str(quick),str(quick),'relative',str(self.root/'missing')]))
        with sqlite3.connect(index/'state_5.sqlite') as db:
            db.execute('CREATE TABLE projects(id,name,position)');db.execute('CREATE TABLE project_roots(project_id,path,position)')
        with patch.object(desktop,'HOME',home),patch.object(desktop,'CODEX_HOME',index),patch.object(desktop,'CHAT_ROOT',home/'default-chat'),patch.object(desktop,'CUSTOM_PROJECTS_FILE',home/'none.json'):
            roots=desktop.project_roots()
            self.assertEqual(len(roots),1);self.assertEqual(Path(roots[0]['root']),quick.resolve())
            self.assertTrue(roots[0]['plain_chat'])
            self.assertEqual(roots[0]['id'],str(desktop.uuid.uuid5(desktop.uuid.NAMESPACE_URL,'workanywhere-chat:'+str(home/'default-chat').lower())))

if __name__=='__main__':unittest.main()
