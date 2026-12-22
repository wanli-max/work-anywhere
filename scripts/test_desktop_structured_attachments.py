"""Desktop attachment queue/history/resource integration; synthetic IPC receipts, no live chats/models."""
import json
import os
import base64
from pathlib import Path
import urllib.error
import urllib.request
from urllib.parse import urlencode
import unittest
import sys
from types import SimpleNamespace
from unittest.mock import patch
import test_desktop_queue as fixture
from test_attachment_store import AID, PNG, image
from attachment_recovery_checks import check_resource_recovery

bridge=fixture.bridge
THREAD,OTHER=fixture.THREAD,fixture.OTHER


class DesktopAssetTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixture.QueueTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.root=self.fixture.root;self.turns=[]
        for name,value in [('HOME',self.root),('queue_worker',lambda *args:None),
                           ('visible_thread',lambda tid:{'cwd':str(self.root)} if tid in (THREAD,OTHER) else None),
                           ('rpc',lambda *args,**kwargs:{'data':self.turns})]:
            item=patch.object(bridge,name,value);item.start();self.addCleanup(item.stop)

    def call(self,path,payload=None,token='test-token'):
        headers={'X-Voiceide-Bridge-Token':token}
        raw=None
        if payload is not None:raw=json.dumps(payload).encode();headers['Content-Type']='application/json'
        request=urllib.request.Request('http://127.0.0.1:'+str(self.fixture.server.server_port)+path,data=raw,headers=headers)
        try:response=urllib.request.urlopen(request,timeout=5)
        except urllib.error.HTTPError as error:response=error
        with response:return response.status,response.read(),dict(response.headers)

    def test_preview_and_download_only_share_verified_sibling_roots(self):
        first = self.root / 'primary'
        second = self.root / 'secondary'
        first.mkdir()
        second.mkdir()
        target = second / 'example.md'
        target.write_bytes(b'# Same native project')
        roots = [{'id': 'shared', 'root': str(root)} for root in (first, second)]
        query = urlencode({'path': str(target)})
        with (patch.object(bridge, 'project_roots', return_value=roots),
              patch.object(bridge, 'visible_thread', return_value={'cwd': str(first)}),
              patch.object(bridge.file_access, 'configured_preview_roots', return_value=[]),
              patch.object(bridge.GEMINI, 'has_thread', return_value=False)):
            for endpoint in ('file', 'download'):
                self.assertEqual(self.call(f'/threads/{THREAD}/{endpoint}?{query}')[0], 403)
            for project in roots:
                project['native_project_id'] = 'verified'
            code, body, _ = self.call(f'/threads/{THREAD}/file?{query}')
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)['text'], '# Same native project')
            code, body, _ = self.call(f'/threads/{THREAD}/download?{query}')
            self.assertEqual(code, 200)
            self.assertEqual(body, target.read_bytes())

    def submit(self,text='  original\nwords  '):
        code,raw,_=self.call('/threads/'+THREAD+'/turns',{'confirmed':True,'mode':'queue','text':text,'images':[image()]})
        self.assertEqual(code,202,raw)
        result=json.loads(raw)
        self.assertEqual(result['attachments'][0]['id'],AID)
        return result

    @staticmethod
    def receipt(prompt,thread=THREAD,ident='receipt',**changes):
        return {'id':ident,'type':'functionCallOutput','namespace':'codex_app','name':'send_message_to_thread',
                'output':'<codex_delegation>\n  <source_thread_id>'+thread+'</source_thread_id>\n  <input>'+prompt+'</input>\n</codex_delegation>',**changes}

    def dispatch(self,accepted):
        jid=accepted['job_id'];job=bridge.JOBS[jid];prompt=job['input_text'];written=[]
        def ipc(*args,**kwargs):
            written.append(json.loads(kwargs['input']))
            return SimpleNamespace(stdout=b'{"delivered":true}',returncode=0)
        with patch.object(bridge.subprocess,'run',side_effect=ipc):
            self.assertIsNotNone(bridge.claim_waiting_job(jid));bridge.send_claimed_job(jid)
        actual=written[0]['text']
        if job.get('_forward_delivery'):
            self.assertTrue(actual.startswith(prompt+'\n\n<work_anywhere_delivery>'))
        else:self.assertEqual(actual,prompt)
        self.assertEqual(bridge.JOBS[jid]['status'],'delivered')
        return actual

    def test_queue_keeps_original_text_and_public_metadata_with_exact_bytes(self):
        accepted=self.submit();jid=accepted['job_id']
        saved=json.loads((bridge.QUEUE_DIR/(jid+'.json')).read_text(encoding='utf-8'))
        self.assertEqual(saved['draft_text'],'  original\nwords  ')
        self.assertEqual(saved['attachments'],accepted['attachments'])
        self.assertIn('图片查看工具',saved['input_text'])
        self.assertEqual(accepted['attachments'][0]['delivery'],'file_tool')
        code,raw,_=self.call('/jobs/'+jid)
        self.assertEqual(code,200);self.assertEqual(json.loads(raw)['input_text'],'  original\nwords  ')
        self.assertNotIn(str(self.root).encode(),raw)
        code,raw,_=self.call('/threads/'+THREAD+'/attachments/'+AID)
        self.assertEqual((code,raw),(200,PNG))
        self.assertEqual(self.call('/threads/'+OTHER+'/attachments/'+AID)[0],404)
        self.assertEqual(self.call('/threads/'+THREAD+'/attachments/'+AID,token='bad')[0],403)

    def test_trusted_receipt_restores_body_and_image_after_consumed_queue_and_memory_reset(self):
        accepted=self.submit(text='');prompt=self.dispatch(accepted)
        self.assertFalse(list(bridge.QUEUE_DIR.glob(accepted['job_id']+'*.json')))
        bridge.JOBS.clear()
        self.turns=[{'id':'turn','status':'completed','completedAt':1,'items':[self.receipt(prompt)]}]
        code,raw,_=self.call('/threads/'+THREAD)
        self.assertEqual(code,200,raw);row=json.loads(raw)['messages'][0]
        self.assertEqual(row['text'],'');self.assertEqual(row['attachments'],accepted['attachments'])
        self.assertNotIn('_bridge_delivery',row)
        self.assertNotIn(str(self.root).encode(),raw)
        self.assertEqual(bridge.asset_store().for_message(THREAD,'turn:receipt')[0]['id'],AID)
        check_resource_recovery(self, bridge.asset_store().directory, THREAD, AID, PNG,
            lambda: self.call('/threads/' + THREAD + '/attachments/' + AID))

    def test_ordinary_text_tampered_receipt_and_other_thread_do_not_claim_assets(self):
        accepted=self.submit();prompt=self.dispatch(accepted)
        self.turns=[{'id':'turn','status':'completed','completedAt':1,'items':[
            {'id':'ordinary','type':'userMessage','content':[{'type':'text','text':prompt}]},
            self.receipt(prompt+' changed',ident='tampered'),
            self.receipt(prompt,ident='other-namespace',namespace='untrusted')]}]
        code,raw,_=self.call('/threads/'+THREAD)
        self.assertEqual(code,200,raw)
        for row in json.loads(raw)['messages']:self.assertNotIn('attachments',row)
        self.turns=[{'id':'turn','status':'completed','completedAt':1,'items':[self.receipt(prompt,thread=OTHER)]}]
        rows=bridge.history(OTHER,None)['messages']
        self.assertNotIn('attachments',rows[0]);self.assertNotIn('_bridge_delivery',rows[0])

    def test_new_thread_binds_only_the_confirmed_created_thread(self):
        bundle=bridge.asset_store().prepare_tool_input('new thread words',[image()])
        jid='c'*32
        bridge.JOBS[jid]={'id':jid,'thread_id':None,'status':'queued','input_text':bundle['input_text'],
                          'draft_text':bundle['text'],'attachments':bundle['attachments'],'events':[],'attachment_schema':1}
        bridge.asset_store().bind(bundle['attachments'],None,jid,jid+':user',text=bundle['text'])
        response=SimpleNamespace(stdout=json.dumps({'delivered':True,'thread_id':OTHER}).encode())
        with patch.object(bridge,'THREAD_CACHE',{THREAD:{}}),patch.object(bridge.subprocess,'run',return_value=response):
            bridge.run_turn(jid,None,str(self.root),bundle['input_text'])
        self.assertEqual(bridge.JOBS[jid]['thread_id'],OTHER)
        self.assertEqual(bridge.asset_store().read(OTHER,AID)[1],PNG)
        self.turns=[{'id':'created-turn','status':'completed','completedAt':1,'items':[
            {'id':'first','type':'userMessage','content':[{'type':'text','text':bundle['input_text']}]}]}]
        row=bridge.history(OTHER,None)['messages'][0]
        self.assertEqual(row['text'],'new thread words');self.assertEqual(row['attachments'],bundle['attachments'])
        self.assertNotIn('_bridge_creation',row)
        wrong=bridge.history(THREAD,None)['messages'][0]
        self.assertNotIn('attachments',wrong)

    def test_created_delivery_index_failure_is_not_retried_or_reported_as_unsent(self):
        bundle=bridge.asset_store().prepare_tool_input('',[image()]);jid='d'*32
        bridge.JOBS[jid]={'id':jid,'thread_id':None,'status':'queued','input_text':bundle['input_text'],
                          'draft_text':'','attachments':bundle['attachments'],'events':[],'attachment_schema':1}
        bridge.asset_store().bind(bundle['attachments'],None,jid,jid+':user',text='')
        response=SimpleNamespace(stdout=json.dumps({'delivered':True,'thread_id':OTHER}).encode())
        with patch.object(bridge,'THREAD_CACHE',{THREAD:{}}),patch.object(bridge.subprocess,'run',return_value=response) as ipc, \
             patch('attachment_store.AttachmentStore.register_delivery',side_effect=OSError('synthetic disk error')):
            bridge.run_turn(jid,None,str(self.root),bundle['input_text'])
        self.assertEqual(ipc.call_count,1)
        self.assertEqual(json.loads(ipc.call_args.kwargs['input'])['title'],'附件消息')
        self.assertEqual(bridge.JOBS[jid]['thread_id'],OTHER)
        self.assertIn('桌面已接收',bridge.JOBS[jid]['error']);self.assertIn('勿重复发送',bridge.JOBS[jid]['error'])

    def test_corrupt_index_is_retriable_and_does_not_return_private_prompt(self):
        accepted=self.submit();prompt=self.dispatch(accepted)
        self.turns=[{'id':'turn','status':'completed','completedAt':1,'items':[self.receipt(prompt)]}]
        bridge.asset_store().database.write_bytes(b'not SQLite')
        for path in ('/threads/'+THREAD,'/threads/'+THREAD+'/attachments/'+AID):
            code,raw,_=self.call(path)
            self.assertEqual(code,503,raw);self.assertIn('error',json.loads(raw))
            self.assertNotIn(str(self.root).encode(),raw)


