from contextlib import closing
import json
import os
from pathlib import Path
import random
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services/bridge'))
import native_sessions as native


class NativeTests(unittest.TestCase):
    def test_native_command_transcript_survives_later_turns(self):
        rows = [
            {'uuid': 'caveat', 'type': 'user', 'isMeta': True, 'message': {'content': '<local-command-caveat>internal</local-command-caveat>'}},
            {'uuid': 'command', 'parentUuid': 'caveat', 'type': 'user', 'entrypoint': 'sdk-cli', 'message': {'content': '<command-name>/context</command-name><command-message>context</command-message><command-args></command-args>'}},
            {'uuid': 'output', 'parentUuid': 'command', 'type': 'system', 'subtype': 'local_command', 'content': '<local-command-stdout>## Context Usage\n73k tokens</local-command-stdout>', 'commandRun': {'command': 'context', 'args': ''}},
            {'uuid': 'next', 'parentUuid': 'output', 'type': 'user', 'message': {'content': 'continue'}},
            {'uuid': 'reply', 'parentUuid': 'next', 'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'next answer'}], 'stop_reason': 'end_turn'}},
        ]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'session.jsonl'
            path.write_text('\n'.join(map(json.dumps, rows)) + '\n')
            items = native.history({'provider': 'claude', 'native_path': str(path)})
        self.assertEqual([(r['role'], r['text']) for r in items], [('user', '/context'), ('assistant', '## Context Usage\n73k tokens'), ('user', 'continue'), ('assistant', 'next answer')])

    def test_codex_cli_model_catalog_precedes_cache_and_recovers_offline(self):
        import codex_native
        with tempfile.TemporaryDirectory() as tmp, patch.object(native, 'HOME', Path(tmp)), \
                patch.object(native, '_MODEL_SNAPSHOT', None), \
                patch.object(native, 'codex_binary', return_value=sys.executable), \
                patch.object(native, 'codex_turn_speed_available', return_value=True), \
                patch.object(codex_native, 'rpc_batch') as rpc:
            root = Path(tmp) / '.codex'
            root.mkdir()
            (root / 'models_cache.json').write_text(json.dumps({'models': [{'slug': 'cached'}]}))
            rpc.return_value = [({'data': [
                {'id': 'visible', 'model': 'live', 'displayName': 'Live',
                 'supportedReasoningEfforts': [{'reasoningEffort': 'low'}, {'reasoningEffort': 'high'}],
                 'defaultReasoningEffort': 'low', 'serviceTiers': [{'id': 'priority'}]},
                {'id': 'hidden', 'hidden': True}]}, None),
                ({'config': {'model': 'live', 'model_reasoning_effort': 'high'}}, None)]
            native.refresh_codex_models()
            native.refresh_codex_models()
            self.assertEqual(rpc.call_count, 1)
            self.assertEqual([m['id'] for m in native.models()], ['default', 'live'])
            default, model = native.models()
            self.assertEqual(default['cli_model'], 'live')
            self.assertEqual(model['default_effort'], 'high')
            self.assertEqual(model['fast_tier'], 'priority')
            (root / 'config.toml').touch()
            rpc.side_effect = OSError('offline')
            native.refresh_codex_models()
            self.assertEqual([m['id'] for m in native.models()], ['default', 'cached'])

    def test_speed_capability_requires_schema_and_model_support(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / 'codex'
            binary.touch()
            cache = root / '.codex/models_cache.json'
            cache.parent.mkdir()
            cache.write_text(json.dumps({'models': [
                {'slug': 'fast-model', 'service_tiers': [{'id': 'priority'}]},
                {'slug': 'plain', 'service_tiers': []},
                {'slug': 'legacy', 'additional_speed_tiers': ['fast']},
            ]}))
            supported = False
            def generate(command, **kwargs):
                schema = Path(command[-1]) / 'v2/TurnStartParams.json'
                schema.parent.mkdir()
                schema.write_text(json.dumps({'properties': {'serviceTierForTurn': {}} if supported else {}}))
            native._has_turn_speed.cache_clear()
            try:
                with patch.object(native, 'HOME', root), patch.object(native, 'codex_binary', return_value=str(binary)), patch.object(native.subprocess, 'run', side_effect=generate) as run:
                    self.assertFalse(any(m.get('fast_tier') for m in native.models()))
                    native.models()
                    self.assertEqual(run.call_count, 1, 'schema probe is cached for this binary')
                    supported = True
                    stamp = binary.stat().st_mtime_ns + 1000000000
                    os.utime(binary, ns=(stamp, stamp))
                    models = {m['id']: m for m in native.models()}
                    self.assertEqual(run.call_count, 2, 'an updated binary is probed again')
                    self.assertEqual(models['fast-model']['fast_tier'], 'priority')
                    self.assertEqual(models['legacy']['fast_tier'], 'fast')
                    self.assertNotIn('fast_tier', models['plain'])
            finally:
                native._has_turn_speed.cache_clear()

    def test_native_import_preserves_old_tools_after_cli_rewrites_live_transcript(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            log = base / 'brain' / 'native' / '.system_generated/logs/transcript.jsonl'
            archive = base / 'brain' / 'native' / '.workanywhere-import/transcript.jsonl'
            log.parent.mkdir(parents=True)
            archive.parent.mkdir()
            old = [{'step_index': 0, 'type': 'USER_INPUT', 'content': 'original question'},
                   {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'read_file', 'args': {'Path': '/project/old.txt'}}]},
                   {'step_index': 2, 'type': 'PLANNER_RESPONSE', 'content': 'original answer'}]
            new = [{'step_index': 3, 'type': 'USER_INPUT', 'content': 'CLI follow-up'},
                   {'step_index': 4, 'type': 'PLANNER_RESPONSE', 'content': 'new answer'}]
            archive.write_text('\n'.join(map(json.dumps, old)) + '\n')
            log.write_text('\n'.join(map(json.dumps, new)) + '\n')
            item = {'id': 'web', 'native_id': 'native', 'native_path': str(base / 'conversations/native.db'), 'messages': []}
            history = native.gemini_history(item)
            self.assertEqual([m['text'] for m in history if m['role'] == 'user'], ['original question', 'CLI follow-up'])
            self.assertTrue(any(m['role'] == 'command' and 'old.txt' in m['text'] for m in history))
            self.assertEqual(len({m['id'] for m in history}), len(history))
            # A later full live transcript must not duplicate the archived prefix.
            log.write_text('\n'.join(map(json.dumps, old + new)) + '\n')
            self.assertEqual([m['text'] for m in native.gemini_history(item)], [m['text'] for m in history])

    def test_latest_message_ignores_tools_metadata_and_file_mtime(self):
        cases = {
            'codex': ({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'hi'}},
                      {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'content': 'yes'}},
                      {'type': 'event_msg', 'payload': {'type': 'token_count'}}),
            'claude': ({'uuid': 'u', 'type': 'user', 'message': {'content': 'hi'}},
                       {'uuid': 'a', 'type': 'assistant', 'message': {'content': 'yes'}},
                       {'type': 'custom-title', 'customTitle': 'renamed'}),
            'gemini': ({'step_index': 1, 'type': 'USER_INPUT', 'content': 'hi'},
                       {'step_index': 2, 'type': 'PLANNER_RESPONSE', 'content': 'yes'},
                       {'step_index': 3, 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command'}]}),
        }
        with tempfile.TemporaryDirectory() as directory:
            for provider, (user, reply, meta) in cases.items():
                with self.subTest(provider=provider):
                    path = Path(directory) / provider
                    field = 'created_at' if provider == 'gemini' else 'timestamp'
                    path.write_text(json.dumps({**user, field: 100}) + '\n')
                    self.assertEqual(native.last_transcript_message(path, provider), 100)
                    with path.open('a') as out:
                        for row, stamp in [(reply, 200), ({**meta, 'padding': 'x' * 140000}, 999)]:
                            out.write(json.dumps({**row, field: stamp}) + '\n')
                        out.write('{"partial":')
                    self.assertEqual(native.last_transcript_message(path, provider), 200)
                    os.utime(path, (5000, 5000))
                    self.assertEqual(native.last_transcript_message(path, provider), 200)

    def test_unchanged_history_is_cached_and_file_changes_invalidate_it(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'rollout.jsonl'
            def row(text):
                return json.dumps({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': text}}) + '\n'
            path.write_text(row('first'))
            item = {'provider': 'codex', 'native_path': str(path), 'native_id': 'test'}
            with patch.object(native, 'codex_rollout', wraps=native.codex_rollout) as parse:
                self.assertEqual(native.history(item)[0]['text'], 'first')
                self.assertEqual(native.history(item)[0]['text'], 'first')
                self.assertEqual(parse.call_count, 1)
                with path.open('a') as handle:
                    handle.write(row('second'))
                self.assertEqual([m['text'] for m in native.history(item)], ['first', 'second'])
                replacement = path.with_suffix('.tmp')
                replacement.write_text(row('replacement'))
                replacement.replace(path)
                self.assertEqual([m['text'] for m in native.history(item)], ['replacement'])
                path.write_text(row('reset'))
                self.assertEqual([m['text'] for m in native.history(item)], ['reset'])
                self.assertEqual(parse.call_count, 4)

    def test_claude_branch_and_tool_results(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'history.jsonl'
            rows = [
                {'uuid': 'u', 'parentUuid': None, 'type': 'user', 'message': {'content': 'Question'}},
                {'uuid': 'old', 'parentUuid': 'u', 'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'Old branch'}]}},
                {'uuid': 'a', 'parentUuid': 'u', 'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'Answer'}], 'stop_reason': 'end_turn'}},
                {'uuid': 'side', 'parentUuid': 'a', 'isSidechain': True, 'type': 'assistant', 'message': {'content': 'Helper output'}},
            ]
            path.write_text('\n'.join(json.dumps(r) for r in rows))
            result = native.history({'provider': 'claude', 'native_path': str(path)})
            self.assertEqual([m['text'] for m in result], ['Question', 'Answer'])
            self.assertEqual(result[-1]['phase'], 'final_answer')

    def test_codex_rollout_fallback_and_deduplication(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'rollout.jsonl'
            rows = [
                {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Question'}]}},
                {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Question'}},
                {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'Answer'}]}},
                {'type': 'event_msg', 'payload': {'type': 'agent_message', 'message': 'Answer', 'phase': 'final_answer'}},
                {'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': 'Answer', 'completed_at': 100}},
            ]
            path.write_text('\n'.join(json.dumps(r) for r in rows))
            messages = native.history({'provider': 'codex', 'native_path': str(path), 'native_id': 'test'})
            self.assertEqual([m['text'] for m in messages], ['Question', 'Answer', '本轮已完成'])
            self.assertEqual(messages[-1]['phase'], 'turn_completed')

    def test_codex_context_rows_are_hidden_and_ide_requests_unwrapped(self):
        # Codex and its IDE plugin store their own context as user messages; only what the user typed is shown.
        agents = '# AGENTS.md instructions\n\n<INSTRUCTIONS>\nBe a trader.\n</INSTRUCTIONS>'
        env = '<environment_context>\n  <cwd>/home/u/p</cwd>\n</environment_context>'
        plugins = '<recommended_plugins>\nHere is a list of plugins.\n- Box\n</recommended_plugins>'
        ide = '# Context from my IDE setup:\n\n## Open tabs:\n- .env: .env\n\n## My request:\n检查网页的 bug\n'
        reply = ('<send_user_message_question_reply>\n[{"questionItemId":"q1","question":"上限是多少？","answer":"改成75吧"},'
                 '{"questionItemId":"q2","question":"要同步吗？","answer":["要","五种语言"]}]\n</send_user_message_question_reply>')
        user = lambda *texts: {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user',
                                                                   'content': [{'type': 'input_text', 'text': t} for t in texts]}}
        answer = lambda text: {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant',
                                                                   'content': [{'type': 'output_text', 'text': text}]}}
        rows = [user(agents, env, plugins), user(ide), answer('好的'), user('<external_codex_apps_open_page>{"page_id":null}</external_codex_apps_open_page>'),
                user(reply), answer('已改'), user('普通问题 <b>保留</b>')]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'rollout.jsonl'
            path.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows[:2]), encoding='utf-8')
            item = {'id': 'c', 'provider': 'codex', 'native_path': str(path), 'native_id': 'c'}
            state = {}
            native.tail_native(item, state)
            with path.open('a', encoding='utf-8') as handle:
                handle.write(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows[2:]))
            messages = native.history(item)
            self.assertEqual([(m['role'], m['text']) for m in messages], [
                ('user', '检查网页的 bug'), ('assistant', '好的'), ('user', reply), ('assistant', '已改'),
                ('user', '普通问题 <b>保留</b>')])
            tail, reset = native.tail_native(item, state)
            self.assertFalse(reset)
            self.assertEqual([(m['role'], m['text']) for m in tail if m['role'] != 'command'], [
                ('assistant', '好的'), ('user', reply), ('assistant', '已改'), ('user', '普通问题 <b>保留</b>')])
        # The same rule covers the user_message events, the item store and the thread titles.
        self.assertEqual(native.codex_user_text(ide), '检查网页的 bug')
        self.assertEqual(native.codex_user_text([{'type': 'text', 'text': env}, {'type': 'text', 'text': ide}]), '检查网页的 bug')
        self.assertEqual(native.codex_user_text('<send_user_message_question_reply>not json</send_user_message_question_reply>'), '<send_user_message_question_reply>not json</send_user_message_question_reply>')
        self.assertEqual(native.codex_user_text('  plain\n'), '  plain\n')
        import sqlite3
        from contextlib import closing
        with tempfile.TemporaryDirectory() as directory, patch.object(native, 'HOME', Path(directory)):
            (Path(directory) / 'proj').mkdir()
            (Path(directory) / '.codex').mkdir()
            with closing(sqlite3.connect(Path(directory) / '.codex/state_5.sqlite')) as db, db:
                db.execute('CREATE TABLE threads (id TEXT, cwd TEXT, title TEXT, updated_at INTEGER, model TEXT, archived INTEGER, source TEXT, rollout_path TEXT)')
                db.executemany('INSERT INTO threads VALUES (?,?,?,?,?,?,?,?)', [
                    ('t1', str(Path(directory) / 'proj'), ide, 1, 'gpt', 0, 'vscode', None),
                    ('t2', str(Path(directory) / 'proj'), env, 1, 'gpt', 0, 'vscode', None)])
            titles = {item['id']: item['title'] for item in native.discover() if item['provider'] == 'codex'}
            self.assertEqual(titles, {'t1': '检查网页的 bug', 't2': 'Codex 会话'})

    def test_codex_history_and_tail_show_command_rows_like_the_live_run(self):
        # Commands come from the item_completed records, under the id the live run uses (cmd:<item id>).
        done = lambda item: {'type': 'event_msg', 'payload': {'type': 'item_completed', 'thread_id': 't', 'item': item}}
        rows = [{'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Check'}]}},
                {'type': 'response_item', 'payload': {'type': 'custom_tool_call', 'name': 'exec', 'input': 'ls -la'}},
                done({'type': 'CommandExecution', 'id': 'exec-1', 'command': ['/bin/bash', '-lc', 'ls -la'],
                      'aggregated_output': '\x1b[1mout\x1b[0m\n', 'exit_code': 1}),
                done({'type': 'FileChange', 'id': 'exec-2', 'changes': {'/x/app.py': {}}, 'status': 'completed'}),
                done({'type': 'Reasoning', 'id': 'r-1'}),
                {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'Done'}]}}]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'rollout.jsonl'
            path.write_text(json.dumps(rows[0]) + '\n')
            item = {'id': 't', 'provider': 'codex', 'native_path': str(path), 'native_id': 't'}
            state = {}
            native.tail_native(item, state)
            with path.open('a') as handle:
                handle.write(''.join(json.dumps(r) + '\n' for r in rows[1:]))
            history = native.history(item)
            tail, _ = native.tail_native(item, state)
        expected = [('cmd:exec-1', '$ /bin/bash -lc ls -la\nout\n[exit 1]'), ('cmd:exec-2', native.format_tool_summary('fileChange', rows[3]['payload']['item']))]
        self.assertEqual([(m['id'], m['text']) for m in history if m['role'] == 'command'], expected)
        self.assertEqual([(m['id'], m['text']) for m in tail if m['role'] == 'command'], expected)
        self.assertEqual(native.codex_user_text('# Context from my IDE setup:\n\n## Active file: a.md\n\n## My request for Codex:\n查一下关键词'), '查一下关键词')

    def test_a_codex_thread_open_in_vs_code_is_marked(self):
        # Codex keeps ~/.codex/thread-writer-locks/<id>.lock while a window has the thread open.
        import sqlite3
        from contextlib import closing
        with tempfile.TemporaryDirectory() as directory, patch.object(native, 'HOME', Path(directory)):
            (Path(directory) / 'proj').mkdir()
            (Path(directory) / '.codex' / 'thread-writer-locks').mkdir(parents=True)
            with closing(sqlite3.connect(Path(directory) / '.codex/state_5.sqlite')) as db, db:
                db.execute('CREATE TABLE threads (id TEXT, cwd TEXT, title TEXT, updated_at INTEGER, model TEXT, archived INTEGER, source TEXT, rollout_path TEXT)')
                db.executemany('INSERT INTO threads VALUES (?,?,?,?,?,?,?,?)', [(t, str(Path(directory) / 'proj'), t, 1, 'gpt', 0, 'vscode', None) for t in ('open', 'closed')])
            path = Path(directory) / '.codex/thread-writer-locks/open.lock'
            path.write_text('')
            self.assertFalse(native.codex_thread_open('open'), 'an orphan file is not a writer')
            with path.open('r+b', buffering=0) as held:
                import os
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(held.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                found = {i['id']: i.get('local_open') for i in native.discover() if i['provider'] == 'codex'}
                self.assertEqual(found, {'open': True, 'closed': False})
                self.assertTrue(native.codex_thread_open('open'))
                self.assertFalse(native.codex_thread_open('closed'))
            self.assertTrue(path.exists(), 'probing never deletes a lock')
            self.assertFalse(native.codex_thread_open('open'))
            self.assertEqual(path.read_bytes(), b'', 'probing never writes lock contents')

    def test_codex_subagent_messages_citations_and_aborted_turns(self):
        msg = lambda role, text, kind='message': {'type': 'response_item', 'payload': {'type': kind, **({'role': role} if role else {}),
                                                  'content': [{'type': 'output_text' if role == 'assistant' else 'input_text', 'text': text}]}}
        cited = 'Here is the plan.\n<oai-mem-citation>\n<citation_entries>\nMEMORY.md:1-2\n</citation_entries>\n</oai-mem-citation>'
        rows = [msg('user', 'Review the cache'),
                msg(None, 'Message Type: NEW_TASK Task name: /root/task3_cache_review Sender: /root Payload: ', 'agent_message'),
                msg(None, 'Message Type: FINAL_ANSWER Task name: /root/task3_cache_review Sender: /root/task3 Payload: all good', 'agent_message'),
                msg('assistant', cited),
                {'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': 'Here is the plan.', 'completed_at': 1}},
                msg('user', 'Go on'),
                {'type': 'event_msg', 'payload': {'type': 'turn_aborted', 'turn_id': 't2', 'reason': 'interrupted'}},
                msg('user', '<turn_aborted>\nThe previous turn was interrupted on purpose.\n</turn_aborted>')]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'rollout.jsonl'
            path.write_text(''.join(json.dumps(r) + '\n' for r in rows))
            history = native.history({'provider': 'codex', 'native_path': str(path), 'native_id': 'x'})
        self.assertEqual([(m['role'], m['text']) for m in history], [
            ('user', 'Review the cache'), ('system', '派出子代理：task3_cache_review'), ('system', '子代理完成：task3_cache_review'),
            ('assistant', 'Here is the plan.'), ('system', '本轮已完成'), ('user', 'Go on'), ('system', '本轮已中断')])
        self.assertEqual(history[3]['phase'], 'final_answer')

    def test_codex_titles_use_the_sidebar_name_and_one_line(self):
        import sqlite3
        from contextlib import closing
        with tempfile.TemporaryDirectory() as directory, patch.object(native, 'HOME', Path(directory)):
            (Path(directory) / 'proj').mkdir()
            (Path(directory) / '.codex').mkdir()
            with closing(sqlite3.connect(Path(directory) / '.codex/state_5.sqlite')) as db, db:
                db.execute('CREATE TABLE threads (id TEXT, cwd TEXT, title TEXT, updated_at INTEGER, model TEXT, archived INTEGER, source TEXT, rollout_path TEXT, name TEXT)')
                db.executemany('INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,?)', [
                    ('named', str(Path(directory) / 'proj'), 'first prompt', 1, 'gpt', 0, 'vscode', None, '修复缓存'),
                    ('long', str(Path(directory) / 'proj'), 'line one\nline two ' + 'x' * 300, 1, 'gpt', 0, 'vscode', None, None)])
            titles = {i['id']: i['title'] for i in native.discover() if i['provider'] == 'codex'}
        self.assertEqual(titles, {'named': '修复缓存', 'long': 'line one'})

    def test_home_scope(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(native, 'HOME', Path(directory)):
            self.assertIsNone(native.allowed_root('/tmp/unrelated'))
            self.assertEqual(native.allowed_root(str(Path(directory) / 'project')), str(Path(directory) / 'project'))

    def test_gemini_history_repeated_prompt_does_not_truncate_middle(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            conv_dir = base / 'conversations'
            conv_dir.mkdir()
            native_path = conv_dir / 'gem-1.db'
            native_path.write_text('')
            db_path = base / 'conversation_summaries.db'
            with sqlite3.connect(db_path) as db:
                db.execute('CREATE TABLE conversations_fts (conversation_id TEXT, chunk_index TEXT, user_body TEXT, agent_body TEXT, user_step_byte_offsets TEXT, agent_step_byte_offsets TEXT)')
                user_body = '继续分析一下继续'
                agent_body = '回复1回复2回复3'
                u_off = json.dumps([[0, 0], [2, len('继续'.encode())], [4, len('继续分析一下'.encode())]])
                a_off = json.dumps([[1, 0], [3, len('回复1'.encode())], [5, len('回复1回复2'.encode())]])
                db.execute('INSERT INTO conversations_fts VALUES (?,?,?,?,?,?)', ('gem-1', '0', user_body, agent_body, u_off, a_off))
            item = {
                'id': 'gem-1', 'native_id': 'gem-1', 'provider': 'gemini', 'native_path': str(native_path),
                'messages': [
                    {'id': 'j1:user', 'role': 'user', 'text': '继续'},
                    {'id': 'j1:a', 'role': 'assistant', 'text': '桥接最新回复'},
                ],
            }
            messages = native.gemini_history(item)
            texts = [m['text'] for m in messages]
            self.assertEqual(texts, ['继续', '回复1', '分析一下', '回复2', '继续', '桥接最新回复'])

    def test_gemini_history_supplements_live_transcript_when_fts_lags(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            conv_dir = base / 'conversations'
            conv_dir.mkdir()
            native_path = conv_dir / 'gem-live.db'
            native_path.write_text('')
            db_path = base / 'conversation_summaries.db'
            with sqlite3.connect(db_path) as db:
                db.execute('CREATE TABLE conversations_fts (conversation_id TEXT, chunk_index TEXT, user_body TEXT, agent_body TEXT, user_step_byte_offsets TEXT, agent_step_byte_offsets TEXT)')
            log_dir = base / 'brain' / 'gem-live' / '.system_generated' / 'logs'
            log_dir.mkdir(parents=True)
            rows = [
                {'step_index': 0, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n检查输出\n</USER_REQUEST>\n<ADDITIONAL_METADATA>x'},
                {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'pytest -q'}}]},
                {'step_index': 2, 'type': 'PLANNER_RESPONSE', 'content': '全部通过'},
            ]
            (log_dir / 'transcript.jsonl').write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')
            item = {'id': 'gem-live', 'native_id': 'gem-live', 'provider': 'gemini', 'native_path': str(native_path), 'messages': []}
            messages = native.gemini_history(item)
            self.assertEqual([(m['role'], m['text']) for m in messages], [
                ('user', '检查输出'),
                ('command', '$ pytest -q'),
                ('assistant', '全部通过'),
            ])

    def _gemini_store(self, directory, conv, indexed, rows, full=None):
        """A fake Antigravity store: search index rows (step, role, text), the live transcript, and
        transcript_full.jsonl with the same rows line for line. full {line: value} gives what is not cut
        there: a string is the whole content, a dict replaces fields (such as raw tool_calls)."""
        import sqlite3
        base = Path(directory)
        (base / 'conversations').mkdir(exist_ok=True)
        native_path = base / 'conversations' / (conv + '.db')
        native_path.write_text('')
        with closing(sqlite3.connect(base / 'conversation_summaries.db')) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS conversations_fts (conversation_id TEXT, chunk_index TEXT, user_body TEXT, agent_body TEXT, user_step_byte_offsets TEXT, agent_step_byte_offsets TEXT)')
            bodies = {'user': b'', 'assistant': b''}
            offsets = {'user': [], 'assistant': []}
            for step, role, text in indexed:
                offsets[role].append([step, len(bodies[role])])
                bodies[role] += text.encode()
            db.execute('INSERT INTO conversations_fts VALUES (?,?,?,?,?,?)', (conv, '0', bodies['user'].decode(), bodies['assistant'].decode(),
                                                                             json.dumps(offsets['user']), json.dumps(offsets['assistant'])))
        log_dir = base / 'brain' / conv / '.system_generated' / 'logs'
        log_dir.mkdir(parents=True)
        (log_dir / 'transcript.jsonl').write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows), encoding='utf-8')
        if full:
            whole = [{**{k: v for k, v in r.items() if k != 'truncated_fields'},
                      **((full[i] if isinstance(full[i], dict) else {'content': full[i]}) if i in full else {})} for i, r in enumerate(rows)]
            (log_dir / 'transcript_full.jsonl').write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in whole), encoding='utf-8')
        return {'id': conv, 'native_id': conv, 'provider': 'gemini', 'native_path': str(native_path), 'messages': []}

    def test_gemini_history_reads_every_step_from_the_transcript(self):
        # The search index keeps only each turn's text; the transcript also has the tool calls and
        # the notes Gemini writes between them, so it is the source whenever it exists.
        def user(step, text):
            return {'step_index': step, 'type': 'USER_INPUT', 'content': f'<USER_REQUEST>\n{text}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>x'}
        def plan(step, text=None, tools=(), **extra):
            return {'step_index': step, 'type': 'PLANNER_RESPONSE', **({'content': text} if text else {}),
                    **({'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': t}} for t in tools]} if tools else {}), **extra}
        rows = [
            user(0, '跑测试'),
            plan(1, '先看一下目录', tools=['ls']),
            {'step_index': 2, 'type': 'GENERIC', 'content': 'Command output:\nREADME.md'},
            plan(3, '再跑测试', tools=['pytest -q', 'git status']),
            {'step_index': 4, 'type': 'SYSTEM_MESSAGE', 'content': 'not for the page'},
            plan(5, '我想一下'),
            plan(6, '全部通过'),
            user(7, '写个总结'),
            plan(8, '总结的开头', truncated_fields=['content']),
            {'step_index': 9, 'type': 'ERROR_MESSAGE', 'content': '额度用完了'},
        ]
        with tempfile.TemporaryDirectory() as directory:
            item = self._gemini_store(directory, 'gem-full', [(0, 'user', '跑测试'), (6, 'assistant', '全部通过'),
                                                              (7, 'user', '写个总结'), (8, 'assistant', '总结的开头')], rows,
                                      {8: '总结的开头……以及完整的结尾'})
            messages = native.gemini_history(item)
        self.assertEqual([(m['role'], m.get('phase'), m['text']) for m in messages], [
            ('user', None, '跑测试'),
            ('assistant', 'commentary', '先看一下目录'),
            ('command', 'command', '$ ls'),
            ('assistant', 'commentary', '再跑测试'),
            ('command', 'command', '$ pytest -q'),
            ('command', 'command', '$ git status'),
            ('assistant', 'commentary', '我想一下'),
            ('assistant', 'final_answer', '全部通过'),
            ('user', None, '写个总结'),
            ('assistant', 'final_answer', '总结的开头……以及完整的结尾'),
            ('system', 'turn_failed', '额度用完了'),
        ])

    def test_gemini_history_keeps_steps_whose_numbers_repeat(self):
        # A background task's notice is filed under the step that started the task, so later rows
        # reuse step numbers. Both rows happened: keep every row in file order with its own id.
        rows = [{'step_index': 0, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n训练\n</USER_REQUEST>'},
                {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'content': '已在后台启动', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'sbatch train.sh'}}]},
                {'step_index': 2, 'type': 'PLANNER_RESPONSE', 'content': '先做别的'},
                {'step_index': 2, 'type': 'SYSTEM_MESSAGE', 'content': 'task-1 finished'},
                {'step_index': 3, 'type': 'PLANNER_RESPONSE', 'content': '训练完成了'}]
        with tempfile.TemporaryDirectory() as directory:
            item = self._gemini_store(directory, 'gem-repeat', [], rows)
            messages = native.gemini_history(item)
        self.assertEqual([(m['id'], m['phase'], m['text']) for m in messages], [
            ('gem-repeat:line:0', None, '训练'),
            ('gem-repeat:line:1', 'commentary', '已在后台启动'),
            ('gem-repeat:line:1:tool:0', 'command', '$ sbatch train.sh'),
            ('gem-repeat:line:2', 'commentary', '先做别的'),
            ('gem-repeat:line:4', 'final_answer', '训练完成了'),
        ])

    def test_gemini_history_restores_truncated_prompts_and_matches_the_bridge_copy(self):
        # Long prompts are cut in transcript.jsonl as well; the bridge keeps its own copy of turns it
        # ran, which must replace that turn even when only whitespace or zero-width spaces differ.
        prompt = '接续说明\n' + '很长的上下文' * 50 + '​'
        rows = [{'step_index': 0, 'type': 'USER_INPUT', 'content': f'<USER_REQUEST>\n{prompt[:20]}\n<truncated 900 bytes>\n</USER_REQUEST>',
                 'truncated_fields': ['content']},
                {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'content': '好的'}]
        with tempfile.TemporaryDirectory() as directory:
            item = self._gemini_store(directory, 'gem-long', [], rows,
                                      {0: f'<USER_REQUEST>\n{prompt.replace(chr(0x200b), "")}  \n</USER_REQUEST>'})
            self.assertEqual(native.gemini_history(item)[0]['text'], prompt.replace('​', '').strip())
            item['messages'] = [{'id': 'j:user', 'role': 'user', 'text': prompt},
                                {'id': 'j:reply', 'role': 'assistant', 'text': '好的', 'phase': 'final_answer'}]
            self.assertEqual([m['id'] for m in native.gemini_history(item)], ['j:user', 'j:reply'])

    def test_gemini_history_unquotes_tool_arguments(self):
        # transcript.jsonl stores each tool argument as a JSON-encoded string.
        rows = [{'step_index': 0, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n看一下\n</USER_REQUEST>'},
                {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'tool_calls': [
                    {'name': 'read_file', 'args': {'Path': '"/etc/hostname"'}},
                    {'name': 'run_command', 'args': {'CommandLine': '"echo \\"hi\\""', 'WaitMsBeforeAsync': '5000'}},
                    {'name': 'run_command', 'args': {'CommandLine': 'plain text'}}]}]
        with tempfile.TemporaryDirectory() as directory:
            item = self._gemini_store(directory, 'gem-args', [], rows)
            messages = native.gemini_history(item)
        self.assertEqual([m['text'] for m in messages if m['role'] == 'command'],
                         ['▶ read_file · hostname', '$ echo "hi"', '$ plain text'])

    def test_gemini_history_takes_cut_tool_arguments_whole_from_the_full_transcript(self):
        # A long argument (a file being written) is cut in transcript.jsonl; transcript_full.jsonl
        # keeps the tool call whole, with its arguments as they are rather than JSON-encoded.
        rows = [{'step_index': 0, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n写个脚本\n</USER_REQUEST>'},
                {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'truncated_fields': ['tool_calls'], 'tool_calls': [
                    {'name': 'run_command', 'args': {'CommandLine': '"\\"/venv/bin/python\\" audit.py\n<truncated 900 bytes>'}}]}]
        whole_calls = [{'name': 'run_command', 'args': {'CommandLine': '"/venv/bin/python" audit.py --all'}}]
        with tempfile.TemporaryDirectory() as directory:
            item = self._gemini_store(directory, 'gem-cut-args', [], rows, {1: {'tool_calls': whole_calls}})
            messages = native.gemini_history(item)
        self.assertEqual([m['text'] for m in messages if m['role'] == 'command'], ['$ "/venv/bin/python" audit.py --all'])

    def test_gemini_history_drops_prompt_and_note_steps_the_bridge_once_saved_as_commands(self):
        rows = [{'step_index': 0, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n跑一下\n</USER_REQUEST>'},
                {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'content': '好了'}]
        with tempfile.TemporaryDirectory() as directory:
            item = self._gemini_store(directory, 'gem-old', [], rows)
            item['messages'] = [{'id': 'j:user', 'role': 'user', 'text': '跑一下'},
                                {'id': 'j:cmd:0', 'role': 'command', 'phase': 'command', 'text': '▶ user_input'},
                                {'id': 'j:cmd:1', 'role': 'command', 'phase': 'command', 'text': '▶ system_message'},
                                {'id': 'j:cmd:2', 'role': 'command', 'phase': 'command', 'text': '▶ read_file'},
                                # Gemini's own progress bookkeeping, which history leaves out
                                {'id': 'j:cmd:4', 'role': 'command', 'phase': 'command', 'text': '▶ update_focus'},
                                {'id': 'j:cmd:5', 'role': 'command', 'phase': 'command', 'text': '▶ update_steps'},
                                {'id': 'j:step:3', 'role': 'assistant', 'phase': 'final_answer', 'text': '好了'}]
            self.assertEqual([m['id'] for m in native.gemini_history(item)], ['j:user', 'j:cmd:2', 'j:step:3'])

    def _turn_rows(self, *turns):
        """Transcript rows for turns given as (prompt, reply)."""
        rows, step = [], 0
        for prompt, reply in turns:
            rows.append({'step_index': step, 'type': 'USER_INPUT', 'content': f'<USER_REQUEST>\n{prompt}\n</USER_REQUEST>'})
            rows.append({'step_index': step + 1, 'type': 'PLANNER_RESPONSE', 'content': reply})
            step += 2
        return rows

    @staticmethod
    def _web_turn(job, prompt, reply=None, failed=None):
        turn = [{'id': job + ':user', 'role': 'user', 'text': prompt}]
        if reply:
            turn.append({'id': job + ':step:1', 'role': 'assistant', 'phase': 'final_answer', 'text': reply})
        turn.append({'id': job + ':end', 'role': 'system', 'phase': 'turn_failed' if failed else 'turn_completed', 'text': failed or '本轮已完成'})
        return turn

    def test_gemini_history_places_each_web_turn_where_it_happened(self):
        # Web turns replace their transcript turns one by one: terminal turns between them stay in place,
        # and a web turn agy never recorded (it failed first) sits next to the web turns around it.
        rows = self._turn_rows(('网页一', '一的回复'), ('终端', '终端回复'), ('网页二', '二的回复'))
        with tempfile.TemporaryDirectory() as directory:
            item = self._gemini_store(directory, 'gem-mix', [], rows)
            item['messages'] = (self._web_turn('a', '网页一', '一（桥接）') + self._web_turn('f', '没送到', failed='AI 执行未成功')
                                + self._web_turn('b', '网页二', '二（桥接）'))
            messages = native.gemini_history(item)
        self.assertEqual([m['text'] for m in messages], [
            '网页一', '一（桥接）', '本轮已完成', '终端', '终端回复', '没送到', 'AI 执行未成功', '网页二', '二（桥接）', '本轮已完成'])

    def test_gemini_history_keeps_a_failed_try_before_its_resend(self):
        rows = self._turn_rows(('跑实验', '跑完了'))
        with tempfile.TemporaryDirectory() as directory:
            item = self._gemini_store(directory, 'gem-resend', [], rows)
            item['messages'] = self._web_turn('f', '跑实验', failed='AI 执行未成功') + self._web_turn('r', '跑实验', '跑完了（桥接）')
            messages = native.gemini_history(item)
        self.assertEqual([m['id'] for m in messages], ['f:user', 'f:end', 'r:user', 'r:step:1', 'r:end'])

    def test_gemini_history_web_turn_then_terminal_turn(self):
        rows = self._turn_rows(('网页', '网页回复'), ('终端', '终端回复'))
        with tempfile.TemporaryDirectory() as directory:
            item = self._gemini_store(directory, 'gem-web-term', [], rows)
            item['messages'] = self._web_turn('a', '网页', '网页回复（桥接）')
            messages = native.gemini_history(item)
        self.assertEqual([m['text'] for m in messages], ['网页', '网页回复（桥接）', '本轮已完成', '终端', '终端回复'])

    def test_gemini_history_never_pairs_a_failed_web_turn_with_an_older_same_prompt(self):
        # A failed web "继续" has nothing in the transcript; it must not replace a terminal "继续" from before.
        rows = self._turn_rows(('继续', '终端的回复'), ('看看结果', '结果'))
        with tempfile.TemporaryDirectory() as directory:
            item = self._gemini_store(directory, 'gem-again', [], rows)
            item['messages'] = self._web_turn('f', '继续', failed='AI 执行未成功')
            messages = native.gemini_history(item)
        self.assertEqual([m['text'] for m in messages], ['继续', '终端的回复', '看看结果', '结果', '继续', 'AI 执行未成功'])

    def test_gemini_history_pairs_web_turns_agy_recorded_before_any_reply(self):
        # agy writes the prompt before it answers: a turn that failed, was stopped while thinking, or is
        # still running has a transcript turn too, and must replace it rather than show twice.
        prompt = lambda text: {'step_index': 0, 'type': 'USER_INPUT', 'content': f'<USER_REQUEST>\n{text}\n</USER_REQUEST>'}
        first = self._turn_rows(('一', '一回'))
        cases = {
            'quota': ([prompt('二'), {'step_index': 1, 'type': 'ERROR_MESSAGE', 'content': '额度用完了'}],
                      self._web_turn('b', '二', failed='AI 执行未成功：额度用完了')),
            'stopped': ([prompt('二')], self._web_turn('b', '二')[:1] + [{'id': 'b:end', 'role': 'system', 'phase': 'turn_interrupted', 'text': '已停止'}]),
            'running': ([prompt('二'), {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': '"sleep 100"'}}]}],
                        self._web_turn('b', '二')[:1]),
        }
        for name, (rows, web) in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                item = self._gemini_store(directory, 'gem-' + name, [], first + rows)
                item['messages'] = self._web_turn('a', '一', '一回（桥接）') + web
                users = [m['text'] for m in native.gemini_history(item) if m['role'] == 'user']
                self.assertEqual(users, ['一', '二'])

    def test_gemini_history_keeps_a_terminal_reply_when_the_same_web_prompt_never_ran(self):
        rows = self._turn_rows(('看看结果', '结果'), ('继续', '终端的回复'))
        with tempfile.TemporaryDirectory() as directory:
            item = self._gemini_store(directory, 'gem-again2', [], rows)
            item['messages'] = self._web_turn('f', '继续', failed='AI 执行未成功')
            messages = native.gemini_history(item)
        self.assertEqual([m['text'] for m in messages], ['看看结果', '结果', '继续', '终端的回复', '继续', 'AI 执行未成功'])

    def test_gemini_pending_question_is_the_question_of_the_current_turn(self):
        ask = lambda q: {'name': 'ask_question', 'args': {'questions': json.dumps([{'question': q, 'options': 3}], ensure_ascii=False)}}
        with tempfile.TemporaryDirectory() as directory, patch.object(native, 'HOME', Path(directory)):
            base = Path(directory) / '.gemini' / 'antigravity-cli'
            base.mkdir(parents=True)
            self._gemini_store(str(base), 'gem-par', [], [
                {'step_index': 0, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n一\n</USER_REQUEST>'},
                {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'tool_calls': [ask('旧问题？')]},
                {'step_index': 2, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n二\n</USER_REQUEST>'},
                {'step_index': 3, 'type': 'PLANNER_RESPONSE', 'tool_calls': [ask('现在的问题？'), {'name': 'run_command', 'args': {'CommandLine': '"ls"'}}]}])
            self._gemini_store(str(base), 'gem-none', [], [
                {'step_index': 0, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n一\n</USER_REQUEST>'},
                {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'tool_calls': [ask('旧问题？')]},
                {'step_index': 2, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n二\n</USER_REQUEST>'},
                {'step_index': 3, 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': '"ls"'}}]}])
            self.assertEqual(native.gemini_pending_question('gem-par')['text'], 'Gemini 提问：现在的问题？\n（网页上无法作答，Gemini 会自行继续）')
            self.assertIsNone(native.gemini_pending_question('gem-none'), "an earlier turn's question is not this step's")

    def test_gemini_history_leaves_out_failed_web_tries_on_a_desktop_session(self):
        rows = self._turn_rows(('桌面', '桌面回复'))
        with tempfile.TemporaryDirectory() as directory:
            item = self._gemini_store(directory, 'gem-desk', [], rows)
            item['desktop_only'] = True
            item['messages'] = self._web_turn('f', '网页试了一下', failed='trajectory not found')
            messages = native.gemini_history(item)
        self.assertEqual([m['text'] for m in messages], ['桌面', '桌面回复'])

    def test_gemini_history_shows_only_the_typed_part_of_a_handoff_prompt(self):
        prompt = '【接续说明】这是从 Antigravity（VS Code）会话「旧」接续的新会话。\n原会话最后一条回复：很长\n\n---\n新消息：\n再采一批数据'
        rows = self._turn_rows((prompt, '好的'), ('后来在终端', '嗯'))
        with tempfile.TemporaryDirectory() as directory:
            item = self._gemini_store(directory, 'gem-handoff', [], rows)
            self.assertEqual([m['text'] for m in native.gemini_history(item) if m['role'] == 'user'], ['再采一批数据', '后来在终端'])
            item['messages'] = self._web_turn('j', prompt, '好的（桥接）')
            messages = native.gemini_history(item)
        self.assertEqual([m['text'] for m in messages], ['再采一批数据', '好的（桥接）', '本轮已完成', '后来在终端', '嗯'])
        self.assertTrue(all('prompt' not in m for m in messages))

    def test_gemini_history_drops_a_saved_bubble_that_only_joins_the_turns_replies(self):
        # Before 2026-12-06 the bridge saved agy's joined response as one more reply; a lone :final stays.
        rows = self._turn_rows(('跑', '已完成'), ('再跑', '好'))
        with tempfile.TemporaryDirectory() as directory:
            item = self._gemini_store(directory, 'gem-final', [], rows)
            item['messages'] = [
                {'id': 'a:user', 'role': 'user', 'text': '跑'},
                {'id': 'a:step:1', 'role': 'assistant', 'phase': 'commentary', 'text': '开始'},
                {'id': 'a:step:3', 'role': 'assistant', 'phase': 'commentary', 'text': '已完成'},
                {'id': 'a:final', 'role': 'assistant', 'phase': 'final_answer', 'text': '开始\n已完成'},
                {'id': 'b:user', 'role': 'user', 'text': '再跑'},
                {'id': 'b:final', 'role': 'assistant', 'phase': 'final_answer', 'text': '好'}]
            messages = native.gemini_history(item)
        self.assertEqual([(m['id'], m.get('phase')) for m in messages],
                         [('a:user', None), ('a:step:1', 'commentary'), ('a:step:3', 'final_answer'), ('b:user', None), ('b:final', 'final_answer')])

    def test_gemini_history_marks_only_a_last_error_as_a_failed_turn(self):
        rows = [{'step_index': 0, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n查一下\n</USER_REQUEST>'},
                {'step_index': 1, 'type': 'ERROR_MESSAGE', 'content': 'API error (attempt 1) 503'},
                {'step_index': 2, 'type': 'PLANNER_RESPONSE', 'content': '查到了'},
                {'step_index': 3, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n再查\n</USER_REQUEST>'},
                {'step_index': 4, 'type': 'ERROR_MESSAGE', 'content': '额度用完了'}]
        with tempfile.TemporaryDirectory() as directory:
            messages = native.gemini_history(self._gemini_store(directory, 'gem-err', [], rows))
        self.assertEqual([(m['role'], m.get('phase'), m['text']) for m in messages], [
            ('user', None, '查一下'), ('system', None, 'API error (attempt 1) 503'), ('assistant', 'final_answer', '查到了'),
            ('user', None, '再查'), ('system', 'turn_failed', '额度用完了')])

    def test_gemini_history_shows_questions_gemini_asks(self):
        questions = [{'question': '搭建哪部分？', 'options': ['本机环境', '远端沙箱'], 'is_multi_select': False}]
        rows = [{'step_index': 0, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n搭环境\n</USER_REQUEST>'},
                {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'ask_question', 'args': {'questions': json.dumps(questions, ensure_ascii=False)}}]},
                {'step_index': 2, 'type': 'PLANNER_RESPONSE', 'content': '没有选，我先按本机来'}]
        with tempfile.TemporaryDirectory() as directory:
            item = self._gemini_store(directory, 'gem-ask', [], rows)
            messages = native.gemini_history(item)
        self.assertEqual([(m['role'], m.get('phase'), m['text']) for m in messages], [
            ('user', None, '搭环境'),
            ('assistant', 'commentary', 'Gemini 提问：搭建哪部分？\n- 本机环境\n- 远端沙箱\n（网页上无法作答，Gemini 会自行继续）'),
            ('assistant', 'final_answer', '没有选，我先按本机来')])

    @staticmethod
    def _notice(step, sender, content, priority='MESSAGE_PRIORITY_HIGH'):
        """A SYSTEM_MESSAGE row: agy hands Gemini a background task's, a timer's or its own notice this way."""
        return {'step_index': step, 'type': 'SYSTEM_MESSAGE', 'content': (
            'The following is a <SYSTEM_MESSAGE> not actually sent by the user. It is provided by the system as important '
            f'information to pay attention to.\n\n<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-05T23:01:35Z sender={sender} '
            f'priority={priority} content={content}\n</SYSTEM_MESSAGE>')}

    def test_gemini_history_shows_background_notices_and_compaction_as_notes(self):
        # A notice wakes Gemini up without a prompt: it shows as a one-line note, like Claude's, and the reply Gemini
        # gives to it ends that notice's part rather than being a note within the turn before. A compaction ends nothing.
        conv = 'gem-notice'
        rows = [
            {'step_index': 0, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n后台跑一下\n</USER_REQUEST>'},
            {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': '"sleep 8; echo bg-done"'}}]},
            {'step_index': 2, 'type': 'GENERIC', 'content': f'Created At: 2026-12-06T07:01:25+08:00\nTool is running as a background task with task id: '
                                                             f'{conv}/task-2\nTask Description: sleep 8; echo bg-done\nTask logs are available at: file:///x/task-2.log'},
            {'step_index': 3, 'type': 'PLANNER_RESPONSE', 'content': '已启动'},
            self._notice(4, f'{conv}/task-2', f'Task id "{conv}/task-2" finished with result:\nDuration: 8s\nCommand exited with code 0.\n\n'
                                              'Command output:\nbg-done\r\n\nLog: file:///x/task-2.log'),
            {'step_index': 5, 'type': 'PLANNER_RESPONSE', 'content': '看一下日志', 'tool_calls': [{'name': 'read_file', 'args': {'Path': '"/x/task-2.log"'}}]},
            {'step_index': 6, 'type': 'PLANNER_RESPONSE', 'content': '后台命令完成了'},
            self._notice(6, f'{conv}/task-9', 'Check whether the job finished.\nIf not, check again.'),
            {'step_index': 7, 'type': 'PLANNER_RESPONSE', 'content': '还在跑'},
            {'step_index': 8, 'type': 'CHECKPOINT', 'content': '# Resuming from a compaction\n\nYou are continuing work on the task described above'},
            {'step_index': 9, 'type': 'PLANNER_RESPONSE', 'content': '接着检查'},
        ]
        with tempfile.TemporaryDirectory() as directory:
            messages = native.gemini_history(self._gemini_store(directory, conv, [], rows))
        self.assertEqual([(m['role'], m.get('phase'), m['text']) for m in messages], [
            ('user', None, '后台跑一下'),
            ('command', 'command', '$ sleep 8; echo bg-done'),
            ('assistant', 'final_answer', '已启动'),
            ('system', None, '后台任务完成：sleep 8; echo bg-done'),
            ('assistant', 'commentary', '看一下日志'),
            ('command', 'command', '▶ read_file · task-2.log'),
            ('assistant', 'final_answer', '后台命令完成了'),
            ('system', None, '定时检查：Check whether the job finished.'),
            ('assistant', 'commentary', '还在跑'),
            ('system', None, '对话较长，已自动压缩上下文'),
            ('assistant', 'final_answer', '接着检查'),
        ])
        self.assertEqual([m['id'] for m in messages if m['role'] == 'system'], [f'{conv}:line:4', f'{conv}:line:7', f'{conv}:line:9'])
        self.assertTrue(all(not key.startswith('_') for m in messages for key in m))

    def test_gemini_history_notice_texts(self):
        conv = 'gem-notices'
        notices = [
            (f'{conv}/task-7', f'Task id "{conv}/task-7" finished with result:\nDuration: 1m2s\nCommand exited with code 1.\n\nCommand output:\nboom',
             'MESSAGE_PRIORITY_HIGH', '后台任务失败（退出码 1）：task-7'),
            (f'{conv}/task-8', f'Task id "{conv}/task-8" finished with result:\nThe tool\'s output was truncated due to being too long.\n\n'
                               'Here is a preview with the middle of the output truncated:\nDuration: 22s\nCommand exited with code 0.\n',
             'MESSAGE_PRIORITY_HIGH', '后台任务完成：task-8'),
            (f'{conv}/task-16', f'Task id "{conv}/task-16" was canceled with result:\nTool execution was canceled\nLog: file:///x/task-16.log',
             'MESSAGE_PRIORITY_LOW', '后台任务已取消：task-16'),
            (f'{conv}/task-20', 'Background command is still running after 180s: python train.py --epochs 3\nmore',
             'MESSAGE_PRIORITY_HIGH', '后台任务仍在运行（180s）：python train.py --epochs 3'),
            ('system', '[Notice] All your subagents and background tasks have been stopped due to server restart. If you want a subagent '
                       'to continue working, it needs to be revived by sending it a new message.', 'MESSAGE_PRIORITY_LOW', '服务重启，后台任务已停止'),
            ('system', '[Notice] All your background tasks have been stopped due to server restart. Interrupted subagents are being '
                       'resumed automatically and may report back on their own.', 'MESSAGE_PRIORITY_NORMAL', '服务重启，后台任务已停止'),
            ('system', '[Notice] The conversation has been idle for 30m with background tasks or subagents still running. You can check '
                       'their status.', 'MESSAGE_PRIORITY_HIGH', '对话空闲 30m，仍有后台任务或子代理在运行'),
            ('system', '[Notice] Something new happened.\nDetails.', 'MESSAGE_PRIORITY_LOW', '系统通知：Something new happened.'),
            ('0c22f6ec-1111-2222-3333-444455556666', 'Completed both clean-room task families.\n\n### 1. Files', 'MESSAGE_PRIORITY_HIGH',
             '子代理消息：Completed both clean-room task families.'),
            (f'{conv}/task-30', 'Check ' + 'x' * 200, 'MESSAGE_PRIORITY_HIGH', '定时检查：Check ' + 'x' * 114 + '…'),
        ]
        rows = [{'step_index': 0, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n跑\n</USER_REQUEST>'}]
        rows += [self._notice(step, sender, content, priority) for step, (sender, content, priority, _) in enumerate(notices, 1)]
        with tempfile.TemporaryDirectory() as directory:
            messages = native.gemini_history(self._gemini_store(directory, conv, [], rows))
        self.assertEqual([m['text'] for m in messages if m['role'] == 'system'], [note for *_, note in notices])

    def test_gemini_history_says_what_agy_tools_do(self):
        # transcript.jsonl JSON-encodes each argument ("120", "\"status\""); the full transcript keeps them raw.
        conv = 'gem-tools'
        calls = [
            ('manage_task', {'Action': '"status"', 'TaskId': f'"{conv}/task-89"'}, '▶ 后台任务 · 查看状态 · task-89'),
            ('manage_task', {'Action': '"kill"', 'TaskId': f'"{conv}/task-90"'}, '▶ 后台任务 · 停止 · task-90'),
            ('manage_task', {'Action': '"list"'}, '▶ 后台任务 · 列表'),
            ('schedule', {'DurationSeconds': '120', 'Prompt': '"Check whether task-187 finished.\\nThen report."', 'TimerCondition': f'"{conv}/task-187"'},
             '▶ 定时检查 · 120 秒后 · Check whether task-187 finished.'),
            ('schedule', {'DurationSeconds': 1200, 'Prompt': 'Check job 3470'}, '▶ 定时检查 · 20 分钟后 · Check job 3470'),
            ('invoke_subagent', {'Prompt': '"You are an isolated author.\\nRules: none"', 'Role': '"Clean Task Author"', 'TypeName': '"self"'},
             '▶ 派出子代理 · Clean Task Author · You are an isolated author.'),
            ('manage_subagents', {'Action': '"list"'}, '▶ 子代理 · 列表'),
            ('send_message', {'Message': '"Built the harness.\\n### Details"', 'Recipient': '"parent-conv"'}, '▶ 发送消息 · Built the harness.'),
            ('update_focus', {'focus': '"Cloning the repo"'}, None),
            ('update_steps', {'steps': '[{"status": "done", "title": "Clone"}]'}, None),
            ('search_web', {'query': '"sub2api github"'}, '▶ search_web · sub2api github'),
        ]
        rows = [{'step_index': 0, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n做事\n</USER_REQUEST>'},
                {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': name, 'args': args} for name, args, _ in calls]}]
        with tempfile.TemporaryDirectory() as directory:
            messages = native.gemini_history(self._gemini_store(directory, conv, [], rows))
        # Gemini's own progress bookkeeping is left out; the other rows keep the ids of their place in the call list.
        self.assertEqual([(m['id'], m['text']) for m in messages if m['role'] == 'command'],
                         [(f'{conv}:line:1:tool:{i}', text) for i, (_, _, text) in enumerate(calls) if text])

    def test_gemini_history_fills_bare_command_rows_of_old_web_turns_from_the_transcript(self):
        # Before 2026-12-06 the bridge saved each tool step of a web turn by name only ("▶ run_command") and saved agy's
        # notices as "▶ system_message". The paired transcript turn has the same steps in the same order: fill those rows
        # in and keep their ids. Rows with content, and turns whose steps do not line up, stay as they are.
        conv = 'gem-bare'
        ask = {'name': 'ask_question', 'args': {'questions': json.dumps([{'question': '用哪个？', 'options': ['甲', '乙']}], ensure_ascii=False)}}
        rows = [
            {'step_index': 0, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n看看\n</USER_REQUEST>'},
            self._notice(1, 'system', '[Notice] All your background tasks have been stopped due to server restart.', 'MESSAGE_PRIORITY_NORMAL'),
            {'step_index': 2, 'type': 'PLANNER_RESPONSE', 'content': '先看看', 'tool_calls': [
                {'name': 'update_focus', 'args': {'focus': '"Looking around"'}},
                {'name': 'run_command', 'args': {'CommandLine': '"ls"'}}, {'name': 'read_file', 'args': {'Path': '"/a/b.txt"'}}]},
            {'step_index': 5, 'type': 'PLANNER_RESPONSE', 'tool_calls': [
                {'name': 'manage_task', 'args': {'Action': '"status"', 'TaskId': f'"{conv}/task-3"'}}, ask]},
            {'step_index': 8, 'type': 'PLANNER_RESPONSE', 'content': '看完了'},
            {'step_index': 9, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n再看\n</USER_REQUEST>'},
            {'step_index': 10, 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': '"pwd"'}}]},
            {'step_index': 12, 'type': 'PLANNER_RESPONSE', 'content': '好了'},
            {'step_index': 13, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n停掉\n</USER_REQUEST>'},
            {'step_index': 14, 'type': 'PLANNER_RESPONSE', 'tool_calls': [
                {'name': 'run_command', 'args': {'CommandLine': '"ls -la"'}}, {'name': 'manage_task', 'args': {'Action': '"kill"', 'TaskId': f'"{conv}/task-4"'}}]},
            {'step_index': 17, 'type': 'PLANNER_RESPONSE', 'content': '停了'},
        ]
        def cmd(job, step, text):
            return {'id': f'{job}:cmd:{step}', 'role': 'command', 'phase': 'command', 'text': text}
        def reply(job, step, text, phase='final_answer'):
            return {'id': f'{job}:step:{step}', 'role': 'assistant', 'phase': phase, 'text': text}
        def end(job):
            return {'id': f'{job}:end', 'role': 'system', 'phase': 'turn_completed', 'text': '本轮已完成'}
        own = ([{'id': 'a:user', 'role': 'user', 'text': '看看'}, cmd('a', 0, '▶ user_input'), cmd('a', 1, '▶ system_message'),
                reply('a', 2, '先看看', 'commentary'), cmd('a', 3, '▶ update_focus'), cmd('a', 4, '▶ run_command'), cmd('a', 5, '▶ read_file'),
                cmd('a', 6, '▶ manage_task'), cmd('a', 7, '▶ unknown'), reply('a', 8, '看完了'), end('a')]
               + [{'id': 'b:user', 'role': 'user', 'text': '再看'}, cmd('b', 1, '▶ run_command'), cmd('b', 2, '▶ run_command'),
                  reply('b', 3, '好了'), end('b')]
               + [{'id': 'c:user', 'role': 'user', 'text': '停掉'}, cmd('c', 1, '$ ls -la\ntotal 0'), cmd('c', 2, '▶ manage_task'),
                  reply('c', 3, '停了'), end('c')])
        with tempfile.TemporaryDirectory() as directory:
            item = self._gemini_store(directory, conv, [], rows)
            item['messages'] = own
            messages = native.gemini_history(item)
        self.assertEqual([(m['id'], m['role'], m.get('phase'), m['text']) for m in messages], [
            ('a:user', 'user', None, '看看'),
            ('a:cmd:1', 'system', None, '服务重启，后台任务已停止'),
            ('a:step:2', 'assistant', 'commentary', '先看看'),
            ('a:cmd:4', 'command', 'command', '$ ls'),
            ('a:cmd:5', 'command', 'command', '▶ read_file · b.txt'),
            ('a:cmd:6', 'command', 'command', '▶ 后台任务 · 查看状态 · task-3'),
            ('a:cmd:7', 'assistant', 'commentary', 'Gemini 提问：用哪个？\n- 甲\n- 乙\n（网页上无法作答，Gemini 会自行继续）'),
            ('a:step:8', 'assistant', 'final_answer', '看完了'),
            ('a:end', 'system', 'turn_completed', '本轮已完成'),
            ('b:user', 'user', None, '再看'),
            ('b:cmd:1', 'command', 'command', '▶ run_command'),
            ('b:cmd:2', 'command', 'command', '▶ run_command'),
            ('b:step:3', 'assistant', 'final_answer', '好了'),
            ('b:end', 'system', 'turn_completed', '本轮已完成'),
            ('c:user', 'user', None, '停掉'),
            ('c:cmd:1', 'command', 'command', '$ ls -la\ntotal 0'),
            ('c:cmd:2', 'command', 'command', '▶ 后台任务 · 停止 · task-4'),
            ('c:step:3', 'assistant', 'final_answer', '停了'),
            ('c:end', 'system', 'turn_completed', '本轮已完成'),
        ])
        self.assertTrue(all(not key.startswith('_') for m in messages for key in m))
        self.assertEqual(own[2]['text'], '▶ system_message', 'the thread record itself is not changed')

    def test_gemini_history_takes_steps_before_the_transcript_from_the_index(self):
        rows = [{'step_index': 4, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n第二轮\n</USER_REQUEST>'},
                {'step_index': 5, 'type': 'PLANNER_RESPONSE', 'content': '第二轮回复'}]
        with tempfile.TemporaryDirectory() as directory:
            item = self._gemini_store(directory, 'gem-cut', [(0, 'user', '第一轮'), (3, 'assistant', '第一轮回复'),
                                                             (4, 'user', '第二轮'), (5, 'assistant', '第二轮回复')], rows)
            messages = native.gemini_history(item)
        self.assertEqual([m['text'] for m in messages], ['第一轮', '第一轮回复', '第二轮', '第二轮回复'])

    def test_gemini_discover_titles_untitled_conversations_with_their_first_prompt(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as directory, patch.object(native, 'HOME', Path(directory)):
            project = Path(directory) / 'proj'
            project.mkdir()
            base = Path(directory) / '.gemini' / 'antigravity-cli'
            (base / 'conversations').mkdir(parents=True)
            with closing(sqlite3.connect(base / 'conversation_summaries.db')) as db, db:
                db.execute('CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, workspace_uris TEXT, status TEXT, last_modified_time TEXT, parent_conversation_id TEXT, nesting_depth INTEGER)')
                for conv, title in [('gem-named', 'Named'), ('gem-untitled', ''), ('gem-empty', '')]:
                    (base / 'conversations' / (conv + '.db')).write_text('')
                    db.execute('INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?)',
                               (conv, title, json.dumps([project.as_uri()]), 'CASCADE_RUN_STATUS_IDLE', '2026-12-05T02:56:12Z', '', 0))
            log_dir = base / 'brain' / 'gem-untitled' / '.system_generated' / 'logs'
            log_dir.mkdir(parents=True)
            (log_dir / 'transcript.jsonl').write_text(json.dumps(
                {'step_index': 0, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n搭建 gym 环境\n第二行\n</USER_REQUEST>'}, ensure_ascii=False) + '\n')
            found = {item['id']: item['title'] for item in native.gemini_discover()}
        self.assertEqual(found, {'gem-named': 'Named', 'gem-untitled': '搭建 gym 环境', 'gem-empty': 'Gemini 会话'})

    def _codex_discover(self, threads, turns):
        """Run discover() over a fake Codex home. threads: {id: updated_at}."""
        import sqlite3
        from contextlib import closing
        with tempfile.TemporaryDirectory() as directory, patch.object(native, 'HOME', Path(directory)):
            project = Path(directory) / 'proj'
            project.mkdir()
            (Path(directory) / '.codex').mkdir()
            with closing(sqlite3.connect(Path(directory) / '.codex/state_5.sqlite')) as db, db:
                db.execute('CREATE TABLE threads (id TEXT, cwd TEXT, title TEXT, updated_at INTEGER, model TEXT, archived INTEGER, source TEXT, rollout_path TEXT)')
                for tid, updated in threads.items():
                    db.execute('INSERT INTO threads VALUES (?,?,?,?,?,?,?,?)', (tid, str(project), tid, updated, 'gpt', 0, 'vscode', None))
            with closing(sqlite3.connect(Path(directory) / '.codex/thread_history_1.sqlite')) as db, db:
                db.execute('CREATE TABLE thread_turns (thread_id TEXT, turn_id TEXT, rollout_ordinal INTEGER, status TEXT, completed_at INTEGER)')
                db.executemany('INSERT INTO thread_turns VALUES (?,?,?,?,?)', turns)
            return {item['id']: item for item in native.discover()}

    def test_codex_discover_ignores_unfinished_turns_followed_by_later_turns(self):
        # Codex sometimes leaves a turn 'inProgress' forever (e.g. VS Code closed
        # mid-turn). Turns in a thread run one at a time, so only the newest turn
        # can still be running.
        now = int(time.time())
        found = self._codex_discover({'orphan': now, 'live': now}, [
            ('orphan', 'o1', 10, 'completed', 100), ('orphan', 'o2', 20, 'inProgress', None), ('orphan', 'o3', 30, 'completed', 300),
            ('live', 'l1', 10, 'completed', 100), ('live', 'l2', 20, 'inProgress', None),
        ])
        self.assertFalse(found['orphan']['external_active'])
        self.assertTrue(found['live']['external_active'])

    def test_codex_discover_treats_long_silent_newest_turn_as_ended(self):
        # Killed during the newest turn: no later turn exists to prove it ended,
        # so a transcript silent for longer than any live turn stays means it died.
        now = int(time.time())
        found = self._codex_discover({'quiet': now - 30 * 60, 'dead': now - 3 * 3600}, [
            ('quiet', 'q1', 10, 'inProgress', None), ('dead', 'd1', 10, 'inProgress', None),
        ])
        self.assertTrue(found['quiet']['external_active'])
        self.assertFalse(found['dead']['external_active'])

    def test_gemini_discover_marks_desktop_app_conversations(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as directory, patch.object(native, 'HOME', Path(directory)):
            project = Path(directory) / 'proj'
            project.mkdir()
            for store, conv in [('antigravity', 'desk-1'), ('antigravity-cli', 'cli-1')]:
                base = Path(directory) / '.gemini' / store
                (base / 'conversations').mkdir(parents=True)
                (base / 'conversations' / (conv + '.db')).write_text('')
                with sqlite3.connect(base / 'conversation_summaries.db') as db:
                    db.execute('CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, workspace_uris TEXT, status TEXT, last_modified_time TEXT, parent_conversation_id TEXT, nesting_depth INTEGER)')
                    db.execute('INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?)',
                               (conv, conv, json.dumps([project.as_uri()]), 'CASCADE_RUN_STATUS_IDLE', '2026-12-05T02:56:12Z', '', 0))
            found = {item['id']: item for item in native.gemini_discover()}
            # The agy CLI cannot resume conversations saved by the Antigravity desktop app.
            self.assertTrue(found['desk-1']['desktop_only'])
            self.assertFalse(found['cli-1']['desktop_only'])

    def test_gemini_discover_stops_showing_a_long_quiet_conversation_as_running(self):
        # The desktop app or a terminal agy that went away can leave a conversation marked running. agy writes the
        # transcript at every step, so one that neither it nor the summary has changed in hours has stopped.
        import sqlite3
        now = time.time()
        conversations = [('recent', 'RUNNING', 30 * 60, None), ('pending', 'PENDING', 60, None), ('stale', 'RUNNING', 3 * 3600, 3 * 3600),
                         ('writing', 'RUNNING', 3 * 3600, 60), ('idle', 'IDLE', 60, None)]
        with tempfile.TemporaryDirectory() as directory, patch.object(native, 'HOME', Path(directory)):
            project = Path(directory) / 'proj'
            project.mkdir()
            base = Path(directory) / '.gemini' / 'antigravity-cli'
            (base / 'conversations').mkdir(parents=True)
            with closing(sqlite3.connect(base / 'conversation_summaries.db')) as db, db:
                db.execute('CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, workspace_uris TEXT, status TEXT, last_modified_time TEXT, parent_conversation_id TEXT, nesting_depth INTEGER)')
                for conv, status, age, written in conversations:
                    (base / 'conversations' / (conv + '.db')).write_text('')
                    db.execute('INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?)',
                               (conv, conv, json.dumps([project.as_uri()]), 'CASCADE_RUN_STATUS_' + status,
                                time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now - age)), '', 0))
                    if written is not None:
                        log_dir = base / 'brain' / conv / '.system_generated' / 'logs'
                        log_dir.mkdir(parents=True)
                        (log_dir / 'transcript.jsonl').write_text('')
                        os.utime(log_dir / 'transcript.jsonl', (now - written, now - written))
            found = {item['id']: item['external_active'] for item in native.gemini_discover()}
        self.assertEqual(found, {'recent': True, 'pending': True, 'stale': False, 'writing': True, 'idle': False})

    def test_sessions_open_on_the_computer_come_from_claude_codes_own_registry(self):
        # ~/.claude/sessions/<pid>.json lists the processes that have a session open. A live process other than the
        # bridge's own `claude -p` runs means the session is open on the computer; busy if it says so or just wrote.
        import subprocess
        def start_time(pid):
            return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19]
        child = subprocess.Popen(['sleep', '30'])  # stands for a run this bridge started
        try:
            with tempfile.TemporaryDirectory() as directory, patch.object(native, 'HOME', Path(directory)):
                home = Path(directory)
                (home / 'proj').mkdir()
                sessions = home / '.claude' / 'projects' / 'p'
                sessions.mkdir(parents=True)
                ids = {name: f'{n}{n}{n}{n}{n}{n}{n}{n}-1111-1111-1111-111111111111' for n, name in enumerate(
                    ['idle', 'busy', 'bridge', 'gone', 'reused', 'closed'], 1)}
                for sid in ids.values():
                    (sessions / f'{sid}.jsonl').write_text(json.dumps({'type': 'user', 'cwd': str(home / 'proj'), 'message': {'content': 'hi'}}) + '\n')
                old = time.time() - 600
                for name, sid in ids.items():
                    if name != 'closed':
                        os.utime(sessions / f'{sid}.jsonl', (old, old))
                registry = home / '.claude' / 'sessions'
                registry.mkdir()
                me = os.getpid()
                entries = {'idle': (me, start_time(me), 'idle'), 'busy': (me, start_time(me), 'busy'),
                           'bridge': (child.pid, start_time(child.pid), 'busy'), 'gone': (2 ** 22 + 7, '1', 'busy'),
                           'reused': (me, '1', 'busy')}
                for name, (pid, start, status) in entries.items():
                    (registry / f'{name}.json').write_text(json.dumps({'pid': pid, 'sessionId': ids[name], 'procStart': start, 'status': status}))
                # The bridge is the parent of its own runs; here that is this test process.
                found = {item['native_id']: item for item in native.discover() if item['provider'] == 'claude'}
            flags = {name: (found[sid].get('local_open', False), found[sid]['external_active']) for name, sid in ids.items()}
            self.assertEqual(flags, {'idle': (True, False), 'busy': (True, True), 'bridge': (False, False),
                                     'gone': (False, False), 'reused': (False, False),
                                     'closed': (False, False)})  # written just now, but no process has it open
        finally:
            child.kill()
            child.wait()

    def test_discover_skips_claude_and_codex_sessions_whose_project_folder_was_deleted(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as directory, patch.object(native, 'HOME', Path(directory)):
            home = Path(directory)
            kept, deleted = home / 'kept', home / 'deleted'
            kept.mkdir()
            sessions = home / '.claude' / 'projects' / 'p'
            sessions.mkdir(parents=True)
            for name, cwd in [('11111111-1111-1111-1111-111111111111', kept), ('22222222-2222-2222-2222-222222222222', deleted)]:
                (sessions / (name + '.jsonl')).write_text(json.dumps(
                    {'type': 'user', 'cwd': str(cwd), 'message': {'content': 'hello'}}) + '\n')
            (home / '.codex').mkdir()
            with closing(sqlite3.connect(home / '.codex' / 'state_5.sqlite')) as db, db:
                db.execute('CREATE TABLE threads (id TEXT, cwd TEXT, title TEXT, updated_at INTEGER, model TEXT, archived INTEGER, source TEXT, rollout_path TEXT)')
                db.executemany('INSERT INTO threads VALUES (?,?,?,?,?,?,?,?)',
                               [('codex-kept', str(kept), 't', 1, 'm', 0, 'cli', ''),
                                ('codex-deleted', str(deleted), 't', 1, 'm', 0, 'cli', '')])
            found = native.discover()
        self.assertEqual(sorted((item['provider'], item['cwd']) for item in found),
                         [('claude', str(kept)), ('codex', str(kept))])

    def test_gemini_discover_skips_conversations_whose_project_folder_was_deleted(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as directory, patch.object(native, 'HOME', Path(directory)):
            kept, deleted = Path(directory) / 'kept', Path(directory) / 'deleted'
            kept.mkdir()
            base = Path(directory) / '.gemini' / 'antigravity-cli'
            (base / 'conversations').mkdir(parents=True)
            with closing(sqlite3.connect(base / 'conversation_summaries.db')) as db, db:
                db.execute('CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, workspace_uris TEXT, status TEXT, last_modified_time TEXT, parent_conversation_id TEXT, nesting_depth INTEGER)')
                for conv, root in [('gem-kept', kept), ('gem-deleted', deleted)]:
                    (base / 'conversations' / (conv + '.db')).write_text('')
                    db.execute('INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?)',
                               (conv, conv, json.dumps([root.as_uri()]), 'CASCADE_RUN_STATUS_IDLE', '2026-12-05T02:56:12Z', '', 0))
            found = [item['id'] for item in native.gemini_discover()]
        self.assertEqual(found, ['gem-kept'])

    def test_gemini_handoff_context_summarizes_the_desktop_conversation(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / 'antigravity'
            (base / 'conversations').mkdir(parents=True)
            native_path = base / 'conversations' / 'desk-1.db'
            native_path.write_text('')
            log_dir = base / 'brain' / 'desk-1' / '.system_generated' / 'logs'
            log_dir.mkdir(parents=True)
            rows = [
                {'step_index': 0, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n先跑一遍基准\n</USER_REQUEST>'},
                {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'content': '旧的结论'},
                {'step_index': 2, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\n结果怎么样\n</USER_REQUEST>'},
                {'step_index': 3, 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'cat RESULTS.md'}}]},
                {'step_index': 4, 'type': 'PLANNER_RESPONSE', 'content': 'MatTools 准确率 61%'},
            ]
            (log_dir / 'transcript.jsonl').write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')
            item = {'id': 'desk-1', 'native_id': 'desk-1', 'provider': 'gemini', 'title': 'MATARIA-GYM', 'native_path': str(native_path),
                    'messages': [{'id': 'j:user', 'role': 'user', 'text': '网页里失败的消息'},
                                 {'id': 'j:failed', 'role': 'system', 'text': 'AI 执行未成功', 'phase': 'turn_failed'}]}
            context = native.gemini_handoff_context(item)
            self.assertIn('MATARIA-GYM', context)
            self.assertIn(str(log_dir / 'transcript.jsonl'), context)
            self.assertIn('结果怎么样', context)
            self.assertIn('MatTools 准确率 61%', context)
            self.assertNotIn('旧的结论', context, 'only the latest turn is quoted; the file holds the rest')
            self.assertNotIn('网页里失败的消息', context, "the bridge's failed attempts are not part of the desktop conversation")

    def test_tail_native_claude_codex_and_gemini_incrementally(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # 1. Claude JSONL incremental tail
            cpath = root / 'claude.jsonl'
            cpath.write_text(json.dumps({'uuid': 'u0', 'type': 'user', 'message': {'content': 'old'}}) + '\n', encoding='utf-8')
            citem = {'id': 'c1', 'native_id': 'c1', 'provider': 'claude', 'native_path': str(cpath)}
            cstate = {}
            self.assertEqual(native.tail_native(citem, cstate), ([], False))
            with cpath.open('a', encoding='utf-8') as handle:
                handle.write(json.dumps({'uuid': 'a1', 'type': 'assistant', 'message': {
                    'stop_reason': 'tool_use',
                    'content': [
                        {'type': 'text', 'text': 'Running check'},
                        {'type': 'tool_use', 'id': 't1', 'name': 'Bash', 'input': {'command': 'ls -la'}},
                    ],
                }}) + '\n')
            msgs, reset = native.tail_native(citem, cstate)
            self.assertFalse(reset)
            self.assertEqual([(m['role'], m['text']) for m in msgs], [('assistant', 'Running check'), ('command', '$ ls -la')])
            # Second poll with no new bytes returns empty.
            self.assertEqual(native.tail_native(citem, cstate), ([], False))

            # 2. Codex rollout incremental tail keeps deterministic line IDs
            xpath = root / 'rollout.jsonl'
            xpath.write_text(json.dumps({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'hi'}}) + '\n', encoding='utf-8')
            xitem = {'id': 'x1', 'native_id': 'x1', 'provider': 'codex', 'native_path': str(xpath)}
            xstate = {}
            self.assertEqual(native.tail_native(xitem, xstate), ([], False))
            with xpath.open('a', encoding='utf-8') as handle:
                handle.write(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'live reply'}]}}) + '\n')
            xmsgs, xreset = native.tail_native(xitem, xstate)
            self.assertFalse(xreset)
            self.assertEqual(xmsgs[0]['id'], 'x1:line:1')
            self.assertEqual(xmsgs[0]['text'], 'live reply')
            # Truncation triggers refresh signal
            xpath.write_text('', encoding='utf-8')
            self.assertEqual(native.tail_native(xitem, xstate), ([], True))

            # 3. Gemini Antigravity transcript incremental tail
            conv_dir = root / 'conversations'
            conv_dir.mkdir()
            gpath = conv_dir / 'g1.db'
            gpath.write_text('')
            glog = root / 'brain' / 'g1' / '.system_generated' / 'logs'
            glog.mkdir(parents=True)
            tpath = glog / 'transcript.jsonl'
            tpath.write_text(json.dumps({'step_index': 0, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\nhi\n</USER_REQUEST>'}) + '\n', encoding='utf-8')
            gitem = {'id': 'g1', 'native_id': 'g1', 'provider': 'gemini', 'native_path': str(gpath)}
            gstate = {}
            self.assertEqual(native.tail_native(gitem, gstate), ([], False))
            with tpath.open('a', encoding='utf-8') as handle:
                handle.write(json.dumps({'step_index': 1, 'type': 'PLANNER_RESPONSE', 'content': '实时回复'}) + '\n')
            gmsgs, greset = native.tail_native(gitem, gstate)
            self.assertFalse(greset)
            self.assertEqual([(m['id'], m['role'], m['text']) for m in gmsgs], [('g1:line:1', 'assistant', '实时回复')])

    def test_tail_native_shows_gemini_notices_as_history_does(self):
        conv = 'gem-tail'
        with tempfile.TemporaryDirectory() as directory:
            item = self._gemini_store(directory, conv, [], [{'step_index': 0, 'type': 'USER_INPUT', 'content': '<USER_REQUEST>\nhi\n</USER_REQUEST>'}])
            transcript = Path(directory) / 'brain' / conv / '.system_generated' / 'logs' / 'transcript.jsonl'
            def append(*rows):
                with transcript.open('a', encoding='utf-8') as handle:
                    handle.write(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows))
            state = {}
            self.assertEqual(native.tail_native(item, state), ([], False))
            append({'step_index': 1, 'type': 'PLANNER_RESPONSE', 'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': '"make"'}},
                                                                                 {'name': 'update_focus', 'args': {'focus': '"Building"'}}]},
                   {'step_index': 2, 'type': 'GENERIC', 'content': f'Tool is running as a background task with task id: {conv}/task-2\nTask Description: make\n'})
            self.assertEqual([m['text'] for m in native.tail_native(item, state)[0]], ['$ make'])
            # The task started in an earlier poll: its notice still names the command.
            append(self._notice(3, f'{conv}/task-2', f'Task id "{conv}/task-2" finished with result:\nCommand exited with code 0.'))
            messages, reset = native.tail_native(item, state)
            self.assertFalse(reset)
            self.assertEqual(messages, [{'id': f'{conv}:line:3', 'role': 'system', 'phase': None, 'text': '后台任务完成：make'}])
            self.assertEqual(messages, [m for m in native.gemini_history(item) if m['role'] == 'system'])


def claude_row(uid, parent, role='assistant', text=None, stop=None, **extra):
    text = text if text is not None else uid
    message = {'content': [{'type': 'text', 'text': text}] if role == 'assistant' else text}
    if stop:
        message['stop_reason'] = stop
    return {'uuid': uid, 'parentUuid': parent, 'type': role, 'message': message, **extra}


def jsonl(*rows):
    return ''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows).encode()


class IncrementalClaudeHistoryTests(unittest.TestCase):
    """history() reads only what a Claude session appended, and must equal a full re-read."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'session.jsonl'
        self.item = {'provider': 'claude', 'native_id': 's', 'native_path': str(self.path)}
        native.HISTORY_CACHE.clear()

    def tearDown(self):
        # Mocks may retain parser states until GC. Close only this fixture's
        # handles before Windows removes its temporary files.
        root = Path(self.tmp.name).resolve()
        with native.HISTORY_CACHE_LOCK:
            owned = [key[2] for key in list(native.CLAUDE_STATES)
                     if Path(key[2]).resolve().is_relative_to(root)]
        for path in owned:
            native.forget(path)
        native.HISTORY_CACHE.clear()
        self.tmp.cleanup()

    def append(self, data):
        with self.path.open('ab') as handle:
            handle.write(data)

    def assertMatchesFullRead(self, item=None):
        item = item or self.item
        result = native.history(item)
        self.assertEqual(result, native._read_history(item))
        return result

    def test_a_message_sent_while_claude_worked_shows_where_the_turn_took_it(self):
        # Claude Code 2.1.301 records a message taken into the running turn as a queued_command attachment (not a user
        # row), under the uuid it was sent with; one that became a turn of its own is a plain user row.
        def queued(uid, parent, text, source, **attachment):
            return {'uuid': uid, 'parentUuid': parent, 'type': 'attachment', 'entrypoint': 'sdk-cli',
                    'attachment': {'type': 'queued_command', 'prompt': text, 'source_uuid': source, 'commandMode': 'prompt', **attachment}}
        tool = {'uuid': 'a1', 'parentUuid': 'u1', 'type': 'assistant',
                'message': {'content': [{'type': 'tool_use', 'id': 't1', 'name': 'Bash', 'input': {'command': 'sleep 4'}}]}}
        result = {'uuid': 'r1', 'parentUuid': 'a1', 'type': 'user',
                  'message': {'content': [{'type': 'tool_result', 'tool_use_id': 't1', 'content': ''}]}}
        rows = [claude_row('u1', None, 'user', 'Run sleep 4 three times'), tool, result,
                queued('q1', 'r1', 'Also say BANANA', 'steer-1'),
                {'uuid': 'x1', 'parentUuid': 'q1', 'type': 'attachment', 'attachment': {'type': 'total_tokens_reminder', 'text': 'n'}},
                queued('q2', 'x1', 'ls', 'bash-1', commandMode='bash'),  # not a message to the model
                claude_row('a2', 'q2', text='done BANANA', stop='end_turn'),
                claude_row('steer-2', 'a2', 'user', 'One more thing'),
                claude_row('a3', 'steer-2', text='Sure', stop='end_turn')]
        self.path.write_bytes(jsonl(*rows[:3]))
        self.assertMatchesFullRead()
        self.append(jsonl(*rows[3:]))
        shown = [(m['id'], m['role'], m['text']) for m in self.assertMatchesFullRead()]
        self.assertEqual(shown, [('u1', 'user', 'Run sleep 4 three times'), ('tool:t1', 'command', shown[1][2]),
                                 ('steer-1', 'user', 'Also say BANANA'), ('a2', 'assistant', 'done BANANA'),
                                 ('steer-2', 'user', 'One more thing'), ('a3', 'assistant', 'Sure')])
        # A live tail of the same rows shows it too.
        state = {}
        self.path.write_bytes(jsonl(*rows[:3]))
        native.tail_native({**self.item, 'id': 's'}, state)
        self.append(jsonl(*rows[3:]))
        tail, reset = native.tail_native({**self.item, 'id': 's'}, state)
        self.assertFalse(reset)
        self.assertEqual([(m['id'], m['role'], m['text']) for m in tail if m['role'] == 'user'],
                         [('steer-1', 'user', 'Also say BANANA'), ('steer-2', 'user', 'One more thing')])

    def test_messages_claude_queues_for_itself_are_not_shown_as_the_users(self):
        # Claude Code also queues what it hands itself mid-turn: a subagent's report, a message from another session,
        # notices. Those carry isMeta or an origin other than a human; what a person typed has neither, or origin human.
        def queued(uid, parent, prompt, source, **attachment):
            return {'uuid': uid, 'parentUuid': parent, 'type': 'attachment',
                    'attachment': {'type': 'queued_command', 'prompt': prompt, 'source_uuid': source, **attachment}}
        rows = [claude_row('u1', None, 'user', 'Start'),
                queued('q1', 'u1', [{'type': 'text', 'text': 'typed in VS Code'}], 'typed-1', commandMode='prompt', origin={'kind': 'human'}),
                queued('q2', 'q1', '<agent-message from="a1">\n[Subagent hand-back] The text below is the final report', 'peer-1',
                       isMeta=True, origin={'kind': 'peer', 'from': 'a1', 'name': 'general-purpose'}),
                queued('q3', 'q2', '<cross-session-message from="uds:/run/x.sock">\nFYI', 'peer-2', commandMode='prompt',
                       isMeta=True, origin={'kind': 'peer', 'from': 'uds:/run/x.sock'}),
                queued('q4', 'q3', '[Cross-session delivery notice] Your message to another session was held', 'notice-1',
                       commandMode='prompt', isMeta=True),
                queued('q5', 'q4', 'Scope change, effective now', 'coordinator-1', origin={'kind': 'coordinator'}),
                queued('q6', 'q5', '<task-notification>\n<task-id>b1</task-id>', 'task-1', commandMode='prompt',
                       origin={'kind': 'task-notification', 'producer': 'session-task'}),
                queued('q7', 'q6', 'Also say BANANA', 'steer-1', commandMode='prompt'),
                claude_row('a2', 'q7', text='done BANANA', stop='end_turn')]
        self.path.write_bytes(jsonl(rows[0]))
        self.assertMatchesFullRead()
        self.append(jsonl(*rows[1:]))
        self.assertEqual([(m['id'], m['role'], m['text']) for m in self.assertMatchesFullRead()],
                         [('u1', 'user', 'Start'), ('typed-1', 'user', 'typed in VS Code'), ('steer-1', 'user', 'Also say BANANA'),
                          ('a2', 'assistant', 'done BANANA')])
        state = {}
        self.path.write_bytes(jsonl(rows[0]))
        native.tail_native({**self.item, 'id': 's'}, state)
        self.append(jsonl(*rows[1:]))
        tail, reset = native.tail_native({**self.item, 'id': 's'}, state)
        self.assertFalse(reset)
        self.assertEqual([(m['id'], m['text']) for m in tail],
                         [('typed-1', 'typed in VS Code'), ('steer-1', 'Also say BANANA'), ('a2', 'done BANANA')])

    def test_appends_match_a_full_read(self):
        self.path.write_bytes(jsonl(claude_row('u1', None, 'user', 'Question')))
        self.assertMatchesFullRead()
        for rows in ([claude_row('a1', 'u1', text='Thinking', stop='tool_use')],
                     [claude_row('a2', 'a1', text='Answer', stop='end_turn'), claude_row('u2', 'a2', 'user', 'Next')],
                     [claude_row('m1', 'u2', 'user', 'meta note', isMeta=True),
                      claude_row('s1', 'm1', text='helper', isSidechain=True),
                      {'type': 'summary', 'summary': 'no uuid'},
                      claude_row('a3', 'm1', text='Done', stop='end_turn')]):
            self.append(jsonl(*rows))
            self.assertMatchesFullRead()
        result = native.history(self.item)
        self.assertEqual([m['id'] for m in result], ['u1', 'a1', 'a2', 'u2', 'a3'])
        self.assertEqual([m['phase'] for m in result], [None, 'commentary', 'final_answer', None, 'final_answer'])

    def test_rows_claude_code_writes_itself_show_as_short_system_lines(self):
        # Background task notices and context compaction summaries are stored as user rows,
        # but the user never typed them: they become one-line system notes.
        notice = ('<task-notification>\n<task-id>a1</task-id>\n<status>completed</status>\n'
                  '<summary>Agent "Fix the sidebar" finished</summary>\n<result>' + 'report ' * 400 + '</result>\n</task-notification>')
        stopped = ('<task-notification>\n<task-id>a1</task-id>\n<task-id>a2</task-id>\n<status>stopped</status>\n'
                   "<summary>2 background agents didn't finish</summary>\n</task-notification>")
        rows = [claude_row('u1', None, 'user', 'Question'),
                claude_row('a1', 'u1', text='Working', stop='end_turn'),
                claude_row('n1', 'a1', 'user', notice, origin={'kind': 'task-notification'}),
                claude_row('n2', 'n1', 'user', stopped),
                claude_row('c1', 'n2', 'user', 'This session is being continued from a previous conversation. ' * 300,
                           isCompactSummary=True, isVisibleInTranscriptOnly=True),
                claude_row('x1', 'c1', 'user', '<command-name>/compact</command-name>'),
                claude_row('u2', 'x1', 'user', 'Next question'),
                claude_row('a2', 'u2', text='Answer', stop='end_turn')]
        self.path.write_bytes(jsonl(*rows[:3]))
        self.assertMatchesFullRead()
        self.append(jsonl(*rows[3:]))
        result = self.assertMatchesFullRead()
        self.assertEqual([(m['id'], m['role'], m['text'], m['phase']) for m in result], [
            ('u1', 'user', 'Question', None), ('a1', 'assistant', 'Working', 'final_answer'),
            ('n1', 'system', '后台任务已完成：Fix the sidebar', None),
            ('n2', 'system', '后台任务已停止 · 2 个', None),
            ('c1', 'system', '对话较长，已自动压缩上下文', None),
            ('u2', 'user', 'Next question', None), ('a2', 'assistant', 'Answer', 'final_answer')])
        # A live tail of the same rows shows the same notes.
        state = {}
        self.path.write_bytes(jsonl(rows[0]))
        native.tail_native({**self.item, 'id': 's'}, state)
        self.append(jsonl(*rows[1:]))
        tail, reset = native.tail_native({**self.item, 'id': 's'}, state)
        self.assertFalse(reset)
        self.assertEqual([(m['id'], m['role'], m['text']) for m in tail],
                         [(m['id'], m['role'], m['text']) for m in result[1:]])
        # A session that starts with a notice takes its title from the first real question.
        first = Path(self.tmp.name) / '00000000-0000-4000-8000-000000000001.jsonl'
        first.write_bytes(jsonl(claude_row('n0', None, 'user', notice, origin={'kind': 'task-notification'}, cwd=str(Path.home())),
                                claude_row('q0', 'n0', 'user', 'Real question', cwd=str(Path.home()))))
        self.assertEqual(native.claude_metadata(first)['title'], 'Real question')

    def test_history_continues_across_a_context_compaction(self):
        # A compaction writes a boundary row whose parentUuid is empty; the conversation before it hangs off
        # logicalParentUuid, or when that row is missing, off the last message written before the boundary.
        boundary = lambda uid, logical: {'uuid': uid, 'parentUuid': None, 'logicalParentUuid': logical,
                                         'type': 'system', 'subtype': 'compact_boundary'}
        summary = lambda uid, parent: claude_row(uid, parent, 'user', 'This session is being continued...', isCompactSummary=True)
        self.path.write_bytes(jsonl(claude_row('u1', None, 'user', 'Before'), claude_row('a1', 'u1', text='Old answer', stop='end_turn')))
        self.assertMatchesFullRead()
        self.append(jsonl(boundary('b1', 'a1'), summary('s1', 'b1'), claude_row('u2', 's1', 'user', 'After'),
                          claude_row('a2', 'u2', text='New answer', stop='end_turn')))
        self.append(jsonl(boundary('b2', 'not-in-file'), summary('s2', 'b2'), claude_row('u3', 's2', 'user', 'Latest'),
                          claude_row('a3', 'u3', text='Latest answer', stop='end_turn')))
        result = self.assertMatchesFullRead()
        self.assertEqual([(m['id'], m['role']) for m in result], [
            ('u1', 'user'), ('a1', 'assistant'), ('s1', 'system'), ('u2', 'user'), ('a2', 'assistant'),
            ('s2', 'system'), ('u3', 'user'), ('a3', 'assistant')])

    def test_placeholder_replies_and_ide_context_are_not_shown(self):
        # --resume adds a synthetic "No response requested." reply; the VS Code extension sends the open file or
        # selection as its own text part before what the user typed.
        synthetic = claude_row('x1', 'u1', text='No response requested.', stop='end_turn')
        synthetic['message']['model'] = '<synthetic>'
        api_error = claude_row('x2', 'u2', text='API Error: 529 overloaded', stop='end_turn')
        api_error['message']['model'] = '<synthetic>'
        ide = {'uuid': 'u2', 'parentUuid': 'x1', 'type': 'user', 'message': {'content': [
            {'type': 'text', 'text': '<ide_opened_file>The user opened the file /home/u/.env in the IDE.</ide_opened_file>'},
            {'type': 'text', 'text': '测试一下最新的接口'}]}}
        self.path.write_bytes(jsonl(claude_row('u1', None, 'user', 'Hello'), synthetic, ide, api_error))
        result = self.assertMatchesFullRead()
        self.assertEqual([(m['id'], m['text']) for m in result],
                         [('u1', 'Hello'), ('u2', '测试一下最新的接口'), ('x2', 'API Error: 529 overloaded')])
        state = {}
        self.path.write_bytes(jsonl(claude_row('u0', None, 'user', 'Start')))
        native.tail_native({**self.item, 'id': 's'}, state)
        self.append(jsonl(synthetic, ide))
        tail, _ = native.tail_native({**self.item, 'id': 's'}, state)
        self.assertEqual([(m['id'], m['text']) for m in tail], [('u2', '测试一下最新的接口')])
        titled = Path(self.tmp.name) / '00000000-0000-4000-8000-000000000002.jsonl'
        titled.write_bytes(jsonl({**ide, 'parentUuid': None, 'cwd': str(Path.home())}))
        self.assertEqual(native.claude_metadata(titled)['title'], '测试一下最新的接口')

    def test_session_title_and_folder_follow_rename_and_relocation(self):
        # /rename appends a custom-title row and moving into a worktree a relocated row, anywhere in the file.
        home = Path(self.tmp.name).resolve()
        roots = patch.object(native, 'CONFIGURED_PROJECT_ROOTS', [*native.CONFIGURED_PROJECT_ROOTS, str(home)])
        roots.start()
        self.addCleanup(roots.stop)
        worktree = home / '.wa-test-worktree'
        path = Path(self.tmp.name) / '00000000-0000-4000-8000-000000000003.jsonl'
        pasted = {'uuid': 'p1', 'parentUuid': None, 'type': 'user', 'cwd': str(home),
                  'message': {'content': '<pasted_content id="4033">Deploy log\nline two</pasted_content>'}}
        path.write_bytes(jsonl(pasted))
        meta = native.claude_metadata(path)
        self.assertEqual((meta['title'], meta['cwd']), ('Deploy log', str(home)))
        worktree.mkdir(exist_ok=True)
        try:
            with path.open('ab') as handle:
                handle.write(jsonl({'type': 'relocated', 'relocatedCwd': str(worktree), 'sessionId': 's'},
                                   claude_row('a1', 'p1', text='ok'), {'type': 'custom-title', 'customTitle': '部署检查', 'sessionId': 's'}))
                handle.write(b'{"type": "custom-title", "customTitle": "half')  # still being written
            meta = native.claude_metadata(path)
            self.assertEqual((meta['title'], meta['cwd']), ('部署检查', str(worktree)))
            with path.open('ab') as handle:
                handle.write(b' written"}\n')
            self.assertEqual(native.claude_metadata(path)['title'], 'half written')
            # Only the appended bytes are read once the beginning has been seen.
            reads = []
            real_open = Path.open
            def counting_open(self_, *args, **kwargs):
                handle = real_open(self_, *args, **kwargs)
                original = handle.read
                handle.read = lambda *a: reads.append(len(chunk := original(*a))) or chunk
                return handle
            with path.open('ab') as handle:
                handle.write(jsonl(claude_row('u2', 'a1', 'user', 'more')))
            with patch.object(native.Path, 'open', counting_open):
                native.claude_metadata(path)
            self.assertLess(sum(reads), 200)
            # A worktree that is gone again sends the session back to its first folder rather than off the list.
            worktree.rmdir()
            self.assertEqual(native.claude_metadata(path)['cwd'], str(home))
        finally:
            if worktree.exists():
                worktree.rmdir()

    def test_history_shows_tool_calls_with_their_output(self):
        # Reloaded history shows the same command rows the live run did, under the tool call's own id.
        tool = lambda uid, parent, tid, name, args: {'uuid': uid, 'parentUuid': parent, 'type': 'assistant', 'message': {
            'content': [{'type': 'tool_use', 'id': tid, 'name': name, 'input': args}], 'stop_reason': 'tool_use'}}
        result = lambda uid, parent, tid, out, error=False: {'uuid': uid, 'parentUuid': parent, 'type': 'user', 'message': {
            'content': [{'type': 'tool_result', 'tool_use_id': tid, 'content': out, 'is_error': error}]}}
        self.path.write_bytes(jsonl(claude_row('u1', None, 'user', 'Check'), claude_row('a1', 'u1', text='Checking', stop='tool_use'),
                                    tool('a2', 'a1', 'toolu_1', 'Bash', {'command': 'ls'})))
        running = self.assertMatchesFullRead()
        self.assertEqual(running[-1], {'id': 'tool:toolu_1', 'role': 'command', 'text': '$ ls', 'phase': 'command'})
        self.append(jsonl(result('r1', 'a2', 'toolu_1', '\x1b[1mfile.txt\x1b[0m'),
                          tool('a3', 'r1', 'toolu_2', 'Read', {'file_path': '/x/app.py'}), result('r2', 'a3', 'toolu_2', 'print(1)'),
                          tool('a4', 'r2', 'toolu_3', 'Edit', {'file_path': '/x/app.py'}), result('r3', 'a4', 'toolu_3', 'no match', True),
                          claude_row('a5', 'r3', text='Done', stop='end_turn')))
        done = self.assertMatchesFullRead()
        self.assertEqual([(m['id'], m['role'], m['text']) for m in done], [
            ('u1', 'user', 'Check'), ('a1', 'assistant', 'Checking'), ('tool:toolu_1', 'command', '$ ls\nfile.txt'),
            ('tool:toolu_2', 'command', '▶ Read · app.py'), ('tool:toolu_3', 'command', '▶ Edit · app.py\nno match'),
            ('a5', 'assistant', 'Done')])

    def test_web_turns_stay_visible_when_a_stale_window_forks_the_session(self):
        # A VS Code window that was open while the web carried on continues from what it last saw, so the file forks.
        # History follows the newest branch, and turns the web wrote on the other one are put back in by time;
        # a branch the user rewound away locally stays hidden.
        def row(uid, parent, role, text, ts, entry):
            r = claude_row(uid, parent, role, text, stop='end_turn' if role == 'assistant' else None)
            return {**r, 'timestamp': ts, 'entrypoint': entry}
        self.path.write_bytes(jsonl(row('u1', None, 'user', 'Start', '2026-12-06T01:00:00Z', 'claude-vscode'),
                                    row('a1', 'u1', 'assistant', 'Hi', '2026-12-06T01:00:05Z', 'claude-vscode'),
                                    row('x1', 'a1', 'user', 'rewound away', '2026-12-06T01:00:10Z', 'claude-vscode')))
        self.assertMatchesFullRead()
        self.append(jsonl(row('w1', 'a1', 'user', 'From the phone', '2026-12-06T02:00:00Z', 'sdk-cli'),
                          row('w2', 'w1', 'assistant', 'Done on the phone', '2026-12-06T02:00:30Z', 'sdk-cli'),
                          row('v1', 'a1', 'user', 'Back at the desk', '2026-12-06T03:00:00Z', 'claude-vscode'),
                          row('v2', 'v1', 'assistant', 'Desk answer', '2026-12-06T03:00:20Z', 'claude-vscode')))
        result = self.assertMatchesFullRead()
        self.assertEqual([m['id'] for m in result], ['u1', 'a1', 'w1', 'w2', 'v1', 'v2'])

    def test_rewound_branch_and_repeated_uuid_match_a_full_read(self):
        self.path.write_bytes(jsonl(claude_row('u1', None, 'user', 'Question'), claude_row('old', 'u1', text='Old branch'),
                                    claude_row('u2', 'old', 'user', 'Follow up')))
        self.assertMatchesFullRead()
        # The user rewinds to u1: the new reply's parent is an earlier node.
        self.append(jsonl(claude_row('new', 'u1', text='New branch')))
        self.assertEqual([m['text'] for m in self.assertMatchesFullRead()], ['Question', 'New branch'])
        # A later row with the same uuid replaces the earlier one.
        self.append(jsonl(claude_row('new', 'u1', text='New branch, rewritten')))
        self.assertEqual([m['text'] for m in self.assertMatchesFullRead()], ['Question', 'New branch, rewritten'])

    def test_unfinished_last_line_is_left_for_the_next_read(self):
        self.path.write_bytes(jsonl(claude_row('u1', None, 'user', 'Question')))
        self.assertMatchesFullRead()
        line = jsonl(claude_row('a1', 'u1', text='半句话的回答'))
        self.append(line[:25])
        self.assertMatchesFullRead()
        self.append(line[25:])
        self.assertEqual([m['id'] for m in self.assertMatchesFullRead()], ['u1', 'a1'])
        # A complete row whose newline has not been written yet is still read, like a full read does.
        self.append(jsonl(claude_row('u2', 'a1', 'user', 'No newline yet'))[:-1])
        self.assertEqual([m['id'] for m in self.assertMatchesFullRead()], ['u1', 'a1', 'u2'])
        self.append(b'\n' + jsonl(claude_row('a2', 'u2', text='Reply')))
        self.assertEqual([m['id'] for m in self.assertMatchesFullRead()], ['u1', 'a1', 'u2', 'a2'])

    def test_appending_parses_only_the_new_lines(self):
        self.path.write_bytes(jsonl(*[claude_row(f'n{i}', f'n{i - 1}' if i else None, 'user' if i % 2 == 0 else 'assistant')
                                      for i in range(50)]))
        self.assertMatchesFullRead()
        self.append(jsonl(claude_row('n50', 'n49', 'user')))
        with patch.object(native.json, 'loads', wraps=json.loads) as loads:
            self.assertEqual(native.history(self.item)[-1]['id'], 'n50')
        self.assertEqual(loads.call_count, 1)

    def test_unchanged_file_is_not_read_again(self):
        self.path.write_bytes(jsonl(claude_row('u1', None, 'user', 'Question')))
        first = native.history(self.item)
        with patch.object(native, '_claude_update', wraps=native._claude_update) as update, \
             patch.object(native.json, 'loads', wraps=json.loads) as loads:
            self.assertEqual(native.history(self.item), first)
        self.assertEqual((update.call_count, loads.call_count), (0, 0))

    def open_descriptors(self, path):
        found = []
        for fd in os.listdir('/proc/self/fd'):
            try:
                if os.readlink(f'/proc/self/fd/{fd}').startswith(str(path)):
                    found.append(fd)
            except OSError:
                continue
        return found

    def test_appended_lines_are_read_through_the_file_already_open(self):
        # On 217 an on-access virus scanner makes the first open of a large file after
        # each change slow, so the session file stays open between reads.
        self.path.write_bytes(jsonl(claude_row('u1', None, 'user', 'Question')))
        native.history(self.item)
        self.path.chmod(0o200)  # appending still works; opening it again for reading does not
        try:
            self.append(jsonl(claude_row('a1', 'u1', text='Answer')))
            self.assertEqual([m['id'] for m in native.history(self.item)], ['u1', 'a1'])
        finally:
            self.path.chmod(0o600)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'requires Linux procfs descriptor diagnostics')
    def test_session_file_is_closed_when_deleted_or_evicted(self):
        self.path.write_bytes(jsonl(claude_row('u1', None, 'user', 'Question')))
        native.history(self.item)
        self.assertEqual(len(self.open_descriptors(self.path)), 1)
        self.path.unlink()
        with self.assertRaises(OSError):
            native.history(self.item)
        self.assertEqual(self.open_descriptors(self.path), [], 'a deleted session does not keep its disk space')
        self.path.write_bytes(jsonl(claude_row('u1', None, 'user', 'Question')))
        native.history(self.item)
        with patch.object(native, 'HISTORY_CACHE_LIMIT', 1):
            other = Path(self.tmp.name) / 'other.jsonl'
            other.write_bytes(jsonl(claude_row('o1', None, 'user', 'Other')))
            native.history({'provider': 'claude', 'native_id': 'o', 'native_path': str(other)})
        self.assertEqual(self.open_descriptors(self.path), [], 'an evicted session closes its file')

    @unittest.skipUnless(sys.platform.startswith('linux'), 'requires Linux procfs descriptor diagnostics')
    def test_forget_closes_a_session_file_and_drops_its_cache(self):
        self.path.write_bytes(jsonl(claude_row('u1', None, 'user', 'Question')))
        native.history(self.item)
        native.forget(self.path)
        self.assertEqual(self.open_descriptors(self.path), [])
        self.assertNotIn(str(self.path), {key[2] for key in native.HISTORY_CACHE})
        self.append(jsonl(claude_row('a1', 'u1', text='Answer')))
        self.assertEqual([m['id'] for m in self.assertMatchesFullRead()], ['u1', 'a1'])

    @unittest.skipIf(os.name == 'nt', 'POSIX replacement of a Python-open file; Windows eviction/reopen tested separately')
    def test_truncated_replaced_or_rewritten_file_is_read_from_the_start(self):
        self.path.write_bytes(jsonl(claude_row('u1', None, 'user', 'Question'), claude_row('a1', 'u1', text='Answer')))
        self.assertMatchesFullRead()
        self.path.write_bytes(jsonl(claude_row('t1', None, 'user', 'Shorter')))
        self.assertEqual([m['id'] for m in self.assertMatchesFullRead()], ['t1'])
        replacement = self.path.with_suffix('.new')
        replacement.write_bytes(jsonl(claude_row('r1', None, 'user', 'Replacement ' * 20), claude_row('r2', 'r1', text='Other')))
        replacement.replace(self.path)
        self.assertEqual([m['id'] for m in self.assertMatchesFullRead()], ['r1', 'r2'])
        # Rewritten in place (same inode) and longer than before.
        with self.path.open('r+b') as handle:
            handle.write(jsonl(claude_row('w1', None, 'user', 'Rewritten ' * 40), claude_row('w2', 'w1', text='In place')))
        self.assertEqual([m['id'] for m in self.assertMatchesFullRead()], ['w1', 'w2'])

    def test_first_read_of_a_large_file_is_parsed_in_chunks(self):
        # Most of a real session's bytes are tool input and output that the node table does not keep
        # (a file write keeps only '▶ Write · name').
        tool = [{'type': 'tool_use', 'id': 't', 'name': 'Write', 'input': {'file_path': '/x/a.py', 'content': 'y' * 2000}}]
        rows = [{'uuid': f'n{i}', 'parentUuid': f'n{i - 1}' if i else None, 'type': 'assistant', 'message': {'content': tool}}
                for i in range(4000)]
        self.path.write_bytes(jsonl(*rows) + jsonl(claude_row('end', 'n3999', text='Done')))
        size = self.path.stat().st_size
        with patch.object(native, 'READ_CHUNK', 256 * 1024):
            tracemalloc.start()
            try:
                result = native.history(self.item)
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
        self.assertEqual(result, native._read_history(self.item))
        self.assertLess(peak, size // 2, f'peak {peak} bytes for a {size}-byte file')

    def test_chunk_boundaries_do_not_change_the_result(self):
        data = (jsonl(claude_row('u1', None, 'user', 'Question ' * 30)).replace(b'\n', b'\r\n')
                + jsonl(claude_row('a1', 'u1', text='中文回答' * 40, stop='end_turn'))
                + b'{"broken": \n' + jsonl(claude_row('u2', 'a1', 'user', 'Next'))[:-1])
        self.path.write_bytes(data)
        expected = native._read_history(self.item)
        for chunk in (1, 2, 3, 7, 64, 1000):
            native.HISTORY_CACHE.clear()
            with patch.object(native, 'READ_CHUNK', chunk):
                self.assertEqual(native.history(self.item), expected, f'chunk of {chunk} bytes')
                self.append(b'\n' + jsonl(claude_row('a2', 'u2', text='Reply')))
                self.assertMatchesFullRead()
            self.path.write_bytes(data)

    def test_rewrite_that_keeps_the_bytes_before_the_offset_is_still_noticed(self):
        second = claude_row('a1', 'u1', text='Answer ' * 20)
        self.path.write_bytes(jsonl(claude_row('u1', None, 'user', 'Question'), second))
        self.assertMatchesFullRead()
        # Same length first row, other uuid: the 64 bytes before the old end are unchanged.
        with self.path.open('r+b') as handle:
            handle.write(jsonl(claude_row('u2', None, 'user', 'Question'), second, claude_row('a2', 'u2', text='More')))
        self.assertEqual([m['id'] for m in self.assertMatchesFullRead()], ['u2', 'a2'])

    def test_random_in_place_rewrites_match_a_full_read(self):
        rng = random.Random(278)
        for _ in range(40):
            native.HISTORY_CACHE.clear()
            rows = [claude_row(f'r{i}', f'r{i - 1}' if i else None, rng.choice(['user', 'assistant']),
                               'x' * rng.randint(1, 120)) for i in range(rng.randint(2, 12))]
            self.path.write_bytes(jsonl(*rows))
            self.assertMatchesFullRead()
            lines = jsonl(*rows).splitlines(keepends=True)
            first = lines[0]
            rng.shuffle(lines)
            if lines[0] == first:
                lines.reverse()
            with self.path.open('r+b') as handle:
                handle.write(b''.join(lines) + jsonl(claude_row('new', rng.choice(rows)['uuid'], 'user', 'Rewritten')))
            self.assertMatchesFullRead()

    def test_random_appends_match_a_full_read(self):
        rng = random.Random(20261205)
        for _ in range(6):
            native.HISTORY_CACHE.clear()
            self.path.write_bytes(b'')
            uuids, data = [], b''
            for index in range(120):
                kind = rng.random()
                parent = rng.choice(uuids[-6:] if rng.random() < 0.85 else uuids) if uuids else None
                uid = rng.choice(uuids) if uuids and rng.random() < 0.08 else f'id{index}'
                if kind < 0.05:
                    line = b'{"broken": '
                elif kind < 0.08:
                    line = b''
                elif kind < 0.12:
                    line = json.dumps({'type': 'summary', 'summary': 'x', 'leafUuid': parent}).encode()
                else:
                    role = rng.choice(['user', 'assistant', 'assistant', 'system'])
                    text = rng.choice(['', 'short', '中文回答', 'x' * rng.randint(1, 300)])
                    content = rng.choice([text, [{'type': 'text', 'text': text}], [{'type': 'tool_result', 'content': 'out'}]])
                    row = {'uuid': uid, 'parentUuid': parent, 'type': role,
                           'message': {'content': content, 'stop_reason': rng.choice([None, 'end_turn', 'tool_use'])}}
                    if rng.random() < 0.1:
                        row['isSidechain'] = True
                    if rng.random() < 0.1:
                        row['isMeta'] = True
                    line = json.dumps(row, ensure_ascii=rng.random() < 0.5).encode()
                    uuids.append(uid)
                data += line + (b'\r\n' if rng.random() < 0.1 else b'\n')
            position = 0
            while position < len(data):
                step = rng.choice([1, 7, 40, 200, 900])
                self.append(data[position:position + step])
                position += step
                try:
                    expected = native._read_history(self.item)
                except UnicodeDecodeError:
                    continue  # a full read fails while a multi-byte character is half written
                self.assertEqual(native.history(self.item), expected)

    def test_concurrent_requests_parse_a_session_once_at_a_time(self):
        self.path.write_bytes(jsonl(claude_row('u1', None, 'user', 'Question')))
        native.history(self.item)
        self.append(jsonl(claude_row('a1', 'u1', text='Answer')))
        update, active, peak, results = native._claude_update, [0], [0], []
        def slow_update(*args):
            active[0] += 1
            peak[0] = max(peak[0], active[0])
            time.sleep(0.05)
            try:
                return update(*args)
            finally:
                active[0] -= 1
        with patch.object(native, '_claude_update', side_effect=slow_update):
            threads = [threading.Thread(target=lambda: results.append(native.history(self.item))) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(5)
        self.assertEqual(peak[0], 1)
        self.assertEqual(results, [native._read_history(self.item)] * 4)

    def test_cache_keeps_32_sessions(self):
        self.assertEqual((native.HISTORY_CACHE_LIMIT, native.HISTORY_CACHE_BYTES), (32, 64 * 1024 * 1024))
        paths = []
        for index in range(33):
            path = Path(self.tmp.name) / f'{index}.jsonl'
            path.write_bytes(jsonl(claude_row('u', None, 'user', f'Question {index}')))
            native.history({'provider': 'claude', 'native_id': str(index), 'native_path': str(path)})
            paths.append(str(path))
        cached = {key[2] for key in native.HISTORY_CACHE}
        self.assertEqual(len(cached), 32)
        self.assertNotIn(paths[0], cached)
        self.assertIn(paths[-1], cached)

    def test_native_image_bytes_are_not_cached_and_eviction_can_restore_identity(self):
        import base64
        import gc
        import struct
        import weakref
        import zlib
        def chunk(kind, body):
            return struct.pack('>I', len(body)) + kind + body + struct.pack('>I', zlib.crc32(kind + body) & 0xffffffff)
        # A valid PNG with uncompressed image data exercises a large native row.
        pixels = (b'\0' + b'\x10\x20\x30\xff' * 512) * 512
        png = (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 512, 512, 8, 6, 0, 0, 0))
               + chunk(b'IDAT', zlib.compress(pixels, level=0)) + chunk(b'IEND', b''))
        encoded = base64.b64encode(png).decode()
        row = claude_row('image-only-user', None, 'user', '')
        row['message']['content'] = [{'type': 'image', 'source': {
            'type': 'base64', 'media_type': 'image/png', 'data': encoded}}]
        self.path.write_bytes(jsonl(row))
        original = native.history(self.item)
        self.assertEqual([(m['id'], m['text']) for m in original], [('image-only-user', '')])
        state = next(value for key, value in native.HISTORY_CACHE.items() if key[2] == str(self.path))
        cached = json.dumps([state.nodes, state.outputs, state.messages])
        self.assertLess(len(cached), 10000)
        self.assertFalse(encoded in cached)
        self.assertLess(state.weight, 10000)
        state_ref, handle = weakref.ref(state), state.handle
        del state
        other = Path(self.tmp.name) / 'other-image-cache.jsonl'
        other.write_bytes(jsonl(claude_row('other', None, 'user', 'Other session')))
        with patch.object(native, 'HISTORY_CACHE_LIMIT', 1):
            native.history({'provider': 'claude', 'native_id': 'other', 'native_path': str(other)})
            gc.collect()
            self.assertIsNone(state_ref())
            self.assertTrue(handle.closed)
            self.assertEqual(native.history(self.item), original)
        self.assertTrue(self.path.is_file(), 'cache eviction must preserve the original native record')

    def test_claude_cache_weight_counts_the_text_of_every_node(self):
        # The rewound branch is not in the messages, but its text is kept in the node table.
        items = []
        for name in ('first', 'second'):
            path = Path(self.tmp.name) / f'{name}.jsonl'
            path.write_bytes(jsonl(claude_row('u', None, 'user', 'Question'), claude_row('old', 'u', text='x' * 25000),
                                   claude_row('new', 'u', text='Short')))
            items.append({'provider': 'claude', 'native_id': name, 'native_path': str(path)})
        with patch.object(native, 'HISTORY_CACHE_BYTES', 150000):
            for item in items:
                self.assertEqual([m['text'] for m in native.history(item)], ['Question', 'Short'])
            self.assertEqual([key[1] for key in native.HISTORY_CACHE], ['second'])


if __name__ == '__main__':
    unittest.main()
