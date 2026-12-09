"""UTF-8 config/state must survive reload even under a non-UTF-8 locale."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class EncodingTests(unittest.TestCase):
    def test_chinese_config_and_renamed_state_reload(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / '中文 项目'
            project.mkdir()
            (root / 'token').write_text('synthetic-token', encoding='ascii')
            config = {'project_root': str(project), 'device_name': '中文 测试', 'claude': '__model_disabled__',
                      'state_file': str(root / 'state.json'), 'token_file': str(root / 'token')}
            (root / 'config.json').write_text(json.dumps(config, ensure_ascii=False), encoding='utf-8')
            tid = '11111111-1111-1111-1111-111111111111'
            state = {'revision': 0, 'jobs': {}, 'threads': {tid: {'id': tid, 'title': '原始中文名称', 'updated_at': 1,
                     'model': 'default', 'provider': 'claude', 'cwd': str(project), 'messages': []}}}
            (root / 'state.json').write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
            env = {**os.environ, 'WORKANYWHERE_CONFIG': str(root / 'config.json'), 'HOME': str(root), 'USERPROFILE': str(root),
                   'PYTHONPATH': str(ROOT / 'services/bridge'), 'PYTHONUTF8': '0', 'PYTHONCOERCECLOCALE': '0', 'LC_ALL': 'C.UTF-8' if os.name != 'nt' else 'C'}
            # ASCII source/output; Windows uses its legacy text codec, Linux retains a UTF-8 filesystem locale.
            rename = "import claude_bridge as b; b.rename_thread(%r, '\\u4fee\\u6539\\u540e\\u540d\\u79f0'); print('saved')" % tid
            first = subprocess.run([sys.executable, '-c', rename], env=env, capture_output=True, timeout=15)
            self.assertEqual(first.returncode, 0, first.stderr.decode(errors='replace'))
            reload = "import json,claude_bridge as b; print(json.dumps(b.STATE['threads'][%r]['title']))" % tid
            second = subprocess.run([sys.executable, '-c', reload], env=env, capture_output=True, timeout=15)
            self.assertEqual(second.returncode, 0, second.stderr.decode(errors='replace'))
            self.assertEqual(json.loads(second.stdout), '修改后名称')


if __name__ == '__main__':
    unittest.main()