def browser_fixture():
    """Real API/relay/desktop storage, synthetic catalog and IPC receipts, never a live desktop send."""
    from test_attachment_http import AttachmentHTTPTests,checkerboard_png
    api=AttachmentHTTPTests();desktop=DesktopAssetTests()
    try:
        api.setUp();desktop.setUp()
        api.bridge.shutdown();api.bridge.server_close()
        api.relays.items['device']['local_port']=desktop.fixture.server.server_port
        bridge.JOBS.clear()
        for path in bridge.QUEUE_DIR.glob('*.json'):path.unlink()
        if os.environ.get('FORWARD_UI_TEST') == '1':
            import inbox
            for target, name, value in (
                (inbox, 'INBOX_DIR', api.root / 'forward-inbox'),
                (inbox, 'WORKSPACES_FILE', api.root / 'workspaces.json'),
                (bridge, 'project_roots', lambda: []),
                (bridge, 'match_project', lambda *args: {'root': str(desktop.root)})):
                active = patch.object(target, name, value); active.start(); desktop.addCleanup(active.stop)
            active = patch.object(api.api_module.Handler, 'on_inbox_received'); active.start(); desktop.addCleanup(active.stop)
        navigation = os.environ.get('QUEUE_NAVIGATION_TEST') == '1'
        original_history = bridge.history
        def navigation_history(thread_id, cursor, limit=20, **kwargs):
            if navigation and thread_id == OTHER:
                return {'messages': [{'id': 'other-fixture', 'role': 'assistant', 'text': 'Independent navigation fixture'}], 'next_cursor': None}
            return original_history(thread_id, cursor, limit, **kwargs)
        if navigation:
            from http.server import BaseHTTPRequestHandler
            class OfflineMachine(BaseHTTPRequestHandler):
                def log_message(self, *args): pass
                def do_GET(self):
                    body = b'{"error":"Synthetic offline machine","online":false,"projects":[]}'
                    self.send_response(503)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
            offline = api.start(OfflineMachine)
            workspace = api.root / 'workspaces.json'
            data = json.loads(workspace.read_text(encoding='utf-8'))
            other = {**data['alice']['machines'][0], 'id': 'other', 'label': 'Offline fixture', 'bridge_port': offline.server_port}
            data['alice']['machines'].append(other)
            workspace.write_text(json.dumps(data), encoding='utf-8')
        original_run=bridge.run_turn
        # POST's background dispatcher must never reach the real desktop pipe in this fixture.
        for name,value in [('run_turn',lambda *args:None),
                           ('history',navigation_history),
                           ('model_catalog',lambda:{'models':[{'id':'default','name':'Synthetic Codex','provider':'codex'}]}),
                           ('get_projects_snapshot',lambda:{'provider':'codex','desktop_ui':True,'device':'Synthetic desktop',
                            'image_paste':True,'file_attachments':True,'attachment_schema':1,'image_delivery':'file_tool',
                            'providers':[{'id':'codex','name':'Codex','ready':True}],
                            'projects':[{'id':'synthetic-project','name':'Synthetic project','provider':'codex','root':str(desktop.root),
                                         'threads':[{'id':THREAD,'title':'hello','provider':'codex','model':'default',
                                                     'status':{'type':'idle'},'updated_at':1,'can_cancel_queued':True,'can_edit_queued':True}]+([{'id':OTHER,'title':'Other isolated conversation','provider':'codex','status':{'type':'idle'},'updated_at':0}] if navigation else [])}]})]:
            item=patch.object(bridge,name,value);item.start();desktop.addCleanup(item.stop)
        caps=patch.object(bridge.codex_native,'probe_capabilities',return_value={});caps.start();desktop.addCleanup(caps.stop)
        picture=checkerboard_png()
        code,raw,_=desktop.call('/threads/'+THREAD+'/turns',{'confirmed':True,'mode':'queue','text':'  exact original  ','images':[image(raw=picture)]})
        if code!=202:raise RuntimeError('Synthetic initial queue failed')
        def settle():
            count=0
            for jid,job in list(bridge.JOBS.items()):
                if job['status'] not in ('waiting','queued'):continue
                claimed=bridge.claim_waiting_job(jid) if job['status']=='waiting' else None
                with patch.object(bridge.subprocess,'run',return_value=SimpleNamespace(stdout=b'{"delivered":true}',returncode=0)):
                    original_run(jid,THREAD,str(desktop.root),job['input_text'])
                if claimed:claimed.unlink(missing_ok=True)
                if job['status']!='delivered':raise RuntimeError('Synthetic IPC delivery failed')
                desktop.turns.insert(0,{'id':'turn-'+jid,'status':'completed','completedAt':1,
                                       'items':[desktop.receipt(job['input_text'],ident='receipt-'+jid)]})
                count+=1
            return count
        settle()
        print(json.dumps({'port':api.api.server_address[1],'thread':THREAD,'other_thread':OTHER if navigation else None,'asset':AID,'png':base64.b64encode(picture).decode(),
                          'session':api.api_module.Handler.session_store.create('alice',False),
                          'bob_session':api.api_module.Handler.session_store.create('bob',False),'delivery':'file_tool',
                          'boundary':'real API/relay/storage; synthetic catalog and desktop IPC; no models'}),flush=True)
        for line in sys.stdin:
            command=json.loads(line)
            if command['op']=='settle':print(json.dumps({'settled':settle()}),flush=True)
            elif command['op']=='fail':
                job=bridge.JOBS[command['job']]
                job['status']='failed';job['error']='synthetic queued failure '+job['id'];job.pop('started_at',None)
                (bridge.QUEUE_DIR/(job['id']+'.json')).write_text(json.dumps(job),encoding='utf-8')
                print(json.dumps({'failed':job['id']}),flush=True)
            elif command['op'] in ('offline', 'online'):
                api.relays.items['device']['local_port'] = 1 if command['op'] == 'offline' else desktop.fixture.server.server_port
                print(json.dumps({'online': command['op'] == 'online'}), flush=True)
            elif command['op']=='stop':break
    finally:
        desktop.doCleanups();api.doCleanups()


if __name__=='__main__':
    if '--browser-fixture' in sys.argv:browser_fixture()
    else:unittest.main()
