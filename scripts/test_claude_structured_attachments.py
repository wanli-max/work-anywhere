"""Synthetic Claude protocol checks; no CLI or model process is started."""
import base64
import unittest
import uuid
from unittest.mock import patch
import test_claude_bridge as fixture
from test_attachment_store import image, PNG

class StructuredClaudeTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixture.BridgeTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.b=self.fixture.bridge
        models=patch.object(self.b,'model_catalog',return_value=[{'id':'default','provider':'claude'}])
        models.start();self.addCleanup(models.stop)

    def test_image_input_and_history_binding_keep_original_body(self):
        b=self.b
        accepted=self.fixture.submit(text='  original body  ',images=[image()])
        job=b.STATE['jobs'][accepted['job_id']]
        self.assertEqual(job['input_text'],'  original body  ')
        self.assertEqual(job['draft_text'],'  original body  ')
        process,writes=self.fixture.command_process([{'type':'result','result':'done'}])
        with patch.object(b.subprocess,'Popen',return_value=process):
            b.execute(job)
        users=[r for r in writes if r['type']=='user']
        self.assertEqual(len(users),1)
        content=users[0]['message']['content']
        self.assertEqual(content[0],{'type':'text','text':'  original body  '})
        self.assertEqual(base64.b64decode(content[1]['source']['data']),PNG)
        native_id=str(uuid.UUID(job['id']))
        self.assertEqual(users[0]['uuid'],native_id)
        rows=b.asset_store().enrich(accepted['thread_id'],[{'id':native_id,'text':'private adapter body'}])
        self.assertEqual(rows[0]['text'],'  original body  ')
        self.assertEqual(rows[0]['attachments'],accepted['attachments'])

    def test_image_only_draft_remains_empty(self):
        accepted=self.fixture.submit(text='',images=[image()])
        job=self.b.STATE['jobs'][accepted['job_id']]
        self.assertEqual(self.b.user_text(job),'')
        self.assertEqual(job['input_text'],'')
        self.assertTrue(accepted['attachments'])

    def test_image_only_native_receipt_is_pushed_over_sse_with_bound_assets(self):
        accepted=self.fixture.submit(text='',images=[image()])
        subscriber=self.b.subscribe_events(accepted['thread_id'])
        self.addCleanup(self.b.unsubscribe_events,subscriber)
        native_id=str(uuid.UUID(accepted['job_id']))
        self.b.emit_stream_message(accepted['thread_id'],{'id':native_id,'role':'user','text':''})
        events=subscriber.drain(0)
        self.assertEqual(len(events),1)
        kind,payload=events[0]
        self.assertEqual((kind,payload['op'],payload['text']),('stream','message',''))
        self.assertEqual(payload['attachments'],accepted['attachments'])

if __name__=='__main__':unittest.main()
