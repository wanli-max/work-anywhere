import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import deploy_bridge_patch_when_idle as deploy


class DeploymentTests(unittest.TestCase):
    def test_new_module_install_and_failed_health_rollback(self):
        for fail in (False, True):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as directory:
                root = Path(directory);live = root / '.local/share/workanywhere';live.mkdir(parents=True)
                stage = root / 'stage';stage.mkdir()
                config = root / '.config/workanywhere';config.mkdir(parents=True)
                state = root / 'state.json';state.write_text('{"jobs":{}}')
                token = root / 'token';token.write_text('test-token')
                (config / 'config.json').write_text(json.dumps({'state_file': str(state), 'token_file': str(token)}))
                (live / 'existing.py').write_text('old = True\n')
                (stage / 'existing.py').write_text('new = True\n')
                (stage / 'account_details.py').write_text('accounts = True\n')
                (stage / 'manifest.json').write_text(json.dumps({'release': '12345678', 'label': 'accounts',
                    'files': ['existing.py', 'account_details.py'], 'expected': {
                        'existing.py': hashlib.sha256((live / 'existing.py').read_bytes()).hexdigest(),
                        'account_details.py': None}, 'account_providers': ['codex']}))
                def response(request, **kwargs):
                    if fail: raise OSError('health failure')
                    data = {'online': True, 'projects': []} if request.full_url.endswith('/projects') else {
                        'accounts': {'providers': {'codex': {'state': 'ready'}}}}
                    return io.BytesIO(json.dumps(data).encode())
                # A task can finish while the restart happens: rollback must retain this newer state.
                def restart(*args, **kwargs): state.write_text('{"jobs":{},"new_event":true}')
                with patch.object(deploy.Path, 'home', return_value=root), patch.object(deploy.subprocess, 'run', side_effect=restart), \
                     patch.object(deploy.urllib.request, 'urlopen', side_effect=response), patch.object(deploy.time, 'sleep'):
                    if fail:
                        with self.assertRaises(OSError): deploy.main(stage)
                    else: deploy.main(stage)
                self.assertEqual((live / 'existing.py').read_text(), 'old = True\n' if fail else 'new = True\n')
                self.assertEqual((live / 'account_details.py').exists(), not fail)
                self.assertTrue(json.loads(state.read_text())['new_event'])
                self.assertEqual((stage / 'result.json').exists(), not fail)


if __name__ == '__main__':
    unittest.main()
