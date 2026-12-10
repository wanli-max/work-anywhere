"""Claude catalog metadata only: no CLI model prompt, install or enable operation."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'services/bridge'))
import claude_plugins

class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.cwd=Path(self.tmp.name)
        self.data={'installed':[{'id':'enabled@official','scope':'user','enabled':True,'version':'1'},
            {'id':'disabled@official','scope':'user','enabled':False},
            {'id':'private@other-project','scope':'project','enabled':True},
            {'id':'unknown@scope','enabled':True}],
            'available':[{'pluginId':'enabled@official','name':'Enabled','description':'A searchable tool'},
                {'pluginId':'available@official','name':'Available','description':'Remote metadata'},
                {'pluginId':'../invalid','name':'Unsafe'}]}
    def run_catalog(self,query='',scope='global'):
        with patch.object(claude_plugins.subprocess,'run',return_value=SimpleNamespace(returncode=0,stdout=json.dumps(self.data),stderr='private credential text')) as run:
            result=claude_plugins.search_plugins('trusted-claude',self.cwd,query,scope=scope)
        return result,run
    def test_actual_cli_argv_cwd_and_no_model_or_mutation(self):
        result,run=self.run_catalog();args,kwargs=run.call_args
        self.assertEqual(args[0],['trusted-claude','plugin','list','--json','--available'])
        self.assertEqual(kwargs['cwd'],str(self.cwd.resolve()));self.assertNotIn('shell',kwargs)
        self.assertEqual(result['provider'],'claude');self.assertEqual(result['installed_count'],2)
        self.assertEqual({p['id'] for p in result['plugins']},{'enabled@official','disabled@official','available@official'})
        self.assertTrue(all(not p['invocable'] for p in result['plugins']))
        self.assertTrue(all('mention_path' not in p for p in result['plugins']))
    def test_installed_keyword_clear_disabled_and_no_match(self):
        rows,_=self.run_catalog('searchable');self.assertEqual([p['id'] for p in rows['plugins']],['enabled@official'])
        rows,_=self.run_catalog('',scope='installed');self.assertEqual(len(rows['plugins']),2)
        disabled=next(p for p in rows['plugins'] if p['id']=='disabled@official');self.assertFalse(disabled['enabled'])
        rows,_=self.run_catalog('no-such-plugin');self.assertEqual(rows['plugins'],[])
    def test_unknown_and_project_scope_not_leaked(self):
        rows,_=self.run_catalog('private');self.assertEqual(rows['plugins'],[])
        with patch.object(claude_plugins.subprocess,'run') as run:
            with self.assertRaisesRegex(ValueError,'范围'):claude_plugins.search_plugins('cli',self.cwd,scope='workspace')
            run.assert_not_called()
    def test_errors_and_malformed_json_do_not_expose_cli_stderr(self):
        for output in [SimpleNamespace(returncode=1,stdout='',stderr='secret token'),SimpleNamespace(returncode=0,stdout='bad json',stderr='secret token')]:
            with patch.object(claude_plugins.subprocess,'run',return_value=output):
                with self.assertRaises(RuntimeError) as caught:claude_plugins.search_plugins('cli',self.cwd)
                self.assertNotIn('secret',str(caught.exception))
        with patch.object(claude_plugins.subprocess,'run',side_effect=subprocess.TimeoutExpired('cli',20)):
            with self.assertRaisesRegex(RuntimeError,'超时'):claude_plugins.search_plugins('cli',self.cwd)
    def test_detail_rechecks_catalog_and_unavailable(self):
        with patch.object(claude_plugins.subprocess,'run',return_value=SimpleNamespace(returncode=0,stdout=json.dumps(self.data),stderr='')):
            detail=claude_plugins.read_plugin('cli',self.cwd,'enabled@official')['plugin']
            self.assertTrue(detail['installed']);self.assertTrue(detail['enabled']);self.assertFalse(detail['invocable'])
            with self.assertRaises(KeyError):claude_plugins.read_plugin('cli',self.cwd,'private@other-project')
    def test_invalid_directory_rejected_before_cli(self):
        with patch.object(claude_plugins.subprocess,'run') as run:
            with self.assertRaises(ValueError):claude_plugins.search_plugins('cli',self.cwd/'missing')
            run.assert_not_called()

class CatalogHTTPTests(unittest.TestCase):
    def setUp(self):
        import test_windows_multi_bridge
        self.case=test_windows_multi_bridge.WindowsAdapterTests();self.case.setUp();self.addCleanup(self.case.doCleanups)
        self.tid='22222222-2222-4222-a222-222222222222'
        self.case.claude.STATE['threads'][self.tid]={'id':self.tid,'provider':'claude','cwd':str(self.case.root),'messages':[]}
        self.addCleanup(patch.stopall)
        self.codex_search=patch.object(self.case.adapter.codex.codex_native,'search_plugins',return_value={'provider':'codex','plugins':[]}).start()
        patch.object(self.case.adapter.codex,'visible_thread',side_effect=lambda tid:{'id':tid,'cwd':str(self.case.root)} if tid==test_windows_multi_bridge.CODEX else None).start()
        patch.object(self.case.adapter.codex.GEMINI,'has_thread',return_value=False).start()
        self.cli=patch.object(claude_plugins.subprocess,'run',return_value=SimpleNamespace(returncode=0,stdout=json.dumps([{'id':'enabled@official','scope':'user','enabled':True}]),stderr='')).start()
    def get(self,path,token='test-token'):
        import http.client
        conn=http.client.HTTPConnection('127.0.0.1',self.case.server.server_port,timeout=10)
        try:
            conn.request('GET',path,headers={'X-Voiceide-Bridge-Token':token});res=conn.getresponse();return res.status,json.loads(res.read())
        finally:conn.close()
    def test_windows_thread_routing_and_wrong_token(self):
        code,data=self.get('/plugins/search?thread='+self.tid+'&scope=installed')
        self.assertEqual(code,200,data);self.assertEqual(data['provider'],'claude');self.codex_search.assert_not_called()
        self.assertEqual(Path(self.cli.call_args.kwargs['cwd']),self.case.root.resolve())
        self.assertEqual(self.get('/plugins/read?thread='+self.tid+'&name=enabled%40official')[0],200)
        count=self.cli.call_count;self.assertEqual(self.get('/plugins/search?thread='+self.tid,token='wrong')[0],403);self.assertEqual(self.cli.call_count,count)
        self.assertEqual(self.get('/plugins/search?thread=11111111-1111-1111-1111-111111111111')[1]['provider'],'codex')
        self.assertEqual(self.codex_search.call_count,1)
    def test_incompatible_mentions_rejected_before_queuing(self):
        before=dict(self.case.claude.STATE['jobs'])
        code,data=self.case.post('/threads/'+self.tid+'/turns',{'text':'keep draft','confirmed':True,'mentions':[{'name':'wrong-provider','path':'plugin://wrong'}]})
        self.assertEqual(code,400,data);self.assertIn('插件',data['error']);self.assertEqual(self.case.claude.STATE['jobs'],before)
        self.cli.assert_not_called();self.codex_search.assert_not_called()
    def test_desktop_gemini_rejects_codex_plugin_reference_before_submit(self):
        with patch.object(self.case.adapter.codex,'gemini_ready',return_value=True),patch.object(self.case.adapter.codex.GEMINI,'submit') as submit:
            code,data=self.case.post('/quick-chat',{'provider':'gemini','text':'keep draft','confirmed':True,'mentions':[{'name':'wrong-provider','path':'plugin://wrong'}]})
        self.assertEqual(code,400,data);self.assertIn('插件显式引用',data['error']);submit.assert_not_called()
    def test_unknown_and_gemini_never_fall_back_to_codex_or_cli(self):
        self.assertEqual(self.get('/plugins/search?thread=unknown')[0],404)
        self.case.claude.STATE['threads'][self.tid]['provider']='gemini'
        self.assertEqual(self.get('/plugins/search?thread='+self.tid)[0],501)
        self.cli.assert_not_called();self.codex_search.assert_not_called()

class CatalogRelayTests(unittest.TestCase):
    def setUp(self):
        import test_attachment_http
        self.case=test_attachment_http.AttachmentHTTPTests();self.case.setUp();self.addCleanup(self.case.doCleanups)
        self.catalog={'installed':[{'id':'enabled@official','scope':'user','enabled':True},{'id':'private@elsewhere','scope':'project','enabled':True}],
            'available':[{'pluginId':'enabled@official','name':'Enabled plugin','description':'Synthetic searchable catalog'}]}
        active=patch.object(claude_plugins.subprocess,'run',return_value=SimpleNamespace(returncode=0,stdout=json.dumps(self.catalog),stderr=''))
        self.cli=active.start();self.addCleanup(active.stop)
        active=patch.object(self.case.b.codex_native,'search_plugins',side_effect=AssertionError('Claude must not read Codex catalog'))
        active.start();self.addCleanup(active.stop)
    def test_api_relay_preserves_thread_context_and_shared_boundary(self):
        path='/api/codex/plugins/search?thread='+self.case.thread+'&machine=host/device&scope=installed'
        code,raw,_=self.case.call(path);self.assertEqual(code,200,raw);data=json.loads(raw)
        self.assertEqual(data['provider'],'claude');self.assertEqual([p['id'] for p in data['plugins']],['enabled@official'])
        self.assertEqual(Path(self.cli.call_args.kwargs['cwd']),self.case.root.resolve())
        code,raw,_=self.case.call('/api/codex/plugins/read?thread='+self.case.thread+'&machine=host/device&name=enabled%40official')
        self.assertEqual(code,200,raw);self.assertFalse(json.loads(raw)['plugin']['invocable'])
        count=self.cli.call_count;self.assertEqual(self.case.call(path,user=None)[0],401)
        self.assertEqual(self.case.call(path.replace('host/device','absent'))[0],404)
        share=self.case.api_module.Handler.team_store.upsert_share('alice','host','bob',['claude'])
        self.assertEqual(self.case.call(path.replace('host/device',share['machine_id']),user='bob')[0],403)
        self.assertEqual(self.cli.call_count,count)


def browser_fixture():
    case=CatalogRelayTests()
    try:
        case.setUp();b=case.case.b
        for job in b.STATE['jobs'].values():job['status']='completed'
        active=patch.object(b.native_sessions,'discover',return_value=[]);active.start();case.addCleanup(active.stop)
        active=patch.object(b,'managed_project_paths',return_value=[]);active.start();case.addCleanup(active.stop)
        print(json.dumps({'port':case.case.api.server_port,'thread':case.case.thread,'session':case.case.api_module.Handler.session_store.create('alice',False)}),flush=True)
        import threading
        held,entered=threading.Event(),threading.Event()
        def delayed_failure(*args,**kwargs):
            entered.set();held.wait(10)
            return SimpleNamespace(returncode=1,stdout='',stderr='synthetic private details')
        for line in sys.stdin:
            command=json.loads(line)
            if command['op']=='stop':break
            if command['op']=='fail':case.cli.return_value=SimpleNamespace(returncode=1,stdout='',stderr='synthetic private details')
            elif command['op']=='restore':
                case.cli.side_effect=None
                case.cli.return_value=SimpleNamespace(returncode=0,stdout=json.dumps(case.catalog),stderr='')
            elif command['op']=='hold':case.cli.side_effect=delayed_failure
            elif command['op']=='release':held.set()
            print(json.dumps({'cli_reads':case.cli.call_count,'blocked':entered.is_set()}),flush=True)
    finally:case.doCleanups()

if __name__=='__main__':
    if '--browser-fixture' in sys.argv:browser_fixture()
    else:unittest.main()
