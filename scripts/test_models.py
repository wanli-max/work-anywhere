import json
import sys
import tempfile
import sqlite3
from contextlib import closing
import threading
import unittest
import urllib.request
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from http.server import ThreadingHTTPServer
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services' / 'bridge'))
try:
    import desktop_bridge as bridge
except ModuleNotFoundError as error:
    # desktop_bridge imports text_preview.py, the admin's Windows desktop module, which is not in git.
    if error.name != 'text_preview':
        raise
    raise unittest.SkipTest('services/bridge/text_preview.py is missing, so desktop_bridge cannot load')
import desktop_send as desktop

class ModelTests(unittest.TestCase):
    def test_native_send_override_and_default(self):
        with patch.object(desktop, 'call_tool') as tool:
            desktop.send('thread', 'message', 'model-a')
            self.assertEqual(tool.call_args.args[2]['model'], 'model-a')
            desktop.send('thread', 'message')
            self.assertNotIn('model', tool.call_args.args[2])

    def test_native_create_override(self):
        result=lambda value: {'contentItems':[{'text':json.dumps(value)}]}
        with patch.object(desktop, 'call_tool', side_effect=[result({'projects':[{'projectKind':'local','path':str(Path.cwd()),'projectId':'project'}]}),result({'threadId':'new'})]) as tool:
            desktop.create('anchor',str(Path.cwd()),'message','model-b')
            self.assertEqual(tool.call_args.args[2]['model'],'model-b')

    def test_delivery_uses_stored_job_model(self):
        bridge.JOBS['job']={'model':'model-b'}
        with patch.object(bridge.subprocess,'CREATE_NO_WINDOW',0,create=True), patch.object(bridge.subprocess,'run',return_value=SimpleNamespace(stdout=b'{"delivered":true}')) as run:
            bridge.run_turn('job','thread',str(Path.cwd()),'message')
            self.assertEqual(json.loads(run.call_args.kwargs['input'])['model'],'model-b')
            self.assertEqual(bridge.JOBS['job']['status'],'delivered')
        bridge.JOBS.clear()

    def test_catalog_filters_hidden_and_caches(self):
        with patch.object(bridge,'MODEL_CACHE',None),patch.object(bridge,'rpc',return_value={'data':[{'model':'a','displayName':'A'},{'model':'hidden','hidden':True}],'nextCursor':None}) as rpc:
            self.assertEqual(bridge.model_catalog(),{'models':[{'id':'a','name':'A','provider':'codex'}]})
            bridge.model_catalog();self.assertEqual(rpc.call_count,1)

    def test_model_only_change_notifies_mobile(self):
        with tempfile.TemporaryDirectory() as folder:
            home=Path(folder)
            with closing(sqlite3.connect(home/'state_5.sqlite')) as db, db:
                db.execute('CREATE TABLE threads(id,name,title,archived,project_id,cwd,model)')
                db.execute("INSERT INTO threads VALUES ('t','name','title',0,'p','path','model-a')")
            sqlite3.connect(home/'thread_history_1.sqlite').close()
            monitor=bridge.ChangeMonitor(home,lambda:[],lambda:{})
            try:
                inbox=monitor.subscribe('')
                inbox.get(timeout=5)
                with closing(sqlite3.connect(home/'state_5.sqlite')) as db, db:
                    db.execute("UPDATE threads SET model='model-b'")
                self.assertTrue(inbox.get(timeout=5).get('projects'))
            finally:monitor.close()

    def test_http_queue_persists_model_and_rejects_unknown(self):
        server=ThreadingHTTPServer(('127.0.0.1',0),bridge.Handler)
        worker=threading.Thread(target=server.serve_forever,daemon=True);worker.start()
        def submit(body):
            request=urllib.request.Request(f'http://127.0.0.1:{server.server_port}/threads/11111111-1111-1111-1111-111111111111/turns',data=json.dumps(body).encode(),headers={'Content-Type':'application/json'})
            with urllib.request.urlopen(request) as r: return json.load(r)
        try:
            with tempfile.TemporaryDirectory() as folder,patch.object(bridge.Handler,'authorized',return_value=True),patch.object(bridge,'visible_thread',return_value={'cwd':str(Path.cwd())}),patch.object(bridge,'model_catalog',return_value={'models':[{'id':'model-a'}]}),patch.object(bridge,'QUEUE_DIR',Path(folder)),patch.object(bridge,'queue_worker'):
                result=submit({'text':'queued','confirmed':True,'mode':'queue','model':'model-a'})
                saved=json.loads((Path(folder)/(result['job_id']+'.json')).read_text())
                self.assertEqual(saved['model'],'model-a');self.assertEqual(saved['status'],'waiting')
                with self.assertRaises(urllib.error.HTTPError) as error:
                    submit({'text':'invalid','confirmed':True,'model':'missing'})
                self.assertEqual(error.exception.code,400)
                self.assertEqual(len(list(Path(folder).glob('*.json'))),1)
        finally:
            server.shutdown();server.server_close();worker.join();bridge.JOBS.clear()

if __name__=='__main__':
    try: unittest.main()
    finally: bridge.MONITOR.close()
