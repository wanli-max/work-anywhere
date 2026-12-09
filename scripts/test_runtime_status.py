import sys,sqlite3,tempfile,unittest
from pathlib import Path
from contextlib import closing
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'services/bridge'))
try:
    import desktop_bridge as bridge
except ModuleNotFoundError as error:
    # desktop_bridge imports text_preview.py, the admin's Windows desktop module, which is not in git.
    if error.name != 'text_preview':
        raise
    raise unittest.SkipTest('services/bridge/text_preview.py is missing, so desktop_bridge cannot load')

class RuntimeTests(unittest.TestCase):
    def test_desktop_message_time_excludes_later_tools_and_metadata(self):
        with tempfile.TemporaryDirectory() as folder:
            home=Path(folder)
            with closing(sqlite3.connect(home/'thread_history_1.sqlite')) as db,db:
                db.execute('CREATE TABLE thread_items(thread_id,item_type,created_at_ms,rollout_ordinal)')
                db.executemany('INSERT INTO thread_items VALUES (?,?,?,?)', [
                    ('desktop','userMessage',100000,1),('desktop','agentMessage',200000,2),
                    ('desktop','commandExecution',300000,3)])
            entry={'id':'desktop','status':{'type':'idle'},'updated_at':1000}
            private={'desktop':dict(entry)}
            with patch.object(bridge,'CODEX_HOME',home):
                bridge.apply_recorded_runtime([{'threads':[entry]}],private)
            self.assertEqual(entry['last_message_at'],200)
            self.assertEqual(private['desktop']['last_message_at'],200)

    def test_cli_start_finish_and_desktop_authority(self):
        with tempfile.TemporaryDirectory() as folder:
            home=Path(folder)
            with closing(sqlite3.connect(home/'thread_history_1.sqlite')) as db,db:
                db.execute('CREATE TABLE thread_turns(thread_id,status,started_at,completed_at,rollout_ordinal)')
                db.executemany('INSERT INTO thread_turns VALUES (?,?,?,?,?)',[
                    ('cli','completed',10,20,0),('cli','inProgress',30,None,1),
                    ('desktop','inProgress',30,None,0),('uncertain','interrupted',30,None,0)])
            def snapshot():
                entries=[{'id':tid,'status':{'type':status},'updated_at':0} for tid,status in [('cli','notLoaded'),('desktop','idle'),('uncertain','notLoaded'),('new','notLoaded')]]
                private={e['id']:dict(e) for e in entries}
                with patch.object(bridge,'CODEX_HOME',home):bridge.apply_recorded_runtime([{'threads':entries}],private)
                return private
            result=snapshot()
            self.assertEqual(result['cli']['status']['type'],'active')
            self.assertEqual(result['desktop']['status']['type'],'idle')
            self.assertEqual(result['uncertain']['status']['type'],'notLoaded')
            self.assertEqual(result['new']['status']['type'],'notLoaded')
            with closing(sqlite3.connect(home/'thread_history_1.sqlite')) as db,db:
                db.execute("UPDATE thread_turns SET status='completed',completed_at=50 WHERE thread_id='cli' AND rollout_ordinal=1")
            result=snapshot();self.assertEqual(result['cli']['status']['type'],'idle');self.assertEqual(result['cli']['updated_at'],50)

    def test_queue_waits_for_explicit_end(self):
        self.assertEqual(bridge.recorded_runtime('inProgress',None),'active')
        self.assertIsNone(bridge.recorded_runtime('interrupted',None))
        self.assertIsNone(bridge.recorded_runtime('completed',None))
        for status in ['completed','failed','interrupted']:
            self.assertEqual(bridge.recorded_runtime(status,100),'idle')

if __name__=='__main__':
    try:unittest.main()
    finally:bridge.MONITOR.close()
