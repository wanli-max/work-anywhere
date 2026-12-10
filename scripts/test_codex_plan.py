"""Native Plan snapshots and serialized mode mutations; no model turns."""
import json
from pathlib import Path
import sys,tempfile,unittest,os
from unittest.mock import patch,Mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'services/bridge'))
import codex_plan
TID='11111111-1111-4111-a111-111111111111'
def mode(value,model='model-a'):
    return {'mode':value,'settings':{'model':model,'reasoning_effort':'medium','developer_instructions':None}}
class PlanTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.home=Path(self.temp.name);self.path=self.home/'sessions/rollout.jsonl';self.path.parent.mkdir()
        self.rows=[{'type':'session_meta','payload':{'id':TID}},{'type':'world_state','payload':{'state':{'collaboration_mode':mode('default')}}}]
    def write(self):self.path.write_text(''.join(json.dumps(row)+'\n' for row in self.rows),encoding='utf-8')
    def snapshot(self):return codex_plan.read_mode(self.path,TID,self.home)
    def test_latest_native_setting_and_default_restore(self):
        self.rows.append({'type':'event_msg','payload':{'type':'thread_settings_applied','thread_settings':{'collaboration_mode':mode('plan')}}})
        self.write();state=self.snapshot();self.assertTrue(state['known']);self.assertEqual(state['mode'],'plan');self.assertEqual(state['model'],'model-a')
        self.rows.append({'type':'event_msg','payload':{'type':'thread_settings_applied','thread_settings':{'collaboration_mode':mode('default')}}});self.write()
        self.assertEqual(self.snapshot()['mode'],'default');self.assertNotEqual(self.snapshot()['revision'],state['revision'])
    def test_native_world_state_has_effective_mode_without_settings_wrapper(self):
        self.rows[-1]={'type':'world_state','payload':{'state':{'collaboration_mode':{'mode':'default','model':None,'instructions':'private effective instructions'}}}}
        self.write();state=self.snapshot();self.assertTrue(state['known']);self.assertEqual(state['mode'],'default');self.assertIsNone(state['model']);self.assertIsNone(state['revision'])
        self.assertNotIn('private effective instructions',json.dumps(state))
        self.rows.append({'type':'event_msg','payload':{'type':'thread_settings_applied','thread_settings':{'collaboration_mode':mode('plan')}}});self.write()
        self.assertEqual(self.snapshot()['mode'],'plan');self.assertIsNotNone(self.snapshot()['revision'])
    def test_response_or_user_lookalike_cannot_change_mode(self):
        self.rows += [{'type':'response_item','payload':{'thread_settings':{'collaboration_mode':mode('plan')}}},
                      {'type':'event_msg','payload':{'type':'user_message','thread_settings':{'collaboration_mode':mode('plan')}}}]
        self.write();self.assertEqual(self.snapshot()['mode'],'default')
    def test_missing_invalid_and_partial_are_unknown_not_default(self):
        self.assertFalse(self.snapshot()['known'])
        self.rows[-1]['payload']['state']['collaboration_mode']=mode('future');self.write();self.assertFalse(self.snapshot()['known'])
        self.rows[-1]['payload']['state']['collaboration_mode']=mode('plan');self.write()
        with self.path.open('ab') as file:file.write(b'{"type":"event_msg"')
        self.assertFalse(self.snapshot()['known'])
    def test_malformed_native_snapshot_cannot_reuse_older_mode(self):
        snapshots = [
            {'type':'world_state','payload':{'state':[]}},
            {'type':'world_state','payload':{'state':None}},
            {'type':'event_msg','payload':{'type':'thread_settings_applied','thread_settings':{}}},
        ]
        for row in snapshots:
            with self.subTest(row=row):
                original=self.rows[:]
                self.rows.append(row);self.write()
                self.assertFalse(self.snapshot()['known'])
                self.rows=original
    def test_wrong_source_and_outside_profile_are_not_read(self):
        self.write();self.assertFalse(codex_plan.read_mode(self.path,'22222222-2222-4222-a222-222222222222',self.home)['known'])
        self.assertFalse(codex_plan.read_mode(self.path,TID,self.home/'different-profile')['known'])
    @unittest.skipUnless(os.name=='nt','native Windows path spelling')
    def test_extended_windows_path_still_requires_the_same_profile(self):
        self.write()
        extended=chr(92)*2+'?'+chr(92)+str(self.path.resolve())
        self.assertTrue(codex_plan.read_mode(extended,TID,self.home)['known'])
        self.assertFalse(codex_plan.read_mode(extended,TID,self.home/'different')['known'])
    def test_public_snapshot_never_exposes_developer_instructions(self):
        self.rows[-1]['payload']['state']['collaboration_mode']['settings']['developer_instructions']='private instruction'
        self.write();self.assertNotIn('private instruction',json.dumps(self.snapshot()));self.assertTrue(self.snapshot()['known'])
    def transaction(self,calls):
        result=[]
        for method,params in calls:
            params=params(result) if callable(params) else params
            self.sent.append((method,params))
            if method=='thread/resume':result.append(({'model':'model-a','collaborationMode':self.actual},None))
            else:self.actual=params['collaborationMode'];result.append(({},None))
        return result
    def test_set_uses_native_model_and_readback_without_a_turn(self):
        self.actual=mode('default');self.sent=[]
        with patch.object(codex_plan.codex_native,'rpc_batch',side_effect=lambda binary,calls,timeout=15:self.transaction(calls)):
            result=codex_plan.set_mode('binary',TID,'plan')
        self.assertEqual(result['mode'],'plan');self.assertEqual([m for m,_ in self.sent],['thread/resume','thread/settings/update','thread/resume'])
        self.assertEqual(self.sent[1][1]['collaborationMode']['settings']['model'],'model-a')
        self.assertIsNone(self.sent[1][1]['collaborationMode']['settings']['developer_instructions'])
    def test_stale_revision_stops_before_mutation(self):
        self.actual=mode('default');self.sent=[]
        with patch.object(codex_plan.codex_native,'rpc_batch',side_effect=lambda binary,calls,timeout=15:self.transaction(calls)):
            with self.assertRaises(codex_plan.ModeConflict):codex_plan.set_mode('binary',TID,'plan',expected_revision='0'*64)
        self.assertEqual([m for m,_ in self.sent],['thread/resume'])
    def test_same_mode_retry_preserves_current_custom_settings(self):
        self.actual=mode('plan');self.actual['settings']['developer_instructions']='custom';self.sent=[]
        with patch.object(codex_plan.codex_native,'rpc_batch',side_effect=lambda binary,calls,timeout=15:self.transaction(calls)):
            self.assertEqual(codex_plan.set_mode('binary',TID,'plan',expected_revision='0'*64)['mode'],'plan')
        self.assertEqual(self.sent[1][1]['collaborationMode']['settings']['developer_instructions'],'custom')
    def test_native_writer_error_never_attempts_update(self):
        self.sent=[]
        def fail(binary,calls,timeout=15):
            output=[(None,codex_plan.codex_native.CodexRpcError('active writer conflict'))]
            calls[1][1](output)
        with patch.object(codex_plan.codex_native,'rpc_batch',side_effect=fail):
            with self.assertRaisesRegex(RuntimeError,'active writer'):codex_plan.set_mode('binary',TID,'plan')
    def test_rpc_cleanup_allows_eof_flush_before_termination(self):
        process=Mock();process.poll.return_value=None
        codex_plan.codex_native._kill_quiet(process)
        process.stdin.close.assert_called_once();process.wait.assert_called_once_with(timeout=2);process.terminate.assert_not_called();process.kill.assert_not_called()
    def test_rpc_cleanup_terminates_only_after_grace_period(self):
        import subprocess
        process=Mock();process.poll.return_value=None;process.wait.side_effect=[subprocess.TimeoutExpired('owned-test-process',2),0]
        codex_plan.codex_native._kill_quiet(process)
        process.terminate.assert_called_once();process.kill.assert_not_called()
    def test_bad_mode_rejected_before_rpc(self):
        with patch.object(codex_plan.codex_native,'rpc_batch') as rpc:
            with self.assertRaises(ValueError):codex_plan.set_mode('binary',TID,'anything')
            rpc.assert_not_called()
if __name__=='__main__':unittest.main()
