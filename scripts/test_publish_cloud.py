import base64
import json
import hashlib
import subprocess
import zipfile
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import publish_cloud


class DeployTest(unittest.TestCase):
    def test_large_inventory_is_batched_but_not_accepted_partially(self):
        paths = ['services/api/module_%d.py' % i for i in range(31)]
        def read(payload):
            self.assertLessEqual(len(payload['paths']), 30)
            return {'hashes': {name: 'digest' for name in payload['paths']}}
        with mock.patch.object(publish_cloud, 'call', side_effect=read) as call:
            self.assertEqual(set(publish_cloud.status(paths)['hashes']), set(paths))
            self.assertEqual(call.call_count, 2)
        with mock.patch.object(publish_cloud, 'call', return_value={'hashes': {}}):
            with self.assertRaisesRegex(SystemExit, 'Incomplete online inventory'):
                publish_cloud.status(paths)

    def deploy(self, argv, baseline, logins=('200', '200')):
        sent = []
        published = {}

        def call(payload):
            if payload['action'] == 'status':
                return {'hashes': published}
            sent.append(payload)
            published.update({name: hashlib.sha256(base64.b64decode(body)).hexdigest() for name, body in payload['files'].items()})
            return {'status': 'published', 'backup': 'jonty-test', 'hashes': dict(published)}

        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / 'baseline.json'
            state.write_text(json.dumps(baseline))
            with mock.patch.object(publish_cloud, 'STATE', state), mock.patch.object(publish_cloud, 'call', call), \
                    mock.patch.object(publish_cloud, 'login_mode', side_effect=list(logins)), \
                    mock.patch.object(publish_cloud, 'verified_main_commit', return_value='HEAD'), \
                    mock.patch.object(publish_cloud, 'validate_backup'), \
                    mock.patch.object(sys, 'argv', ['publish_cloud.py', '--deploy', '--from-head', '--backup-manifest', 'synthetic.json'] + argv), \
                    mock.patch('builtins.print'):
                try:
                    publish_cloud.main()
                    error = None
                except SystemExit as exit:
                    error = str(exit)
            return sent, json.loads(state.read_text()), error

    def test_only_sends_the_named_files_and_keeps_the_rest_of_the_baseline(self):
        baseline = {'apps/mobile/index.html': 'old-page', 'services/api/app.py': 'admin-api'}
        sent, saved, error = self.deploy(['--only', 'apps/mobile/index.html'], baseline)
        self.assertIsNone(error)
        self.assertEqual(list(sent[0]['files']), ['apps/mobile/index.html'])
        self.assertEqual(sent[0]['expected'], {'apps/mobile/index.html': 'old-page'})
        self.assertTrue(base64.b64decode(sent[0]['files']['apps/mobile/index.html']).lower().startswith(b'<!doctype html>'))
        self.assertEqual(saved, {'apps/mobile/index.html': hashlib.sha256(base64.b64decode(sent[0]['files']['apps/mobile/index.html'])).hexdigest(), 'services/api/app.py': 'admin-api'})

    def test_only_refuses_a_file_outside_the_published_set(self):
        sent, _, error = self.deploy(['--only', 'services/bridge/claude_bridge.py'], {})
        self.assertEqual(sent, [])
        self.assertIn('Not a published file', error)

    def test_a_deploy_that_changes_the_login_page_says_so(self):
        _, _, error = self.deploy(['--only', 'apps/mobile/index.html'], {'apps/mobile/index.html': 'old-page'},
                                  logins=('200', '401 Basic realm="996 private preview"'))
        self.assertIn('login changed', error)
        self.assertIn('jonty-test', error)



    def test_remote_main_guard_rejects_dirty_and_unmerged_checkouts(self):
        with mock.patch.object(publish_cloud.subprocess, 'check_output', return_value=' M file'):
            with self.assertRaisesRegex(SystemExit, 'clean worktree'):
                publish_cloud.verified_main_commit()
        with mock.patch.object(publish_cloud.subprocess, 'check_output', side_effect=['', 'a' * 40, 'b' * 40 + '\trefs/heads/main']):
            with self.assertRaisesRegex(SystemExit, 'current remote main'):
                publish_cloud.verified_main_commit()
        with mock.patch.object(publish_cloud.subprocess, 'check_output', side_effect=['', 'a' * 40, 'a' * 40 + '\trefs/heads/main']):
            self.assertEqual(publish_cloud.verified_main_commit(), 'a' * 40)
        with mock.patch.object(publish_cloud.subprocess, 'check_output', side_effect=OSError('offline')):
            with self.assertRaisesRegex(SystemExit, 'Cannot verify'):
                publish_cloud.verified_main_commit()

    def test_backup_validation_rejects_drift_and_archive_corruption(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); archive = root / 'backup.zip'; manifest = root / 'verified.json'
            name = 'services/api/app.py'; body = b'original online source'
            digest = hashlib.sha256(body).hexdigest()
            with zipfile.ZipFile(archive, 'w') as z:
                z.writestr(name, body)
                z.writestr('BACKUP-MANIFEST.json', json.dumps({'files': {name: {'sha256': digest}}}))
            manifest.write_text(json.dumps({'path': str(archive), 'sha256': hashlib.sha256(archive.read_bytes()).hexdigest()}))
            publish_cloud.validate_backup(manifest, {name: digest}, [name])
            with self.assertRaisesRegex(SystemExit, 'reviewed online baseline'):
                publish_cloud.validate_backup(manifest, {name: 'changed'}, [name])
            archive.write_bytes(b'corrupted')
            with self.assertRaisesRegex(SystemExit, 'digest mismatch'):
                publish_cloud.validate_backup(manifest, {name: digest}, [name])


if __name__ == '__main__':
    unittest.main()
