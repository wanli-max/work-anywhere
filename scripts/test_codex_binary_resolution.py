"""Executable discovery regression; never launches Codex."""
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services/bridge'))
import codex_native


class BinaryTests(unittest.TestCase):
    def test_valid_configured_binary_wins(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / 'codex.exe'
            binary.touch()
            with patch('shutil.which', return_value='other'):
                self.assertEqual(codex_native.resolve_binary(str(binary)), str(binary))

    def test_removed_store_version_uses_current_path(self):
        old = 'C:/Program Files/WindowsApps/OpenAI.Codex_old/app/resources/codex.exe'
        with patch('shutil.which', return_value=None), patch.object(codex_native, 'installed_store_binary', return_value='current-codex.exe'):
            self.assertEqual(codex_native.resolve_binary(old), 'current-codex.exe')

    def test_version_probe_uses_recovered_store_binary(self):
        old = r'C:\Program Files\WindowsApps\OpenAI.Codex_old\app\resources\codex.exe'
        with patch('shutil.which', return_value=None), patch.object(codex_native, 'installed_store_binary', return_value='current-codex.exe'), \
                patch.object(codex_native.subprocess, 'run') as run:
            run.return_value.stdout = 'codex-cli test-version'
            run.return_value.stderr = ''
            self.assertEqual(codex_native.codex_version(old), 'codex-cli test-version')
            self.assertEqual(run.call_args.args[0][0], 'current-codex.exe')

    def test_missing_binary_returns_error_for_every_rpc(self):
        calls = [('thread/loaded/list', {}), ('experimentalFeature/list', {})]
        with patch('shutil.which', return_value=None):
            results = codex_native.rpc_batch('/missing/custom/codex.exe', calls)
        self.assertEqual(len(results), len(calls))
        for result, error in results:
            self.assertIsNone(result)
            self.assertIsInstance(error, codex_native.CodexStartupError)

    def test_process_start_failure_is_a_startup_error(self):
        with patch('shutil.which', return_value='codex'), \
                patch.object(codex_native.subprocess, 'Popen', side_effect=FileNotFoundError('missing')):
            result, error = codex_native.rpc_batch('codex', [('thread/loaded/list', {})])[0]
        self.assertIsNone(result)
        self.assertIsInstance(error, codex_native.CodexStartupError)

    def test_stale_path_entry_uses_package_registration_on_each_call(self):
        old = 'C:/Program Files/WindowsApps/OpenAI.Codex_old/app/resources/codex.exe'
        with patch('shutil.which', return_value='/missing/codex.exe'), patch.object(
                codex_native, 'installed_store_binary', side_effect=['new-one', 'new-two']) as discover:
            self.assertEqual(codex_native.resolve_binary(old), 'new-one')
            self.assertEqual(codex_native.resolve_binary(old), 'new-two')
            self.assertEqual(discover.call_count, 2)

    def test_missing_custom_path_is_not_silently_replaced(self):
        with patch('shutil.which', return_value='other'):
            with self.assertRaises(codex_native.CodexRpcError):
                codex_native.resolve_binary('/missing/custom/codex.exe')


if __name__ == '__main__':
    unittest.main()
