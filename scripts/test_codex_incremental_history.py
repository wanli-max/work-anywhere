"""Append-only history must preserve native display semantics without rereading the prefix."""
import gc
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services/bridge'))
import native_sessions as native


def row(kind, typ, **payload):
    return {'type': kind, 'timestamp': '2026-12-21T01:00:00Z', 'payload': {'type': typ, **payload}}


def encoded(*rows):
    return ''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows).encode()


class CodexIncrementalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'session.jsonl'
        self.item = {'provider': 'codex', 'native_id': 's', 'native_path': str(self.path)}
        self.path.write_bytes(b'')
        native.HISTORY_CACHE.clear()

    def tearDown(self):
        native.forget(self.path)
        native.HISTORY_CACHE.clear()
        gc.collect()
        self.tmp.cleanup()

    def append(self, data):
        with self.path.open('ab') as f:
            f.write(data)

    def check(self):
        actual = native.history(self.item)
        self.assertEqual(actual, native._read_history(self.item))
        return actual

    def test_append_preserves_phases_commands_compaction_and_immutable_snapshots(self):
        rows = [
            row('event_msg', 'task_started'),
            row('response_item', 'message', role='user', content=[{'type': 'input_text', 'text': 'Question'}]),
            row('event_msg', 'user_message', message='Question'),
            row('response_item', 'message', role='assistant', content=[{'type': 'output_text', 'text': 'Answer'}]),
            row('event_msg', 'agent_message', message='Answer', phase='commentary'),
            row('response_item', 'function_call', name='exec_command', call_id='c1', arguments='{"cmd":"pwd"}'),
            row('response_item', 'function_call_output', call_id='c1', output='/tmp'),
            row('event_msg', 'task_complete', last_agent_message='Answer'),
            row('compacted', 'contextCompaction', message='summary'),
            row('event_msg', 'task_started'),
            row('event_msg', 'task_complete', last_agent_message='Next answer'),
            row('event_msg', 'turn_aborted'),
        ]
        snapshots = []
        for entry in rows:
            self.append(encoded(entry))
            result = self.check()
            snapshots.append((result, json.dumps(result, sort_keys=True)))
        for result, saved in snapshots:
            self.assertEqual(json.dumps(result, sort_keys=True), saved)
        texts = [m['text'] for m in self.check()]
        self.assertEqual(texts.count('Question'), 1)
        self.assertEqual(texts.count('Answer'), 1)

    def test_reads_only_new_lines_and_reuses_open_handle(self):
        self.append(encoded(*(row('event_msg', 'user_message', message='x' * 1000) for _ in range(200))))
        self.check()
        state = next(iter(native.CODEX_STATES.values()))
        handle = state.handle
        original, calls = native._CodexRollout.ingest, []
        def observe(parser, line):
            calls.append(len(line))
            return original(parser, line)
        with patch.object(native._CodexRollout, 'ingest', observe):
            self.append(encoded(row('event_msg', 'user_message', message='new')))
            result = native.history(self.item)
            self.assertEqual(len(calls), 1)
            self.assertEqual(result[-1]['text'], 'new')
            self.assertIs(native.history(self.item), result)
            self.assertEqual(len(calls), 1)
        self.assertIs(state.handle, handle)

    def test_partial_json_utf8_and_unterminated_rows(self):
        data = encoded(row('event_msg', 'user_message', message='中文🙂'),
                       row('event_msg', 'task_complete', last_agent_message='完成'))
        with patch.object(native, 'READ_CHUNK', 17):
            for byte in data:
                self.append(bytes([byte]))
                actual = native.history(self.item)
                try:
                    expected = native._read_history(self.item)
                except UnicodeDecodeError:
                    continue
                self.assertEqual(actual, expected)
        self.assertEqual(self.check()[-1]['phase'], 'turn_completed')

    def test_truncate_replace_and_same_size_rewrite(self):
        self.append(encoded(row('event_msg', 'user_message', message='first')))
        self.check()
        for text in ['other', 'a', 'replacement']:
            self.path.write_bytes(encoded(row('event_msg', 'user_message', message=text)))
            self.assertEqual(self.check()[0]['text'], text)
        replacement = self.path.with_suffix('.new')
        replacement.write_bytes(encoded(row('event_msg', 'user_message', message='new inode')))
        replacement.replace(self.path)
        self.assertEqual(self.check()[0]['text'], 'new inode')

    def test_concurrent_readers_parse_an_append_once(self):
        self.append(encoded(row('event_msg', 'user_message', message='first')))
        self.check()
        self.append(encoded(row('event_msg', 'task_complete', last_agent_message='done')))
        original, calls, results, errors = native._codex_update, [], [], []
        def slow(*args):
            calls.append(1)
            time.sleep(.03)
            return original(*args)
        def read():
            try:
                results.append(native.history(self.item))
            except Exception as exc:
                errors.append(exc)
        with patch.object(native, '_codex_update', side_effect=slow):
            threads = [threading.Thread(target=read) for _ in range(4)]
            for t in threads: t.start()
            for t in threads: t.join(5)
        self.assertFalse(errors)
        self.assertEqual(len(calls), 1)
        self.assertEqual(results, [native._read_history(self.item)] * 4)

    def test_append_during_snapshot_is_picked_up_next_time(self):
        self.append(encoded(row('event_msg', 'user_message', message='first')))
        original = native._codex_update
        def append_during_read(state, path, stat):
            self.append(encoded(row('event_msg', 'user_message', message='second')))
            return original(state, path, stat)
        with patch.object(native, '_codex_update', side_effect=append_during_read):
            self.assertEqual([m['text'] for m in native.history(self.item)], ['first'])
        self.assertEqual([m['text'] for m in self.check()], ['first', 'second'])

    def test_forget_and_eviction_release_files_without_deleting_history(self):
        self.append(encoded(row('event_msg', 'user_message', message='first')))
        self.check()
        state = next(iter(native.CODEX_STATES.values()))
        handle = state.handle
        native.forget(self.path)
        if native.os.name == 'nt':
            self.assertIsNone(handle)
        else:
            self.assertTrue(handle.closed)
        self.assertEqual(self.check()[0]['text'], 'first')
        state = next(iter(native.CODEX_STATES.values()))
        handle = state.handle
        with patch.object(native, 'HISTORY_CACHE_BYTES', 0):
            native.history(self.item)
        del state
        gc.collect()
        if native.os.name == 'nt':
            self.assertIsNone(handle)
        else:
            self.assertTrue(handle.closed)
        self.assertTrue(self.path.is_file())

    def test_large_tool_results_are_not_retained(self):
        self.append(encoded(row('response_item', 'function_call_output', call_id='missing', output='x' * 2000000)))
        self.check()
        state = next(iter(native.CODEX_STATES.values()))
        self.assertLess(state.weight, 10000)
        self.assertEqual(state.parser.records, [])


if __name__ == '__main__':
    unittest.main()
