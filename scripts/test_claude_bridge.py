import importlib.util
import io
import json
import os
import sqlite3
from pathlib import Path
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)  # after the cleanups a test adds, which may end a task that still saves state
        root = Path(self.tmp.name)
        (root / 'token').write_text('test-token')
        config = {'project_root': str(root), 'project_name': 'mat_llm', 'device_name': '217',
                  'state_file': str(root / 'state.json'), 'token_file': str(root / 'token'), 'claude': 'claude'}
        (root / 'config.json').write_text(json.dumps(config))
        with patch.dict(os.environ, WORKANYWHERE_CONFIG=str(root / 'config.json')):
            spec = importlib.util.spec_from_file_location('bridge_test', Path(__file__).resolve().parents[1] / 'services/bridge/claude_bridge.py')
            self.bridge = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.bridge)

    def submit(self, tid=None, **kwargs):
        return self.bridge.post_turn(tid, {'text': 'hello', 'confirmed': True, **kwargs})

    def test_native_codex_names_only_label_existing_catalog_roots(self):
        b = self.bridge
        native_home = b.ROOT / 'native'
        native_home.mkdir()
        hidden_root = b.ROOT / 'hidden'
        hidden_root.mkdir()
        db_path = native_home / 'state_5.sqlite'
        with sqlite3.connect(db_path) as db:
            db.executescript("""
                CREATE TABLE projects (id TEXT, name TEXT, position INTEGER);
                CREATE TABLE project_roots (project_id TEXT, path TEXT, position INTEGER);
                INSERT INTO projects VALUES ('shared', 'Native project title', 0);
            """)
            db.executemany('INSERT INTO project_roots VALUES (?, ?, ?)', [
                ('shared', str(b.ROOT), 0),
                ('shared', str(hidden_root), 1),
            ])
        db.close()
        with patch.dict(os.environ, CODEX_HOME=str(native_home)), patch.object(b, 'MULTI', True), \
             patch.object(b, 'managed_project_paths', return_value=[]):
            projects = {p['provider']: p for p in b.catalog().values()}
            self.assertEqual(projects['codex']['name'], 'Native project title')
            self.assertEqual(projects['codex']['native_project_id'], 'shared')
            self.assertNotIn('native_project_id', projects['claude'])
            self.assertEqual(projects['claude']['name'], b.ROOT.name)
            self.assertTrue(all(Path(p['root']).samefile(b.ROOT) for p in b.catalog().values()))
            db_path.unlink()
            self.assertEqual(b.catalog()[projects['codex']['id']]['name'], b.ROOT.name)

    def test_recovered_history_survives_scan_and_retention_without_replaying(self):
        b = self.bridge
        tid = '11111111-1111-4111-8111-111111111111'
        messages = [{'id': str(i), 'role': 'user', 'text': 'saved ' + str(i)} for i in range(2100)]
        b.STATE['threads'][tid] = {'id': tid, 'title': 'Recovered', 'cwd': str(b.ROOT),
            'provider': 'codex', 'model': 'default', 'updated_at': 1, 'resumable': False,
            'native_id': tid, 'native_path': str(b.ROOT / 'missing.jsonl'),
            'imported': True, 'messages': list(messages), 'history_recovery': {'version': 1}}
        with patch.object(b, 'MULTI', True), patch.object(b, 'GEMINI', False), \
             patch.object(b.native_sessions, 'discover', return_value=[]), \
             patch.object(b.native_sessions, 'codex_terminal_writers', return_value=set()), \
             patch.object(b.codex_native, 'read_goals_sqlite', return_value={}):
            b.refresh_native()
            with b.LOCK:
                b.save()
        self.assertEqual(b.STATE['threads'][tid]['messages'], messages)
        self.assertEqual(json.loads(b.STATE_FILE.read_text())['threads'][tid]['messages'], messages)
        request = self._bridge_server()
        _, page = request('/threads/' + tid + '?limit=20')
        self.assertEqual(page['messages'], messages[-200:])
        _, previous = request('/threads/' + tid + '?limit=20&cursor=' + page['next_cursor'])
        self.assertEqual(previous['messages'], messages[-400:-200])
        _, catalog = request('/projects')
        row = next(t for p in catalog['projects'] for t in p['threads'] if t['id'] == tid)
        self.assertTrue(row['history_read_only'])
        self.assertIn('备份恢复', row['title'])
        self.assertEqual(b.STATE['jobs'], {})

    def test_recovered_history_rejects_turns_commands_and_forward_delivery(self):
        b = self.bridge
        for provider in ('claude', 'codex', 'gemini'):
            b.STATE['threads']['recovered'] = {'provider': provider, 'history_recovery': {'version': 1}}
            for payload in ({'text': 'hello'}, {'mode': 'compact', 'text': ''}, {'text': '/compact'}):
                for delivery in (None, {'id': 'forward'}):
                    with self.subTest(provider=provider, payload=payload, delivery=delivery), \
                         patch.object(b, 'asset_store') as assets, patch.object(b, 'model_catalog') as models:
                        with self.assertRaisesRegex(RuntimeError, '只读历史'):
                            b.submit('recovered', {'confirmed': True, **payload}, delivery=delivery)
                        assets.assert_not_called()
                        models.assert_not_called()
                        self.assertEqual(b.STATE['jobs'], {})

    def test_gemini_account_reader_uses_configured_cli(self):
        config_path = Path(self.tmp.name) / 'config.json'
        config = json.loads(config_path.read_text())
        config.update(gemini_enabled=True, gemini='/configured/agy')
        config_path.write_text(json.dumps(config))
        with patch.dict(os.environ, WORKANYWHERE_CONFIG=str(config_path)), \
             patch('account_details.read_gemini', return_value={'state': 'ready'}) as read:
            spec = importlib.util.spec_from_file_location('bridge_gemini_account_test',
                Path(__file__).resolve().parents[1] / 'services/bridge/claude_bridge.py')
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            module.GEMINI_ACCOUNT.usage = {'signedOut': True}
            self.assertEqual(module.ACCOUNT_DETAILS.readers['gemini']()['state'], 'ready')
        read.assert_called_once_with(binary='/configured/agy', signed_out=True)

    def test_live_message_time_is_stable_across_deltas_and_completion(self):
        b = self.bridge
        emitted = []
        class Subscriber:
            thread_id = 'thread'
            def push(self, kind, payload): emitted.append(payload)
        b.EVENT_SUBSCRIBERS.add(Subscriber())
        with patch.object(b.time, 'time', return_value=100):
            b.emit_stream_delta('thread', 'answer', 'first')
        with patch.object(b.time, 'time', return_value=200):
            b.emit_stream_delta('thread', 'answer', 'second')
            self.assertEqual(b.live_stream_snapshot('thread')[0]['timestamp'], 100)
            b.emit_stream_done('thread', 'answer', 'firstsecond')
        self.assertEqual([event['timestamp'] for event in emitted], [100, 100, 100])

    def test_native_report_metadata_reaches_stream_without_changing_input_role(self):
        b = self.bridge
        emitted = []
        class Subscriber:
            thread_id = 'thread'
            def push(self, kind, payload): emitted.append(payload)
        b.EVENT_SUBSCRIBERS.add(Subscriber())
        source = {'kind': 'agent_report', 'sender': 'admin'}
        b.asset_store().bind([], 'thread', 'job', 'native-user', message_source=source, timestamp=100)
        b.emit_stream_message('thread', {'id': 'native-user', 'role': 'user', 'text': '任务完成', 'timestamp': 101})
        self.assertEqual(emitted[0]['role'], 'user')
        self.assertEqual(emitted[0]['message_source'], source)
        self.assertEqual(emitted[0]['timestamp'], 101)

    def command_process(self, events):
        writes = []
        class Input(io.StringIO):
            def write(self, value):
                writes.extend(json.loads(line) for line in value.splitlines() if line)
                return super().write(value)
        class Process:
            stdin = Input()
            stdout = io.StringIO('\n'.join(json.dumps(e) for e in events))
            def wait(self, timeout=None): return 0
            def poll(self): return 0
        return Process(), writes

    def command_init(self, *names):
        return {'type': 'control_response', 'response': {'subtype': 'success', 'request_id': 'native-command',
                'response': {'commands': [{'name': n} for n in names]}}}

    def test_native_command_is_validated_before_user_input(self):
        b = self.bridge
        for text, supported in [('/compact', ['context']), ('/custom-review', ['custom-review'])]:
            with self.subTest(text=text):
                accepted = self.submit(text=text)
                process, writes = self.command_process([self.command_init(*supported), {'type': 'result', 'result': 'done'}])
                with patch.object(b.subprocess, 'Popen', return_value=process):
                    b.execute(b.STATE['jobs'][accepted['job_id']])
                self.assertEqual(writes[0]['type'], 'control_request')
                users = [r for r in writes if r['type'] == 'user']
                self.assertEqual(len(users), int(text == '/custom-review'))
                job = b.STATE['jobs'][accepted['job_id']]
                self.assertEqual(job['status'], 'completed' if users else 'failed')
                if users: self.assertEqual(users[0]['message']['content'], text)

    def test_plugin_command_rechecks_live_child_surface_after_cached_selection(self):
        import subprocess
        import sys
        b=self.bridge
        root=Path(self.tmp.name)
        child=root/'synthetic_command_child.py'
        child.write_text("""import json,sys
log,supported=sys.argv[1:]
for line in sys.stdin:
 event=json.loads(line)
 with open(log,'a',encoding='utf-8') as out:out.write(json.dumps(event)+'\\n')
 if event.get('type')=='control_request':
  names=[{'name':'fixture:hello'}] if supported=='yes' else []
  print(json.dumps({'type':'control_response','response':{'subtype':'success','request_id':'native-command','response':{'commands':names}}}),flush=True)
 elif event.get('type')=='user':
  print(json.dumps({'type':'result','result':'synthetic accepted','is_error':False}),flush=True)
  break
""",encoding='utf-8')
        real_popen=subprocess.Popen
        for supported in (False,True):
            with self.subTest(supported=supported):
                b.CLAUDE_COMMANDS.remember('claude',str(b.ROOT),{'commands':[{'name':'fixture:hello'}]})
                accepted=self.submit(text='/fixture:hello keep arguments',mode='steer')
                log=root/('writes-'+str(supported)+'.jsonl')
                spawned=[]
                def spawn(argv,**kwargs):
                    self.assertEqual(argv[0],'claude')
                    process=real_popen([sys.executable,'-u',str(child),str(log),'yes' if supported else 'no'],**kwargs)
                    spawned.append(process)
                    return process
                with patch.object(b.subprocess,'Popen',side_effect=spawn):
                    b.execute(b.STATE['jobs'][accepted['job_id']])
                writes=[json.loads(line) for line in log.read_text(encoding='utf-8').splitlines()]
                self.assertEqual(writes[0]['type'],'control_request')
                users=[event for event in writes if event['type']=='user']
                self.assertEqual(len(users),int(supported),'cached component cannot bypass the live initialized command surface')
                if supported:self.assertEqual(users[0]['message']['content'],'/fixture:hello keep arguments')
                job=b.STATE['jobs'][accepted['job_id']]
                self.assertEqual(job['status'],'completed' if supported else 'failed')
                self.assertEqual(b.user_text(job),'/fixture:hello keep arguments')
                if not supported:self.assertIsNotNone(spawned[0].returncode,'rejected initializer must be reaped before execute returns')
                for process in spawned:
                    if process.poll() is None:process.kill()
                    process.wait(timeout=3)
                    for stream in (process.stdin,process.stdout,process.stderr):
                        if stream is not None:stream.close()

    def test_compact_requires_boundary_and_keeps_session_identity(self):
        b = self.bridge
        for boundary in [False, True]:
            with self.subTest(boundary=boundary):
                accepted = self.submit(text='/compact 保留目标')
                tid = accepted['thread_id']
                events = [self.command_init('compact'), {'type': 'system', 'subtype': 'status', 'status': 'compacting'}]
                if boundary: events.append({'type': 'system', 'subtype': 'compact_boundary', 'compact_metadata': {'pre_tokens': 730000}})
                events.append({'type': 'result', 'result': 'Compacted' if boundary else 'Not enough messages to compact.', 'is_error': False})
                process, writes = self.command_process(events)
                with patch.object(b.subprocess, 'Popen', return_value=process): b.execute(b.STATE['jobs'][accepted['job_id']])
                job = b.STATE['jobs'][accepted['job_id']]
                self.assertEqual(job['status'], 'completed' if boundary else 'failed')
                self.assertEqual(job['thread_id'], tid)
                if boundary:
                    self.assertEqual(job['compaction']['pre_tokens'], 730000)
                    self.assertIn('压缩完成', job['notes'][0]['text'])
                else: self.assertIn('未完成压缩', job['error'])

    def test_slash_command_queues_instead_of_steering(self):
        b = self.bridge
        accepted = self.submit()
        with b.LOCK: b.claim_job()
        with patch.object(b, 'steer_running_job') as steer:
            queued = self.submit(accepted['thread_id'], text='/context', mode='steer')
        steer.assert_not_called()
        self.assertEqual(b.STATE['jobs'][queued['job_id']]['status'], 'waiting')
        with self.assertRaises(ValueError): self.submit(accepted['thread_id'], text='/clear', mode='queue')

    def test_read_only_task_catalog(self):
        b = self.bridge
        accepted = self.submit()
        request = self._bridge_server()
        job = b.STATE['jobs'][accepted['job_id']]
        item = b.STATE['threads'][accepted['thread_id']]

        def catalog(query='?tasks=1'):
            code, data = request('/projects' + query)
            self.assertEqual(code, 200)
            return next(t for p in data['projects'] for t in p['threads'] if t['id'] == accepted['thread_id'])

        with patch.object(b, 'execute') as execute, patch.object(b.native_sessions, 'history') as history:
            self.assertNotIn('task', catalog(''))
            self.assertEqual(catalog()['task'], {'queued_at': job['created_at']})
            stamp = time.time()
            job.update(status='running', started_at=stamp, approvals=[
                {'title': 'Replace file?', 'created_at': stamp, 'status': 'pending', 'detail': 'private'}])
            row = catalog()
            self.assertEqual(row['approvals_pending'], 1)
            self.assertEqual(row['task'], {'started_at': stamp, 'approval_since': stamp, 'approval_title': 'Replace file?'})
            job.update(status='completed', reply_snapshot={'role': 'assistant', 'text': 'reply  ' + 'x' * 500})
            self.assertNotIn('task', catalog())
            item['messages'].append({'id': job['id'] + ':end', 'role': 'system', 'phase': 'turn_completed', 'completed_at': stamp+30})
            self.assertNotIn('task', catalog(''))
            result = catalog()['task']
            self.assertEqual(result['outcome'], 'completed')
            self.assertEqual(result['ended_at'] - result['started_at'], 30)
            self.assertEqual(result['reply'], 'reply ' + 'x' * 174)
            item['messages'][-1]['phase'] = 'turn_failed'
            self.assertNotIn('reply', catalog()['task'])
            item['native_last_message_at'] = stamp + 40
            self.assertNotIn('task', catalog())
            history.assert_not_called()
            execute.assert_not_called()

    def test_commands_query_avoids_history_and_keeps_project_scope(self):
        b = self.bridge
        accepted = self.submit()
        request = self._bridge_server()
        snapshot = {'state': 'ready', 'commands': [{'name': 'compact'}]}
        with patch.object(b.CLAUDE_COMMANDS, 'snapshot', return_value=snapshot) as catalog, patch.object(b.native_sessions, 'history') as history:
            code, data = request('/threads/' + accepted['thread_id'] + '?commands=1')
        self.assertEqual(code, 200)
        self.assertEqual(data, {'native_commands': snapshot})
        catalog.assert_called_once_with('claude', str(b.ROOT))
        history.assert_not_called()

    def test_login_endpoint_is_separate_from_jobs_and_usage(self):
        b = self.bridge
        request = self._bridge_server()
        initial = json.dumps(b.STATE)
        with patch.object(b.CLI_LOGIN, 'binaries', {'codex': None}), patch.object(
                b.CLI_LOGIN, 'request', return_value=(200, {'state':'starting'})) as start:
            body = {'action':'start', 'provider':'codex'}
            self.assertEqual(request('/account-login', {**body, '_owner':'owner'}), (200, {'state':'starting'}))
            start.assert_called_once_with(body, 'owner')
            with patch.object(b.ACCOUNT_DETAILS, 'snapshot', return_value={'providers':{}}):
                usage = request('/usage')[1]
                self.assertEqual(usage['loginProviders'], ['codex'])
                self.assertNotIn('starting', str(usage))
        self.assertEqual(json.dumps(b.STATE), initial)

    def test_account_summary_is_added_without_changing_usage_or_jobs(self):
        b = self.bridge
        request = self._bridge_server()
        accounts = {'experimental': True, 'providers': {'claude': {'state': 'ready', 'identity': 'test@example.com', 'plan': 'Claude Max'}}}
        before = json.dumps(b.STATE)
        with patch.object(b.ACCOUNT_DETAILS, 'snapshot', return_value=accounts):
            code, payload = request('/usage')
        self.assertEqual(code, 200)
        self.assertEqual(payload['accounts'], accounts)
        self.assertEqual(payload['usageByProvider']['claude'], b.ACCOUNT.usage)
        self.assertEqual(json.dumps(b.STATE), before)

    def test_project_aliases_share_one_folder_without_changing_session_cwds(self):
        b = self.bridge
        base = Path(self.tmp.name)
        home, real = base / 'home', base / 'data' / 'current' / 'mat_llm'
        home.mkdir()
        real.mkdir(parents=True)
        (real / 'nested').mkdir()
        (base / 'data' / 'old').symlink_to(real.parent, target_is_directory=True)
        old = base / 'data' / 'old' / real.name
        alias = home / real.name
        alias.symlink_to(real, target_is_directory=True)
        other = home / 'workspace' / real.name
        other.mkdir(parents=True)
        request = self._bridge_server()
        with (patch.object(b, 'MULTI', True), patch.object(b, 'GEMINI', True),
              patch.object(b, 'ROOT', real), patch.object(b.native_sessions, 'HOME', home),
              patch.dict(b.CONFIG, project_root=str(alias))):
            # Even an empty default project should use the configured name.
            self.assertEqual({p['root'] for p in b.snapshot()['projects']}, {str(alias), str(other)})
            for provider, path in [('claude', alias), ('claude', old), ('codex', real), ('gemini', old),
                                   ('codex', alias / 'nested'), ('claude', other)]:
                self._imported_thread(provider + '-' + path.parent.name, provider, path, base / 'config.json')
            before = {k: v['cwd'] for k, v in b.STATE['threads'].items()}
            projects = request('/projects')[1]['projects']
            self.assertEqual({p['root'] for p in projects}, {str(alias), str(alias / 'nested'), str(other)})
            main = [p for p in projects if p['root'] == str(alias)]
            self.assertEqual(len(main), 3)
            self.assertFalse(any('_aliases' in p for p in projects))
            self.assertEqual({p['provider']: {t['id'] for t in p['threads']} for p in main}, {
                'claude': {'claude-home', 'claude-old'}, 'codex': {'codex-current'}, 'gemini': {'gemini-old'}})
            self.assertEqual({k: v['cwd'] for k, v in b.STATE['threads'].items()}, before)
            project = next(p for p in main if p['provider'] == 'claude')
            self.assertEqual(project['id'], b.project_id('claude', str(alias)))
            status, job = request('/projects/' + project['id'] + '/threads', {'text': 'hello', 'confirmed': True})
            self.assertEqual(status, 202)
            self.assertEqual(b.STATE['threads'][job['thread_id']]['cwd'], str(alias))

    def test_project_aliases_added_through_the_real_directory_keep_the_default_name(self):
        b = self.bridge
        home = Path(self.tmp.name)
        real, alias = home / 'data', home / 'work'
        real.mkdir()
        alias.symlink_to(real, target_is_directory=True)
        with (patch.object(b.native_sessions, 'HOME', home), patch.object(b, 'MULTI', True),
              patch.object(b, 'ROOT', real), patch.dict(b.CONFIG, project_root=str(alias))):
            added = b.manage_project({'action': 'add', 'path': 'data'})
            self.assertEqual(added['root'], str(alias))
            self.assertEqual(added['projects'], b.snapshot()['projects'])
            alias.unlink()
            alias.symlink_to(home, target_is_directory=True)
            self.assertEqual({p['root'] for p in b.snapshot()['projects']}, {str(real)})

    def test_project_aliases_are_rechecked_and_broken_paths_stay_distinct(self):
        b = self.bridge
        home = Path(self.tmp.name)
        real, other = home / 'one' / 'demo', home / 'two' / 'demo'
        real.mkdir(parents=True)
        other.mkdir(parents=True)
        alias = home / 'demo'
        alias.symlink_to(real, target_is_directory=True)
        with patch.object(b.native_sessions, 'HOME', home):
            for key, path in [('real', real), ('link', alias), ('other', other), ('missing', home / 'gone' / 'demo')]:
                self._imported_thread(key, 'claude', path, home / 'config.json')

            def groups():
                return {frozenset(t['id'] for t in p['threads']) for p in b.snapshot()['projects'] if p['threads']}

            self.assertEqual(groups(), {frozenset(['real', 'link']), frozenset(['other']), frozenset(['missing'])})
            alias.unlink()
            alias.symlink_to(other, target_is_directory=True)
            self.assertEqual(groups(), {frozenset(['other', 'link']), frozenset(['real']), frozenset(['missing'])})
            alias.unlink()
            self.assertEqual(len(groups()), 4)

    def test_web_projects_create_discover_attach_and_start_first_turn(self):
        b = self.bridge
        home = Path(self.tmp.name)
        request = self._bridge_server()
        with patch.object(b, 'MULTI', True), patch.object(b, 'GEMINI', True), patch.object(b.native_sessions, 'HOME', home):
            created = request('/projects', {'action': 'create', 'name': '材料 研究'})[1]
            root = home / 'workspace' / '材料 研究'
            self.assertEqual(created['root'], str(root))
            self.assertTrue(root.is_dir())
            self.assertEqual({p['provider'] for p in created['projects']}, {'claude', 'codex', 'gemini'})
            self.assertEqual(request('/project-directories?path=workspace')[1]['directories'], ['材料 研究'])
            (root / 'original.txt').write_text('preserve')
            with self.assertRaises(urllib.error.HTTPError) as conflict:
                request('/projects', {'action': 'create', 'name': '材料 研究'})
            self.assertEqual(conflict.exception.code, 409)
            self.assertEqual((root / 'original.txt').read_text(), 'preserve')

            external = root.parent / 'copied-in'
            external.mkdir()
            visible = request('/projects')[1]
            self.assertTrue(visible['can_manage_projects'])
            self.assertEqual(sum(p['root'] == str(external) for p in visible['projects']), 3)

            nested = home / 'research' / 'existing'
            nested.mkdir(parents=True)
            for _ in range(2):
                added = request('/projects', {'action': 'add', 'path': 'research/existing'})[1]
            self.assertEqual(json.loads(b.STATE_FILE.read_text())['project_paths'], ['research/existing'])
            project = next(p for p in added['projects'] if p['provider'] == 'claude')
            status, job = request('/projects/' + project['id'] + '/threads', {'text': 'first task', 'confirmed': True})
            self.assertEqual(status, 202)
            self.assertEqual(b.STATE['threads'][job['thread_id']]['cwd'], str(nested))
            nested.rmdir()
            external.rmdir()
            self.assertNotIn('research/existing', b.managed_project_paths())
            self.assertFalse(any(p['root'] == str(external) for p in request('/projects')[1]['projects']))

    def test_workspace_exclusions_preserve_explicit_add_and_session_roots(self):
        b = self.bridge
        home = Path(self.tmp.name)
        target = home / 'workspace' / 'excluded'
        target.mkdir(parents=True)
        with patch.object(b.native_sessions, 'HOME', home), patch.dict(b.CONFIG, workspace_auto_exclude=['workspace/excluded']):
            self.assertNotIn('workspace/excluded', b.managed_project_paths())
            b.STATE['threads']['existing'] = {'id':'existing','provider':'claude','cwd':str(target),'title':'existing','messages':[]}
            self.assertTrue(any(p['root']==str(target) for p in b.project_index()[0].values()))
            b.manage_project({'action':'add','path':'workspace/excluded'})
            self.assertIn('workspace/excluded', b.managed_project_paths())
            self.assertIn('workspace/excluded', json.loads(b.STATE_FILE.read_text())['project_paths'])

    def test_project_browser_limits_choices_to_visible_real_directories(self):
        b = self.bridge
        home = Path(self.tmp.name)
        (home / 'visible').mkdir()
        (home / '.config').mkdir()
        (home / 'link').symlink_to(home / 'visible', target_is_directory=True)
        request = self._bridge_server()
        with patch.object(b, 'MULTI', True), patch.object(b.native_sessions, 'HOME', home):
            self.assertEqual(request('/project-directories')[1]['directories'], ['visible'])
            for path in ('.config', 'link', 'gone'):
                with self.assertRaises(urllib.error.HTTPError):
                    request('/projects', {'action': 'add', 'path': path})
            for name in ('nested/name', '..', '  '):
                with self.assertRaises(urllib.error.HTTPError) as error:
                    request('/projects', {'action': 'create', 'name': name})
                self.assertEqual(error.exception.code, 400)
            self.assertFalse((home / 'workspace').exists())

    def test_cancel_one_waiting_job_preserves_running_and_other_queues(self):
        b = self.bridge
        first = self.submit()
        with b.LOCK:
            self.assertEqual(b.claim_job()['id'], first['job_id'])
        tid = first['thread_id']
        one = self.submit(tid, text='remove only this', mode='queue')
        two = self.submit(tid, text='keep this', mode='queue')
        other = self.submit()
        request = self._bridge_server()
        with patch.object(b, 'interrupt_job') as interrupt:
            code, result = request('/jobs/' + one['job_id'] + '/cancel', {})
            self.assertEqual((code, result['status']), (200, 'cancelled'))
            self.assertEqual(result['thread_id'], tid)
            self.assertEqual(request('/jobs/' + one['job_id'] + '/cancel', {})[1], result)
            interrupt.assert_not_called()
        self.assertTrue(b.STATE['jobs'][one['job_id']]['dropped'])
        self.assertEqual(b.STATE['jobs'][first['job_id']]['status'], 'running')
        self.assertNotIn('cancel_requested', b.STATE['jobs'][first['job_id']])
        for job in [two, other]:
            self.assertEqual(b.STATE['jobs'][job['job_id']]['status'], 'waiting')
        saved = json.loads(b.STATE_FILE.read_text())
        self.assertEqual(saved['jobs'][one['job_id']]['status'], 'cancelled')
        with b.LOCK:
            b.STATE['jobs'][first['job_id']]['status'] = 'completed'
            self.assertEqual(b.claim_job()['id'], two['job_id'])

    def test_cancel_job_that_has_started_returns_conflict_without_stopping(self):
        b = self.bridge
        first = self.submit()
        with b.LOCK:
            b.claim_job()
        request = self._bridge_server()
        with self.assertRaises(urllib.error.HTTPError) as caught:
            request('/jobs/' + first['job_id'] + '/cancel', {})
        self.assertEqual(caught.exception.code, 409)
        self.assertEqual(b.STATE['jobs'][first['job_id']]['status'], 'running')
        self.assertNotIn('cancel_requested', b.STATE['jobs'][first['job_id']])
        with self.assertRaises(urllib.error.HTTPError) as caught:
            request('/jobs/' + 'f' * 32 + '/cancel', {})
        self.assertEqual(caught.exception.code, 404)

    def test_all_cli_tools_advertise_controls_and_separate_pending_queue(self):
        b = self.bridge
        request = self._bridge_server()
        for provider in ('claude', 'codex', 'gemini'):
            with self.subTest(provider=provider):
                first = self.submit()
                tid = first['thread_id']
                second = self.submit(tid, mode='queue', text='pending')
                b.STATE['threads'][tid]['provider'] = provider
                with b.LOCK:
                    b.claim_job()
                    listing = b.snapshot()
                thread = next(t for p in listing['projects'] for t in p['threads'] if t['id'] == tid)
                self.assertTrue(thread['can_rename'])
                self.assertTrue(thread['can_cancel_queued'])
                _, page = request('/threads/' + tid + '?queue=separate')
                self.assertEqual([j['id'] for j in page['queued_instructions']], [second['job_id']])
                self.assertFalse(any(m['id'].endswith(':waiting') for m in page['messages']))
                # Old pages that do not request a separate queue still get their waiting bubbles.
                _, old = request('/threads/' + tid)
                self.assertTrue(any(m['id'] == second['job_id'] + ':waiting' for m in old['messages']))
                request('/jobs/' + second['job_id'] + '/cancel', {})
                self.assertEqual(request('/threads/' + tid + '?queue=separate')[1]['queued_instructions'], [])
                self.assertFalse(any(m.get('phase') == 'turn_interrupted' for m in request('/threads/' + tid)[1]['messages']))
                b.STATE['jobs'][first['job_id']]['status'] = 'completed'

    def test_rename_imported_sessions_survives_native_refresh_and_persists(self):
        b = self.bridge
        b.MULTI = b.GEMINI = True
        request = self._bridge_server()
        for provider in ('claude', 'codex', 'gemini'):
            with self.subTest(provider=provider):
                new = self.submit()
                tid = new['thread_id']
                b.STATE['jobs'][new['job_id']]['status'] = 'completed'
                path = Path(self.tmp.name) / (provider + '.jsonl')
                path.write_text('native history stays intact')
                item = b.STATE['threads'][tid]
                item.update(provider=provider, native_id=tid, imported=True, native_path=str(path), archived=False,
                            external_active=False, desktop_only=False, cwd=str(b.ROOT))
                original_updated = item['updated_at']
                code, result = request('/threads/' + tid + '/rename', {'title': '  我的新名称 ' + provider + '  '})
                self.assertEqual(code, 200)
                expected = '我的新名称 ' + provider
                self.assertEqual(result['title'], expected)
                source = {**item, 'title': 'native title from later discovery'}
                with patch.object(b.native_sessions, 'discover', return_value=[source]), \
                     patch.object(b.native_sessions, 'gemini_discover', return_value=[]):
                    b.refresh_native()
                self.assertEqual(b.STATE['threads'][tid]['title'], expected)
                self.assertEqual(b.STATE['threads'][tid]['updated_at'], original_updated)
                self.assertEqual(json.loads(b.STATE_FILE.read_text())['threads'][tid]['title'], expected)
                self.assertEqual(path.read_text(), 'native history stays intact')
                self.assertEqual(next(t for p in b.snapshot()['projects'] for t in p['threads'] if t['id'] == tid)['title'], expected)

    def test_codex_name_uses_native_id_retries_after_restart_and_follows_local_rename(self):
        b = self.bridge
        native_id = '01020304-1234-7000-8888-000000000001'
        path = b.ROOT / 'rollout.jsonl'
        path.write_text('history')
        new = self._codex_thread(native_id=native_id, native_path=str(path), resumable=True, local_open=True)
        tid = new['thread_id']
        b.STATE['jobs'][new['job_id']]['status'] = 'completed'
        request = self._bridge_server()
        def listing():
            return next(t for p in b.snapshot()['projects'] for t in p['threads'] if t['id'] == tid)
        with patch.object(b.native_sessions, 'codex_binary', return_value='codex'), \
                patch.object(b.codex_native, 'rpc_call') as rpc:
            request('/threads/' + tid + '/rename', {'title': '  Mataria A1  '})
            self.assertTrue(listing()['codex_name_pending'])
            rpc.side_effect = b.codex_native.CodexRpcError('offline')
            self.assertTrue(b.sync_codex_names())
            rpc.assert_called_once_with('codex', 'thread/name/set',
                                        {'threadId':native_id, 'name':'Mataria A1'}, timeout=6)
            b.STATE = json.loads(b.STATE_FILE.read_text())
            self.assertTrue(listing()['codex_name_pending'])
            source = self._native_source('codex', native_id, path)
            rpc.side_effect = None
            def stale_scan():
                self.assertFalse(b.sync_codex_names())
                return [{**source, 'codex_named': True, 'title': 'stale'}]
            with patch.object(b.native_sessions, 'discover', side_effect=stale_scan):
                b.refresh_native()
            self.assertNotIn('codex_name_pending', listing())
            self.assertEqual(listing()['title'], 'Mataria A1')
            # A terminal rename may happen before the next four-second scan.
            self._discover({**source, 'codex_named': True, 'title': '终端改名'})
            self.assertEqual(listing()['title'], '终端改名')
            self._discover(source)
            self.assertEqual(listing()['title'], '终端改名', 'a fallback prompt is not a rename')
            self.assertEqual(set(b.STATE['threads']), {tid})
            b.sync_codex_names()
            self.assertEqual(rpc.call_count, 2)
            self.assertEqual(path.read_text(), 'history')

    def test_codex_name_concurrent_edit_preserves_latest_target_without_blocking_bridge(self):
        b = self.bridge
        native_id = '01020304-1234-7000-8888-000000000002'
        tid = self._codex_thread(native_id=native_id, resumable=True)['thread_id']
        b.rename_thread(tid, 'first')
        def during_rpc(*args, **kwargs):
            update = threading.Thread(target=b.rename_thread, args=(tid, 'second'), daemon=True)
            update.start()
            update.join(timeout=2)
            self.assertFalse(update.is_alive(), 'RPC must not block a simultaneous rename')
        with patch.object(b.native_sessions, 'codex_binary', return_value='codex'), \
                patch.object(b.codex_native, 'rpc_call', side_effect=during_rpc) as rpc:
            b.sync_codex_names()
            self.assertTrue(b.STATE['threads'][tid]['codex_name_pending'])
            rpc.side_effect = None
            b.sync_codex_names()
            self.assertEqual([c.args[2]['name'] for c in rpc.call_args_list], ['first', 'second'])
            self.assertNotIn('codex_name_pending', b.STATE['threads'][tid])

    def test_codex_empty_session_and_non_codex_names_do_not_write_native_records(self):
        b = self.bridge
        b.MULTI = True
        with b.LOCK:
            empty = b.create_thread({'title':'Name'}, {'provider':'codex','root':str(b.ROOT)})
        b.rename_thread(empty['thread_id'], 'Name 2')
        b.rename_thread(self.submit()['thread_id'], 'Claude name')
        self._codex_thread(native_id='01020304-1234-7000-8888-000000000003', resumable=True)
        with patch.object(b.codex_native, 'rpc_call') as rpc:
            b.sync_codex_names()
            rpc.assert_not_called()
        self.assertFalse(any(t.get('cli_resume') for p in b.snapshot()['projects'] for t in p['threads']))

    def test_codex_existing_web_alias_needs_explicit_save_to_replace_a_different_cli_name(self):
        b = self.bridge
        native_id = '01020304-1234-7000-8888-000000000006'
        path = b.ROOT / 'rollout.jsonl'
        path.touch()
        new = self._codex_thread(native_id=native_id, resumable=True, title='Web name', title_override='Web name')
        tid = new['thread_id']
        source = self._native_source('codex', native_id, path)
        self._discover({**source, 'codex_named':True, 'title':'CLI name'})
        with patch.object(b.native_sessions, 'codex_binary', return_value='codex'), \
                patch.object(b.codex_native, 'rpc_call') as rpc:
            b.sync_codex_names()
            rpc.assert_not_called()
            self.assertEqual(b.STATE['threads'][tid]['title'], 'Web name')
            b.rename_thread(tid, 'Web name')
            b.sync_codex_names()
            rpc.assert_called_once_with('codex', 'thread/name/set',
                                        {'threadId':native_id, 'name':'Web name'}, timeout=6)

    def test_codex_resume_command_uses_real_id_and_only_available_records(self):
        import shlex
        b = self.bridge
        cwd = b.ROOT / "space ' and $(foo)"
        cwd.mkdir()
        path = cwd / 'record.jsonl'
        path.touch()
        native_id = '01020304-1234-7000-8888-000000000004'
        new = self._codex_thread(native_id=native_id, native_path=str(path), resumable=True, cwd=str(cwd))
        item = b.STATE['threads'][new['thread_id']]
        def listing():
            return next(t for p in b.snapshot()['projects'] for t in p['threads'] if t['id'] == item['id'])
        self.assertNotIn('cli_resume', listing(), 'do not race queued turns')
        b.STATE['jobs'][new['job_id']]['status'] = 'completed'
        info = listing()['cli_resume']
        self.assertEqual(info['session_id'], native_id)
        self.assertEqual(shlex.split(info['command']), ['cd', '--', str(cwd), '&&', 'codex', 'resume', native_id])
        for changes in ({'archived':True}, {'resumable':False}, {'native_id':None}, {'native_id':'other; echo test'}):
            self.assertIsNone(b.codex_cli_resume({**item, **changes}))
        path.unlink()
        self.assertNotIn('cli_resume', listing())

    def test_delete_idle_session_preserves_native_history_and_cannot_be_rediscovered(self):
        b = self.bridge
        request = self._bridge_server()
        keep = self._finished_bridge_thread()
        source = Path(self.tmp.name) / 'session.jsonl'
        source.write_text('original')
        for i, provider in enumerate(('codex', 'claude', 'gemini')):
            tid = '11111111-1111-4111-a111-11111111111' + str(i)
            native = '22222222-2222-4222-a222-22222222222' + str(i)
            self._imported_thread(tid, provider, b.ROOT, source)
            item = b.STATE['threads'][tid]
            item['native_id'] = native
            rescanned = dict(item, id=native)
            b.STATE['jobs']['old'] = dict(id='old', thread_id=tid, status='completed')
            with patch.object(b.native_sessions, 'codex_thread_open', return_value=False):
                self.assertEqual(request('/threads/'+tid+'/delete', {}),
                                 (200, {'deleted': True, 'thread_id': tid}))
            self.assertEqual(source.read_text(), 'original')
            saved = json.loads(b.STATE_FILE.read_text())
            self.assertNotIn(tid, saved['threads'])
            self.assertNotIn('old', saved['jobs'])
            self.assertIn(keep, saved['threads'])
            self.assertEqual(b.session_policy.select_native(saved, [rescanned])[0], [])
            other = dict(rescanned, provider='claude' if provider != 'claude' else 'codex')
            self.assertEqual(b.session_policy.select_native(saved, [other])[0], [other])
            with patch.object(b, 'MULTI', True), patch.object(b.native_sessions, 'discover', return_value=[rescanned]):
                b.refresh_native()
            self.assertEqual(set(b.STATE['threads']), {keep})
            for path, body in [('/threads/'+tid, None), ('/threads/'+tid+'/delete', {})]:
                with self.assertRaises(urllib.error.HTTPError) as error:
                    request(path, body)
                self.assertEqual(error.exception.code, 404)

    def test_delete_refuses_busy_held_or_unsaved_and_emits_only_after_persistence(self):
        b = self.bridge
        request = self._bridge_server()
        tid = self._finished_bridge_thread()
        item = b.STATE['threads'][tid]
        self.assertTrue(request('/projects')[1]['projects'][0]['threads'][0]['can_delete'])
        job = next(iter(b.STATE['jobs'].values()))
        url = '/threads/'+tid+'/delete'
        def refuses(code, body=None):
            before = json.dumps(b.STATE)
            with self.assertRaises(urllib.error.HTTPError) as error:
                request(url, body if body is not None else {})
            self.assertEqual(error.exception.code, code)
            self.assertEqual(json.dumps(b.STATE), before)
        refuses(400, {'all': True})
        for status in ('running', 'waiting', 'recovery_pending'):
            job['status'] = status
            refuses(409)
        job['status'] = 'completed'
        for field in ('local_open', 'external_active'):
            item[field] = True
            refuses(409)
            del item[field]
        b.STATE['excluded_jobs'] = {'hold': dict(job)}
        refuses(409)
        del b.STATE['excluded_jobs']
        with patch.object(b, 'publish_changes') as wake:
            with patch.object(b.queue_recovery, 'atomic_json', side_effect=OSError('disk full')):
                refuses(503)
            wake.assert_not_called()
            self.assertEqual(request(url, {})[0], 200)
            wake.assert_called_once()
        self.assertNotIn(tid, b.STATE['threads'])

    def test_rename_rejects_invalid_titles_and_unknown_threads(self):
        b = self.bridge
        tid = self.submit()['thread_id']
        title = b.STATE['threads'][tid]['title']
        request = self._bridge_server()
        for invalid in ('', '   ', 'x' * 201, None, [], 42, 'two\nlines'):
            with self.subTest(title=invalid), self.assertRaises(urllib.error.HTTPError) as caught:
                request('/threads/' + tid + '/rename', {'title': invalid})
            self.assertEqual(caught.exception.code, 400)
            self.assertEqual(b.STATE['threads'][tid]['title'], title)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            request('/threads/ffffffff-ffff-ffff-ffff-ffffffffffff/rename', {'title': 'name'})
        self.assertEqual(caught.exception.code, 404)

    def test_project_list_reports_latest_native_or_web_message(self):
        bridge = self.bridge
        tid = self.submit()['thread_id']
        item = bridge.STATE['threads'][tid]
        def listed():
            return next(t for p in bridge.snapshot()['projects'] for t in p['threads'] if t['id'] == tid)
        sent_at = listed()['last_message_at']
        item['native_last_message_at'] = sent_at - 10
        item['updated_at'] = sent_at + 60
        self.assertEqual(listed()['last_message_at'], sent_at)
        item['native_last_message_at'] = sent_at + 30
        self.assertEqual(listed()['last_message_at'], sent_at + 30)

    def test_slow_history_does_not_block_projects(self):
        b = self.bridge
        new = self.submit()
        path = Path(self.tmp.name) / 'history.jsonl'
        path.write_text('')
        b.STATE['threads'][new['thread_id']]['native_path'] = str(path)
        entered, release, projects_done = threading.Event(), threading.Event(), threading.Event()
        responses, failures = {}, []
        def slow_history(item):
            entered.set()
            release.wait(5)
            return [{'id': 'native', 'role': 'assistant', 'text': 'hello'}]
        server = ThreadingHTTPServer(('127.0.0.1', 0), b.Handler)
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
        def request(name, route, done=None):
            try:
                req = urllib.request.Request(f'http://127.0.0.1:{server.server_port}' + route,
                                             headers={'X-Voiceide-Bridge-Token': 'test-token'})
                with urllib.request.urlopen(req, timeout=5) as response:
                    responses[name] = json.load(response)
            except Exception as exc:
                failures.append(exc)
            finally:
                if done:
                    done.set()
        history = threading.Thread(target=request, args=('history', '/threads/' + new['thread_id']))
        projects = threading.Thread(target=request, args=('projects', '/projects', projects_done))
        try:
            with patch.object(b.native_sessions, 'history', side_effect=slow_history):
                history.start()
                self.assertTrue(entered.wait(2))
                projects.start()
                try:
                    self.assertTrue(projects_done.wait(1), 'history parsing held the global request lock')
                finally:
                    release.set()
                    history.join(5)
                    projects.join(5)
            self.assertFalse(failures)
            self.assertIn('projects', responses['projects'])
            self.assertEqual(responses['history']['messages'][0]['id'], 'native')
        finally:
            release.set()
            server.shutdown()
            server.server_close()
            serving.join(5)

    def test_queue_validation_and_project_scope(self):
        b = self.bridge
        new = self.submit()
        with self.assertRaises(RuntimeError):
            self.submit(new['thread_id'])
        queued = self.submit(new['thread_id'], mode='queue')
        self.assertEqual(queued['thread_id'], new['thread_id'])
        with self.assertRaises(KeyError):
            self.submit('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa')
        for value in [dict(confirmed=False), dict(model='arbitrary'), dict(text=''), dict(mode='bogus')]:
            with self.assertRaises(ValueError):
                self.submit(**value)
        with b.LOCK:
            snapshot = b.snapshot()
        self.assertEqual(len(snapshot['projects']), 1)
        self.assertEqual(snapshot['provider'], 'claude')
        self.assertEqual(snapshot['projects'][0]['threads'][0]['status']['type'], 'active')
        self.assertTrue(b.STATE_FILE.exists())

    def test_different_chats_claim_independently(self):
        b = self.bridge
        first = self.submit()
        queued = self.submit(first['thread_id'], mode='queue')
        second = self.submit()
        with b.LOCK:
            self.assertEqual(b.claim_job()['id'], first['job_id'])
            self.assertEqual(b.claim_job()['id'], second['job_id'])
            self.assertIsNone(b.claim_job())
            b.STATE['jobs'][first['job_id']]['status'] = 'completed'
            self.assertEqual(b.claim_job()['id'], queued['job_id'])

    def test_codex_queue_previews_are_independent_of_history_pagination(self):
        b = self.bridge
        b.MULTI = True
        with patch.object(b.native_sessions, 'models', return_value=[{'id': 'default', 'provider': 'codex'}]):
            with b.LOCK:
                first = b.submit(None, {'text': 'first', 'confirmed': True}, {'provider': 'codex', 'root': str(b.ROOT)})
            tid = first['thread_id']
            queued = [self.submit(tid, mode='queue', text=f'{n} ' + '字' * 300)['job_id'] for n in range(8)]
        with b.LOCK:
            self.assertEqual(b.claim_job()['id'], first['job_id'])
        request = self._bridge_server()
        _, page = request(f'/threads/{tid}?limit=1')
        self.assertEqual(len(page['messages']), 10)
        self.assertNotIn(queued[0] + ':user', [m['id'] for m in page['messages']])
        self.assertEqual([j['id'] for j in page['queued_instructions']], queued)
        self.assertEqual(page['queued_instructions'][0]['preview'], ('0 ' + '字' * 300)[:240])
        with b.LOCK:
            b.STATE['threads'][tid]['messages'] = [{'id': str(n), 'role': 'assistant', 'text': str(n)} for n in range(12)]
        _, page = request(f'/threads/{tid}?limit=1&queue=separate')
        self.assertEqual([m['id'] for m in page['messages']], list(map(str, range(2, 12))))
        self.assertEqual(page['next_cursor'], '2')
        self.assertEqual([j['id'] for j in page['queued_instructions']], queued)
        with b.LOCK:
            b.STATE['jobs'][first['job_id']]['status'] = 'completed'
            self.assertEqual(b.claim_job()['id'], queued[0])
        _, page = request(f'/threads/{tid}?limit=1')
        self.assertEqual([j['id'] for j in page['queued_instructions']], queued[1:])

    def test_execution_and_resume(self):
        b = self.bridge
        new = self.submit()
        home = Path(self.tmp.name) / 'home'
        def process(*args, **kwargs):
            # Like Claude Code, the first run writes the session file that later runs resume.
            session = home / '.claude/projects/-tmp' / (args[0][-1] + '.jsonl')
            session.parent.mkdir(parents=True, exist_ok=True)
            session.touch()
            class Process:
                stdin = io.StringIO()
                stdout = io.StringIO('\n'.join(json.dumps(e) for e in [
                    {'type': 'system', 'subtype': 'init'},
                    {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'ok'}]}},
                    {'type': 'result', 'result': 'ok', 'is_error': False}]))
                def wait(self): return 0
            return Process()
        with patch.object(b.native_sessions, 'HOME', home), patch.object(b.subprocess, 'Popen', side_effect=process) as run:
            b.execute(b.STATE['jobs'][new['job_id']])
            self.assertIn('--session-id', run.call_args.args[0])
            self.assertEqual(run.call_args.kwargs['cwd'], b.ROOT)
            again = self.submit(new['thread_id'])
            b.execute(b.STATE['jobs'][again['job_id']])
            self.assertIn('--resume', run.call_args.args[0])
        self.assertEqual(b.STATE['jobs'][again['job_id']]['status'], 'completed')
        messages = b.STATE['threads'][new['thread_id']]['messages']
        self.assertEqual(sum(m.get('phase') == 'final_answer' for m in messages), 2)
        self.assertEqual(messages[-1]['phase'], 'turn_completed')

    def test_failed_process_is_reported(self):
        b = self.bridge
        new = self.submit()
        with patch.object(b.subprocess, 'Popen', side_effect=OSError('cannot launch')):
            b.execute(b.STATE['jobs'][new['job_id']])
        self.assertEqual(b.STATE['jobs'][new['job_id']]['status'], 'failed')
        self.assertEqual(b.STATE['threads'][new['thread_id']]['messages'][-1]['phase'], 'turn_failed')

    def test_gemini_native_id_and_resume(self):
        b = self.bridge
        b.GEMINI = True
        b.CONFIG['gemini'] = 'agy'
        with b.LOCK:
            new = b.submit(None, {'text': 'hello', 'confirmed': True}, {'provider': 'gemini', 'root': str(b.ROOT)})
        home = Path(self.tmp.name) / 'home'
        def process(*args, **kwargs):
            # Like agy, the first run writes the conversation that later runs resume.
            conversation = home / '.gemini/antigravity-cli/conversations/native-gemini-id.db'
            conversation.parent.mkdir(parents=True, exist_ok=True)
            conversation.touch()
            class Process:
                stdin = io.StringIO()
                stdout = io.StringIO('\n'.join(json.dumps(e) for e in [
                    {'event': 'init', 'conversation_id': 'native-gemini-id'},
                    {'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'ok\n'}}]))
                def wait(self): return 0
            return Process()
        with patch.object(b.native_sessions, 'HOME', home), patch.object(b.subprocess, 'Popen', side_effect=process) as run:
            b.execute(b.STATE['jobs'][new['job_id']])
            self.assertNotIn('--conversation', run.call_args.args[0])
            again = self.submit(new['thread_id'])
            b.execute(b.STATE['jobs'][again['job_id']])
            self.assertIn('native-gemini-id', run.call_args.args[0])
        self.assertEqual(b.STATE['jobs'][again['job_id']]['status'], 'completed')
        self.assertEqual(b.STATE['threads'][new['thread_id']]['messages'][-2]['text'], 'ok')

    def test_gemini_conversation_that_is_gone_goes_on_in_a_new_one(self):
        # agy fails every turn on a conversation it no longer has ("conversation … not found").
        b = self.bridge
        b.GEMINI = True
        b.CONFIG['gemini'] = 'agy'
        with b.LOCK:
            new = b.submit(None, {'text': 'hello', 'confirmed': True}, {'provider': 'gemini', 'root': str(b.ROOT)})
        tid = new['thread_id']
        b.STATE['threads'][tid].update(native_id='gone-id', resumable=True)
        home = Path(self.tmp.name) / 'home'
        runs = []
        def process(command, **kwargs):
            runs.append(command)
            started = len(runs) > 1  # the first run fails before agy starts a conversation
            if started:
                conversation = home / '.gemini/antigravity-cli/conversations/fresh-id.db'
                conversation.parent.mkdir(parents=True, exist_ok=True)
                conversation.touch()
            class Process:
                stdin = io.StringIO()
                stdout = io.StringIO('\n'.join(json.dumps(e) for e in ([
                    {'event': 'init', 'conversation_id': 'fresh-id'},
                    {'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'ok'}}] if started else [])))
                def wait(self): return 0 if started else 1
            return Process()
        note = '原 Gemini 会话记录已不存在，已开新会话继续'
        with patch.object(b.native_sessions, 'HOME', home), patch.object(b.subprocess, 'Popen', side_effect=process):
            b.execute(b.STATE['jobs'][new['job_id']])
            self.assertNotIn('--conversation', runs[-1])
            self.assertEqual(b.STATE['jobs'][new['job_id']]['status'], 'failed')
            self.assertFalse(b.STATE['threads'][tid]['resumable'], 'a later turn does not try the gone conversation again')
            messages = b.STATE['threads'][tid]['messages']
            self.assertEqual([(m['role'], m['text']) for m in messages[:2]], [('user', 'hello'), ('system', note)])
            self.assertFalse(str(messages[1].get('phase') or '').startswith('turn_'), 'the note does not end the turn')
            second = self.submit(tid)
            b.execute(b.STATE['jobs'][second['job_id']])
            self.assertNotIn('--conversation', runs[-1])
            third = self.submit(tid)
            b.execute(b.STATE['jobs'][third['job_id']])
            self.assertEqual(runs[-1][runs[-1].index('--conversation') + 1], 'fresh-id')
        self.assertEqual(b.STATE['jobs'][third['job_id']]['status'], 'completed')
        self.assertEqual([m['text'] for m in b.STATE['threads'][tid]['messages']].count(note), 1)

    def _run_gemini(self, events, cancel=False):
        """Run one Gemini web turn whose agy prints the given events; returns (job, thread messages)."""
        b = self.bridge
        b.GEMINI = True
        b.CONFIG['gemini'] = 'agy'
        with b.LOCK:
            new = b.submit(None, {'text': 'hello', 'confirmed': True}, {'provider': 'gemini', 'root': str(b.ROOT)})
        job = b.STATE['jobs'][new['job_id']]
        def process(*args, **kwargs):
            if cancel:
                job['cancel_requested'] = True  # the user stops the turn once agy has started
            class Process:
                pid = 2 ** 22 + 1  # no such process: a stop request finds nothing to signal
                stdin = io.StringIO()
                stdout = io.StringIO('\n'.join(json.dumps(e, ensure_ascii=False) for e in events))
                def wait(self): return 1 if cancel else 0
                def poll(self): return 1 if cancel else 0
            return Process()
        with patch.object(b.subprocess, 'Popen', side_effect=process):
            b.execute(job)
        return job, b.STATE['threads'][new['thread_id']]['messages']

    @staticmethod
    def _gemini_step(index, step_type, state='DONE', **extra):
        return {'event': 'step_update', 'step_update': {'conversation_id': 'g', 'step_index': index, 'step_type': step_type, 'state': state, **extra}}

    def test_gemini_turn_with_several_replies_ends_on_its_last_reply(self):
        # agy's result.response joins every reply of the turn; it must not come back as one more bubble.
        step = self._gemini_step
        job, messages = self._run_gemini([
            {'event': 'init', 'conversation_id': 'g'},
            step(1, 'agent_response', text_delta='Starting.'),
            step(2, 'tool', tool_name='run_command', tool_info={'parameters': {'CommandLine': 'true'}, 'output': ''}),
            step(3, 'agent_response', text_delta='DONE'),
            {'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'Starting.\nDONE\n'}}])
        self.assertEqual(job['status'], 'completed')
        self.assertEqual([(m['phase'], m['text']) for m in messages if m['role'] == 'assistant'],
                         [('commentary', 'Starting.'), ('final_answer', 'DONE')])

    def test_gemini_own_tools_stream_as_readable_rows_and_bookkeeping_is_hidden(self):
        # The live rows must read like the history rows of the same steps.
        step = self._gemini_step
        job, messages = self._run_gemini([
            {'event': 'init', 'conversation_id': 'g'},
            step(1, 'tool', tool_name='update_focus', tool_info={'parameters': {'Focus': 'Checking'}}),
            step(2, 'tool', tool_name='manage_task', tool_info={'parameters': {'Action': 'status', 'TaskId': 'g/task-89'}}),
            step(3, 'tool', tool_name='update_steps', tool_info={'parameters': {'Steps': []}}),
            step(4, 'agent_response', text_delta='DONE'),
            {'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'DONE'}}])
        self.assertEqual(job['status'], 'completed')
        self.assertEqual([m['text'] for m in messages if m['role'] == 'command'], ['▶ 后台任务 · 查看状态 · task-89'])

    def test_gemini_notice_steps_leave_a_slot_the_history_fills(self):
        # The saved copy of a web turn replaces the transcript's, so it keeps a slot where agy handed over a
        # notice (filed under the step that started the task); gemini_history puts the notice's text there.
        step = self._gemini_step
        job, messages = self._run_gemini([
            {'event': 'init', 'conversation_id': 'g'},
            step(1, 'tool', tool_name='run_command', tool_info={'parameters': {'CommandLine': 'sleep 8'}, 'output': ''}),
            step(1, 'system_message', text_delta='Task finished'),
            step(2, 'agent_response', text_delta='DONE'),
            {'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'DONE'}}])
        self.assertEqual([(m['id'].split(':', 1)[1], m['text']) for m in messages if m['role'] == 'command'],
                         [('cmd:1', '$ sleep 8'), ('note:1', '▶ system_message')])
        self.assertEqual(len({m['id'] for m in messages}), len(messages))

    def test_gemini_answer_that_was_not_streamed_still_shows(self):
        step = self._gemini_step
        job, messages = self._run_gemini([
            {'event': 'init', 'conversation_id': 'g'},
            step(1, 'agent_response', text_delta='我先看一下'),
            step(2, 'tool', tool_name='run_command', tool_info={'parameters': {'CommandLine': 'ls'}, 'output': 'a'}),
            step(2, 'tool', tool_name='run_command', tool_info={'parameters': {'CommandLine': 'ls'}, 'output': 'a'}),
            {'event': 'result', 'result': {'status': 'SUCCESS', 'response': '我先看一下\n答案是 a'}}])
        self.assertEqual([(m['phase'], m['text']) for m in messages if m['role'] == 'assistant'],
                         [('commentary', '我先看一下'), ('final_answer', '我先看一下\n答案是 a')])
        self.assertEqual(len([m for m in messages if m['role'] == 'command']), 1, 'a repeated DONE saves the command once')

    def test_stopping_a_gemini_turn_keeps_the_step_in_progress(self):
        step = self._gemini_step
        job, messages = self._run_gemini([
            {'event': 'init', 'conversation_id': 'g'},
            step(1, 'agent_response', 'ACTIVE', text_delta='我先跑一下'),
            step(2, 'tool', 'ACTIVE', tool_name='run_command', tool_info={'parameters': {'CommandLine': 'sleep 30'}}),
            {'event': 'result', 'result': {'status': 'ERROR', 'error': 'interrupted'}}], cancel=True)
        self.assertEqual(job['status'], 'cancelled')
        self.assertEqual([(m['id'].split(':', 1)[1], m['role'], m['text']) for m in messages], [
            ('user', 'user', 'hello'), ('step:1', 'assistant', '我先跑一下'), ('cmd:2', 'command', '$ sleep 30'), ('end', 'system', '已停止')])

    def test_a_turn_stopped_before_it_starts_runs_nothing(self):
        b = self.bridge
        new = self.submit()
        job = b.STATE['jobs'][new['job_id']]
        job['cancel_requested'] = True  # the stop came between claiming the turn and starting the CLI
        with patch.object(b.subprocess, 'Popen') as run, patch.object(b.os, 'killpg') as killpg:
            run.return_value.pid = 2 ** 22 + 1  # never a MagicMock pid: it reads as 1, and killpg(1) signals everything
            b.execute(job)
        run.assert_not_called()
        killpg.assert_not_called()
        self.assertEqual(job['status'], 'cancelled')
        last = b.STATE['threads'][new['thread_id']]['messages'][-1]
        self.assertEqual((last['role'], last['phase'], last['text']), ('system', 'turn_interrupted', '已停止'))

    def test_gemini_question_streamed_without_a_name_is_shown_from_the_transcript(self):
        b = self.bridge
        step = self._gemini_step
        question = {'id': 'x', 'role': 'assistant', 'phase': 'commentary', 'text': 'Gemini 提问：红还是蓝？\n- 红\n- 蓝'}
        with patch.object(b.native_sessions, 'gemini_pending_question', return_value=question) as lookup:
            job, messages = self._run_gemini([
                {'event': 'init', 'conversation_id': 'g'},
                step(1, 'unknown', 'ACTIVE'),
                step(1, 'unknown'),
                step(2, 'agent_response', text_delta='没有选，我选红'),
                {'event': 'result', 'result': {'status': 'SUCCESS', 'response': '没有选，我选红'}}])
        lookup.assert_called_once_with('g')
        self.assertEqual([(m['role'], m['text']) for m in messages if m['role'] != 'system'],
                         [('user', 'hello'), ('assistant', 'Gemini 提问：红还是蓝？\n- 红\n- 蓝'), ('assistant', '没有选，我选红')])
        self.assertNotIn('▶ unknown', [m['text'] for m in messages])

    def test_stopping_a_queued_cli_session_returns_the_prompt(self):
        b = self.bridge
        b.GEMINI = True
        b.CONFIG['gemini'] = 'agy'
        new = b.post_turn(None, {'text': '再采一批数据', 'confirmed': True},
                          {'provider': 'gemini', 'root': str(b.ROOT)})
        self.assertEqual(b.stop_thread(new['thread_id'])['cancelled'], ['再采一批数据'])

    def test_gemini_turn_keeps_real_tool_calls_with_their_commands(self):
        # Events as agy 2026-12 sends them: the command and its output sit in tool_info, and the
        # user_input / system_message steps are the prompt and notes, not actions.
        b = self.bridge
        b.GEMINI = True
        b.CONFIG['gemini'] = 'agy'
        with b.LOCK:
            new = b.submit(None, {'text': 'hello', 'confirmed': True}, {'provider': 'gemini', 'root': str(b.ROOT)})
        def step(index, step_type, state='DONE', **extra):
            return {'event': 'step_update', 'step_update': {'conversation_id': 'g', 'step_index': index, 'step_type': step_type, 'state': state, **extra}}
        events = [
            {'event': 'init', 'conversation_id': 'g'},
            step(0, 'user_input'),
            step(1, 'system_message'),
            step(2, 'agent_response', 'ACTIVE', text_delta='先看一下'),
            step(2, 'agent_response'),
            step(3, 'tool', 'ACTIVE', tool_name='run_command', tool_info={'name': 'run_command', 'parameters': {'CommandLine': 'echo raw-test'}}),
            step(3, 'tool', tool_name='run_command', tool_info={'name': 'run_command', 'parameters': {'CommandLine': 'echo raw-test'},
                                                                'output': 'Command exited with code 0.\n\nCommand output:\nraw-test\r\n'}),
            step(4, 'tool', 'ACTIVE', tool_name='read_file', tool_info={'name': 'read_file', 'parameters': {'Path': '/etc/hostname'}}),
            step(4, 'tool', tool_name='read_file', tool_info={'name': 'read_file', 'parameters': {'Path': '/etc/hostname'}, 'output': '1 lines, 13 bytes'}),
            step(5, 'agent_response', 'ACTIVE', text_delta='done'),
            step(5, 'agent_response'),
            {'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'done'}},
        ]
        def process(*args, **kwargs):
            class Process:
                stdin = io.StringIO()
                stdout = io.StringIO('\n'.join(json.dumps(e, ensure_ascii=False) for e in events))
                def wait(self): return 0
            return Process()
        with patch.object(b.subprocess, 'Popen', side_effect=process):
            b.execute(b.STATE['jobs'][new['job_id']])
        messages = b.STATE['threads'][new['thread_id']]['messages']
        self.assertEqual([m['text'] for m in messages if m['role'] == 'command' and ':note:' not in m['id']],
                         ['$ echo raw-test\nCommand exited with code 0.\n\nCommand output:\nraw-test', '▶ read_file · hostname'])
        # The notice handed over with the prompt only keeps a slot, which gemini_history fills from the transcript.
        self.assertEqual([m['text'] for m in messages if ':note:' in m['id']], ['▶ system_message'])
        self.assertEqual([(m['role'], m['text']) for m in messages if m['role'] == 'assistant'], [('assistant', '先看一下'), ('assistant', 'done')])

    def test_new_web_threads_use_cli_for_all_providers_including_legacy_records(self):
        b = self.bridge
        b.MULTI = b.GEMINI = True
        models = [{'provider': provider, 'id': 'default'} for provider in ('claude','codex','gemini')]
        with patch.object(b, 'model_catalog', return_value=models):
            for model in models:
                project = {'provider': model['provider'], 'root': str(b.ROOT)}
                with b.LOCK:
                    named = b.create_thread({'title': 'Example'}, project)
                    sent = b.submit(None, {'text': 'First', 'confirmed': True}, project)
                for result in (sent, named):
                    item = b.STATE['threads'][result['thread_id']]
                    self.assertEqual(item['session_origin'], 'cli')
                b.STATE['threads'][named['thread_id']]['session_origin'] = 'web'
        rows = [t for p in b.snapshot()['projects'] for t in p['threads']]
        self.assertEqual(len(rows), 6)
        self.assertEqual({row['session_origin'] for row in rows}, {'cli'})

    def test_origin_survives_native_refresh_for_imported_and_web_threads(self):
        b = self.bridge
        tid = self.submit()['thread_id']
        b.MULTI = True
        def origins():
            return {t['id']:t.get('session_origin') for p in b.snapshot()['projects'] for t in p['threads']}
        self.assertEqual(origins()[tid], 'cli')
        rows = []
        for ident, origin in [(tid, 'cli'), ('other', 'jetbrains'), ('filtered', 'plugin')]:
            rows.append(dict(id=ident, native_id=ident, cwd=str(b.ROOT), provider='claude', session_origin=origin,
                             title='Example', updated_at=10, model='default', resumable=True, archived=False,
                             native_path=str(b.ROOT/'config.json'), external_active=False))
        with patch.object(b.native_sessions, 'discover', return_value=rows):
            b.refresh_native()
            b.refresh_native()
        self.assertEqual(origins()[tid], 'cli')
        self.assertEqual(origins(), {tid:'cli','other':'jetbrains','filtered':'plugin'})

    def test_old_gemini_desktop_requests_are_rejected_before_queueing(self):
        b = self.bridge
        b.MULTI = b.GEMINI = True
        b.CONFIG['gemini'] = 'agy'
        project = {'provider': 'gemini', 'root': str(b.ROOT)}
        for old in [{'gemini_original': True}, {'continue_from': 'desk-1'}, {'native_import': True}]:
            with self.assertRaisesRegex(ValueError, 'CLI'):
                b.post_turn(None, {'text': 'old client', 'confirmed': True, **old}, project)
        self.assertFalse(b.STATE['jobs'])
        self.assertFalse(b.STATE['threads'])

    def test_cli_copy_keeps_its_own_id_when_the_parent_is_removed(self):
        b = self.bridge
        b.MULTI = b.GEMINI = True
        b.CONFIG['gemini'] = 'agy'
        source = b.ROOT / 'source.db'
        source.touch()
        self._imported_thread('parent', 'gemini', b.ROOT, source)
        b.STATE['threads']['parent'].update(gemini_origin='plugin', desktop_only=True)
        path = b.ROOT / '.gemini/antigravity-cli/conversations/copied.db'
        path.parent.mkdir(parents=True)
        path.touch()
        self._imported_thread('copy', 'gemini', b.ROOT, path)
        b.STATE['threads']['copy'].update(native_id='copied', continued_from='parent',
                                          native_import_source='parent', gemini_import={'kind': 'native'})
        self._discover(dict(self._native_source('gemini', 'copied', path), gemini_origin='plugin'))
        self.assertEqual(set(b.STATE['threads']), {'copy','parent'})
        row = self._thread_status('copy')
        self.assertEqual(row['history_rev'], b.native_sessions.MESSAGE_HISTORY_REV + b.native_sessions.GEMINI_HISTORY_REV)
        self.assertEqual(row['session_origin'], 'cli')
        self.assertNotIn('native_import_available', row)
        self.assertNotIn('gemini_original', row)
        self.assertTrue(source.exists())
        with patch.object(b.native_sessions, 'HOME', b.ROOT):
            self.assertEqual(b.gemini_cli_resume(b.STATE['threads']['copy'])['session_id'], 'copied')

    def test_gemini_resume_command_uses_native_id_and_quotes_shell_paths(self):
        import shlex
        b = self.bridge
        b.CONFIG['gemini'] = "/opt/CLI tools/agy"
        root = b.ROOT / "a 'quoted' $(directory)"
        root.mkdir()
        home = b.ROOT / 'test-home'
        conversation = home / '.gemini/antigravity-cli/conversations/native-id.db'
        conversation.parent.mkdir(parents=True)
        conversation.touch()
        item = {'id': 'web-id', 'native_id': 'native-id', 'provider': 'gemini', 'resumable': True, 'cwd': str(root)}
        with patch.object(b.native_sessions, 'HOME', home):
            resume = b.gemini_cli_resume(item)
            self.assertEqual(resume['session_id'], 'native-id')
            self.assertEqual(shlex.split(resume['command']), ['cd', '--', str(root), '&&', b.CONFIG['gemini'], '--conversation', 'native-id'])
            self.assertIsNone(b.gemini_cli_resume({**item, 'desktop_only': True}))
            self.assertIsNone(b.gemini_cli_resume({**item, 'native_id': '../../other'}))
            conversation.unlink()
            self.assertIsNone(b.gemini_cli_resume(item), 'never offer a command for a missing native record')

    def test_pending_desktop_import_is_never_executed(self):
        b=self.bridge
        b.MULTI=b.GEMINI=True
        self._imported_thread('pending','gemini',b.ROOT,b.ROOT/'config.json')
        b.STATE['threads']['pending'].update(continued_from='old',native_import_source='old')
        b.STATE['jobs']['j']={'id':'j','status':'waiting','thread_id':'pending'}
        self._discover()
        with b.LOCK:self.assertIsNone(b.claim_job())
        self.assertIn('pending',b.STATE['threads'])
        self.assertIn('j',b.STATE['jobs'])

    def _imported_thread(self, thread_id, provider, cwd, native_path):
        self.bridge.STATE['threads'][thread_id] = {
            'id': thread_id, 'native_id': thread_id, 'provider': provider, 'cwd': str(cwd), 'title': thread_id,
            'updated_at': 1.0, 'model': 'default', 'resumable': True, 'imported': True, 'messages': [],
            'session_origin': 'cli', 'native_path': str(native_path), 'archived': False, 'external_active': False}

    def _finished_bridge_thread(self):
        b = self.bridge
        tid = self.submit()['thread_id']
        with b.LOCK:
            for job in b.STATE['jobs'].values():
                job['status'] = 'completed'
        return tid

    def _project_roots(self):
        with self.bridge.LOCK:
            return {(p['provider'], p['root']) for p in self.bridge.snapshot()['projects']}

    def test_refresh_drops_threads_whose_project_folder_was_deleted(self):
        b = self.bridge
        b.MULTI = True
        deleted = Path(self.tmp.name) / 'deleted_project'
        rollout = Path(self.tmp.name) / 'rollout.jsonl'
        rollout.write_text('')  # the Codex session file itself is still there
        self._imported_thread('codex-old', 'codex', deleted, rollout)
        bridge_tid = self._finished_bridge_thread()
        b.STATE['threads'][bridge_tid]['cwd'] = str(deleted)
        with patch.object(b.native_sessions, 'discover', return_value=[]):
            b.refresh_native()
        self.assertNotIn('codex-old', b.STATE['threads'])
        self.assertNotIn(bridge_tid, b.STATE['threads'])
        self.assertFalse({('codex', str(deleted)), ('claude', str(deleted))} & self._project_roots())

    def test_refresh_drops_imported_threads_whose_session_file_was_deleted(self):
        b = self.bridge
        b.MULTI = True
        self._imported_thread('claude-old', 'claude', b.ROOT, Path(self.tmp.name) / 'deleted.jsonl')
        with patch.object(b.native_sessions, 'discover', return_value=[]):
            b.refresh_native()
        self.assertNotIn('claude-old', b.STATE['threads'])

    def test_refresh_keeps_threads_that_discovery_missed_while_their_files_remain(self):
        # A discovery pass can come back short (a locked SQLite store, a read error);
        # only positive evidence that the session or its folder is gone may drop a thread.
        b = self.bridge
        b.MULTI = True
        session = Path(self.tmp.name) / 'kept.jsonl'
        session.write_text('')
        self._imported_thread('claude-kept', 'claude', b.ROOT, session)
        with patch.object(b.native_sessions, 'discover', return_value=[]):
            b.refresh_native()
        self.assertIn('claude-kept', b.STATE['threads'])

    def test_refresh_keeps_bridge_created_thread_whose_session_file_is_gone(self):
        # The bridge stores the messages of chats it started, so they stay readable.
        b = self.bridge
        b.MULTI = True
        tid = self._finished_bridge_thread()
        b.STATE['threads'][tid]['native_path'] = str(Path(self.tmp.name) / 'deleted.jsonl')
        with patch.object(b.native_sessions, 'discover', return_value=[]):
            b.refresh_native()
        self.assertIn(tid, b.STATE['threads'])

    def test_refresh_keeps_thread_with_a_waiting_job_even_if_its_folder_was_deleted(self):
        b = self.bridge
        b.MULTI = True
        tid = self.submit()['thread_id']
        b.STATE['threads'][tid]['cwd'] = str(Path(self.tmp.name) / 'deleted_project')
        with patch.object(b.native_sessions, 'discover', return_value=[]):
            b.refresh_native()
        self.assertIn(tid, b.STATE['threads'])

    def _start_sse_reader(self, port, thread_id):
        events = []
        ready = threading.Event()
        stop = threading.Event()
        def read_sse():
            req = urllib.request.Request(f'http://127.0.0.1:{port}/events?thread={thread_id}',
                                         headers={'X-Voiceide-Bridge-Token': 'test-token'})
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    kind = None
                    for raw in resp:
                        if stop.is_set():
                            break
                        line = raw.decode('utf-8').rstrip('\r\n')
                        if line.startswith('event: '):
                            kind = line[7:]
                        elif line.startswith('data: '):
                            payload = json.loads(line[6:])
                            events.append((kind, payload))
                            if kind == 'ready':
                                ready.set()
            except OSError:
                pass
        thread = threading.Thread(target=read_sse, daemon=True)
        thread.start()
        self.assertTrue(ready.wait(3), 'SSE reader did not become ready')
        return events, stop, thread

    def test_gemini_streams_deltas_over_sse_and_history_overlay(self):
        b = self.bridge
        b.GEMINI = True
        b.CONFIG['gemini'] = 'agy'
        with b.LOCK:
            new = b.submit(None, {'text': 'hello', 'confirmed': True}, {'provider': 'gemini', 'root': str(b.ROOT)})
            other = b.submit(None, {'text': 'other', 'confirmed': True}, {'provider': 'gemini', 'root': str(b.ROOT)})
        tid = new['thread_id']
        server = ThreadingHTTPServer(('127.0.0.1', 0), b.Handler)
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
        events, stop, sse_thread = self._start_sse_reader(server.server_port, tid)
        other_events, other_stop, other_thread = self._start_sse_reader(server.server_port, other['thread_id'])
        first_chunk_sent = threading.Event()
        allow_finish = threading.Event()
        try:
            def fake_stdout():
                yield json.dumps({'event': 'init', 'conversation_id': 'gem-1'}) + '\n'
                yield json.dumps({'event': 'step_update', 'step_update': {
                    'step_index': 2, 'state': 'ACTIVE', 'step_type': 'agent_response', 'text_delta': 'Hello '}}) + '\n'
                first_chunk_sent.set()
                allow_finish.wait(5)
                yield json.dumps({'event': 'step_update', 'step_update': {
                    'step_index': 2, 'state': 'DONE', 'step_type': 'agent_response', 'text_delta': 'world\n'}}) + '\n'
                yield json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'Hello world\n'}}) + '\n'
            def process(*args, **kwargs):
                class Process:
                    stdin = io.StringIO()
                    stdout = fake_stdout()
                    def wait(self, timeout=None): return 0
                return Process()
            with patch.object(b.subprocess, 'Popen', side_effect=process):
                runner = threading.Thread(target=b.execute, args=(b.STATE['jobs'][new['job_id']],))
                runner.start()
                self.assertTrue(first_chunk_sent.wait(3))
                # Wait briefly for delta to arrive on SSE while process is still mid-turn.
                deadline = threading.Event()
                for _ in range(40):
                    if any(k == 'stream' and p.get('op') == 'delta' for k, p in events):
                        break
                    deadline.wait(0.05)
                deltas = [p['delta'] for k, p in events if k == 'stream' and p.get('op') == 'delta']
                self.assertEqual(''.join(deltas), 'Hello ')
                # Live /threads/<id> overlay includes the in-progress streaming message.
                req = urllib.request.Request(f'http://127.0.0.1:{server.server_port}/threads/{tid}',
                                             headers={'X-Voiceide-Bridge-Token': 'test-token'})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    mid = json.load(resp)['messages']
                self.assertTrue(any(m.get('streaming') and m['text'] == 'Hello ' for m in mid))
                # A newly connecting SSE client gets an immediate snapshot catchup.
                snap_events, snap_stop, snap_thread = self._start_sse_reader(server.server_port, tid)
                for _ in range(20):
                    if any(k == 'stream' and p.get('op') == 'snapshot' for k, p in snap_events):
                        break
                    deadline.wait(0.05)
                snap_stop.set()
                self.assertTrue(any(k == 'stream' and p.get('op') == 'snapshot' and p['messages'][0]['text'] == 'Hello '
                                    for k, p in snap_events))
                allow_finish.set()
                runner.join(5)
            # Another thread's SSE subscriber must never receive this thread's stream events.
            self.assertFalse(any(k == 'stream' for k, _ in other_events))
            assistants = [m for m in b.STATE['threads'][tid]['messages'] if m['role'] == 'assistant']
            self.assertEqual(len(assistants), 1)
            self.assertEqual(assistants[0]['text'], 'Hello world')
            self.assertEqual(assistants[0]['phase'], 'final_answer')
        finally:
            allow_finish.set()
            stop.set()
            other_stop.set()
            server.shutdown()
            server.server_close()
            serving.join(5)

    def test_claude_streams_partial_text_deltas_and_reconciles_uuid(self):
        b = self.bridge
        new = self.submit()
        tid = new['thread_id']
        subscriber = b.subscribe_events(tid)
        def process(*args, **kwargs):
            class Process:
                stdin = io.StringIO()
                stdout = io.StringIO('\n'.join(json.dumps(e) for e in [
                    {'type': 'system', 'subtype': 'init'},
                    {'type': 'stream_event', 'event': {'type': 'message_start'}},
                    {'type': 'stream_event', 'event': {'type': 'content_block_start', 'content_block': {'type': 'text'}}},
                    {'type': 'stream_event', 'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'Hi '}}},
                    {'type': 'stream_event', 'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'there'}}},
                    {'type': 'assistant', 'uuid': 'claude-msg-uuid', 'message': {'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': 'Hi there'}]}},
                    {'type': 'result', 'result': 'Hi there', 'is_error': False},
                ]))
                def wait(self, timeout=None): return 0
            return Process()
        try:
            with patch.object(b.subprocess, 'Popen', side_effect=process) as run:
                b.execute(b.STATE['jobs'][new['job_id']])
                self.assertIn('--include-partial-messages', run.call_args.args[0])
            received = subscriber.drain(0.1)
            stream_events = [p for k, p in received if k == 'stream']
            self.assertEqual(''.join(p['delta'] for p in stream_events if p.get('op') == 'delta'), 'Hi there')
            done_events = [p for p in stream_events if p.get('op') == 'done']
            self.assertEqual(len(done_events), 1)
            self.assertEqual(done_events[0]['final_id'], 'claude-msg-uuid')
            assistants = [m for m in b.STATE['threads'][tid]['messages'] if m['role'] == 'assistant']
            self.assertEqual(len(assistants), 1)
            self.assertEqual(assistants[0]['id'], 'claude-msg-uuid')
            self.assertEqual(assistants[0]['phase'], 'final_answer')
        finally:
            b.unsubscribe_events(subscriber)

    def test_codex_app_server_streams_deltas_and_resumes(self):
        b = self.bridge
        b.MULTI = True
        with b.LOCK:
            new = b.submit(None, {'text': 'first', 'confirmed': True}, {'provider': 'codex', 'root': str(b.ROOT)})
        tid = new['thread_id']
        subscriber = b.subscribe_events(tid)
        rpc_methods = []
        class FakeCodexProcess:
            def __init__(self):
                self.lines = []
                self.closed = False
                self._out_q = __import__('queue').Queue()
                self.stdin = self
                self.stdout = self._iter_out()
            def write(self, data):
                for raw in data.splitlines():
                    if not raw.strip():
                        continue
                    msg = json.loads(raw)
                    method = msg.get('method')
                    rpc_methods.append(method)
                    if method == 'initialize':
                        self._out_q.put(json.dumps({'id': 1, 'result': {}}))
                    elif method in ('thread/start', 'thread/resume'):
                        self._out_q.put(json.dumps({'id': 2, 'result': {'thread': {'id': 'codex-native-1'}}}))
                    elif method == 'turn/start':
                        self._out_q.put(json.dumps({'id': 3, 'result': {'turn': {'id': 'turn-1'}}}))
                        self._out_q.put(json.dumps({'method': 'item/agentMessage/delta', 'params': {'itemId': 'm1', 'delta': 'Rain '}}))
                        self._out_q.put(json.dumps({'method': 'item/agentMessage/delta', 'params': {'itemId': 'm1', 'delta': 'falls'}}))
                        self._out_q.put(json.dumps({'method': 'item/completed', 'params': {'item': {'id': 'm1', 'type': 'agentMessage', 'text': 'Rain falls', 'phase': 'final_answer'}}}))
                        self._out_q.put(json.dumps({'method': 'turn/completed', 'params': {'turn': {'id': 'turn-1', 'status': 'completed'}}}))
                        self._out_q.put(None)
            def flush(self): pass
            def close(self): self.closed = True
            def _iter_out(self):
                while True:
                    item = self._out_q.get(timeout=5)
                    if item is None:
                        break
                    yield item + '\n'
            def wait(self, timeout=None): return 0
            def poll(self): return 0 if self.closed else None
        try:
            with patch.object(b.native_sessions, 'codex_binary', return_value='codex'), \
                 patch.object(b.subprocess, 'Popen', side_effect=lambda *a, **kw: FakeCodexProcess()) as run:
                b.execute(b.STATE['jobs'][new['job_id']])
                self.assertEqual(run.call_args.args[0], ['codex', 'app-server', '--stdio'])
                again = self.submit(tid)
                b.execute(b.STATE['jobs'][again['job_id']])
            self.assertIn('thread/start', rpc_methods)
            self.assertIn('thread/resume', rpc_methods)
            received = subscriber.drain(0.1)
            deltas = [p['delta'] for k, p in received if k == 'stream' and p.get('op') == 'delta']
            self.assertEqual(''.join(deltas), 'Rain fallsRain falls')
            assistants = [m for m in b.STATE['threads'][tid]['messages'] if m['role'] == 'assistant']
            self.assertEqual(len(assistants), 2)
            self.assertEqual(assistants[-1]['text'], 'Rain falls')
            self.assertEqual(b.STATE['threads'][tid]['native_id'], 'codex-native-1')
        finally:
            b.unsubscribe_events(subscriber)

    def test_a_worker_survives_an_error_outside_the_task_and_fails_that_task(self):
        b = self.bridge
        first, second = self.submit(text='one'), self.submit(text='two')
        real_save, saves = b.save, []
        def save(*args, **kwargs):
            saves.append(1)
            if len(saves) in (1, 3):  # claiming the first task, then the save that starts it: the disk is full
                raise OSError(28, 'No space left on device')
            return real_save(*args, **kwargs)
        class Stop(BaseException):
            pass
        started = []
        def popen(command, **kwargs):
            started.append(command)
            raise Stop()  # ends the worker once it has gone on to the second task
        with patch.object(b, 'save', side_effect=save), patch.object(b.subprocess, 'Popen', side_effect=popen), \
             patch.object(threading, 'excepthook', lambda args: None):
            worker = threading.Thread(target=b.worker, daemon=True)
            worker.start()
            worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertEqual(b.STATE['jobs'][first['job_id']]['status'], 'failed')
        self.assertTrue(b.STATE['jobs'][first['job_id']]['error'])
        self.assertNotIn(first['job_id'], b.RUNNING)
        self.assertEqual(len(started), 1, 'the worker went on to the next task')
        self.assertIn('started_at', b.STATE['jobs'][second['job_id']])

    def test_claim_job_serializes_same_thread_and_runs_distinct_threads_concurrently(self):
        b = self.bridge
        first = self.submit()
        second = self.submit()
        queued_same = self.submit(first['thread_id'], mode='queue')
        with b.LOCK:
            c1 = b.claim_job()
            c2 = b.claim_job()
            c3 = b.claim_job()
            snap = b.snapshot()
        self.assertEqual({c1['id'], c2['id']}, {first['job_id'], second['job_id']})
        self.assertIsNone(c3, 'same-thread queued job must wait while thread is already running')
        by_id = {t['id']: t for t in snap['projects'][0]['threads']}
        self.assertEqual(by_id[first['thread_id']]['runtime_phase'], 'running')
        self.assertEqual(by_id[first['thread_id']]['queued_count'], 1)
        with b.LOCK:
            b.STATE['jobs'][first['job_id']]['status'] = 'completed'
            c4 = b.claim_job()
        self.assertEqual(c4['id'], queued_same['job_id'])

    def test_codex_server_request_replies_with_error_without_hanging(self):
        b = self.bridge
        b.MULTI = True
        with b.LOCK:
            new = b.submit(None, {'text': 'run', 'confirmed': True}, {'provider': 'codex', 'root': str(b.ROOT)})
        sent_messages = []
        class FakeCodexWithServerReq:
            def __init__(self):
                self._out_q = __import__('queue').Queue()
                self.stdin = self
                self.stdout = self._iter_out()
                self.stderr = io.StringIO('')
                self.closed = False
            def write(self, data):
                for raw in data.splitlines():
                    if not raw.strip():
                        continue
                    msg = json.loads(raw)
                    sent_messages.append(msg)
                    method = msg.get('method')
                    if method == 'initialize':
                        self._out_q.put(json.dumps({'id': 1, 'result': {}}))
                    elif method == 'thread/start':
                        self._out_q.put(json.dumps({'id': 2, 'result': {'thread': {'id': 'codex-2'}}}))
                    elif method == 'turn/start':
                        self._out_q.put(json.dumps({'id': 3, 'result': {'turn': {'id': 't1'}}}))
                        # A server-to-client request the web cannot answer, which would deadlock if unhandled.
                        self._out_q.put(json.dumps({'id': 99, 'method': 'item/tool/requestUserInput', 'params': {}}))
                    elif msg.get('id') == 99 and 'error' in msg:
                        self._out_q.put(json.dumps({'method': 'item/completed', 'params': {'item': {'id': 'm1', 'type': 'agentMessage', 'text': 'Recovered', 'phase': 'final_answer'}}}))
                        self._out_q.put(json.dumps({'method': 'turn/completed', 'params': {'turn': {'id': 't1', 'status': 'completed'}}}))
                        self._out_q.put(None)
            def flush(self): pass
            def close(self): self.closed = True
            def _iter_out(self):
                while True:
                    item = self._out_q.get(timeout=5)
                    if item is None:
                        break
                    yield item + '\n'
            def wait(self, timeout=None): return 0
            def poll(self): return 0 if self.closed else None
        with patch.object(b.native_sessions, 'codex_binary', return_value='codex'), \
             patch.object(b.subprocess, 'Popen', side_effect=lambda *a, **kw: FakeCodexWithServerReq()):
            b.execute(b.STATE['jobs'][new['job_id']])
        self.assertEqual(b.STATE['jobs'][new['job_id']]['status'], 'completed')
        self.assertTrue(any(m.get('id') == 99 and m.get('error', {}).get('code') == -32601 for m in sent_messages))

    def _blocking_process(self, signals, ends_on=(15,)):
        """A CLI process that prints nothing until one of the signals in ends_on reaches it."""
        import queue as queue_module
        out = queue_module.Queue()
        class Process:
            pid = 2 ** 22 + 1  # no such process (pid_max is 2 ** 22)
            stdin = io.StringIO()
            stderr = io.StringIO('')
            returncode = None
            def __init__(self): self.stdout = iter(out.get, None)
            def wait(self, timeout=None): return self.returncode or 0
            def poll(self): return self.returncode
        process = Process()
        def killpg(pid, sig):
            signals.append(sig)
            if sig in ends_on and process.returncode is None:
                process.returncode = -sig
                out.put(None)
        return process, killpg

    def _run_in_thread(self, job):
        worker = threading.Thread(target=self.bridge.execute, args=(job,), daemon=True)
        worker.start()
        for _ in range(200):
            if job['id'] in self.bridge.RUNNING:
                break
            time.sleep(0.01)
        self.assertIn(job['id'], self.bridge.RUNNING)
        return worker

    def test_stop_ends_the_running_task_and_hands_back_queued_messages(self):
        b = self.bridge
        first = self.submit(text='first')
        tid = first['thread_id']
        with b.LOCK:
            job = b.claim_job()
        self.submit(tid, text='second', mode='queue')
        self.submit(tid, text='third', mode='queue')
        signals = []
        process, killpg = self._blocking_process(signals)
        with patch.object(b.subprocess, 'Popen', return_value=process), patch.object(b.os, 'killpg', side_effect=killpg):
            worker = self._run_in_thread(job)
            self.assertEqual(b.stop_thread(tid), {'stopped': first['job_id'], 'cancelled': ['second', 'third']})
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(signals[0], b.signal.SIGTERM)
        self.assertEqual(job['status'], 'cancelled')
        self.assertEqual([j['status'] for j in b.STATE['jobs'].values() if j['thread_id'] == tid], ['cancelled'] * 3)
        with b.LOCK:
            self.assertIsNone(b.claim_job(), 'cancelled messages never run')
        last = b.STATE['threads'][tid]['messages'][-1]
        self.assertEqual((last['role'], last['phase'], last['text']), ('system', 'turn_interrupted', '已停止'))
        self.assertNotIn(job['id'], b.RUNNING)
        # Nothing left to stop: the call succeeds and stops nothing.
        self.assertEqual(b.stop_thread(tid), {'stopped': None, 'cancelled': []})
        self.assertIsNone(b.stop_thread('00000000-0000-4000-8000-000000000999'))

    def test_stop_kills_a_task_that_ignores_the_first_signal(self):
        b = self.bridge
        new = self.submit()
        with b.LOCK:
            job = b.claim_job()
        signals, killed, searched = [], [], []
        process, killpg = self._blocking_process(signals, ends_on=(b.signal.SIGKILL,))
        def descendants(pid):
            searched.append(pid)
            signals.append('descendants found')
            return [5001, 5002]  # commands that left the task's process group
        def kill(pid, sig):
            killed.append((pid, sig))
            signals.append('descendant killed')
        with patch.object(b.subprocess, 'Popen', return_value=process), patch.object(b.os, 'killpg', side_effect=killpg), \
             patch.object(b, 'descendants', side_effect=descendants), patch.object(b.os, 'kill', side_effect=kill), \
             patch.object(b, 'STOP_GRACE', 0.05):
            worker = self._run_in_thread(job)
            b.stop_thread(new['thread_id'])
            worker.join(5)
        self.assertEqual(signals[:5], [b.signal.SIGTERM, 'descendants found', 'descendant killed', 'descendant killed', b.signal.SIGKILL])
        self.assertEqual(searched, [process.pid])
        self.assertEqual(killed, [(5001, b.signal.SIGKILL), (5002, b.signal.SIGKILL)])
        self.assertEqual(job['status'], 'cancelled')

    def test_forced_stop_reaches_commands_that_left_the_process_group(self):
        # agy runs each command in a session of its own. When agy hangs and is killed, a command that ignores
        # the hangup must not survive it. Only processes this test starts are signalled.
        import subprocess
        import sys
        b = self.bridge
        marker = 'workanywhere-test-' + os.urandom(8).hex()
        command = 'import signal, time; signal.signal(signal.SIGHUP, signal.SIG_IGN); signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'
        agent_code = ('import signal, subprocess, sys, time\n'
                      'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'  # a hung agent: only SIGKILL ends it
                      f'child = subprocess.Popen([sys.executable, "-c", {command!r}, sys.argv[1]], start_new_session=True)\n'
                      'print(child.pid, flush=True)\n'
                      'time.sleep(60)\n')
        agent = subprocess.Popen([sys.executable, '-c', agent_code, marker], stdout=subprocess.PIPE, text=True, start_new_session=True)
        def running(pid):
            # A killed process stays a zombie until its new parent reaps it.
            try:
                return Path(f'/proc/{pid}/stat').read_bytes().rsplit(b')', 1)[1].split()[0] != b'Z'
            except OSError:
                return False
        command_pid = None
        try:
            command_pid = int(agent.stdout.readline())
            self.assertNotEqual(os.getpgid(command_pid), agent.pid)
            with patch.object(b, 'STOP_GRACE', 0.05):
                b.interrupt_job({'process': agent, 'interrupt': None})
                agent.wait(5)
            for _ in range(100):
                if not running(command_pid):
                    break
                time.sleep(0.05)
            self.assertFalse(running(command_pid), 'the command outlived the killed agent')
        finally:
            if agent.poll() is None:
                agent.kill()
                agent.wait(5)
            agent.stdout.close()
            try:  # only our own command, which carries the marker, never a process that took over its pid
                if command_pid and marker.encode() in Path(f'/proc/{command_pid}/cmdline').read_bytes():
                    os.kill(command_pid, 9)
            except OSError:
                pass

    def test_descendants_are_the_whole_tree_below_a_process(self):
        import subprocess
        import sys
        b = self.bridge
        code = ('import subprocess, sys, time\n'
                'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])\n'
                'print(child.pid, flush=True)\n'
                'time.sleep(60)\n')
        parent = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE, text=True, start_new_session=True)
        try:
            grandchild = int(parent.stdout.readline())
            self.assertEqual(b.descendants(parent.pid), [grandchild])
            self.assertIn(grandchild, b.descendants(os.getpid()), 'children of children count too')
            self.assertEqual(b.descendants(grandchild), [])
        finally:
            os.killpg(parent.pid, 9)  # the group this test started: the parent and its child
            parent.wait(5)
            parent.stdout.close()

    def test_stop_never_signals_a_pid_that_means_every_process(self):
        # os.killpg(1, …) is kill(-1, …), which reaches every process of the account; a MagicMock pid reads as 1.
        from unittest.mock import MagicMock
        b = self.bridge
        for pid in (MagicMock(), 1, 0):
            with patch.object(b.os, 'killpg') as killpg, patch.object(b, 'STOP_GRACE', 0.01):
                b.interrupt_job({'process': MagicMock(pid=pid), 'interrupt': None})
                time.sleep(0.05)
            killpg.assert_not_called()

    def test_ending_a_turn_never_signals_a_pid_that_means_every_process(self):
        # A CLI still running when its turn ends gets SIGTERM; killpg(0) is the bridge's own group, killpg(1) everything.
        from unittest.mock import MagicMock
        b = self.bridge
        for pid in (MagicMock(), 1, 0):
            new = self.submit()
            class Process:
                def __init__(self):
                    self.pid, self.stdin, self.stdout, self.stderr = pid, io.StringIO(), io.StringIO(''), io.StringIO('')
                def wait(self): return 1
                def poll(self): return None  # still running
                def terminate(self): pass
            with patch.object(b.subprocess, 'Popen', return_value=Process()), patch.object(b.os, 'killpg') as killpg:
                b.execute(b.STATE['jobs'][new['job_id']])
            killpg.assert_not_called()
            self.assertEqual(b.STATE['jobs'][new['job_id']]['status'], 'failed')

    def test_stop_interrupts_a_codex_turn_like_the_official_client(self):
        b = self.bridge
        b.MULTI = True
        with b.LOCK:
            new = b.submit(None, {'text': 'long job', 'confirmed': True}, {'provider': 'codex', 'root': str(b.ROOT)})
            job = b.claim_job()
        import queue as queue_module
        out, sent = queue_module.Queue(), []
        class FakeCodex:
            pid = 2 ** 22 + 1  # no such process (pid_max is 2 ** 22)
            stderr = io.StringIO('')
            def __init__(self): self.stdin, self.stdout, self.done = self, iter(out.get, None), False
            def write(self, data):
                for raw in data.splitlines():
                    msg = json.loads(raw); sent.append(msg)
                    method = msg.get('method')
                    if method == 'initialize': out.put(json.dumps({'id': 1, 'result': {}}))
                    elif method == 'thread/start': out.put(json.dumps({'id': 2, 'result': {'thread': {'id': 'codex-t'}}}))
                    elif method == 'turn/start': out.put(json.dumps({'id': 3, 'result': {'turn': {'id': 'turn-9'}}}))
                    elif method == 'turn/interrupt':
                        out.put(json.dumps({'id': msg['id'], 'result': {}}))
                        out.put(json.dumps({'method': 'turn/completed', 'params': {'turn': {'id': 'turn-9', 'status': 'interrupted'}}}))
                        out.put(None)
            def flush(self): pass
            def close(self): self.done = True
            def wait(self, timeout=None): return 0
            def poll(self): return 0 if self.done else None
        signals = []
        with patch.object(b.native_sessions, 'codex_binary', return_value='codex'), \
             patch.object(b.subprocess, 'Popen', return_value=FakeCodex()), \
             patch.object(b.os, 'killpg', side_effect=lambda pid, sig: signals.append(sig)):
            worker = self._run_in_thread(job)
            for _ in range(200):
                if b.RUNNING.get(job['id'], {}).get('interrupt'):
                    break
                time.sleep(0.01)
            b.stop_thread(new['thread_id'])
            worker.join(5)
        interrupts = [m for m in sent if m.get('method') == 'turn/interrupt']
        self.assertEqual([m['params'] for m in interrupts], [{'threadId': 'codex-t', 'turnId': 'turn-9'}])
        self.assertNotIn(b.signal.SIGTERM, signals[:1], 'a Codex turn is interrupted, not killed')
        self.assertEqual(job['status'], 'cancelled')

    def _wait_for(self, condition, message='timed out'):
        for _ in range(500):
            if condition():
                return
            time.sleep(0.01)
        self.fail(message)

    def _live_claude(self):
        """A `claude -p` stand-in the test drives: it keeps what the bridge writes on its stdin and prints the events
        the test puts in its queue (None ends its output)."""
        import queue as queue_module
        out = queue_module.Queue()
        class Process:
            pid = 2 ** 22 + 1  # no such process (pid_max is 2 ** 22); the tests patch os.killpg and os.kill as well
            stderr = io.StringIO('')
            def __init__(self):
                self.stdin, self.written, self.closed, self.ended = self, [], False, False
                self.stdout = self._lines()
            def write(self, data):
                if self.closed:
                    raise ValueError('I/O operation on closed file')
                self.written.append(json.loads(data))
            def flush(self): pass
            def close(self): self.closed = True
            def _lines(self):
                for event in iter(out.get, None):
                    if isinstance(event, threading.Event):
                        event.set()  # all preceding events have been processed
                        continue
                    yield json.dumps(event) + '\n'
                self.ended = True
            def wait(self, timeout=None): return 0
            def poll(self): return 0 if self.ended else None
        return Process(), out

    def test_claude_background_tasks_keep_the_same_process_writable_after_a_result(self):
        b = self.bridge
        for silent in (False, True):
            with self.subTest(silent=silent):
                tid = self.submit(text='start background work')['thread_id']
                with b.LOCK:
                    job = b.claim_job()
                process, out = self._live_claude()
                with patch.object(b.subprocess, 'Popen', return_value=process), patch.object(b, 'CLAUDE_BACKGROUND_IDLE_WAIT', 0.15):
                    worker = self._run_in_thread(job)
                    try:
                        self._wait_for(lambda: b.RUNNING.get(job['id'], {}).get('steer'))
                        out.put({'type':'system','subtype':'background_tasks_changed','tasks':[{'task_id':'bg1'},{'task_id':'bg2'}]})
                        out.put({'type':'result','result':'launched','is_error':False})
                        out.put({'type':'system','subtype':'task_notification','task_id':'bg1','status':'completed'})
                        barrier = threading.Event()
                        out.put(barrier)
                        self.assertTrue(barrier.wait(2))
                        self.assertFalse(process.closed)
                        result = self.submit(tid, text='change the background task', mode='insert')
                        self.assertEqual((result['status'], result['job_id']), ('steered', job['id']))
                        self.assertEqual(process.written[-1]['message']['content'], 'change the background task')
                        out.put({'type':'result','result':'received change','is_error':False})
                        out.put({'type':'system','subtype':'background_tasks_changed','tasks':[]})
                        if not silent:
                            out.put({'type':'system','subtype':'status','status':'requesting'})
                            barrier = threading.Event()
                            out.put(barrier)
                            self.assertTrue(barrier.wait(2))
                            time.sleep(0.25)
                            self.assertFalse(process.closed, 'the background notification is still being answered')
                            out.put({'type':'result','result':'finished','is_error':False})
                        self._wait_for(lambda: process.closed, 'input stayed open after the last background task')
                    finally:
                        out.put(None)
                        worker.join(3)
                self.assertEqual(job['status'], 'completed')

    def test_a_message_sent_while_claude_works_goes_into_its_turn(self):
        b = self.bridge
        tid = self.submit(text='Run sleep 4 three times')['thread_id']
        with b.LOCK:
            job = b.claim_job()
        process, out = self._live_claude()
        signals = []
        with patch.object(b.subprocess, 'Popen', return_value=process) as run, \
             patch.object(b.os, 'killpg', side_effect=lambda pid, sig: signals.append(sig)), \
             patch.object(b.os, 'kill', side_effect=lambda pid, sig: signals.append(sig)):
            worker = self._run_in_thread(job)
            self._wait_for(lambda: b.RUNNING.get(job['id'], {}).get('steer'))
            command = run.call_args.args[0]
            self.assertEqual(command[command.index('--input-format') + 1], 'stream-json')
            self.assertIn('--replay-user-messages', command)
            self.assertEqual(process.written, [{'type': 'user', 'message': {'role': 'user', 'content': 'Run sleep 4 three times'}}])
            out.put({'type': 'system', 'subtype': 'init'})
            out.put({'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 't1', 'name': 'Bash', 'input': {'command': 'sleep 4'}}]}})
            steered = self.submit(tid, text='Also say BANANA', mode='steer')
            self.assertEqual((steered['status'], steered['job_id']), ('steered', job['id']))
            self.assertNotIn('_confirm', steered)  # Claude reads it from stdin: there is no answer to wait for
            self.assertEqual(process.written[-1], {'type': 'user', 'message': {'role': 'user', 'content': 'Also say BANANA'},
                                                   'uuid': steered['message_id']})
            self.assertGreater(b.STATE['threads'][tid]['messages'][-1]['timestamp'], 0)
            self.assertEqual({k: v for k, v in b.STATE['threads'][tid]['messages'][-1].items() if k != 'timestamp'}, {'id': steered['message_id'], 'role': 'user', 'text': 'Also say BANANA'})
            # Claude echoes the message when its turn takes it, at its next step.
            out.put({'type': 'user', 'isReplay': True, 'uuid': steered['message_id'],
                     'message': {'role': 'user', 'content': 'Also say BANANA'}})
            out.put({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 't1', 'content': ''}]}})
            out.put({'type': 'assistant', 'message': {'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': 'done BANANA'}]}})
            out.put({'type': 'result', 'result': 'done BANANA', 'is_error': False})
            self._wait_for(lambda: process.closed, 'stdin stayed open after the result: Claude would wait for more input')
            self.assertTrue(job['steers'][0].get('delivered'))
            # Once its turn is over Claude reads nothing more: a message sent now waits for the next turn, and says so.
            late = self.submit(tid, text='Then commit', mode='steer')
            self.assertEqual((late['status'], late.get('steer')), ('waiting', 'queued'))
            out.put(None)
            worker.join(5)
        self.assertEqual(job['status'], 'completed')
        self.assertEqual(signals, [], 'a finished run is never signalled')
        messages = b.STATE['threads'][tid]['messages']
        self.assertEqual([(m['role'], m['text']) for m in messages if m['role'] in ('user', 'assistant')],
                         [('user', 'Run sleep 4 three times'), ('user', 'Also say BANANA'), ('assistant', 'done BANANA')])
        self.assertEqual(messages[-1]['phase'], 'turn_completed')
        self.assertEqual((b.STATE['jobs'][late['job_id']]['status'], b.STATE['jobs'][late['job_id']]['input_text']), ('waiting', 'Then commit'))

    def test_stopping_gives_back_a_message_the_turn_has_not_taken_yet(self):
        b = self.bridge
        tid = self.submit(text='Long job')['thread_id']
        with b.LOCK:
            job = b.claim_job()
        process, out = self._live_claude()
        signals = []
        def killpg(pid, sig):
            signals.append((pid, sig))
            out.put(None)  # the stand-in ends on the first signal
        with patch.object(b.subprocess, 'Popen', return_value=process), patch.object(b.os, 'killpg', side_effect=killpg), \
             patch.object(b.os, 'kill', side_effect=lambda pid, sig: signals.append((pid, sig))):
            worker = self._run_in_thread(job)
            self._wait_for(lambda: b.RUNNING.get(job['id'], {}).get('steer'))
            steered = self.submit(tid, text='Also this', mode='steer')
            self.submit(tid, text='Afterwards', mode='queue')
            stopped = b.stop_thread(tid)
            worker.join(5)
        # Like queued messages, it goes back into the box, in the order it was sent; the page takes its bubble away.
        self.assertEqual(stopped['cancelled'], ['Also this', 'Afterwards'])
        self.assertEqual(stopped['withdrawn'], [steered['message_id']])
        self.assertEqual(signals[0], (2 ** 22 + 1, b.signal.SIGTERM))
        self.assertEqual(job['status'], 'cancelled')
        self.assertNotIn('Also this', [m['text'] for m in b.STATE['threads'][tid]['messages']])
        self.assertFalse(any(j['status'] == 'waiting' for j in b.STATE['jobs'].values()))
        self.assertEqual(self.submit(tid, text='later', mode='steer')['status'], 'waiting', 'a stopped turn takes nothing more')

    def test_a_message_a_failed_claude_turn_never_took_runs_next(self):
        b = self.bridge
        tid = self.submit(text='Long job')['thread_id']
        with b.LOCK:
            job = b.claim_job()
        process, out = self._live_claude()
        with patch.object(b.subprocess, 'Popen', return_value=process), patch.object(b.os, 'killpg'), patch.object(b.os, 'kill'):
            worker = self._run_in_thread(job)
            self._wait_for(lambda: b.RUNNING.get(job['id'], {}).get('steer'))
            self.submit(tid, text='Also this', mode='steer', model='haiku')
            out.put({'type': 'result', 'is_error': True, 'result': 'API Error: overloaded'})
            out.put(None)
            worker.join(5)
        self.assertEqual(job['status'], 'failed')
        waiting = [j for j in b.STATE['jobs'].values() if j['status'] == 'waiting']
        self.assertEqual([(j['input_text'], j['model']) for j in waiting], [('Also this', 'haiku')])
        self.assertNotIn('Also this', [m['text'] for m in b.STATE['threads'][tid]['messages']])
        with b.LOCK:
            self.assertEqual(b.claim_job()['id'], waiting[0]['id'])

    def _bridge_server(self):
        """Serve the bridge's routes for this test; returns request(path, body=None, timeout) -> (status, JSON)."""
        server = ThreadingHTTPServer(('127.0.0.1', 0), self.bridge.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        def request(path, body=None, timeout=10):
            headers = {'X-Voiceide-Bridge-Token': 'test-token', **({'Content-Type': 'application/json'} if body is not None else {})}
            req = urllib.request.Request(f'http://127.0.0.1:{server.server_port}{path}', headers=headers,
                                         data=None if body is None else json.dumps(body).encode())
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return response.status, json.loads(response.read())
        return request

    def _blocked_steer_write(self, process, write, marker):
        """Make the stand-in's stdin block on the write that carries marker, until the returned release is set."""
        writing, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def blocked(data):
            if marker in data:
                writing.set()
                release.wait(10)
            return write(data)
        process.write = blocked  # the stand-ins are their own stdin
        return writing, release

    def _assert_other_requests_go_on(self, request, writing, release, tid):
        answers = []
        poster = threading.Thread(target=lambda: answers.append(request(
            f'/threads/{tid}/turns', {'text': 'Also say BANANA', 'confirmed': True, 'mode': 'steer'})), daemon=True)
        poster.start()
        self.assertTrue(writing.wait(5))
        try:
            code, projects = request('/projects', timeout=2)
        except OSError:
            self.fail('a CLI that does not read its stdin held up the whole bridge')
        finally:
            release.set()
            poster.join(10)
        self.assertEqual(code, 200)
        self.assertEqual(answers[0][1]['status'], 'steered')
        return answers[0][1]

    def test_a_claude_turn_that_does_not_read_a_steered_message_holds_up_nothing_else(self):
        b = self.bridge
        tid = self.submit(text='Long job')['thread_id']
        with b.LOCK:
            job = b.claim_job()
        process, out = self._live_claude()
        writing, release = self._blocked_steer_write(process, process.write, 'Also say BANANA')
        request = self._bridge_server()
        with patch.object(b.subprocess, 'Popen', return_value=process), patch.object(b.os, 'killpg'), patch.object(b.os, 'kill'):
            worker = self._run_in_thread(job)
            self._wait_for(lambda: b.RUNNING.get(job['id'], {}).get('steer'))
            steered = self._assert_other_requests_go_on(request, writing, release, tid)
            self.assertEqual(process.written[-1]['uuid'], steered['message_id'])
            out.put({'type': 'result', 'result': 'done', 'is_error': False})
            out.put(None)
            worker.join(5)
        self.assertEqual(job['status'], 'completed')
        self.assertTrue(job['steers'][0]['delivered'])

    def test_a_codex_turn_that_does_not_read_a_steered_message_holds_up_nothing_else(self):
        b = self.bridge
        tid, job = self._codex_job()
        process, out, sent = self._live_codex(lambda request, out: out.put({'id': request['id'], 'result': {'turnId': 'turn-1'}}))
        writing, release = self._blocked_steer_write(process, process.write, 'turn/steer')
        request = self._bridge_server()
        with patch.object(b.native_sessions, 'codex_binary', return_value='codex'), \
             patch.object(b.subprocess, 'Popen', return_value=process), patch.object(b.os, 'killpg'), patch.object(b.os, 'kill'):
            worker = self._run_in_thread(job)
            self._wait_for(lambda: b.RUNNING.get(job['id'], {}).get('steer'))
            self._assert_other_requests_go_on(request, writing, release, tid)
            out.put({'method': 'turn/completed', 'params': {'threadId': 'codex-t', 'turn': {'id': 'turn-1', 'status': 'completed'}}})
            worker.join(5)
        self.assertEqual(job['status'], 'completed')

    def test_a_steered_message_claude_could_not_be_given_runs_next(self):
        b = self.bridge
        tid = self.submit(text='Long job')['thread_id']
        with b.LOCK:
            job = b.claim_job()
        process, out = self._live_claude()
        write = process.write
        def broken(data):
            if 'Also this' in data:
                raise BrokenPipeError(32, 'Broken pipe')
            return write(data)
        process.write = broken
        with patch.object(b.subprocess, 'Popen', return_value=process), patch.object(b.os, 'killpg'), patch.object(b.os, 'kill'):
            worker = self._run_in_thread(job)
            self._wait_for(lambda: b.RUNNING.get(job['id'], {}).get('steer'))
            answer = self.submit(tid, text='Also this', mode='steer')
            out.put({'type': 'result', 'result': 'done', 'is_error': False})
            out.put(None)
            worker.join(5)
        self.assertEqual((answer['status'], answer['steer']), ('waiting', 'queued'))
        self.assertEqual((b.STATE['jobs'][answer['job_id']]['status'], b.STATE['jobs'][answer['job_id']]['input_text']), ('waiting', 'Also this'))
        self.assertNotIn('Also this', [m['text'] for m in b.STATE['threads'][tid]['messages']])

    def test_a_steered_message_whose_turn_ends_before_it_is_written_runs_next(self):
        b = self.bridge
        tid = self.submit(text='Long job')['thread_id']
        with b.LOCK:
            job = b.claim_job()
        process, out = self._live_claude()
        with patch.object(b.subprocess, 'Popen', return_value=process), patch.object(b.os, 'killpg'), patch.object(b.os, 'kill'):
            worker = self._run_in_thread(job)
            self._wait_for(lambda: b.RUNNING.get(job['id'], {}).get('steer'))
            steer = b.RUNNING[job['id']]['steer']
            def late(text, message_id):
                # The turn ends (Claude's result, stdin closed, the task settled) between recording and writing.
                out.put({'type': 'result', 'result': 'done', 'is_error': False})
                out.put(None)
                worker.join(2)
                return steer(text, message_id)
            b.RUNNING[job['id']]['steer'] = late
            answer = self.submit(tid, text='Also this', mode='steer')
            worker.join(5)
        self.assertEqual(job['status'], 'completed')
        self.assertEqual((answer['status'], answer.get('steer')), ('waiting', 'queued'))
        self.assertEqual([j['input_text'] for j in b.STATE['jobs'].values() if j['status'] == 'waiting'], ['Also this'])
        self.assertNotIn('Also this', [m['text'] for m in b.STATE['threads'][tid]['messages']])

    def _live_codex(self, on_steer):
        """A `codex app-server` stand-in: it starts a turn (turn-1) and then prints what the test puts in its queue;
        on_steer(request, out) answers turn/steer."""
        import queue as queue_module
        out, sent = queue_module.Queue(), []
        class Process:
            pid = 2 ** 22 + 1  # no such process (pid_max is 2 ** 22); the tests patch os.killpg and os.kill as well
            stderr = io.StringIO('')
            def __init__(self):
                self.stdin, self.closed, self.ended = self, False, False
                self.stdout = self._lines()
            def write(self, data):
                for raw in data.splitlines():
                    msg = json.loads(raw)
                    sent.append(msg)
                    method = msg.get('method')
                    if method == 'initialize':
                        out.put({'id': 1, 'result': {}})
                    elif method in ('thread/start', 'thread/resume'):
                        out.put({'id': 2, 'result': {'thread': {'id': 'codex-t'}}})
                    elif method == 'turn/start':
                        out.put({'id': 3, 'result': {'turn': {'id': 'turn-1'}}})
                    elif method == 'turn/steer':
                        on_steer(msg, out)
            def flush(self): pass
            def close(self): self.closed = True
            def _lines(self):
                for event in iter(out.get, None):
                    yield json.dumps(event) + '\n'
                self.ended = True
            def wait(self, timeout=None): return 0
            def poll(self): return 0 if self.ended else None
        return Process(), out, sent

    def _codex_job(self):
        b = self.bridge
        b.MULTI = True
        with b.LOCK:
            new = b.submit(None, {'text': 'Run sleep 4 three times', 'confirmed': True}, {'provider': 'codex', 'root': str(b.ROOT)})
            job = b.claim_job()
        return new['thread_id'], job

    def _post_turn(self, tid, body):
        b = self.bridge
        server = ThreadingHTTPServer(('127.0.0.1', 0), b.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            req = urllib.request.Request(f'http://127.0.0.1:{server.server_port}/threads/{tid}/turns', data=json.dumps(body).encode(),
                                         headers={'X-Voiceide-Bridge-Token': 'test-token', 'Content-Type': 'application/json'})
            with urllib.request.urlopen(req, timeout=10) as response:
                return response.status, json.loads(response.read())
        finally:
            server.shutdown(); server.server_close()

    def test_a_message_sent_while_codex_works_goes_into_its_turn_with_turn_steer(self):
        b = self.bridge
        tid, job = self._codex_job()
        def accept(request, out):
            out.put({'id': request['id'], 'result': {'turnId': 'turn-1'}})
            out.put({'method': 'item/completed', 'params': {'threadId': 'codex-t', 'item': {
                'type': 'userMessage', 'id': 'u2', 'clientId': request['params']['clientUserMessageId'],
                'content': request['params']['input']}}})
        process, out, sent = self._live_codex(accept)
        with patch.object(b.native_sessions, 'codex_binary', return_value='codex'), \
             patch.object(b.subprocess, 'Popen', return_value=process), patch.object(b.os, 'killpg'), patch.object(b.os, 'kill'):
            worker = self._run_in_thread(job)
            self._wait_for(lambda: b.RUNNING.get(job['id'], {}).get('steer'))
            code, steered = self._post_turn(tid, {'text': 'Also say BANANA', 'confirmed': True, 'mode': 'steer'})
            self.assertEqual((code, steered['status'], steered['job_id']), (202, 'steered', job['id']))
            steers = [m for m in sent if m.get('method') == 'turn/steer']
            self.assertEqual([m['params'] for m in steers], [{
                'threadId': 'codex-t', 'expectedTurnId': 'turn-1', 'clientUserMessageId': steered['message_id'],
                'input': [{'type': 'text', 'text': 'Also say BANANA'}]}])
            self._wait_for(lambda: job['steers'][0].get('delivered'))
            out.put({'method': 'item/completed', 'params': {'threadId': 'codex-t', 'item': {
                'id': 'm1', 'type': 'agentMessage', 'text': 'done BANANA', 'phase': 'final_answer'}}})
            out.put({'method': 'turn/completed', 'params': {'threadId': 'codex-t', 'turn': {'id': 'turn-1', 'status': 'completed'}}})
            worker.join(5)
        self.assertEqual(job['status'], 'completed')
        self.assertEqual([(m['role'], m['text']) for m in b.STATE['threads'][tid]['messages'] if m['role'] in ('user', 'assistant')],
                         [('user', 'Run sleep 4 three times'), ('user', 'Also say BANANA'), ('assistant', 'done BANANA')])
        self.assertFalse(any(j['status'] == 'waiting' for j in b.STATE['jobs'].values()))

    def _codex_user_message(self, out, request, method='item/started'):
        # Codex puts a steered message into its turn as a userMessage item that carries the id it was sent with.
        out.put({'method': method, 'params': {'threadId': 'codex-t', 'item': {
            'type': 'userMessage', 'id': f"u-{request['id']}", 'clientId': request['params']['clientUserMessageId'],
            'content': request['params']['input']}}})

    def _steer_codex(self, on_steer):
        """Start a Codex turn and steer 'Also say BANANA' into it over HTTP; the stand-in answers with on_steer."""
        b = self.bridge
        tid, job = self._codex_job()
        requests = []
        def answer(request, out):
            requests.append(request)
            on_steer(request, out)
        process, out, sent = self._live_codex(answer)
        patches = [patch.object(b.native_sessions, 'codex_binary', return_value='codex'), patch.object(b.subprocess, 'Popen', return_value=process),
                   patch.object(b.os, 'killpg'), patch.object(b.os, 'kill')]
        for active in patches:
            active.start()
            self.addCleanup(active.stop)
        worker = self._run_in_thread(job)
        self.addCleanup(lambda: (out.put(None), worker.join(5)))
        self._wait_for(lambda: b.RUNNING.get(job['id'], {}).get('steer'))
        code, steered = self._post_turn(tid, {'text': 'Also say BANANA', 'confirmed': True, 'mode': 'steer'})
        self.assertEqual((code, steered['status'], steered['job_id']), (202, 'steered', job['id']))
        return tid, job, out, worker, requests

    def test_a_message_codex_accepted_is_pending_until_its_turn_shows_it(self):
        b = self.bridge
        # turn/steer's answer only says Codex accepted the message; the turn has it once its userMessage item arrives.
        tid, job, out, worker, requests = self._steer_codex(lambda request, out: out.put({'id': request['id'], 'result': {'turnId': 'turn-1'}}))
        time.sleep(0.1)
        with b.LOCK:
            self.assertEqual([s['text'] for s in b.unsettled_steers(job)], ['Also say BANANA'])
        self._codex_user_message(out, requests[0])
        self._wait_for(lambda: job['steers'][0].get('delivered'))
        out.put({'method': 'turn/completed', 'params': {'threadId': 'codex-t', 'turn': {'id': 'turn-1', 'status': 'completed'}}})
        worker.join(5)
        self.assertEqual(job['status'], 'completed')
        self.assertFalse(any(j['status'] == 'waiting' for j in b.STATE['jobs'].values()))
        self.assertIn('Also say BANANA', [m['text'] for m in b.STATE['threads'][tid]['messages']])

    def test_a_codex_user_message_item_that_comes_before_the_steer_answer_settles_the_message(self):
        b = self.bridge
        def item_first(request, out):
            self._codex_user_message(out, request)
            out.put({'id': request['id'], 'result': {'turnId': 'turn-1'}})
        tid, job, out, worker, _ = self._steer_codex(item_first)
        self._wait_for(lambda: job['steers'][0].get('delivered'))
        out.put({'method': 'turn/completed', 'params': {'threadId': 'codex-t', 'turn': {'id': 'turn-1', 'status': 'completed'}}})
        worker.join(5)
        self.assertEqual(job['status'], 'completed')
        self.assertFalse(any(j['status'] == 'waiting' for j in b.STATE['jobs'].values()))

    def test_a_message_codex_accepted_but_never_put_in_a_failed_turn_runs_next(self):
        b = self.bridge
        tid, job, out, worker, _ = self._steer_codex(lambda request, out: out.put({'id': request['id'], 'result': {'turnId': 'turn-1'}}))
        out.put({'method': 'turn/completed', 'params': {'threadId': 'codex-t', 'turn': {
            'id': 'turn-1', 'status': 'failed', 'error': {'message': 'stream disconnected'}}}})
        worker.join(5)
        self.assertEqual(job['status'], 'failed')
        self.assertEqual([j['input_text'] for j in b.STATE['jobs'].values() if j['status'] == 'waiting'], ['Also say BANANA'])
        self.assertNotIn('Also say BANANA', [m['text'] for m in b.STATE['threads'][tid]['messages']])

    def test_stopping_codex_gives_back_a_message_it_accepted_but_has_not_put_in_the_turn(self):
        b = self.bridge
        tid, job, out, worker, _ = self._steer_codex(lambda request, out: out.put({'id': request['id'], 'result': {'turnId': 'turn-1'}}))
        time.sleep(0.1)
        stopped = b.stop_thread(tid)
        self.assertEqual(stopped['cancelled'], ['Also say BANANA'])
        self.assertEqual(stopped['withdrawn'], [job['steers'][0]['id']])
        out.put({'method': 'turn/completed', 'params': {'threadId': 'codex-t', 'turn': {'id': 'turn-1', 'status': 'interrupted'}}})
        worker.join(5)
        self.assertEqual(job['status'], 'cancelled')
        self.assertFalse(any(j['status'] == 'waiting' for j in b.STATE['jobs'].values()))

    def test_a_message_codex_turns_down_waits_for_the_next_turn(self):
        b = self.bridge
        tid, job = self._codex_job()
        def refuse(request, out):
            out.put({'id': request['id'], 'error': {'code': -32600, 'message': 'no active turn to steer'}})
        process, out, sent = self._live_codex(refuse)
        with patch.object(b.native_sessions, 'codex_binary', return_value='codex'), \
             patch.object(b.subprocess, 'Popen', return_value=process), patch.object(b.os, 'killpg'), patch.object(b.os, 'kill'):
            worker = self._run_in_thread(job)
            self._wait_for(lambda: b.RUNNING.get(job['id'], {}).get('steer'))
            code, answer = self._post_turn(tid, {'text': 'Also say BANANA', 'confirmed': True, 'mode': 'steer'})
            self.assertEqual((code, answer['status'], answer.get('steer')), (202, 'waiting', 'queued'))
            self.assertEqual(b.STATE['jobs'][answer['job_id']]['input_text'], 'Also say BANANA')
            self.assertNotIn('Also say BANANA', [m['text'] for m in b.STATE['threads'][tid]['messages']])
            out.put({'method': 'turn/completed', 'params': {'threadId': 'codex-t', 'turn': {'id': 'turn-1', 'status': 'completed'}}})
            worker.join(5)
        self.assertEqual(job['status'], 'completed')
        self.assertEqual(b.STATE['jobs'][answer['job_id']]['status'], 'waiting')

    def test_codex_turn_that_ends_with_a_steer_request_out_waits_for_its_answer(self):
        b = self.bridge
        tid, job = self._codex_job()
        def late_answer(request, out):
            # The turn takes the message and ends, and Codex answers the request after turn/completed.
            self._codex_user_message(out, request)
            out.put({'method': 'turn/completed', 'params': {'threadId': 'codex-t', 'turn': {'id': 'turn-1', 'status': 'completed'}}})
            out.put({'id': request['id'], 'result': {'turnId': 'turn-1'}})
        process, out, sent = self._live_codex(late_answer)
        with patch.object(b.native_sessions, 'codex_binary', return_value='codex'), \
             patch.object(b.subprocess, 'Popen', return_value=process), patch.object(b.os, 'killpg'), patch.object(b.os, 'kill'):
            worker = self._run_in_thread(job)
            self._wait_for(lambda: b.RUNNING.get(job['id'], {}).get('steer'))
            self.assertEqual(self.submit(tid, text='Also say BANANA', mode='steer')['status'], 'steered')
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(job['status'], 'completed')
        self.assertTrue(job['steers'][0]['delivered'])
        self.assertTrue(process.closed)
        self.assertFalse(any(j['status'] == 'waiting' for j in b.STATE['jobs'].values()))

    def test_a_codex_turn_ends_soon_after_turn_completed_even_if_a_steer_request_goes_unanswered(self):
        b = self.bridge
        b.STEER_ANSWER_WAIT = 0.3
        tid, job = self._codex_job()
        # The turn ends as the message arrives, and Codex (which stays up for more requests) never answers it.
        process, out, sent = self._live_codex(lambda request, out: out.put({'method': 'turn/completed', 'params': {
            'threadId': 'codex-t', 'turn': {'id': 'turn-1', 'status': 'completed'}}}))
        with patch.object(b.native_sessions, 'codex_binary', return_value='codex'), \
             patch.object(b.subprocess, 'Popen', return_value=process), patch.object(b.os, 'killpg'), patch.object(b.os, 'kill'):
            worker = self._run_in_thread(job)
            self.addCleanup(lambda: (out.put(None), worker.join(5)))
            self._wait_for(lambda: b.RUNNING.get(job['id'], {}).get('steer'))
            started = time.monotonic()
            answer = self.submit(tid, text='Also say BANANA', mode='steer')
            worker.join(3)
            self.assertFalse(worker.is_alive(), 'the task waited on for an answer that never came')
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(job['status'], 'completed')
        self.assertEqual((answer['status'], answer.get('steer')), ('waiting', 'queued'))
        self.assertEqual([j['input_text'] for j in b.STATE['jobs'].values() if j['status'] == 'waiting'], ['Also say BANANA'])

    def test_messages_a_turn_cut_off_by_a_bridge_restart_never_took_run_next_in_send_order(self):
        b = self.bridge
        tid = self.submit(text='Long job')['thread_id']
        with b.LOCK:
            job = b.claim_job()
        b.STATE['threads'][tid]['messages'] += [{'id': 's1', 'role': 'user', 'text': 'first'}, {'id': 's2', 'role': 'user', 'text': 'taken'},
                                                {'id': 's3', 'role': 'user', 'text': 'second'}]
        now = time.time()
        job['steers'] = [{'id': 's1', 'text': 'first', 'model': 'default', 'at': now + 1},
                         {'id': 's2', 'text': 'taken', 'model': 'default', 'at': now + 2, 'delivered': True},
                         # The old bridge stopped while writing this one.
                         {'id': 's3', 'text': 'second', 'model': 'haiku', 'at': now + 3, 'writing': True}]
        self.submit(tid, text='queued before', mode='queue')
        b.fail_interrupted_jobs()
        self.assertEqual(job['status'], 'failed')
        self.assertIn('桥接重启', job['error'])
        waiting = sorted((j for j in b.STATE['jobs'].values() if j['status'] == 'waiting'), key=lambda j: j['created_at'])
        self.assertEqual([(j['input_text'], j['model']) for j in waiting], [('queued before', 'default'), ('first', 'default'), ('second', 'haiku')])
        self.assertEqual([m['text'] for m in b.STATE['threads'][tid]['messages'] if m['role'] == 'user'], ['taken'])
        with b.LOCK:
            self.assertEqual(b.claim_job()['input_text'], 'queued before')

    def test_explicit_claude_insert_waits_for_the_original_process_without_creating_a_job(self):
        b = self.bridge
        tid = self.submit()['thread_id']
        started = threading.Event()
        accepted = []
        def wait_for_input(thread_id):
            started.set()
            original_wait(thread_id)
        original_wait = b.wait_for_claude_input
        with patch.object(b, 'wait_for_claude_input', wait_for_input):
            sender = threading.Thread(target=lambda: accepted.append(self.submit(tid, text='follow up', mode='insert')))
            sender.start()
            self.assertTrue(started.wait(2))
            with b.LOCK:
                job = b.claim_job()
                writes = []
                b.RUNNING[job['id']] = {'steer': lambda text, mid: writes.append(text) or True}
                b.LOCK.notify_all()
            sender.join(3)
        self.assertEqual(writes, ['follow up'])
        self.assertEqual((accepted[0]['status'], accepted[0]['job_id']), ('steered', job['id']))
        self.assertEqual(list(b.STATE['jobs']), [job['id']])
        queued = self.submit(tid, text='separate turn', mode='queue')
        self.assertEqual(queued['status'], 'waiting')
        self.assertNotEqual(queued['job_id'], job['id'])
        self.assertEqual(writes, ['follow up'])

    def test_explicit_claude_insert_refusals_never_enqueue(self):
        b = self.bridge
        tid = self.submit()['thread_id']
        with b.LOCK:
            job = b.claim_job()
        with patch.object(b, 'INSERT_START_WAIT', 0):
            with self.assertRaisesRegex(RuntimeError, '未排队'):
                self.submit(tid, mode='insert')
        b.RUNNING[job['id']] = {'steer': lambda text, mid: False}
        with self.assertRaisesRegex(RuntimeError, '未排队'):
            self.submit(tid, text='closed input', mode='insert')
        self.assertFalse(any(m.get('text') == 'closed input' for m in b.STATE['threads'][tid]['messages']))
        with self.assertRaisesRegex(RuntimeError, '单独执行'):
            self.submit(tid, text='/compact', mode='insert')
        b.RUNNING[job['id']]['steer'] = lambda text, mid: True
        self.submit(tid, text='unconfirmed on restart', mode='insert')
        b.fail_interrupted_jobs()
        self.assertEqual(list(b.STATE['jobs']), [job['id']])
        self.assertTrue(any('unconfirmed on restart' in n['text'] for n in job['notes']))
        self.assertEqual(self.submit(tid, mode='insert')['dispatch'], 'starting')

    def test_a_turn_that_cannot_take_a_message_queues_it(self):
        b = self.bridge
        # An idle session just starts a turn.
        idle = self.submit(text='first', mode='steer')
        self.assertEqual(idle['status'], 'waiting')
        self.assertNotIn('steer', idle)
        tid = idle['thread_id']
        with b.LOCK:
            job = b.claim_job()
        # A Gemini turn (agy runs each message as a turn of its own), or one whose CLI is still starting.
        b.RUNNING[job['id']] = {'process': None, 'interrupt': None, 'steer': None}
        try:
            queued = self.submit(tid, text='second', mode='steer')
            self.assertEqual((queued['status'], queued['steer']), ('waiting', 'queued'))
            # A turn being stopped takes nothing either.
            took = []
            b.RUNNING[job['id']]['steer'] = lambda text, message_id: took.append(text) or True
            job['cancel_requested'] = True
            self.assertEqual(self.submit(tid, text='third', mode='steer')['steer'], 'queued')
            self.assertEqual(took, [])
        finally:
            b.RUNNING.pop(job['id'], None)
        self.assertEqual(sorted(j['input_text'] for j in b.STATE['jobs'].values() if j['status'] == 'waiting'), ['second', 'third'])

    def test_history_shows_a_message_sent_into_the_turn_until_the_session_file_has_it(self):
        b = self.bridge
        tid = self.submit(text='Run sleep 4 three times')['thread_id']
        with b.LOCK:
            job = b.claim_job()
        path = Path(self.tmp.name) / 'native.jsonl'
        rows = [{'uuid': 'u1', 'parentUuid': None, 'type': 'user', 'message': {'content': 'Run sleep 4 three times'}},
                {'uuid': 'a1', 'parentUuid': 'u1', 'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'Starting'}]}}]
        path.write_text(''.join(json.dumps(r) + '\n' for r in rows))
        b.STATE['threads'][tid].update(native_path=str(path))
        job['steers'] = [{'id': 'steer-uuid', 'text': 'Also say BANANA', 'at': time.time()}]
        server = ThreadingHTTPServer(('127.0.0.1', 0), b.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        def history():
            req = urllib.request.Request(f'http://127.0.0.1:{server.server_port}/threads/{tid}', headers={'X-Voiceide-Bridge-Token': 'test-token'})
            with urllib.request.urlopen(req, timeout=5) as response:
                return [(m['id'], m['role'], m['text']) for m in json.loads(response.read())['messages']]
        try:
            self.assertEqual(history()[-1], ('steer-uuid', 'user', 'Also say BANANA'))
            # The turn took it: Claude wrote it into the session file where it did, under the id it was sent with.
            with path.open('a') as handle:
                handle.write(json.dumps({'uuid': 'q1', 'parentUuid': 'a1', 'type': 'attachment', 'attachment': {
                    'type': 'queued_command', 'prompt': 'Also say BANANA', 'source_uuid': 'steer-uuid', 'commandMode': 'prompt'}}) + '\n')
                handle.write(json.dumps({'uuid': 'a2', 'parentUuid': 'q1', 'type': 'assistant',
                                         'message': {'content': [{'type': 'text', 'text': 'done BANANA'}], 'stop_reason': 'end_turn'}}) + '\n')
            self.assertEqual(history(), [('u1', 'user', 'Run sleep 4 three times'), ('a1', 'assistant', 'Starting'),
                                         ('steer-uuid', 'user', 'Also say BANANA'), ('a2', 'assistant', 'done BANANA')])
        finally:
            server.shutdown(); server.server_close()

    def test_stop_route_and_stopped_note_on_a_native_history(self):
        b = self.bridge
        new = self.submit()
        tid = new['thread_id']
        with b.LOCK:
            job = b.claim_job()
        path = Path(self.tmp.name) / 'native.jsonl'
        path.write_text(json.dumps({'uuid': 'u1', 'type': 'user', 'message': {'content': 'hello'}}) + '\n')
        b.STATE['threads'][tid].update(native_path=str(path), provider='claude')
        signals = []
        process, killpg = self._blocking_process(signals)
        server = ThreadingHTTPServer(('127.0.0.1', 0), b.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        def call(path_, data=None):
            req = urllib.request.Request(f'http://127.0.0.1:{server.server_port}{path_}', data=data,
                                         headers={'X-Voiceide-Bridge-Token': 'test-token', 'Content-Type': 'application/json'})
            with urllib.request.urlopen(req, timeout=5) as response:
                return json.loads(response.read())
        try:
            with patch.object(b.subprocess, 'Popen', return_value=process), patch.object(b.os, 'killpg', side_effect=killpg):
                worker = self._run_in_thread(job)
                self.assertEqual(call(f'/threads/{tid}/stop', b'{}'), {'stopped': job['id'], 'cancelled': []})
                worker.join(5)
            messages = call(f'/threads/{tid}')['messages']
            self.assertEqual([(m['role'], m.get('phase'), m['text']) for m in messages][-1], ('system', 'turn_interrupted', '已停止'))
            self.assertEqual(messages[0]['text'], 'hello')
            # The note belongs to the latest web turn only: a new message moves past it.
            self.submit(tid, text='next')
            self.assertNotIn('已停止', [m['text'] for m in call(f'/threads/{tid}')['messages']])
        finally:
            server.shutdown(); server.server_close()

    def _claude_run(self, lines, code=0):
        """Popen stand-in for one `claude -p` run printing the given stream-json events."""
        def run(*args, **kwargs):
            class Process:
                pid = 2 ** 22 + 1  # no such process (pid_max is 2 ** 22)
                stdin = io.StringIO()
                stdout = io.StringIO(''.join(json.dumps(line) + '\n' for line in lines))
                stderr = io.StringIO('')
                def wait(self, timeout=None): return code
                def poll(self): return code
            return Process()
        return run

    def test_claude_failure_shows_claude_own_reason_and_stays_in_history(self):
        b = self.bridge
        new = self.submit()
        tid = new['thread_id']
        limit = "You've hit your 5-hour limit · resets 3am"
        run = self._claude_run([{'type': 'system', 'subtype': 'init'},
                                {'type': 'result', 'subtype': 'success', 'is_error': True, 'result': limit}], code=1)
        with patch.object(b.subprocess, 'Popen', side_effect=run):
            b.execute(b.STATE['jobs'][new['job_id']])
        job = b.STATE['jobs'][new['job_id']]
        self.assertEqual((job['status'], job['error']), ('failed', 'AI 执行未成功：' + limit))
        self.assertTrue(job.get('started_at'), 'the page tells a run that started from one that never did')
        errors = self._claude_run([{'type': 'result', 'subtype': 'error_during_execution', 'is_error': True, 'errors': ['Not logged in']}], code=1)
        again = self.submit(tid)
        with patch.object(b.subprocess, 'Popen', side_effect=errors):
            b.execute(b.STATE['jobs'][again['job_id']])
        self.assertEqual(b.STATE['jobs'][again['job_id']]['error'], 'AI 执行未成功：Not logged in')
        # A session file has no record of the failure, so the latest failed turn ends with its reason.
        path = Path(self.tmp.name) / 'native.jsonl'
        path.write_text(json.dumps({'uuid': 'u1', 'type': 'user', 'message': {'content': 'hello'}}) + '\n')
        b.STATE['threads'][tid].update(native_path=str(path), provider='claude')
        server = ThreadingHTTPServer(('127.0.0.1', 0), b.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            req = urllib.request.Request(f'http://127.0.0.1:{server.server_port}/threads/{tid}', headers={'X-Voiceide-Bridge-Token': 'test-token'})
            with urllib.request.urlopen(req, timeout=5) as response:
                last = json.loads(response.read())['messages'][-1]
        finally:
            server.shutdown(); server.server_close()
        self.assertEqual((last['role'], last['phase'], last['text']), ('system', 'turn_failed', 'AI 执行未成功：Not logged in'))

    def test_claude_resumes_only_a_session_whose_file_exists(self):
        # init arrives before the session file is written, so a run stopped at once leaves no file to resume.
        b = self.bridge
        new = self.submit()
        tid = new['thread_id']
        home = Path(self.tmp.name) / 'home'
        b.STATE['threads'][tid]['resumable'] = True
        native_id = b.STATE['threads'][tid].get('native_id', tid)
        commands = []
        run = self._claude_run([{'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'ok'}])
        def record(command, **kwargs):
            commands.append(command)
            return run()
        with patch.object(b.native_sessions, 'HOME', home), patch.object(b.subprocess, 'Popen', side_effect=record):
            b.execute(b.STATE['jobs'][new['job_id']])
            session = home / '.claude/projects/-home-u-mat-llm' / f'{native_id}.jsonl'
            session.parent.mkdir(parents=True)
            session.write_text('')
            b.STATE['threads'][tid]['resumable'] = False
            again = self.submit(tid)
            b.execute(b.STATE['jobs'][again['job_id']])
        self.assertIn('--session-id', commands[0])
        self.assertIn('--resume', commands[1])

    def test_subagent_messages_are_not_stored_as_replies(self):
        b = self.bridge
        new = self.submit()
        tid = new['thread_id']
        def assistant(text, parent=None, stop='end_turn'):
            return {'type': 'assistant', 'parent_tool_use_id': parent, 'uuid': 'u-' + text,
                    'message': {'content': [{'type': 'text', 'text': text}], 'stop_reason': stop}}
        run = self._claude_run([assistant('Agent working', 'toolu_1', None), assistant('Main answer'),
                                assistant('Agent done', 'toolu_1'),
                                {'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'Main answer'}])
        with patch.object(b.subprocess, 'Popen', side_effect=run):
            b.execute(b.STATE['jobs'][new['job_id']])
        replies = [m['text'] for m in b.STATE['threads'][tid]['messages'] if m['role'] == 'assistant']
        self.assertEqual(replies, ['Main answer'])

    def _codex_app_server(self, after_turn, sent):
        """A codex app-server stand-in: answers the handshake, then prints after_turn's events once a turn starts."""
        import queue as queue_module
        out = queue_module.Queue()
        class FakeCodex:
            pid = 2 ** 22 + 1  # no such process (pid_max is 2 ** 22)
            stderr = io.StringIO('')
            def __init__(self): self.stdin, self.stdout, self.done = self, iter(out.get, None), False
            def write(self, data):
                for raw in data.splitlines():
                    msg = json.loads(raw); sent.append(msg)
                    method = msg.get('method')
                    if method == 'initialize': out.put(json.dumps({'id': 1, 'result': {}}))
                    elif method in ('thread/start', 'thread/resume'):
                        out.put(json.dumps({'id': 2, 'result': {'thread': {'id': 'codex-t'}}}))
                    elif method == 'thread/unarchive': out.put(json.dumps({'id': msg['id'], 'result': {}}))
                    elif method == 'turn/start':
                        out.put(json.dumps({'id': 3, 'result': {'turn': {'id': 'turn-main'}}}))
                        for event in after_turn:
                            out.put(json.dumps(event))
                        out.put(None)
            def flush(self): pass
            def close(self): self.done = True
            def wait(self, timeout=None): return 0
            def poll(self): return 0 if self.done else None
        return FakeCodex

    def _codex_thread(self, **fields):
        b = self.bridge
        b.MULTI = True
        with b.LOCK:
            new = b.submit(None, {'text': 'task', 'confirmed': True}, {'provider': 'codex', 'root': str(b.ROOT)})
            b.STATE['threads'][new['thread_id']].update(fields)
        return new

    def _compact_target(self):
        b = self.bridge
        native_id = '11111111-1111-4111-8111-111111111111'
        new = self._codex_thread(native_id=native_id, resumable=True, model='keep-model', permission='ask')
        tid = new['thread_id']
        b.STATE['jobs'][new['job_id']]['status'] = 'completed'
        return tid, native_id

    def test_codex_compact_requires_same_thread_item_and_completed_turn(self):
        b = self.bridge
        for case in ('ok', 'wrong-thread', 'wrong-turn', 'failed', 'no-event', 'unsupported', 'missing', 'changed'):
            with self.subTest(case=case):
                tid, native = self._compact_target()
                item = b.STATE['threads'][tid]
                initial_time = item['last_message_at']
                response = self.submit(tid, mode='compact', text='')
                job = b.STATE['jobs'][response['job_id']]
                self.assertEqual(response['dispatch'], 'compacting')
                resumed = {'id': 2, 'result': {'thread': {'id': 'other' if case == 'changed' else native}}}
                if case == 'missing':
                    resumed = {'id': 2, 'error': {'message': 'no rollout found'}}
                events = [{'id': 1, 'result': {}}, resumed,
                          {'id': 3, 'error': {'message': 'unknown method'}} if case == 'unsupported' else {'id': 3, 'result': {}},
                          {'method': 'turn/started', 'params': {'threadId': native, 'turn': {'id': 'one'}}}]
                if case != 'no-event':
                    events.append({'method': 'item/completed', 'params': {
                        'threadId': native if case != 'wrong-thread' else 'other',
                        'turnId': 'one' if case != 'wrong-turn' else 'other', 'item': {'type': 'contextCompaction'}}})
                events.append({'method': 'turn/completed', 'params': {
                    'threadId': native, 'turn': {'id': 'one', 'status': 'failed' if case == 'failed' else 'completed'}}})
                process, writes = self.command_process(events)
                with patch.object(b.native_sessions, 'codex_binary', return_value='codex'), \
                        patch.object(b.subprocess, 'Popen', return_value=process):
                    b.execute(job)
                self.assertEqual(job['status'], 'completed' if case == 'ok' else 'failed', job)
                self.assertEqual(item['native_id'], native)
                self.assertEqual((item['model'], item['permission'], item['last_message_at']), ('keep-model', 'ask', initial_time))
                self.assertEqual([m['role'] for m in item['messages']], ['system'])
                self.assertEqual([m['method'] for m in writes], ['initialize', 'initialized', 'thread/resume'] +
                                 ([] if case in ('missing', 'changed') else ['thread/compact/start']))
                self.assertEqual(writes[2]['params'], {'threadId': native, 'deferGoalContinuation': True})
                if case == 'ok':
                    self.assertEqual(writes[3]['params'], {'threadId': native})
                    self.assertEqual(job['compaction']['state'], 'completed')

    def test_codex_compact_does_not_steer_queue_fork_or_send_raw_text(self):
        b = self.bridge
        tid, native = self._compact_target()
        item = b.STATE['threads'][tid]
        for extra in ({'text': '/compact more'}, {'images': [{}]}, {'codex_local': True}, {'permission': 'full'}):
            with self.assertRaises(ValueError):
                self.submit(tid, **{'mode': 'compact', 'text': '', **extra})
        with self.assertRaises(ValueError):
            self.submit(tid, text='/compact', mode='steer')
        with self.assertRaises(ValueError):
            self.submit(mode='compact', text='')
        for field, value in [('archived', True), ('external_active', True), ('resumable', False), ('provider', 'claude')]:
            with patch.dict(item, {field: value}), self.assertRaises((RuntimeError, ValueError)):
                self.submit(tid, mode='compact', text='')
        with patch.object(b.native_sessions, 'codex_thread_open', return_value=True), self.assertRaises(RuntimeError):
            self.submit(tid, mode='compact', text='')
        request = self._bridge_server()
        code, accepted = request('/threads/' + tid + '/turns', {'confirmed': True, 'text': '', 'mode': 'compact'})
        self.assertEqual(code, 202)
        _, page = request('/threads/' + tid + '?queue=separate')
        self.assertEqual(page['queued_instructions'], [])
        self.assertEqual(page['messages'], [])
        with self.assertRaises(b.queue_edit.EditError):
            b.edit_waiting_job(accepted['job_id'])
        with self.assertRaises(RuntimeError):
            self.submit(tid, mode='compact', text='')
        job = b.STATE['jobs'][accepted['job_id']]
        item['native_id'] = '22222222-2222-4222-8222-222222222222'
        with patch.object(b.subprocess, 'Popen') as popen:
            b.execute(job)
            popen.assert_not_called()
        self.assertEqual(job['status'], 'failed')

    def test_codex_subagent_events_do_not_end_or_answer_the_turn(self):
        # The app-server sends a subagent's events on the same connection under the subagent's thread id.
        b = self.bridge
        new = self._codex_thread()
        done = lambda thread, turn, status='completed': {'method': 'turn/completed', 'params': {'threadId': thread, 'turn': {'id': turn, 'status': status}}}
        said = lambda thread, text, iid: {'method': 'item/completed', 'params': {'threadId': thread, 'item': {'type': 'agentMessage', 'id': iid, 'text': text}}}
        run = {'method': 'item/completed', 'params': {'threadId': 'codex-t', 'item': {
            'type': 'commandExecution', 'id': 'exec-1', 'command': 'pytest', 'aggregatedOutput': 'ok', 'exitCode': 0}}}
        events = [said('sub-1', 'subagent report', 'm1'), done('sub-1', 'turn-sub'),
                  {'method': 'error', 'params': {'threadId': 'sub-1', 'error': {'message': 'sub failed'}, 'willRetry': False}},
                  run, said('codex-t', 'Main answer', 'm2'), done('codex-t', 'turn-main')]
        sent = []
        with patch.object(b.native_sessions, 'codex_binary', return_value='codex'), \
             patch.object(b.subprocess, 'Popen', side_effect=lambda *a, **k: self._codex_app_server(events, sent)()):
            b.execute(b.STATE['jobs'][new['job_id']])
        self.assertEqual(b.STATE['jobs'][new['job_id']]['status'], 'completed')
        messages = b.STATE['threads'][new['thread_id']]['messages']
        self.assertEqual([m['text'] for m in messages if m['role'] == 'assistant'], ['Main answer'])
        self.assertEqual([(m['id'], m['text']) for m in messages if m['role'] == 'command'], [('cmd:exec-1', '$ pytest\nok')])

    def test_an_archived_codex_thread_is_unarchived_before_it_resumes(self):
        b = self.bridge
        new = self._codex_thread(resumable=True, archived=True, native_id='codex-old')
        sent = []
        with patch.object(b.native_sessions, 'codex_binary', return_value='codex'), \
             patch.object(b.subprocess, 'Popen', side_effect=lambda *a, **k: self._codex_app_server(
                 [{'method': 'turn/completed', 'params': {'threadId': 'codex-t', 'turn': {'id': 'turn-main', 'status': 'completed'}}}], sent)()):
            b.execute(b.STATE['jobs'][new['job_id']])
        methods = [m.get('method') for m in sent if m.get('method')]
        self.assertLess(methods.index('thread/unarchive'), methods.index('thread/resume'))
        self.assertEqual([m['params'] for m in sent if m.get('method') == 'thread/unarchive'], [{'threadId': 'codex-old'}])
        self.assertFalse(b.STATE['threads'][new['thread_id']]['archived'])

    def test_a_codex_thread_open_in_vs_code_is_refused_with_a_clear_reason(self):
        # Codex will not open a thread another window holds; say so instead of failing with its English error.
        b = self.bridge
        new = self._codex_thread(native_id='codex-busy')
        b.STATE['jobs'][new['job_id']]['status'] = 'completed'
        # A leftover lock file is harmless. Simulate the other window holding the writer.
        with patch.object(b.native_sessions, 'codex_thread_open', return_value=True):
            with self.assertRaises(RuntimeError) as caught:
                self.submit(new['thread_id'])
            self.assertIn('其他程序', str(caught.exception))
            # While this bridge's own task holds the lock, a queued message is fine.
            b.STATE['jobs'][new['job_id']]['status'] = 'running'
            self.submit(new['thread_id'], mode='queue')
        self.assertEqual(b.codex_error('thread codex-busy already has an active writer'), b.CODEX_OPEN_ELSEWHERE)

    def _local_codex(self, **changes):
        b = self.bridge
        path = b.ROOT / 'original.jsonl'
        path.write_text('')
        row = dict(native_id='01a255f2-1111-7111-8111-111111111111', native_path=str(path), resumable=True,
                   local_open=True, permission='ask', model='local-model', codex_queue_available=True, codex_terminal=True)
        new = self._codex_thread(**{**row, **changes})
        b.STATE['jobs'][new['job_id']]['status'] = 'completed'
        for name, value in [('codex_binary', 'synthetic-codex'), ('codex_queue_available', True),
                            ('codex_thread_open', True), ('codex_terminal_writers', {row['native_id']})]:
            mock = patch.object(b.native_sessions, name, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)
        return new['thread_id']

    def test_all_authorized_sources_survive_refresh_without_deleting_jobs(self):
        # v39: source discovery changes metadata, never deletes queue/history.
        b = self.bridge
        b.MULTI = b.GEMINI = True
        path = b.ROOT / 'old.jsonl'
        path.write_text('original')
        sources = []
        for provider in ('codex', 'claude', 'gemini'):
            tid = provider + '-old'
            self._imported_thread(tid, provider, b.ROOT, path)
            b.STATE['threads'][tid]['messages'].append({'text': 'preserved'})
            b.STATE['jobs'][tid] = {'id': tid, 'thread_id': tid, 'status': 'waiting'}
            field = 'gemini_origin' if provider == 'gemini' else 'session_origin'
            for suffix, origin in [('old','plugin'),('new','plugin'),('cli','cli'),('desktop','desktop')]:
                sources.append(dict(self._native_source(provider,provider+'-'+suffix,path), **{field:origin}))
        with patch.object(b.native_sessions, 'codex_terminal_writers', return_value=set()):
            self._discover(*sources)
            self._discover(*sources)
        expected = {row['id'] for row in sources}
        self.assertEqual(set(b.STATE['threads']), expected)
        self.assertEqual({t['id'] for project in b.snapshot()['projects'] for t in project['threads']}, expected)
        self.assertEqual(len(b.STATE['jobs']), 3)
        self.assertTrue(all(job['status']=='waiting' for job in b.STATE['jobs'].values()))
        saved = json.loads(b.STATE_FILE.read_text())
        self.assertEqual(len(saved['jobs']), 3)
        for provider in ('codex','claude','gemini'):
            self.assertEqual(saved['threads'][provider+'-old']['messages'][0]['text'],'preserved')
        self.assertEqual(path.read_text(),'original')

    def test_authorized_plugin_history_remains_accessible_without_dispatch(self):
        # Admission is independent of each operation's runtime capabilities.
        b=self.bridge
        b.MULTI=b.GEMINI=True
        request=self._bridge_server()
        for provider in ('claude','codex','gemini'):
            tid=str(b.uuid.uuid4())
            self._imported_thread(tid,provider,b.ROOT,b.ROOT/'config.json')
            field='gemini_origin' if provider=='gemini' else 'session_origin'
            b.STATE['threads'][tid][field]='plugin'
            self._discover()
            with patch.object(b.native_sessions,'history',return_value=[]):
                code,data=request('/threads/'+tid)
            self.assertEqual(code,200)
            self.assertIn('messages',data)
        self.assertFalse(b.STATE['jobs'])

    def test_desktop_and_web_origins_survive_ambiguous_client_on_refresh(self):
        b = self.bridge
        b.MULTI = True
        tid = self._finished_bridge_thread()
        path = b.ROOT / 'config.json'
        self._imported_thread('desktop', 'codex', b.ROOT, path)
        b.STATE['threads']['desktop']['session_origin'] = 'desktop'
        self._discover(dict(self._native_source('claude', tid, path), session_origin='editor', local_open=True),
                       dict(self._native_source('codex', 'desktop', path), session_origin='editor', local_open=True))
        self.assertTrue(b.STATE['threads'][tid]['local_open'])
        self.assertIn('desktop', b.STATE['threads'])
        self.assertEqual(b.STATE['threads'][tid]['session_origin'], 'cli')

    def test_incomplete_source_scan_preserves_plugin_catalog_and_jobs(self):
        b=self.bridge
        b.MULTI=b.GEMINI=True
        for tid in ('extension','jetbrains'):
            self._imported_thread(tid,'claude',b.ROOT,b.ROOT/'config.json')
            b.STATE['threads'][tid]['session_origin']='plugin'
        b.STATE['jobs']['j']={'id':'j','thread_id':'extension','status':'waiting'}
        self._discover()
        self._discover(dict(self._native_source('claude','jetbrains',b.ROOT/'config.json'),session_origin='jetbrains'))
        self.assertEqual(set(b.STATE['threads']),{'extension','jetbrains'})
        self.assertEqual(b.STATE['jobs']['j']['status'],'waiting')
        self.assertNotIn('excluded_jobs',b.STATE)

    def test_codex_cli_created_thread_reopened_in_plugin_rejects_even_stale_queue(self):
        b = self.bridge
        tid = self._local_codex(session_origin='cli')
        self.assertTrue(self._thread_status(tid)['codex_terminal'])
        self.submit(tid, mode='queue', codex_local=True)
        with b.LOCK:
            job = b.claim_job()
        with patch.object(b.native_sessions, 'codex_terminal_writers', return_value=set()), \
                patch.object(b.codex_native, 'rpc_call') as rpc:
            with self.assertRaises(RuntimeError):
                self.submit(tid, mode='queue', codex_local=True)
            b.execute(job)
            self.assertEqual(job['status'], 'failed')
            rpc.assert_not_called()

    def test_codex_local_handoff_preserves_owner_and_recovers_without_replaying(self):
        b = self.bridge
        tid = self._local_codex(external_active=True)
        item = b.STATE['threads'][tid]

        def listed():
            return next(t for p in b.snapshot()['projects'] for t in p['threads'] if t['id'] == tid)

        self.assertTrue(listed()['can_queue_codex'])
        self.assertNotIn('can_fork_codex', listed())
        first = self.submit(tid, mode='queue', codex_local=True)
        second = self.submit(tid, mode='queue', codex_local=True)
        with b.LOCK:
            job = b.claim_job()
        self.assertEqual(job['id'], first['job_id'])
        self.assertEqual(first['thread_id'], tid)
        receipt = b.attachment_client_id(job['id'])
        with patch.object(b.codex_native, 'rpc_call', return_value={
                'queuedSubmission': {'id': 'submission', 'clientUserMessageId': receipt}}) as rpc:
            b.execute(job)
            rpc.assert_called_once_with('synthetic-codex', 'thread/queue/add', {
                'threadId': item['native_id'], 'clientUserMessageId': receipt,
                'input': [{'type': 'text', 'text': 'hello'}]})
            self.assertEqual(listed()['codex_local_state'], 'queued')
            self.assertFalse(listed()['can_stop_current'])
            self.assertIsNone(b.claim_job())
            self.assertEqual(item['permission'], 'ask')
            self.assertEqual(item['model'], 'local-model')
            self.assertFalse(item['messages'])
            b.fail_interrupted_jobs()
            self.assertEqual(job['status'], 'running')
            with patch.object(b.native_sessions, 'codex_queue_status',
                              side_effect=[('inProgress', 'turn'), ('completed', 'turn')]) as status:
                b.poll_codex_local_jobs()
                status.assert_called_once_with(item['native_id'], receipt, None, item['native_path'])
                self.assertEqual(listed()['codex_local_state'], 'inProgress')
                b.poll_codex_local_jobs()
                status.assert_called_with(item['native_id'], receipt, 'turn', item['native_path'])
            self.assertEqual(job['status'], 'completed')
            self.assertEqual(rpc.call_count, 1)
            with b.LOCK:
                self.assertEqual(b.claim_job()['id'], second['job_id'])
            self.assertEqual(list(b.STATE['threads']), [tid])

    def test_codex_local_handoff_requires_opt_in_and_current_owner(self):
        b = self.bridge
        tid = self._local_codex()
        for options in ({}, {'codex_local': True, 'permission': 'ask'}, {'codex_local': True, 'mode': 'steer'}):
            with self.assertRaises((RuntimeError, ValueError)):
                self.submit(tid, **{'mode': 'queue', **options})
        with patch.object(b.native_sessions, 'codex_thread_open', return_value=False), self.assertRaises(RuntimeError):
            self.submit(tid, mode='queue', codex_local=True)
        self.submit(tid, mode='queue', codex_local=True)
        with b.LOCK:
            job = b.claim_job()
        with patch.object(b.native_sessions, 'codex_thread_open', return_value=False), patch.object(b.codex_native, 'rpc_call') as rpc:
            b.execute(job)
            self.assertEqual(job['status'], 'failed')
            rpc.assert_not_called()
            self.assertNotIn('codex_local', b.STATE['jobs'][self.submit(tid)['job_id']])

    def test_codex_local_rollout_only_owner_and_recovery_do_not_resend(self):
        b = self.bridge
        tid = self._local_codex()
        item = b.STATE['threads'][tid]
        path = Path(item['native_path'])
        self.submit(tid, mode='queue', codex_local=True)
        with b.LOCK:
            job = b.claim_job()
        client = b.attachment_client_id(job['id'])
        job.update(codex_local_state='queued', receipt_missing_since=time.time() - 600)

        def event(**payload):
            with path.open('a') as f:
                f.write(json.dumps({'type': 'event_msg', 'payload': payload}) + '\n')

        with patch.object(b.codex_native, 'rpc_call') as rpc, \
                patch.object(b.native_sessions, '_codex_sqlite_status', return_value=('missing', None)):
            event(type='task_started', turn_id='local')
            event(type='user_message', client_id=client)
            b.poll_codex_local_jobs()
            self.assertEqual((job['status'], job['codex_local_state']), ('running', 'inProgress'))
            self.assertNotIn('receipt_missing_since', job)
            self.assertEqual(job['codex_local_turn'], 'local')
            # An old bridge timed out while this same submission was still executing.
            job.update(status='failed', error=b.CODEX_RECEIPT_UNKNOWN, codex_local_state='queued',
                       receipt_missing_since=time.time() - 600)
            job.pop('codex_local_turn')
            b.fail_interrupted_jobs()
            b.poll_codex_local_jobs(recheck_uncertain=True)
            self.assertEqual(job['status'], 'failed')
            event(type='task_complete', turn_id='local')
            b.poll_codex_local_jobs(recheck_uncertain=True)
            self.assertEqual((job['status'], job['codex_local_turn']), ('completed', 'local'))
            self.assertNotIn('error', job)
            self.assertNotIn('receipt_missing_since', job)
            saved = json.loads((b.ROOT / 'state.json').read_text())['jobs'][job['id']]
            self.assertEqual(saved['status'], 'completed')
            job.update(status='failed', error='real failure')
            b.poll_codex_local_jobs(recheck_uncertain=True)
            self.assertEqual(job['error'], 'real failure')
            self.assertIsNone(b.claim_job())
            rpc.assert_not_called()

    def test_codex_local_stale_turn_does_not_block_the_thread_forever(self):
        b = self.bridge
        tid = self._local_codex()
        self.submit(tid, mode='queue', codex_local=True)
        with b.LOCK:
            job = b.claim_job()
        job.update(codex_local_state='inProgress', codex_local_turn='lost')
        with patch.object(b.native_sessions, 'codex_thread_open', return_value=False), \
                patch.object(b.native_sessions, 'codex_queue_status', return_value=('inProgress', 'lost')):
            b.poll_codex_local_jobs()
            self.assertEqual(job['status'], 'running')
            job['receipt_missing_since'] -= 31
            b.poll_codex_local_jobs()
            self.assertEqual(job['status'], 'failed')
            self.assertIn('未能确认', job['error'])

    def test_codex_local_lost_ack_checks_history_without_resending(self):
        b = self.bridge
        tid = self._local_codex()
        self.submit(tid, mode='queue', codex_local=True)
        with b.LOCK:
            job = b.claim_job()
        with patch.object(b.codex_native, 'rpc_call', side_effect=RuntimeError('disconnected')) as rpc, \
                patch.object(b.native_sessions, 'codex_queue_status', side_effect=[
                    ('missing', None), ('queued', None), ('interrupted', 'turn')]):
            b.execute(job)
            self.assertEqual(job['codex_local_state'], 'checking')
            b.poll_codex_local_jobs()
            self.assertEqual(job['status'], 'running')
            b.poll_codex_local_jobs()
            self.assertEqual(job['codex_local_state'], 'queued')
            b.poll_codex_local_jobs()
            self.assertEqual(job['status'], 'cancelled')
            self.assertEqual(rpc.call_count, 1)

    def test_codex_continue_only_forks_idle_native_thread_without_sending(self):
        b = self.bridge
        path = b.ROOT / 'source.jsonl'
        path.write_text(json.dumps({'type':'event_msg','payload':{'type':'user_message','message':'before'}}) + '\n' +
                        json.dumps({'type':'event_msg','payload':{'type':'user_message','message':'after'}}) + '\n')
        new = self._codex_thread(native_id='native', native_path=str(path), resumable=True, local_open=True, permission='ask')
        b.STATE['jobs'][new['job_id']]['status'] = 'completed'
        tid = new['thread_id']
        branch = '12345678-1234-1234-1234-123456789012'
        source = dict(b.STATE['threads'][tid])
        with patch.object(b.native_sessions, 'codex_binary', return_value='codex'), \
                patch.object(b.native_sessions, 'codex_thread_open', return_value=True), \
                patch.object(b.codex_native, 'rpc_call') as rpc:
            latest = {'data': [{'id': 'last', 'status': 'completed'}]}
            output = b.ROOT / 'branch.jsonl'
            output.write_text(json.dumps({'type':'session_meta','payload':{
                'id':branch,'forked_from_id':'native','forked_from_ordinal_exclusive':1}}))
            forked = {'thread': {'id': branch, 'forkedFromId': 'native', 'cwd': str(b.ROOT), 'path': str(output)}}
            rpc.side_effect = [latest, forked]
            result = b.fork_codex_thread(tid, '新分支')
            self.assertEqual(result['thread_id'], branch)
            self.assertEqual(b.STATE['threads'][tid], source)
            self.assertEqual(b.STATE['threads'][branch]['permission'], 'ask')
            self.assertEqual([r['text'] for r in b.native_sessions.history(b.STATE['threads'][branch])], ['before'])
            self.assertEqual(b.STATE['threads'][branch]['continued_from'], tid)
            self.assertTrue(b.STATE['threads'][branch]['codex_name_pending'])
            self.assertEqual([c.args[1] for c in rpc.call_args_list], ['thread/turns/list', 'thread/fork'])
            self.assertEqual(rpc.call_args.args[2]['lastTurnId'], 'last')
            self.assertTrue(rpc.call_args.args[2]['deferGoalContinuation'])
            self.assertEqual(len(b.STATE['jobs']), 1)
            rpc.side_effect = [{'data': [{'id': 'next', 'status': 'inProgress'}]}]
            with self.assertRaises(RuntimeError):
                b.fork_codex_thread(tid, 'busy')
            b.STATE['threads'][tid]['external_active'] = True
            with self.assertRaises(RuntimeError):
                b.fork_codex_thread(tid, 'busy')
            self.assertEqual(rpc.call_count, 3)

    def _codex_scripted(self, answers, sent):
        """An app-server stand-in that answers each method from `answers` (a dict of method -> list of replies)."""
        import queue as queue_module
        out = queue_module.Queue()
        class FakeCodex:
            pid = 2 ** 22 + 1  # no such process (pid_max is 2 ** 22)
            stderr = io.StringIO('')
            def __init__(self): self.stdin, self.stdout, self.done = self, iter(out.get, None), False
            def write(self, data):
                for raw in data.splitlines():
                    msg = json.loads(raw); sent.append(msg)
                    for reply in answers.get(msg.get('method'), [])[:1]:
                        answers[msg['method']] = answers[msg['method']][1:]
                        for event in reply:
                            out.put(None if event is None else json.dumps({**event, 'id': msg['id']} if 'id' in event else event))
            def flush(self): pass
            def close(self): self.done = True
            def wait(self, timeout=None): return 0
            def poll(self): return 0 if self.done else None
        return FakeCodex

    def test_a_codex_thread_resumes_only_once_its_first_turn_started(self):
        # Codex writes a thread's rollout when its first turn starts; resuming before that finds nothing.
        b = self.bridge
        new = self._codex_thread()
        sent = []
        answers = {'initialize': [[{'id': 0, 'result': {}}]], 'thread/start': [[{'id': 0, 'result': {'thread': {'id': 'codex-new'}}}]],
                   'turn/start': [[{'id': 0, 'error': {'message': 'model overloaded'}}, None]]}
        with patch.object(b.native_sessions, 'codex_binary', return_value='codex'), \
             patch.object(b.subprocess, 'Popen', side_effect=lambda *a, **k: self._codex_scripted(answers, sent)()):
            b.execute(b.STATE['jobs'][new['job_id']])
        self.assertFalse(b.STATE['threads'][new['thread_id']]['resumable'])
        # A thread already marked resumable whose rollout is missing starts over instead of failing for good.
        b.STATE['threads'][new['thread_id']].update(resumable=True, native_id='codex-new')
        again = self.submit(new['thread_id'])
        sent.clear()
        answers = {'initialize': [[{'id': 0, 'result': {}}]],
                   'thread/resume': [[{'id': 0, 'error': {'message': 'no rollout found for thread id codex-new'}}]],
                   'thread/start': [[{'id': 0, 'result': {'thread': {'id': 'codex-fresh'}}}]],
                   'turn/start': [[{'id': 0, 'result': {'turn': {'id': 'turn-1'}}},
                                   {'method': 'turn/completed', 'params': {'threadId': 'codex-fresh', 'turn': {'id': 'turn-1', 'status': 'completed'}}}, None]]}
        with patch.object(b.native_sessions, 'codex_binary', return_value='codex'), \
             patch.object(b.subprocess, 'Popen', side_effect=lambda *a, **k: self._codex_scripted(answers, sent)()):
            b.execute(b.STATE['jobs'][again['job_id']])
        self.assertEqual([m['method'] for m in sent if m.get('method') in ('thread/resume', 'thread/start')], ['thread/resume', 'thread/start'])
        self.assertEqual(b.STATE['jobs'][again['job_id']]['status'], 'completed')
        self.assertEqual(b.STATE['threads'][new['thread_id']]['native_id'], 'codex-fresh')
        self.assertTrue(b.STATE['threads'][new['thread_id']]['resumable'])

    def test_a_scan_from_before_a_web_turn_ended_does_not_mark_it_busy(self):
        # Discovery reads Codex's turn status while the web turn still runs; applied after the turn ended it is stale.
        b = self.bridge
        b.MULTI = True
        new = self._codex_thread(native_id='codex-native')
        item = b.STATE['threads'][new['thread_id']]
        b.STATE['jobs'][new['job_id']]['status'] = 'completed'
        source = {'id': 'codex-native', 'native_id': 'codex-native', 'provider': 'codex', 'cwd': str(b.ROOT), 'title': 'task',
                  'updated_at': time.time(), 'model': 'default', 'resumable': True, 'archived': False, 'native_path': '',
                  'external_active': True}
        def scan_while_the_turn_ends():
            item['bridge_finished_at'] = time.time() + 0.01
            return [source]
        with patch.object(b.native_sessions, 'discover', side_effect=scan_while_the_turn_ends):
            b.refresh_native()
        self.assertFalse(item.get('external_active'))
        with patch.object(b.native_sessions, 'discover', return_value=[source]):
            time.sleep(0.02)
            b.refresh_native()
        self.assertTrue(item.get('external_active'), 'a later scan still sees another client running it')

    def test_a_job_has_no_time_limit(self):
        # Tasks can run for hours or days; the bridge never stops one on a timer.
        b = self.bridge
        new = self.submit()
        def finishing_process(*args, **kwargs):
            class Process:
                pid = 2 ** 22 + 1  # no such process (pid_max is 2 ** 22)
                stdin = io.StringIO()
                stdout = io.StringIO(json.dumps({'type': 'result', 'result': 'done'}) + '\n')
                stderr = io.StringIO('')
                def wait(self, timeout=None): return 0
                def poll(self): return 0
            return Process()
        with patch.object(b.subprocess, 'Popen', side_effect=finishing_process), patch.object(b.threading, 'Timer') as timer:
            b.execute(b.STATE['jobs'][new['job_id']])
        self.assertEqual(b.STATE['jobs'][new['job_id']]['status'], 'completed')
        timer.assert_not_called()

    def test_failed_job_surfaces_stderr_detail_and_prunes_old_jobs(self):
        b = self.bridge
        new = self.submit()
        def failing_process(*args, **kwargs):
            class Process:
                stdin = io.StringIO()
                stdout = io.StringIO('')
                stderr = io.StringIO('\x1b[31mError: quota exceeded\x1b[0m\n')
                def wait(self, timeout=None): return 1
            return Process()
        with patch.object(b.subprocess, 'Popen', side_effect=failing_process):
            b.execute(b.STATE['jobs'][new['job_id']])
        self.assertEqual(b.STATE['jobs'][new['job_id']]['status'], 'failed')
        self.assertIn('quota exceeded', b.STATE['jobs'][new['job_id']]['error'])
        # Verify prune_jobs bounds finished job records while preserving active jobs.
        with b.LOCK:
            for i in range(b.MAX_FINISHED_JOBS + 25):
                b.STATE['jobs'][f'done-{i:04d}'] = {'id': f'done-{i:04d}', 'thread_id': new['thread_id'], 'status': 'completed', 'created_at': i}
            b.STATE['jobs']['active-1'] = {'id': 'active-1', 'thread_id': new['thread_id'], 'status': 'waiting', 'created_at': 0}
            b.save()
        finished = [j for j in b.STATE['jobs'].values() if j['status'] in ('completed', 'failed')]
        self.assertEqual(len(finished), b.MAX_FINISHED_JOBS)
        self.assertIn('active-1', b.STATE['jobs'])

    def test_history_falls_back_on_sqlite_error(self):
        import sqlite3
        b = self.bridge
        new = self.submit()
        tid = new['thread_id']
        path = Path(self.tmp.name) / 'locked.db'
        path.write_text('')
        with b.LOCK:
            b.STATE['threads'][tid]['native_path'] = str(path)
            b.STATE['threads'][tid]['messages'].append({'id': 'm1', 'role': 'assistant', 'text': 'fallback ok'})
        server = ThreadingHTTPServer(('127.0.0.1', 0), b.Handler)
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
        try:
            with patch.object(b.native_sessions, 'history', side_effect=sqlite3.OperationalError('database is locked')):
                req = urllib.request.Request(f'http://127.0.0.1:{server.server_port}/threads/{tid}',
                                             headers={'X-Voiceide-Bridge-Token': 'test-token'})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    data = json.load(resp)
            self.assertEqual(data['messages'][0]['text'], 'fallback ok')
        finally:
            server.shutdown()
            server.server_close()
            serving.join(5)

    def _native_claude(self, thread_id, updated_at, external_active):
        # Shape returned by native_sessions.discover() for a Claude CLI session.
        return {'id': thread_id, 'native_id': thread_id, 'provider': 'claude', 'session_origin': 'cli', 'cwd': str(self.bridge.ROOT),
                'title': 'hello', 'updated_at': updated_at, 'model': 'default', 'resumable': True,
                'native_path': str(Path(self.tmp.name) / (thread_id + '.jsonl')), 'archived': False,
                'external_active': external_active}

    def _run_claude_turn(self, job):
        written = []
        def process(*args, **kwargs):
            written.append(time.time())  # the CLI appends to its session file during the turn
            class Process:
                stdin = io.StringIO()
                stdout = io.StringIO('\n'.join(json.dumps(e) for e in [
                    {'type': 'system', 'subtype': 'init'},
                    {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'ok'}]}},
                    {'type': 'result', 'result': 'ok', 'is_error': False}]))
                def wait(self): return 0
            return Process()
        with patch.object(self.bridge.subprocess, 'Popen', side_effect=process):
            self.bridge.execute(job)
        return written[0]

    def _thread_status(self, thread_id):
        with self.bridge.LOCK:
            return next(t for p in self.bridge.snapshot()['projects'] for t in p['threads'] if t['id'] == thread_id)

    def test_finished_bridge_turn_is_not_reported_as_external_activity(self):
        b = self.bridge
        b.MULTI = True
        new = self.submit()
        tid = new['thread_id']
        written_at = self._run_claude_turn(b.STATE['jobs'][new['job_id']])
        # Within 12 s of that write, discovery flags the session file as recently active.
        with patch.object(b.native_sessions, 'discover', return_value=[self._native_claude(tid, written_at, True)]):
            b.refresh_native()
        self.assertEqual(self._thread_status(tid)['runtime_phase'], 'idle')
        follow_up = self.submit(tid)
        self.assertEqual(follow_up['status'], 'waiting')

    def test_external_activity_after_bridge_turn_still_blocks_input(self):
        b = self.bridge
        b.MULTI = True
        new = self.submit()
        tid = new['thread_id']
        written_at = self._run_claude_turn(b.STATE['jobs'][new['job_id']])
        # Another local Claude process writes to the same session afterwards.
        later = [self._native_claude(tid, written_at + 30, True)]
        with patch.object(b.native_sessions, 'discover', return_value=later):
            b.refresh_native()
        self.assertEqual(self._thread_status(tid)['runtime_phase'], 'running')
        with self.assertRaises(RuntimeError):
            self.submit(tid, mode='queue')

    def test_listing_marks_sessions_running_in_a_local_tool(self):
        # Both sessions show as running, but only the web job can take a queued reply,
        # so the page needs to tell them apart.
        b = self.bridge
        b.MULTI = True
        web = self.submit()
        b.STATE['jobs'][web['job_id']]['status'] = 'running'
        local = '0b8e7c1e-0000-4000-8000-000000000001'
        (Path(self.tmp.name) / (local + '.jsonl')).write_text('')
        with patch.object(b.native_sessions, 'discover', return_value=[self._native_claude(local, time.time(), True)]):
            b.refresh_native()
        self.assertEqual(self._thread_status(local)['runtime_phase'], 'running')
        self.assertIs(self._thread_status(local).get('external_active'), True)
        self.assertEqual(self._thread_status(web['thread_id'])['runtime_phase'], 'running')
        self.assertNotIn('external_active', self._thread_status(web['thread_id']))
        # A second terminal can have the CLI session open but idle.
        idle = {**self._native_claude(local, time.time() - 600, False), 'local_open': True}
        with patch.object(b.native_sessions, 'discover', return_value=[idle]):
            b.refresh_native()
        self.assertIs(self._thread_status(local).get('local_open'), True)
        self.assertNotIn('external_active', self._thread_status(local))
        with patch.object(b.native_sessions, 'discover', return_value=[{**idle, 'local_open': False}]):
            b.refresh_native()
        self.assertNotIn('local_open', self._thread_status(local))

    def test_explicit_codex_in_progress_status_is_never_suppressed(self):
        b = self.bridge
        b.MULTI = True
        with b.LOCK:
            new = b.submit(None, {'text': 'hello', 'confirmed': True}, {'provider': 'codex', 'root': str(b.ROOT)})
            item = b.STATE['threads'][new['thread_id']]
            item.update(native_id='codex-native-id', bridge_finished_at=time.time())
            b.STATE['jobs'][new['job_id']]['status'] = 'completed'
        # Codex reports an in-progress turn from another client; its thread timestamp
        # has not moved since the bridge turn ended.
        source = {'id': 'codex-native-id', 'native_id': 'codex-native-id', 'provider': 'codex', 'cwd': str(b.ROOT),
                  'title': 'hello', 'updated_at': item['bridge_finished_at'] - 5, 'model': 'default', 'resumable': True,
                  'archived': False, 'native_path': '', 'external_active': True}
        with patch.object(b.native_sessions, 'discover', return_value=[source]):
            b.refresh_native()
        self.assertEqual(self._thread_status(new['thread_id'])['runtime_phase'], 'running')

    def test_gemini_prompt_is_sent_on_stdin_not_command_line(self):
        b = self.bridge
        b.GEMINI = True
        b.CONFIG['gemini'] = 'agy'
        prompt = '--model 私密任务内容'
        with b.LOCK:
            new = b.submit(None, {'text': prompt, 'confirmed': True}, {'provider': 'gemini', 'root': str(b.ROOT)})
        sent = []
        class RecordingStdin(io.StringIO):
            def close(self):
                sent.append(self.getvalue())
                super().close()
        def process(*args, **kwargs):
            class Process:
                stdin = RecordingStdin()
                stdout = io.StringIO('\n'.join(json.dumps(e) for e in [
                    {'event': 'init', 'conversation_id': 'native-gemini-id'},
                    {'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'ok\n'}}]))
                def wait(self): return 0
            return Process()
        with patch.object(b.subprocess, 'Popen', side_effect=process) as run:
            b.execute(b.STATE['jobs'][new['job_id']])
        argv = run.call_args.args[0]
        self.assertFalse(any('私密任务内容' in arg for arg in argv), argv)
        self.assertEqual([json.loads(line) for line in sent[0].splitlines()],
                         [{'event': 'user', 'message': {'role': 'user', 'content': prompt}}])
        self.assertEqual(b.STATE['jobs'][new['job_id']]['status'], 'completed')

    def test_gemini_run_that_fails_on_sign_in_says_so_in_chinese(self):
        b = self.bridge
        b.GEMINI = True
        b.CONFIG['gemini'] = 'agy'
        failed = {'event': 'result', 'result': {'status': 'ERROR', 'error': 'authentication failed or timed out'}}
        cases = [([failed], "authentication required. Run 'agy' to log in, then retry.\n", 'Gemini 未登录，请在「账号与订阅」中登录 Antigravity 后重试'),
                 ([], 'Error: Please sign in to continue.\n', 'Gemini 未登录，请在「账号与订阅」中登录 Antigravity 后重试'),
                 ([{'event': 'result', 'result': {'status': 'ERROR', 'error': 'model overloaded'}}], '', 'AI 执行未成功：model overloaded'),
                 # Only agy's own error and its sign-in hint count, not what the model or a command said.
                 ([{'event': 'result', 'result': {'status': 'ERROR', 'response': 'git push 失败：Authentication failed for origin'}}], '',
                  'AI 执行未成功：git push 失败：Authentication failed for origin'),
                 ([{'event': 'result', 'result': {'status': 'ERROR', 'error': 'RESOURCE_EXHAUSTED'}}], 'curl: 401 authentication required\n',
                  'AI 执行未成功：RESOURCE_EXHAUSTED')]
        for events, stderr, expected in cases:
            with b.LOCK:
                new = b.submit(None, {'text': 'hello', 'confirmed': True}, {'provider': 'gemini', 'root': str(b.ROOT)})
            def process(*args, **kwargs):
                class Process:
                    pid = 2 ** 22 + 1  # no such process: nothing real is ever signalled
                    stdin = io.StringIO()
                    stdout = io.StringIO('\n'.join(json.dumps(e) for e in events))
                    def wait(self, timeout=None): return 1
                    def poll(self): return 1
                Process.stderr = io.StringIO(stderr)
                return Process()
            with patch.object(b.subprocess, 'Popen', side_effect=process), patch.object(b.os, 'killpg'), patch.object(b.os, 'kill'):
                b.execute(b.STATE['jobs'][new['job_id']])
            job = b.STATE['jobs'][new['job_id']]
            self.assertEqual((job['status'], job['error']), ('failed', expected))
            self.assertEqual(b.STATE['threads'][new['thread_id']]['messages'][-1]['text'], expected)

    def test_gemini_quota_is_read_again_after_each_gemini_task(self):
        b = self.bridge
        calls = []
        class Account:
            usage = {'rateLimitsByLimitId': {}}
            models = []
            def refresh_soon(self):
                calls.append('soon')
        done = [{'event': 'init', 'conversation_id': 'g'}, {'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'ok'}}]
        with patch.object(b, 'GEMINI_ACCOUNT', Account()), patch.object(b.os, 'killpg'), patch.object(b.os, 'kill'):
            job, _ = self._run_gemini(done)
            self.assertEqual((job['status'], calls), ('completed', ['soon']))
            job, _ = self._run_gemini([{'event': 'result', 'result': {'status': 'ERROR', 'error': 'boom'}}])
            self.assertEqual((job['status'], calls), ('failed', ['soon', 'soon']))
            new = self.submit()
            with patch.object(b.subprocess, 'Popen', side_effect=OSError('cannot launch')):
                b.execute(b.STATE['jobs'][new['job_id']])
            self.assertEqual(calls, ['soon', 'soon'], 'a Claude task leaves the Gemini quota alone')

    def test_gemini_models_are_agy_own_list_with_its_default_first(self):
        b = self.bridge
        b.GEMINI = True
        b.CONFIG['gemini'] = 'agy'
        b.CONFIG['gemini_models'] = [{'id': 'gemini-configured', 'name': 'Configured', 'provider': 'gemini'}]
        class Account:
            usage = {'rateLimitsByLimitId': {}}
            models = [{'id': 'gemini-4-neon-high', 'name': 'Gemini 4 Neon (High)', 'provider': 'gemini'},
                      {'id': 'claude-opus-5-5-high', 'name': 'Claude Opus 5.5 (High)', 'provider': 'gemini'}]
            default_model = 'Gemini 4 Neon (High)'
            def refresh_soon(self):
                pass
        def listed():
            return [(m['id'], m['name']) for m in b.model_catalog() if m['provider'] == 'gemini']
        account = Account()
        with patch.object(b, 'GEMINI_ACCOUNT', account):
            self.assertEqual(listed(), [('default', 'Gemini 默认 · Gemini 4 Neon (High)'), ('gemini-4-neon-high', 'Gemini 4 Neon (High)'),
                                        ('claude-opus-5-5-high', 'Claude Opus 5.5 (High)')])
            # A Claude model that agy offers is accepted for a Gemini task and handed to agy unchanged.
            with b.LOCK:
                new = b.submit(None, {'text': 'hello', 'confirmed': True, 'model': 'claude-opus-5-5-high'}, {'provider': 'gemini', 'root': str(b.ROOT)})
            def process(*args, **kwargs):
                class Process:
                    pid = 2 ** 22 + 1  # no such process: nothing real is ever signalled
                    stdin = io.StringIO()
                    stdout = io.StringIO(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'ok'}}))
                    def wait(self, timeout=None): return 0
                    def poll(self): return 0
                return Process()
            with patch.object(b.subprocess, 'Popen', side_effect=process) as run, patch.object(b.os, 'killpg'), patch.object(b.os, 'kill'):
                b.execute(b.STATE['jobs'][new['job_id']])
            argv = run.call_args.args[0]
            self.assertEqual(argv[argv.index('--model') + 1], 'claude-opus-5-5-high')
            with self.assertRaises(ValueError), b.LOCK:
                b.submit(None, {'text': 'hello', 'confirmed': True, 'model': 'gemini-configured'}, {'provider': 'gemini', 'root': str(b.ROOT)})
            account.models, account.default_model = [], None  # agy could not list its models yet
            self.assertEqual(listed(), [('default', 'Gemini 默认'), ('gemini-configured', 'Configured')])
        self.assertEqual(listed(), [('default', 'Gemini 默认'), ('gemini-configured', 'Configured')], 'no agy account: the configured list')

    def test_gemini_is_not_ready_while_signed_out(self):
        b = self.bridge
        class Account:
            usage = {'rateLimitsByLimitId': {}, 'stale': True, 'signedOut': True, 'error': 'Gemini 未登录，请在「账号与订阅」中登录 Antigravity'}
            models = []
        def gemini():
            return next(p for p in b.snapshot()['providers'] if p['id'] == 'gemini')
        b.GEMINI = True
        with patch.object(b, 'GEMINI_ACCOUNT', Account()):
            self.assertEqual(gemini(), {'id': 'gemini', 'name': 'Gemini · 待登录', 'ready': False, 'status': 'signed_out'})
            Account.usage = {'rateLimitsByLimitId': {}, 'checkedAt': 1, 'stale': False}
            self.assertEqual(gemini(), {'id': 'gemini', 'name': 'Gemini', 'ready': True})
            Account.usage = {'rateLimitsByLimitId': {}, 'stale': True, 'signedOut': False, 'error': 'Gemini 额度刷新失败：timeout'}
            self.assertEqual(gemini()['ready'], True, 'a failed read that is not about signing in keeps Gemini usable')
        b.GEMINI = False
        self.assertEqual(gemini(), {'id': 'gemini', 'name': 'Gemini', 'ready': False}, 'not set up on this machine: not ready, no sign-in hint')

    def test_account_monitor_keeps_running_after_a_refresh_error(self):
        b = self.bridge
        calls = []
        class BrokenAccount:
            def refresh(self):
                calls.append('claude')
                raise AttributeError("'list' object has no attribute 'get'")
        class WorkingAccount:
            def refresh(self):
                calls.append('gemini')
        class StopLoop(Exception):
            pass
        with patch.object(b, 'ACCOUNT', BrokenAccount()), patch.object(b, 'GEMINI_ACCOUNT', WorkingAccount()), \
             patch.object(b, 'CODEX_ACCOUNT', None), patch.object(b.time, 'sleep', side_effect=[None, StopLoop()]):
            with self.assertRaises(StopLoop):
                b.account_monitor()
        self.assertCountEqual(calls, ['claude', 'gemini', 'claude', 'gemini'])

    def _preread_sessions(self):
        """Imported sessions for the pre-read thread: {name: thread id}."""
        b = self.bridge
        now = time.time()
        sessions = {}
        for name, provider, age, running in [('recent', 'claude', 0, False), ('old_running', 'claude', 3600, True),
                                             ('old_idle', 'claude', 3600, False), ('gemini', 'gemini', 0, False)]:
            path = Path(self.tmp.name) / (name + '.jsonl')
            path.write_text(json.dumps({'uuid': 'u', 'type': 'user', 'message': {'content': name}}) + '\n')
            os.utime(path, (now - age, now - age))
            tid = '0b8e7c1e-0000-4000-8000-00000000000' + str(len(sessions))
            self._imported_thread(tid, provider, b.ROOT, path)
            if running:
                b.STATE['jobs']['f' * 31 + str(len(sessions))] = {'id': 'f' * 31 + str(len(sessions)), 'thread_id': tid, 'status': 'running'}
            sessions[name] = tid
        self._imported_thread('0b8e7c1e-0000-4000-8000-000000000009', 'claude', b.ROOT, '')  # no session file
        return sessions

    def _run_prereads(self):
        b = self.bridge
        read = []
        def history(item):
            read.append((item['id'], b.LOCK._is_owned()))
            return []
        with patch.object(b.native_sessions, 'history', side_effect=history):
            while b.preread_next(block=False):
                pass
        return read

    def test_preread_reads_changed_sessions_that_run_or_changed_lately(self):
        b = self.bridge
        sessions = self._preread_sessions()
        b.queue_preread()
        b.queue_preread()  # a session already waiting is not added twice
        read = self._run_prereads()
        self.assertEqual(sorted(read), sorted([(sessions['recent'], False), (sessions['old_running'], False)]),
                         'only running or recently written sessions (not Gemini), read without the state lock')
        b.queue_preread()
        self.assertEqual(self._run_prereads(), [], 'files unchanged since their pre-read')
        with (Path(self.tmp.name) / 'recent.jsonl').open('a') as handle:
            handle.write('{}\n')
        b.queue_preread()
        self.assertEqual(self._run_prereads(), [(sessions['recent'], False)])

    def test_preread_reads_a_codex_session_once_it_is_quiet(self):
        # Codex histories are parsed whole, so a file being written is read once it stops changing.
        b = self.bridge
        path = Path(self.tmp.name) / 'rollout.jsonl'
        path.write_text('{}\n')
        tid = '0b8e7c1e-0000-4000-8000-00000000000c'
        self._imported_thread(tid, 'codex', b.ROOT, path)
        def round_reads():
            b.queue_preread()
            return self._run_prereads()
        self.assertEqual(round_reads(), [], 'first seen in this round')
        self.assertEqual(round_reads(), [(tid, False)], 'unchanged since the previous round')
        self.assertEqual(round_reads(), [], 'already read')
        for _ in range(2):
            with path.open('a') as handle:
                handle.write('{}\n')
            self.assertEqual(round_reads(), [], 'still being written')
        self.assertEqual(round_reads(), [(tid, False)], 'quiet again')

    def _open_session_file(self, thread_id, path):
        """Read the session through native_sessions; return a check for its file still being open."""
        path.write_text(json.dumps({'uuid': 'u', 'type': 'user', 'message': {'content': 'hi'}}) + '\n')
        self.bridge.STATE['threads'][thread_id]['native_path'] = str(path)
        self.bridge.native_sessions.history(self.bridge.STATE['threads'][thread_id])
        def still_open():
            return any(os.readlink(f'/proc/self/fd/{fd}').startswith(str(path))
                       for fd in os.listdir('/proc/self/fd') if os.path.islink(f'/proc/self/fd/{fd}'))
        self.assertTrue(still_open())
        return still_open

    def test_deleted_session_file_is_closed_when_refresh_drops_its_thread(self):
        b = self.bridge
        b.MULTI = True
        path = Path(self.tmp.name) / 'imported.jsonl'
        self._imported_thread('claude-old', 'claude', b.ROOT, path)
        still_open = self._open_session_file('claude-old', path)
        path.unlink()
        with patch.object(b.native_sessions, 'discover', return_value=[]):
            b.refresh_native()
        self.assertNotIn('claude-old', b.STATE['threads'])
        self.assertFalse(still_open(), 'the deleted file no longer holds disk space')

    def test_deleted_session_file_of_a_kept_thread_is_closed_by_the_preread_scan(self):
        b = self.bridge
        tid = self._finished_bridge_thread()
        path = Path(self.tmp.name) / 'bridge-made.jsonl'
        still_open = self._open_session_file(tid, path)
        path.unlink()
        b.queue_preread()
        self.assertFalse(still_open())

    def test_preread_failure_is_logged_in_one_line_and_does_not_stop_others(self):
        b = self.bridge
        sessions = self._preread_sessions()
        b.queue_preread()
        read = []
        def history(item):
            if item['id'] == sessions['recent']:
                raise UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'invalid start byte')
            read.append(item['id'])
            return []
        output = io.StringIO()
        with patch.object(b.native_sessions, 'history', side_effect=history), patch('sys.stdout', output):
            while b.preread_next(block=False):
                pass
        self.assertEqual(read, [sessions['old_running']])
        self.assertEqual(output.getvalue(), 'Session pre-read failed: UnicodeDecodeError\n')

    def test_native_monitor_queues_prereads_after_each_refresh(self):
        b = self.bridge
        class StopLoop(Exception):
            pass
        calls = []
        def refresh():
            calls.append('refresh')
            raise OSError('locked store')
        output = io.StringIO()
        with patch.object(b, 'refresh_native', side_effect=refresh), \
             patch.object(b, 'queue_preread', side_effect=lambda: calls.append('preread')), \
             patch.object(b.time, 'sleep', side_effect=[None, StopLoop()]), patch('sys.stdout', output):
            with self.assertRaises(StopLoop):
                b.native_monitor()
        self.assertEqual(calls, ['refresh', 'preread', 'refresh', 'preread'])

    def test_saved_state_keeps_a_bounded_copy_of_each_session(self):
        b = self.bridge
        def thread(provider, turns, size, **fields):
            tid = self.submit(text='first')['thread_id']
            b.STATE['jobs'].clear()
            messages = [{'id': f'{tid}:{n}:{k}', 'role': 'user' if k == 0 else 'command', 'text': f'{n}.{k}'}
                        for n in range(turns) for k in range(size)]
            b.STATE['threads'][tid].update(provider=provider, messages=messages, **fields)
            return tid, messages[-1]
        native = Path(self.tmp.name) / 'session.jsonl'
        claude, claude_last = thread('claude', 100, 5, native_path=str(native))  # 500, its history read from its file
        codex, _ = thread('codex', 100, 5, native_path=str(native))
        gemini, gemini_last = thread('gemini', 357, 7, native_path=str(native))  # 2499: its history merges this copy
        own, _ = thread('claude', 500, 5)  # 2500, no session file yet: this copy is its history
        small, _ = thread('claude', 30, 5, native_path=str(native))
        with b.LOCK:
            b.save()
        saved = json.loads(b.STATE_FILE.read_text())['threads']
        lengths = {tid: len(saved[tid]['messages']) for tid in (claude, codex, gemini, own, small)}
        self.assertEqual(lengths, {claude: 200, codex: 200, gemini: 2002, own: 2000, small: 150})
        self.assertEqual(saved[claude]['messages'][-1], claude_last)
        self.assertEqual(saved[gemini]['messages'][-1], gemini_last)
        # Cut where a prompt starts: Gemini pairs the bridge's turns with its transcript by their prompts.
        self.assertEqual((saved[gemini]['messages'][0]['role'], saved[own]['messages'][0]['role']), ('user', 'user'))
        self.assertEqual(b.STATE['threads'][claude]['messages'], saved[claude]['messages'])

    def test_targeted_save_does_not_push_history_change_to_other_threads(self):
        b = self.bridge
        first = self.submit()
        second = self.submit()
        sub_a = b.subscribe_events(first['thread_id'])
        sub_b = b.subscribe_events(second['thread_id'])
        try:
            with b.LOCK:
                b.save({'history': True}, thread_ids={first['thread_id']})
            ev_a = sub_a.drain(0.05)
            ev_b = sub_b.drain(0.05)
            self.assertTrue(any(k == 'changes' and p.get('history') for k, p in ev_a))
            self.assertFalse(any(k == 'changes' and p.get('history') for k, p in ev_b))
        finally:
            b.unsubscribe_events(sub_a)
            b.unsubscribe_events(sub_b)

    def test_poll_watched_threads_pushes_local_output_directly_over_sse(self):
        b = self.bridge
        new = self.submit()
        tid = new['thread_id']
        path = Path(self.tmp.name) / 'live-claude.jsonl'
        path.write_text(json.dumps({'uuid': 'u0', 'type': 'user', 'message': {'content': 'old'}}) + '\n', encoding='utf-8')
        with b.LOCK:
            b.STATE['threads'][tid]['native_path'] = str(path)
            b.STATE['jobs'][new['job_id']]['status'] = 'completed'
            rev_before = b.STATE['revision']
        sub = b.subscribe_events(tid)
        watch_states = {}
        try:
            # First tick records baseline without replaying old history.
            b.poll_watched_threads(watch_states)
            self.assertEqual(sub.drain(0.02), [])
            # Local IDE appends a tool call and assistant reply.
            with path.open('a', encoding='utf-8') as handle:
                handle.write(json.dumps({'uuid': 'a2', 'type': 'assistant', 'message': {
                    'stop_reason': 'end_turn',
                    'content': [
                        {'type': 'text', 'text': '本地实时输出'},
                        {'type': 'tool_use', 'id': 'tu1', 'name': 'Bash', 'input': {'command': 'nvidia-smi'}},
                    ],
                }}) + '\n')
            b.poll_watched_threads(watch_states)
            received = sub.drain(0.05)
            stream_events = [p for k, p in received if k == 'stream']
            self.assertTrue(any(p.get('op') == 'done' and p.get('role') == 'assistant' and p.get('text') == '本地实时输出' for p in stream_events))
            self.assertTrue(any(p.get('op') == 'message' and p.get('role') == 'command' and '$ nvidia-smi' in p.get('text', '') for p in stream_events))
            # Direct SSE push must NOT rewrite state.json on every local append.
            self.assertEqual(b.STATE['revision'], rev_before)
        finally:
            b.unsubscribe_events(sub)

    def test_codex_and_claude_stream_live_command_output(self):
        b = self.bridge
        b.MULTI = True
        # 1. Codex live commandExecution streaming
        with b.LOCK:
            cnew = b.submit(None, {'text': 'check gpu', 'confirmed': True}, {'provider': 'codex', 'root': str(b.ROOT)})
        ctid = cnew['thread_id']
        csub = b.subscribe_events(ctid)
        class FakeCodexCmd:
            def __init__(self):
                self._out_q = __import__('queue').Queue()
                self.stdin = self
                self.stdout = self._iter_out()
                self.closed = False
            def write(self, data):
                for raw in data.splitlines():
                    if not raw.strip():
                        continue
                    method = json.loads(raw).get('method')
                    if method == 'initialize':
                        self._out_q.put(json.dumps({'id': 1, 'result': {}}))
                    elif method == 'thread/start':
                        self._out_q.put(json.dumps({'id': 2, 'result': {'thread': {'id': 'codex-cmd-1'}}}))
                    elif method == 'turn/start':
                        self._out_q.put(json.dumps({'id': 3, 'result': {'turn': {'id': 't1'}}}))
                        self._out_q.put(json.dumps({'method': 'item/started', 'params': {'item': {'id': 'cmd1', 'type': 'commandExecution', 'command': 'echo hi'}}}))
                        self._out_q.put(json.dumps({'method': 'item/commandExecution/outputDelta', 'params': {'itemId': 'cmd1', 'delta': 'hi\n'}}))
                        self._out_q.put(json.dumps({'method': 'item/completed', 'params': {'item': {'id': 'cmd1', 'type': 'commandExecution', 'command': 'echo hi', 'aggregatedOutput': 'hi\n', 'exitCode': 0}}}))
                        self._out_q.put(json.dumps({'method': 'item/completed', 'params': {'item': {'id': 'm1', 'type': 'agentMessage', 'text': 'Done', 'phase': 'final_answer'}}}))
                        self._out_q.put(json.dumps({'method': 'turn/completed', 'params': {'turn': {'id': 't1', 'status': 'completed'}}}))
                        self._out_q.put(None)
            def flush(self): pass
            def close(self): self.closed = True
            def _iter_out(self):
                while True:
                    item = self._out_q.get(timeout=5)
                    if item is None:
                        break
                    yield item + '\n'
            def wait(self, timeout=None): return 0
            def poll(self): return 0 if self.closed else None
        try:
            with patch.object(b.native_sessions, 'codex_binary', return_value='codex'), \
                 patch.object(b.subprocess, 'Popen', side_effect=lambda *a, **kw: FakeCodexCmd()):
                b.execute(b.STATE['jobs'][cnew['job_id']])
            cevents = [p for k, p in csub.drain(0.1) if k == 'stream']
            cmd_deltas = ''.join(p['delta'] for p in cevents if p.get('op') == 'delta' and p.get('role') == 'command')
            self.assertIn('$ echo hi', cmd_deltas)
            self.assertIn('hi\n', cmd_deltas)
            self.assertTrue(any(p.get('op') == 'done' and p.get('role') == 'command' for p in cevents))
        finally:
            b.unsubscribe_events(csub)

        # 2. Claude tool_use + tool_result streaming
        clnew = self.submit()
        cltid = clnew['thread_id']
        clsub = b.subscribe_events(cltid)
        def claude_proc(*args, **kwargs):
            class Process:
                stdin = io.StringIO()
                stdout = io.StringIO('\n'.join(json.dumps(e) for e in [
                    {'type': 'system', 'subtype': 'init'},
                    {'type': 'stream_event', 'event': {'type': 'message_start'}},
                    {'type': 'stream_event', 'event': {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'tool_use', 'id': 'tu9', 'name': 'Bash'}}},
                    {'type': 'stream_event', 'event': {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'input_json_delta', 'partial_json': '{"command":"uname -a"}'}}},
                    {'type': 'stream_event', 'event': {'type': 'content_block_stop', 'index': 0}},
                    {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'tu9', 'content': 'Linux 217'}]}},
                    {'type': 'assistant', 'uuid': 'u-final', 'message': {'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': 'All good'}]}},
                    {'type': 'result', 'result': 'All good', 'is_error': False},
                ]))
                def wait(self, timeout=None): return 0
            return Process()
        try:
            with patch.object(b.subprocess, 'Popen', side_effect=claude_proc):
                b.execute(b.STATE['jobs'][clnew['job_id']])
            clevents = [p for k, p in clsub.drain(0.1) if k == 'stream']
            cmd_dones = [p for p in clevents if p.get('op') == 'done' and p.get('role') == 'command']
            self.assertTrue(any('$ uname -a' in p.get('text', '') and 'Linux 217' in p.get('text', '') for p in cmd_dones))
        finally:
            b.unsubscribe_events(clsub)

    def test_relay_routes_reach_the_relay_list(self):
        """Settings add and drop internal-network devices; /relay/<id>/... goes to the device; /projects lists them."""
        b = self.bridge
        calls = []

        class Stub:
            items = {}
            def listing(self, detail=False):
                return [{'id': '130', 'label': '130', 'online': True, **({'address': 'u@h'} if detail else {})}] if self.items else []
            def add(self, label, address):
                calls.append(('add', label, address))
                if address == 'bad':
                    raise b.relays.RelayError('地址格式应为 用户名@地址')
                self.items = {'130': {}}
                return self.listing(True)[0]
            def remove(self, relay_id):
                calls.append(('remove', relay_id))
                found, self.items = bool(self.items), {}
                return found
            def proxy(self, handler, method):
                calls.append(('proxy', method, handler.path))
                handler.send_json(200, {'via': 'relay'})
        b.RELAYS = Stub()
        server = ThreadingHTTPServer(('127.0.0.1', 0), b.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        def call(path, body=None):
            req = urllib.request.Request(f'http://127.0.0.1:{server.server_port}' + path, data=None if body is None else json.dumps(body).encode(),
                                         headers={'X-Voiceide-Bridge-Token': 'test-token', **({'Content-Type': 'application/json'} if body is not None else {})})
            try:
                with urllib.request.urlopen(req, timeout=5) as response:
                    return response.status, json.load(response)
            except urllib.error.HTTPError as exc:
                return exc.code, json.load(exc)
        self.assertNotIn('relays', call('/projects')[1], 'no relays, no field')
        self.assertEqual(call('/relays', {'label': '130', 'address': 'bad'}), (400, {'error': '地址格式应为 用户名@地址'}))
        self.assertEqual(call('/relays', {'label': 130}), (400, {'error': '请填写名称和地址'}))
        code, data = call('/relays', {'label': '130', 'address': 'u@h'})
        self.assertEqual((code, data['relay']['id']), (200, '130'))
        self.assertEqual(call('/projects')[1]['relays'], [{'id': '130', 'label': '130', 'online': True}])
        self.assertEqual(call('/relays'), (200, {'relays': [{'id': '130', 'label': '130', 'online': True, 'address': 'u@h'}]}))
        self.assertEqual(call('/relay/130/projects?x=1'), (200, {'via': 'relay'}))
        self.assertEqual(call('/relay/130/threads/abc/turns', {'text': 'hi'}), (200, {'via': 'relay'}))
        self.assertEqual(call('/relays/130/remove', {}), (200, {'relays': []}))
        self.assertEqual(call('/relays/130/remove', {}), (404, {'error': '没有这台内网设备'}))
        self.assertEqual(calls, [('add', '130', 'bad'), ('add', '130', 'u@h'), ('proxy', 'GET', '/relay/130/projects?x=1'),
                                 ('proxy', 'POST', '/relay/130/threads/abc/turns'), ('remove', '130'), ('remove', '130')])
    # 权限: below full access the CLI asks before acting, the page answers, and the answer goes back to the CLI.
    def _scripted_process(self, replies, close_ends_output=True):
        """A CLI process whose stdout is fed by `replies(line)`, called with every line written to its stdin. Without
        close_ends_output it goes on printing after its stdin is closed, as Claude does, until a reply gives None."""
        import queue as queue_module
        out, written = queue_module.Queue(), []
        class Process:
            pid = 2 ** 22 + 1  # no such process (pid_max is 2 ** 22)
            stderr = io.StringIO('')
            returncode = None
            def __init__(self):
                self.stdout = iter(out.get, None)
                self.stdin = self
                self.closed = False
            def write(self, data):
                for raw in data.splitlines():
                    if raw.strip():
                        written.append(json.loads(raw))
                        for line in replies(written[-1]) or ():
                            out.put(None if line is None else json.dumps(line) + '\n')
            def flush(self): pass
            def close(self):
                if not self.closed:
                    self.closed = True
                    if close_ends_output:
                        out.put(None)
            def wait(self, timeout=None): return 0
            def poll(self): return 0 if self.closed else None
        return Process, written

    def _until(self, predicate, timeout=5):
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self.bridge.LOCK:
                if predicate():
                    return True
            time.sleep(0.02)
        self.fail('timed out')

    def test_permission_modes_reach_the_cli(self):
        b = self.bridge
        commands = []
        def process(command, **kwargs):
            commands.append(command)
            raise OSError('stop here')
        for permission, flags in [('full', ['--permission-mode', 'bypassPermissions']),
                                  ('ask', ['--permission-mode', 'manual', '--permission-prompt-tool', 'stdio']),
                                  ('edits', ['--permission-mode', 'acceptEdits', '--permission-prompt-tool', 'stdio']),
                                  ('auto', ['--permission-mode', 'auto', '--permission-prompt-tool', 'stdio'])]:
            with b.LOCK:
                new = b.submit(None, {'text': 'hi', 'confirmed': True, 'permission': permission})
            with patch.object(b.subprocess, 'Popen', side_effect=process):
                b.execute(b.STATE['jobs'][new['job_id']])
            joined = ' '.join(commands[-1])
            self.assertIn(' '.join(flags), joined, permission)
            self.assertEqual(b.STATE['threads'][new['thread_id']]['permission'], permission, 'the session keeps its mode')
        with self.assertRaises(ValueError):
            with b.LOCK:
                b.submit(None, {'text': 'hi', 'confirmed': True, 'permission': 'root'})
        # The next turn keeps the session's mode when the page sends none.
        with b.LOCK:
            again = b.submit(new['thread_id'], {'text': 'more', 'confirmed': True})
        self.assertEqual(b.STATE['jobs'][again['job_id']]['permission'], 'auto')

    def test_claude_asks_and_the_page_answers(self):
        b = self.bridge
        with b.LOCK:
            new = b.submit(None, {'text': 'make files', 'confirmed': True, 'permission': 'ask'})
        tid = new['thread_id']
        def ask(n, tool, tool_input):
            return {'type': 'control_request', 'request_id': f'req-{n}', 'request': {'subtype': 'can_use_tool', 'tool_name': tool, 'input': tool_input}}
        def replies(msg):
            if msg.get('type') == 'user':
                return [{'type': 'system', 'subtype': 'init'}, ask(1, 'Bash', {'command': 'touch y.txt', 'description': 'make y'})]
            if msg.get('type') == 'control_response':
                rid = msg['response']['request_id']
                if rid == 'req-1':  # allowed for the session: the next Bash call does not ask the page
                    return [ask(2, 'Bash', {'command': 'ls'}), ask(3, 'Write', {'file_path': '/tmp/x.txt', 'content': 'hi'})]
                if rid == 'req-3':
                    return [ask(4, 'AskUserQuestion', {'questions': []}), {'type': 'result', 'result': 'done', 'is_error': False}]
            return []
        Process, written = self._scripted_process(replies)
        with patch.object(b.subprocess, 'Popen', side_effect=lambda *a, **kw: Process()):
            runner = threading.Thread(target=b.execute, args=(b.STATE['jobs'][new['job_id']],))
            runner.start()
            self._until(lambda: any(a['status'] == 'pending' for a in b.STATE['jobs'][new['job_id']].get('approvals', ())))
            # The list says the session waits, and its history ends with the request as a card.
            listed = next(t for p in b.snapshot()['projects'] for t in p['threads'] if t['id'] == tid)
            self.assertEqual((listed['approvals_pending'], listed['permission']), (1, 'ask'))
            card = b.public_approval(b.STATE['jobs'][new['job_id']]['approvals'][0])
            self.assertEqual({k: card[k] for k in ('id', 'kind', 'title', 'detail', 'note', 'status')},
                             {'id': 'req-1', 'kind': 'command', 'title': '运行命令', 'detail': 'touch y.txt', 'note': 'make y', 'status': 'pending'})
            self.assertIsNone(b.answer_approval(tid, 'req-9', 'allow'), 'no such request')
            self.assertEqual(b.answer_approval(tid, 'req-1', 'allow_session')['status'], 'allowed')
            self.assertIsNone(b.answer_approval(tid, 'req-1', 'deny'), 'answered once only')
            self._until(lambda: any(a['id'] == 'req-3' and a['status'] == 'pending' for a in b.STATE['jobs'][new['job_id']].get('approvals', ())))
            write = b.STATE['jobs'][new['job_id']]['approvals'][-1]
            self.assertEqual((write['kind'], write['title'], write['path'], write['detail']), ('file', '写入文件', '/tmp/x.txt', 'hi'))
            self.assertEqual(b.answer_approval(tid, 'req-3', 'deny')['status'], 'denied')
            runner.join(5)
        answers = {m['response']['request_id']: m['response']['response'] for m in written if m.get('type') == 'control_response'}
        self.assertEqual(answers['req-1'], {'behavior': 'allow', 'updatedInput': {'command': 'touch y.txt', 'description': 'make y'}})
        self.assertEqual(answers['req-2'], {'behavior': 'allow', 'updatedInput': {'command': 'ls'}}, 'Bash allowed for the session')
        self.assertEqual(answers['req-3']['behavior'], 'deny')
        self.assertEqual(answers['req-4']['behavior'], 'allow', 'asking the user needs no approval')
        self.assertEqual([a['id'] for a in b.STATE['jobs'][new['job_id']]['approvals']], ['req-1', 'req-3'])
        self.assertEqual(b.STATE['jobs'][new['job_id']]['status'], 'completed')
        listed = next(t for p in b.snapshot()['projects'] for t in p['threads'] if t['id'] == tid)
        self.assertNotIn('approvals_pending', listed)

    def test_the_list_says_when_the_newest_pending_request_came(self):
        b = self.bridge
        tid = self.submit(permission='ask')['thread_id']
        with b.LOCK:
            job = b.claim_job()
        listed = lambda: next(t for p in b.snapshot()['projects'] for t in p['threads'] if t['id'] == tid)
        self.assertNotIn('approval_at', listed())
        job['approvals'] = [{'id': 'r1', 'status': 'pending', 'created_at': 100.5}, {'id': 'r2', 'status': 'allowed', 'created_at': 300.0},
                            {'id': 'r3', 'status': 'pending', 'created_at': 200.25}]
        self.assertEqual((listed()['approvals_pending'], listed()['approval_at']), (2, 200.25))
        job['approvals'][2]['status'] = 'denied'
        self.assertEqual((listed()['approvals_pending'], listed()['approval_at']), (1, 100.5))
        job['approvals'][0]['status'] = 'expired'
        self.assertNotIn('approvals_pending', listed())
        self.assertNotIn('approval_at', listed())

    def test_a_stopped_turn_drops_its_requests(self):
        b = self.bridge
        with b.LOCK:
            new = b.submit(None, {'text': 'go', 'confirmed': True, 'permission': 'ask'})
        def replies(msg):
            if msg.get('type') == 'user':
                return [{'type': 'control_request', 'request_id': 'r1', 'request': {'subtype': 'can_use_tool', 'tool_name': 'Bash', 'input': {'command': 'rm -rf build'}}}]
            return []
        Process, written = self._scripted_process(replies)
        procs = []
        def start(*a, **kw):
            procs.append(Process())
            return procs[-1]
        with patch.object(b.subprocess, 'Popen', side_effect=start), patch.object(b, 'interrupt_job', side_effect=lambda handle: procs[0].close()):
            runner = threading.Thread(target=b.execute, args=(b.STATE['jobs'][new['job_id']],))
            runner.start()
            self._until(lambda: b.STATE['jobs'][new['job_id']].get('approvals'))
            b.stop_thread(new['thread_id'])
            runner.join(5)
        self.assertEqual(b.STATE['jobs'][new['job_id']]['approvals'][0]['status'], 'expired')
        self.assertIsNone(b.answer_approval(new['thread_id'], 'r1', 'allow'))

    @staticmethod
    def _ask(request_id, tool, tool_input):
        return {'type': 'control_request', 'request_id': request_id, 'request': {'subtype': 'can_use_tool', 'tool_name': tool, 'input': tool_input}}

    def test_a_request_claude_makes_after_its_turn_ended_is_not_offered(self):
        # Claude's input is closed at its first result, yet a message it took meanwhile runs as one more turn: a
        # request made there can never be answered, so the page gets a note instead of a card.
        b = self.bridge
        with b.LOCK:
            new = b.submit(None, {'text': 'go', 'confirmed': True, 'permission': 'ask'})
        tid = new['thread_id']
        def replies(msg):
            if msg.get('type') == 'user' and not msg.get('uuid'):
                return [{'type': 'system', 'subtype': 'init'}]
            if msg.get('type') == 'user':
                return [{'type': 'user', 'isReplay': True, 'uuid': msg['uuid'], 'message': {'content': msg['message']['content']}},
                        {'type': 'result', 'is_error': False, 'result': 'first'},
                        self._ask('late-1', 'Bash', {'command': 'make\nmake install'}),
                        {'type': 'result', 'is_error': False, 'result': 'I could not build it'}, None]
            return []
        Process, written = self._scripted_process(replies, close_ends_output=False)
        with patch.object(b.subprocess, 'Popen', side_effect=lambda *a, **kw: Process()):
            runner = threading.Thread(target=b.execute, args=(b.STATE['jobs'][new['job_id']],), daemon=True)
            runner.start()
            self._until(lambda: b.RUNNING.get(new['job_id'], {}).get('steer'))
            b.post_turn(tid, {'text': 'then build it', 'confirmed': True, 'mode': 'steer'})
            runner.join(5)
        job = b.STATE['jobs'][new['job_id']]
        self.assertEqual(job['status'], 'completed')
        self.assertEqual(job.get('approvals', []), [], 'no card that cannot be answered')
        self.assertIsNone(b.answer_approval(tid, 'late-1', 'allow'))
        self.assertEqual([m for m in written if m.get('type') == 'control_response'], [])
        note = {'id': job['id'] + ':unanswered:late-1', 'role': 'system', 'phase': None,
                'text': '这一步需要批准，但这一轮已经结束，没有执行：运行命令 make'}
        self.assertIn(note, [{k: v for k, v in row.items() if k != 'timestamp'} for row in b.STATE['threads'][tid]['messages']])
        # A session file has no such note: the history of a session read from its file shows it all the same.
        path = Path(self.tmp.name) / 'native.jsonl'
        rows = [{'uuid': 'u1', 'parentUuid': None, 'type': 'user', 'message': {'content': 'go'}},
                {'uuid': 'a1', 'parentUuid': 'u1', 'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'first'}]}}]
        path.write_text(''.join(json.dumps(r) + '\n' for r in rows))
        b.STATE['threads'][tid]['native_path'] = str(path)
        messages = self._bridge_server()(f'/threads/{tid}')[1]['messages']
        self.assertEqual([m['id'] for m in messages], ['u1', 'a1', note['id']])
        self.assertEqual({k: v for k, v in messages[-1].items() if k != 'timestamp'}, note)

    def test_an_answer_that_cannot_reach_claude_is_not_reported_as_given(self):
        b = self.bridge
        with b.LOCK:
            new = b.submit(None, {'text': 'go', 'confirmed': True, 'permission': 'ask'})
        tid = new['thread_id']
        Process, written = self._scripted_process(lambda msg: [self._ask('r1', 'Bash', {'command': 'make'})] if msg.get('type') == 'user' else [])
        procs = []
        def start(*args, **kwargs):
            procs.append(Process())
            return procs[-1]
        request = self._bridge_server()
        with patch.object(b.subprocess, 'Popen', side_effect=start):
            runner = threading.Thread(target=b.execute, args=(b.STATE['jobs'][new['job_id']],), daemon=True)
            runner.start()
            self._until(lambda: b.STATE['jobs'][new['job_id']].get('approvals'))
            def gone(data):
                raise BrokenPipeError(32, 'Broken pipe')
            procs[0].write = gone  # Claude has stopped reading
            with self.assertRaises(urllib.error.HTTPError) as refused:
                request(f'/threads/{tid}/approvals/r1', {'decision': 'allow'})
            self.assertEqual(refused.exception.code, 409)
            self.assertEqual(b.STATE['jobs'][new['job_id']]['approvals'][0]['status'], 'expired')
            procs[0].close()
            runner.join(5)
        self.assertNotIn('decision', b.STATE['jobs'][new['job_id']]['approvals'][0])

    def test_a_request_claude_cancels_leaves_the_page(self):
        b = self.bridge
        with b.LOCK:
            new = b.submit(None, {'text': 'go', 'confirmed': True, 'permission': 'ask'})
        tid = new['thread_id']
        def replies(msg):
            if msg.get('type') == 'user':
                return [self._ask('r1', 'Bash', {'command': 'sleep 100'}), {'type': 'control_cancel_request', 'request_id': 'r1'},
                        self._ask('r2', 'Write', {'file_path': '/tmp/x', 'content': 'x'})]
            if msg.get('type') == 'control_response':
                return [{'type': 'result', 'is_error': False, 'result': 'done'}]
            return []
        Process, written = self._scripted_process(replies)
        with patch.object(b.subprocess, 'Popen', side_effect=lambda *a, **kw: Process()):
            runner = threading.Thread(target=b.execute, args=(b.STATE['jobs'][new['job_id']],), daemon=True)
            runner.start()
            job = b.STATE['jobs'][new['job_id']]
            self._until(lambda: len(job.get('approvals', ())) == 2)
            self.assertEqual([(a['id'], a['status']) for a in job['approvals']], [('r1', 'expired'), ('r2', 'pending')])
            listed = next(t for p in b.snapshot()['projects'] for t in p['threads'] if t['id'] == tid)
            self.assertEqual(listed['approvals_pending'], 1)
            self.assertIsNone(b.answer_approval(tid, 'r1', 'allow'))
            self.assertEqual(b.answer_approval(tid, 'r2', 'deny')['status'], 'denied')
            runner.join(5)
        self.assertEqual([m['response']['request_id'] for m in written if m.get('type') == 'control_response'], ['r2'])
        self.assertEqual(job['status'], 'completed')

    def test_allowing_a_tool_for_the_session_answers_its_other_waiting_requests(self):
        b = self.bridge
        with b.LOCK:
            new = b.submit(None, {'text': 'go', 'confirmed': True, 'permission': 'ask'})
        tid = new['thread_id']
        def replies(msg):
            if msg.get('type') == 'user':
                # Calls made side by side (or by subagents) ask at once.
                return [self._ask('r1', 'Bash', {'command': 'ls'}), self._ask('r2', 'Write', {'file_path': '/tmp/x', 'content': 'x'}),
                        self._ask('r3', 'Bash', {'command': 'pwd'})]
            if msg.get('type') == 'control_response' and msg['response']['request_id'] == 'r2':
                return [{'type': 'result', 'is_error': False, 'result': 'done'}]
            return []
        Process, written = self._scripted_process(replies)
        with patch.object(b.subprocess, 'Popen', side_effect=lambda *a, **kw: Process()):
            runner = threading.Thread(target=b.execute, args=(b.STATE['jobs'][new['job_id']],), daemon=True)
            runner.start()
            job = b.STATE['jobs'][new['job_id']]
            self._until(lambda: len(job.get('approvals', ())) == 3)
            self.assertEqual(b.answer_approval(tid, 'r1', 'allow_session')['status'], 'allowed')
            self.assertEqual([(a['id'], a['status']) for a in job['approvals']], [('r1', 'allowed'), ('r2', 'pending'), ('r3', 'allowed')])
            self.assertNotIn('tool', b.public_approval(job['approvals'][0]))
            b.answer_approval(tid, 'r2', 'deny')
            runner.join(5)
        answers = [(m['response']['request_id'], m['response']['response']['behavior']) for m in written if m.get('type') == 'control_response']
        self.assertEqual(answers, [('r1', 'allow'), ('r3', 'allow'), ('r2', 'deny')])
        self.assertEqual(job['status'], 'completed')

    def test_codex_asks_and_the_page_answers(self):
        b = self.bridge
        b.MULTI = True
        with b.LOCK:
            new = b.submit(None, {'text': 'edit', 'confirmed': True, 'permission': 'ask'}, {'provider': 'codex', 'root': str(b.ROOT)})
        tid = new['thread_id']
        def replies(msg):
            method = msg.get('method')
            if method == 'initialize':
                return [{'id': 1, 'result': {}}]
            if method == 'thread/start':
                return [{'id': 2, 'result': {'thread': {'id': 'codex-9'}}}]
            if method == 'turn/start':
                return [{'id': 3, 'result': {'turn': {'id': 't1'}}},
                        {'method': 'item/started', 'params': {'threadId': 'codex-9', 'item': {'id': 'f1', 'type': 'fileChange', 'changes': [{'path': 'a.py', 'diff': '+x = 1'}]}}},
                        {'id': 40, 'method': 'item/fileChange/requestApproval', 'params': {'threadId': 'codex-9', 'turnId': 't1', 'itemId': 'f1', 'startedAtMs': 1}}]
            if msg.get('id') == 40:
                return [{'id': 41, 'method': 'item/commandExecution/requestApproval',
                         'params': {'threadId': 'codex-9', 'turnId': 't1', 'itemId': 'c1', 'startedAtMs': 1, 'command': 'pytest -q', 'cwd': '/w', 'reason': 'run the tests'}}]
            if msg.get('id') == 41:
                return [{'method': 'turn/completed', 'params': {'turn': {'id': 't1', 'status': 'completed'}}}]
            return []
        Process, written = self._scripted_process(replies)
        with patch.object(b.native_sessions, 'codex_binary', return_value='codex'), \
             patch.object(b.subprocess, 'Popen', side_effect=lambda *a, **kw: Process()):
            runner = threading.Thread(target=b.execute, args=(b.STATE['jobs'][new['job_id']],))
            runner.start()
            job = b.STATE['jobs'][new['job_id']]
            self._until(lambda: job.get('approvals'))
            first = b.public_approval(job['approvals'][0])
            self.assertEqual((first['kind'], first['title'], first['path'], first['detail']), ('file', '修改文件', 'a.py', '+x = 1'))
            b.answer_approval(tid, first['id'], 'allow')
            self._until(lambda: len(job['approvals']) == 2)
            second = b.public_approval(job['approvals'][1])
            self.assertEqual((second['kind'], second['detail'], second['note'], second['path']), ('command', 'pytest -q', 'run the tests', '/w'))
            b.answer_approval(tid, second['id'], 'allow_session')
            runner.join(5)
        start = next(m for m in written if m.get('method') == 'thread/start')['params']
        turn = next(m for m in written if m.get('method') == 'turn/start')['params']
        self.assertEqual((start['approvalPolicy'], start['sandbox']), ('untrusted', 'read-only'))
        self.assertEqual((turn['approvalPolicy'], turn['sandboxPolicy']), ('untrusted', {'type': 'readOnly'}))
        self.assertEqual([(m['id'], m['result']) for m in written if m.get('id') in (40, 41)],
                         [(40, {'decision': 'accept'}), (41, {'decision': 'acceptForSession'})])
        self.assertEqual(job['status'], 'completed')

    def test_codex_speed_reaches_turn_start_and_uses_resolved_model(self):
        b = self.bridge
        b.MULTI = True
        root = Path(self.tmp.name)
        cache = root / '.codex' / 'models_cache.json'
        cache.parent.mkdir(exist_ok=True)
        cache.write_text(json.dumps({'models': [
            {'slug': 'model-a', 'service_tiers': [{'id': 'priority', 'name': 'Fast'}]},
            {'slug': 'model-b', 'additional_speed_tiers': ['fast'], 'supported_reasoning_levels': [{'effort': 'high'}]},
            {'slug': 'plain', 'service_tiers': []},
        ]}))
        project = {'provider': 'codex', 'root': str(root)}
        with patch.object(b.native_sessions, 'HOME', root), patch.object(b.native_sessions, 'codex_turn_speed_available', return_value=True):
            for speed, model, resolved, expected in [
                (None, 'default', 'model-a', None), ('standard', 'default', 'model-a', 'default'),
                ('fast', 'default', 'model-a', 'priority'), ('fast', 'model-b', 'model-b', 'fast'),
                ('fast', 'default', 'plain', 'unsupported'),
            ]:
                with self.subTest(speed=speed, model=model, resolved=resolved), b.LOCK:
                    payload = {'confirmed': True, 'text': 'next', 'model': model}
                    if speed:
                        payload['speed'] = speed
                    if model == 'model-b':
                        with self.assertRaises(ValueError):
                            b.submit(None, {**payload, 'thinking': 'invalid'}, project)
                        payload['thinking'] = 'high'
                    posted = b.submit(None, payload, project)
                    job = b.STATE['jobs'][posted['job_id']]
                    self.assertEqual(job.get('speed'), speed)
                def replies(msg):
                    return {'initialize': [{'id': 1, 'result': {}}],
                            'thread/start': [{'id': 2, 'result': {'thread': {'id': 'c'}, 'model': resolved}}],
                            'turn/start': [{'id': 3, 'result': {'turn': {'id': 't'}}},
                                           {'method': 'turn/completed', 'params': {'turn': {'id': 't', 'status': 'completed'}}}]}.get(msg.get('method'), [])
                process, written = self._scripted_process(replies)
                with patch.object(b.native_sessions, 'codex_binary', return_value='codex'), patch.object(b.subprocess, 'Popen', side_effect=lambda *a, **kw: process()):
                    b.execute(job)
                turns = [m['params'] for m in written if m.get('method') == 'turn/start']
                if expected == 'unsupported':
                    self.assertEqual(turns, [])
                    self.assertIn('未提供 Fast', job['error'])
                else:
                    self.assertEqual(len(turns), 1)
                    self.assertEqual(turns[0].get('serviceTierForTurn'), expected)
                    self.assertEqual(turns[0].get('effort'), payload.get('thinking'))
                    self.assertNotIn('serviceTier', turns[0])
            for provider, model, speed in [('codex', 'plain', 'fast'), ('claude', 'default', 'fast'), ('codex', 'default', 'invalid')]:
                with self.assertRaises(ValueError), b.LOCK:
                    b.submit(None, {'text': 'x', 'confirmed': True, 'model': model, 'speed': speed}, {**project, 'provider': provider})

    def test_codex_speed_change_during_a_turn_is_queued(self):
        b = self.bridge
        models = [{'id': 'default', 'provider': 'codex', 'fast_tier': 'priority'}]
        with patch.object(b, 'model_catalog', return_value=models), b.LOCK:
            first = self._codex_thread()
            running = b.claim_job()
            b.RUNNING[running['id']] = {'steer': lambda *args: True}
            payload = {'text': 'next', 'confirmed': True, 'mode': 'steer', 'speed': 'fast'}
            queued = b.submit(first['thread_id'], payload)
            self.assertEqual(queued['status'], 'waiting')
            self.assertEqual(b.STATE['jobs'][queued['job_id']]['speed'], 'fast')
            running['speed'] = 'fast'
            inherited = b.submit(first['thread_id'], {'text': 'follow native', 'confirmed': True, 'mode': 'steer'})
            self.assertEqual(inherited['status'], 'waiting')
            self.assertNotIn('speed', b.STATE['jobs'][inherited['job_id']])
            inserted = b.submit(first['thread_id'], payload)
            self.assertEqual(inserted['status'], 'steered')
            b.requeue_steer(running, inserted['message_id'])
            self.assertEqual(b.STATE['jobs'][running['steers'][0]['queued_as']]['speed'], 'fast')

    def test_a_codex_subagent_file_change_request_shows_its_changes(self):
        b = self.bridge
        b.MULTI = True
        with b.LOCK:
            new = b.submit(None, {'text': 'edit', 'confirmed': True, 'permission': 'ask'}, {'provider': 'codex', 'root': str(b.ROOT)})
        def replies(msg):
            method = msg.get('method')
            if method == 'initialize':
                return [{'id': 1, 'result': {}}]
            if method == 'thread/start':
                return [{'id': 2, 'result': {'thread': {'id': 'main'}}}]
            if method == 'turn/start':
                # A subagent's events come under its own thread id.
                return [{'id': 3, 'result': {'turn': {'id': 't1'}}},
                        {'method': 'item/started', 'params': {'threadId': 'sub-1', 'item': {'id': 'f9', 'type': 'fileChange', 'changes': [{'path': 'b.py', 'diff': '-old\n+new'}]}}},
                        {'id': 50, 'method': 'item/fileChange/requestApproval', 'params': {'threadId': 'sub-1', 'turnId': 'st', 'itemId': 'f9'}}]
            if msg.get('id') == 50:
                return [{'method': 'turn/completed', 'params': {'turn': {'id': 't1', 'status': 'completed'}}}]
            return []
        Process, written = self._scripted_process(replies)
        with patch.object(b.native_sessions, 'codex_binary', return_value='codex'), \
             patch.object(b.subprocess, 'Popen', side_effect=lambda *a, **kw: Process()):
            runner = threading.Thread(target=b.execute, args=(b.STATE['jobs'][new['job_id']],))
            runner.start()
            job = b.STATE['jobs'][new['job_id']]
            self._until(lambda: job.get('approvals'))
            card = b.public_approval(job['approvals'][0])
            b.answer_approval(new['thread_id'], card['id'], 'deny')
            runner.join(5)
        self.assertEqual((card['kind'], card['path'], card['detail']), ('file', 'b.py', '-old\n+new'))
        self.assertEqual(job['status'], 'completed')

    def test_codex_auto_review_and_full_access(self):
        b = self.bridge
        b.MULTI = True
        for permission, expected in [('auto', ('on-request', 'workspace-write', {'type': 'workspaceWrite'}, 'auto_review')),
                                     ('edits', ('on-request', 'workspace-write', {'type': 'workspaceWrite'}, 'user')),
                                     ('ask', ('untrusted', 'read-only', {'type': 'readOnly'}, 'user')),
                                     ('full', ('never', 'danger-full-access', {'type': 'dangerFullAccess'}, None))]:
            with b.LOCK:
                new = b.submit(None, {'text': 'x', 'confirmed': True, 'permission': permission}, {'provider': 'codex', 'root': str(b.ROOT)})
            def replies(msg):
                method = msg.get('method')
                return {'initialize': [{'id': 1, 'result': {}}], 'thread/start': [{'id': 2, 'result': {'thread': {'id': 'c'}}}],
                        'turn/start': [{'id': 3, 'result': {'turn': {'id': 't'}}}, {'method': 'turn/completed', 'params': {'turn': {'id': 't', 'status': 'completed'}}}]}.get(method, [])
            Process, written = self._scripted_process(replies)
            with patch.object(b.native_sessions, 'codex_binary', return_value='codex'), \
                 patch.object(b.subprocess, 'Popen', side_effect=lambda *a, **kw: Process()):
                b.execute(b.STATE['jobs'][new['job_id']])
            start = next(m for m in written if m.get('method') == 'thread/start')['params']
            turn = next(m for m in written if m.get('method') == 'turn/start')['params']
            self.assertEqual((start['approvalPolicy'], start['sandbox'], turn['sandboxPolicy'], turn.get('approvalsReviewer')), expected, permission)
            self.assertEqual(start.get('approvalsReviewer'), expected[3])

    def test_a_requeued_message_keeps_the_permission_it_was_sent_with(self):
        b = self.bridge
        tid = self.submit(text='Long job', permission='ask')['thread_id']
        with b.LOCK:
            job = b.claim_job()
        process, out = self._live_claude()
        with patch.object(b.subprocess, 'Popen', return_value=process), patch.object(b.os, 'killpg'), patch.object(b.os, 'kill'):
            worker = self._run_in_thread(job)
            self._wait_for(lambda: b.RUNNING.get(job['id'], {}).get('steer'))
            self.submit(tid, text='Also this', mode='steer')
            out.put({'type': 'result', 'is_error': True, 'result': 'API Error: overloaded'})  # it never took the message
            out.put(None)
            worker.join(5)
        with b.LOCK:
            queued = b.claim_job()
        self.assertEqual((queued['input_text'], queued['permission']), ('Also this', 'ask'))
        commands = []
        def start(command, **kwargs):
            commands.append(command)
            raise OSError('stop here')
        with patch.object(b.subprocess, 'Popen', side_effect=start):
            b.execute(queued)
            # A job saved without its mode (before jobs kept one) runs in the session's mode, never with full access.
            with b.LOCK:
                legacy = b.submit(tid, {'text': 'old', 'confirmed': True})
            del b.STATE['jobs'][legacy['job_id']]['permission']
            b.execute(b.STATE['jobs'][legacy['job_id']])
        for command in commands:
            self.assertEqual(command[command.index('--permission-mode') + 1], 'manual')

    def test_steer_queues_when_permission_changes(self):
        b = self.bridge
        tid = self.submit(text='Full job', permission='full')['thread_id']
        with b.LOCK:
            job = b.claim_job()
        process, out = self._live_claude()
        with patch.object(b.subprocess, 'Popen', return_value=process), patch.object(b.os, 'killpg'), patch.object(b.os, 'kill'):
            worker = self._run_in_thread(job)
            self._wait_for(lambda: b.RUNNING.get(job['id'], {}).get('steer'))
            res = self.submit(tid, text='Need approval now', mode='steer', permission='ask')
            self.assertEqual(res['status'], 'waiting')
            self.assertEqual(b.STATE['jobs'][res['job_id']]['permission'], 'ask')
            self.assertEqual(b.STATE['threads'][tid]['permission'], 'ask')
            self.assertFalse(job.get('steers'))
            out.put({'type': 'result', 'is_error': False, 'result': 'done'})
            out.put(None)
            worker.join(5)

    def test_codex_server_request_resolved_expires_pending_approval(self):
        b = self.bridge
        b.MULTI = True
        with b.LOCK:
            new = b.submit(None, {'text': 'x', 'confirmed': True, 'permission': 'ask'}, {'provider': 'codex', 'root': str(b.ROOT)})
        job = b.STATE['jobs'][new['job_id']]
        def replies(msg):
            method = msg.get('method')
            if method == 'initialize':
                return [{'id': 1, 'result': {}}]
            if method == 'thread/start':
                return [{'id': 2, 'result': {'thread': {'id': 'c'}}}]
            if method == 'turn/start':
                return [
                    {'id': 3, 'result': {'turn': {'id': 't'}}},
                    {'id': 42, 'method': 'item/commandExecution/requestApproval', 'params': {'command': 'ls', 'cwd': str(b.ROOT)}},
                    {'method': 'serverRequest/resolved', 'params': {'requestId': 42, 'threadId': 'c'}},
                    {'method': 'turn/completed', 'params': {'turn': {'id': 't', 'status': 'completed'}}},
                ]
            return []
        Process, _ = self._scripted_process(replies)
        with patch.object(b.native_sessions, 'codex_binary', return_value='codex'), \
             patch.object(b.subprocess, 'Popen', side_effect=lambda *a, **kw: Process()):
            b.execute(job)
        self.assertEqual(len(job.get('approvals', [])), 1)
        self.assertEqual(job['approvals'][0]['status'], 'expired')

    def test_gemini_always_runs_with_full_access(self):
        b = self.bridge
        b.GEMINI = True
        with b.LOCK:
            new = b.submit(None, {'text': 'x', 'confirmed': True, 'permission': 'ask'}, {'provider': 'gemini', 'root': str(b.ROOT)})
        self.assertEqual(b.STATE['jobs'][new['job_id']]['permission'], 'full')

    def test_the_approval_route_checks_its_input(self):
        b = self.bridge
        with b.LOCK:
            new = b.submit(None, {'text': 'x', 'confirmed': True})
        server = ThreadingHTTPServer(('127.0.0.1', 0), b.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        def post(path, body):
            req = urllib.request.Request(f'http://127.0.0.1:{server.server_port}' + path, data=json.dumps(body).encode(),
                                         headers={'X-Voiceide-Bridge-Token': 'test-token', 'Content-Type': 'application/json'})
            try:
                with urllib.request.urlopen(req, timeout=5) as response:
                    return response.status, json.load(response)
            except urllib.error.HTTPError as exc:
                return exc.code, json.load(exc)
        base = '/threads/' + new['thread_id'] + '/approvals/'
        self.assertEqual(post(base + 'abc', {'decision': 'maybe'}), (400, {'error': '无效的批准结果'}))
        self.assertEqual(post(base + 'abc', {'decision': 'allow'}), (409, {'error': '这个请求已经处理过，或者这一轮已经结束'}))

    # 新建会话 (the CLI workspace): the dialog names a session and creates it empty. Nothing runs until its first message,
    # which starts the CLI session like any send.
    def _new_session(self, request, provider, body):
        return request('/projects/' + self.bridge.project_id(provider, str(self.bridge.ROOT)) + '/threads', body)

    def _native_source(self, provider, native_id, native_path):
        """A session as native discovery lists it once the CLI has written it, under the CLI's own title."""
        return {'id': native_id, 'native_id': native_id, 'provider': provider, 'session_origin': 'cli', 'cwd': str(self.bridge.ROOT), 'title': 'CLI 自己的标题',
                'updated_at': time.time() + 5, 'model': 'default', 'resumable': True, 'native_path': str(native_path),
                'archived': False, 'external_active': False, **({'desktop_only': False} if provider == 'gemini' else {})}

    def _discover(self, *sources):
        b = self.bridge
        with patch.object(b.native_sessions, 'discover', return_value=[s for s in sources if s['provider'] != 'gemini']), \
             patch.object(b.native_sessions, 'gemini_discover', return_value=[s for s in sources if s['provider'] == 'gemini']):
            b.refresh_native()

    def _claude_cli(self, home, commands):
        """A `claude -p` stand-in that writes its session file, as Claude Code does, and answers ok."""
        def process(command, **kwargs):
            commands.append(command)
            flag = '--session-id' if '--session-id' in command else '--resume'
            session = home / '.claude/projects/-tmp' / (command[command.index(flag) + 1] + '.jsonl')
            session.parent.mkdir(parents=True, exist_ok=True)
            session.touch()
            class Process:
                pid = 2 ** 22 + 1  # no such process (pid_max is 2 ** 22); the tests patch os.killpg and os.kill as well
                stdin = io.StringIO()
                stdout = io.StringIO('\n'.join(json.dumps(e) for e in [
                    {'type': 'system', 'subtype': 'init'},
                    {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'ok'}]}},
                    {'type': 'result', 'result': 'ok', 'is_error': False}]))
                def wait(self): return 0
            return Process()
        return process

    def test_new_session_is_created_empty_with_its_name_and_starts_nothing(self):
        b = self.bridge
        b.MULTI = b.GEMINI = True
        b.CONFIG['gemini'] = 'agy'
        request = self._bridge_server()
        with patch.object(b.native_sessions, 'HOME', Path(self.tmp.name) / 'home'), \
             patch.object(b.subprocess, 'Popen', side_effect=AssertionError('creating a session starts no CLI')) as run:
            for provider, model in (('claude', 'sonnet'), ('codex', 'default'), ('gemini', 'default')):
                with self.subTest(provider=provider):
                    name = '整理交易日志 ' + provider
                    status, created = self._new_session(request, provider, {'title': '  ' + name + ' ', 'model': model, 'permission': 'auto'})
                    self.assertEqual(status, 201)
                    tid = created['thread_id']
                    self.assertEqual(created, {'thread_id': tid, 'title': name, 'status': 'idle'})
                    item = b.STATE['threads'][tid]
                    self.assertEqual((item['provider'], item['cwd'], item['model'], item['messages'], item['resumable']),
                                     (provider, str(b.ROOT), model, [], False))
                    self.assertEqual(item['permission'], 'full' if provider == 'gemini' else 'auto')
                    self.assertFalse([j for j in b.STATE['jobs'].values() if j['thread_id'] == tid], 'no job is created')
                    listed = next(t for p in request('/projects')[1]['projects'] for t in p['threads'] if t['id'] == tid)
                    self.assertEqual((listed['title'], listed['provider'], listed['status'], listed['runtime_phase'], listed['queued_count']),
                                     (name, provider, {'type': 'idle'}, 'idle', 0))
                    self.assertNotIn('last_message_at', listed, 'nothing was said in it yet')
                    self.assertEqual(request('/threads/' + tid)[1]['messages'], [])
                    self.assertEqual(json.loads(b.STATE_FILE.read_text())['threads'][tid]['title'], name)
            run.assert_not_called()
        with b.LOCK:
            self.assertIsNone(b.claim_job(), 'the workers find nothing to run')

    def test_new_session_checks_its_name_and_settings(self):
        b = self.bridge
        request = self._bridge_server()
        source = self.submit()['thread_id']
        for body in ({'title': 'x' * 81}, {'title': '两行\n名称'}, {'title': 'tab\there'}, {'title': 7}, {'title': None}, {'title': ['x']},
                     {'title': 'ok', 'model': 'no-such-model'}, {'title': 'ok', 'permission': 'root'}, {'title': 'ok', 'continue_from': source}):
            with self.subTest(body=body), self.assertRaises(urllib.error.HTTPError) as caught:
                self._new_session(request, 'claude', body)
            self.assertEqual(caught.exception.code, 400)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            request('/quick-chat', {'title': 'a chat needs its first message'})
        self.assertEqual(caught.exception.code, 400)
        self.assertEqual(list(b.STATE['threads']), [source])
        status, created = self._new_session(request, 'claude', {'title': ' ' + 'x' * 80 + ' '})
        self.assertEqual((status, created['title']), (201, 'x' * 80))
        # With text, the request is a task as before: it creates the session and runs the text at once.
        status, task = self._new_session(request, 'claude', {'title': 'ignored', 'text': 'first task', 'confirmed': True})
        self.assertEqual((status, task['status']), (202, 'waiting'))
        self.assertEqual(b.STATE['threads'][task['thread_id']]['title'], 'first task')

    def test_unnamed_new_session_takes_the_first_line_of_its_first_message(self):
        b = self.bridge
        request = self._bridge_server()
        for name in ('', '   '):
            with self.subTest(name=name):
                status, created = self._new_session(request, 'claude', {'title': name})
                tid = created['thread_id']
                self.assertEqual((status, created['title']), (201, '新会话'))
                self.assertEqual(next(t for p in b.snapshot()['projects'] for t in p['threads'] if t['id'] == tid)['title'], '新会话')
                request('/threads/' + tid + '/turns', {'text': '  修复登录页\n细节见日志', 'confirmed': True, 'mode': 'queue'})
                self.assertEqual(b.STATE['threads'][tid]['title'], '修复登录页')
                self.assertEqual(json.loads(b.STATE_FILE.read_text())['threads'][tid]['title'], '修复登录页')
                request('/threads/' + tid + '/turns', {'text': '第二条消息', 'confirmed': True, 'mode': 'queue'})
                self.assertEqual(b.STATE['threads'][tid]['title'], '修复登录页', 'later messages leave the name alone')
        # Renamed before its first message: the name given stays.
        tid = self._new_session(request, 'claude', {'title': ''})[1]['thread_id']
        request('/threads/' + tid + '/rename', {'title': '手动命名'})
        request('/threads/' + tid + '/turns', {'text': '第一条', 'confirmed': True, 'mode': 'queue'})
        self.assertEqual(b.STATE['threads'][tid]['title'], '手动命名')

    def test_first_message_in_a_new_session_starts_a_new_claude_session_and_keeps_the_name(self):
        b = self.bridge
        b.MULTI = True  # native discovery runs on multi-tool bridges
        home = Path(self.tmp.name) / 'home'
        request = self._bridge_server()
        tid = self._new_session(request, 'claude', {'title': '交易日志', 'model': 'sonnet'})[1]['thread_id']
        commands = []
        with patch.object(b.native_sessions, 'HOME', home), patch.object(b.subprocess, 'Popen', side_effect=self._claude_cli(home, commands)), \
             patch.object(b.os, 'killpg'), patch.object(b.os, 'kill'):
            sent = request('/threads/' + tid + '/turns', {'text': '把交易日志整理成表格\n按日期排序', 'confirmed': True, 'model': 'sonnet', 'mode': 'queue'})[1]
            self.assertEqual((sent['thread_id'], sent['status']), (tid, 'waiting'))
            b.execute(b.STATE['jobs'][sent['job_id']])
            first = commands[-1]
            self.assertEqual(first[first.index('--session-id') + 1], tid, 'a new Claude session under the session\'s id')
            self.assertNotIn('--resume', first)
            self.assertEqual(first[first.index('--model') + 1], 'sonnet')
            self.assertEqual(b.STATE['jobs'][sent['job_id']]['status'], 'completed')
            # Discovery finds the session file under the same id: no second session, and the CLI's title does not replace the name.
            self._discover(self._native_source('claude', tid, next((home / '.claude/projects').glob('*/' + tid + '.jsonl'))))
            self.assertEqual(list(b.STATE['threads']), [tid])
            self.assertEqual(b.STATE['threads'][tid]['title'], '交易日志')
            again = request('/threads/' + tid + '/turns', {'text': '再加一列', 'confirmed': True, 'model': 'sonnet', 'mode': 'queue'})[1]
            b.execute(b.STATE['jobs'][again['job_id']])
            self.assertEqual(commands[-1][commands[-1].index('--resume') + 1], tid, 'later messages resume it')
        self.assertEqual(b.STATE['threads'][tid]['title'], '交易日志')

    def test_first_message_in_a_new_session_starts_a_new_codex_thread_and_keeps_the_name(self):
        b = self.bridge
        b.MULTI = True
        request = self._bridge_server()
        tid = self._new_session(request, 'codex', {'title': '交易日志'})[1]['thread_id']
        native_id = '01020304-1234-7000-8888-000000000005'
        def replies(msg):
            return {'initialize': [{'id': 1, 'result': {}}], 'thread/start': [{'id': 2, 'result': {'thread': {'id': native_id}}}],
                    'turn/start': [{'id': 3, 'result': {'turn': {'id': 't'}}},
                                   {'method': 'turn/completed', 'params': {'turn': {'id': 't', 'status': 'completed'}}}]}.get(msg.get('method'), [])
        Process, written = self._scripted_process(replies)
        rollout = Path(self.tmp.name) / 'rollout-codex-new.jsonl'
        rollout.write_text('')
        with patch.object(b.native_sessions, 'HOME', Path(self.tmp.name) / 'home'), \
             patch.object(b.native_sessions, 'codex_binary', return_value='codex'), \
             patch.object(b.subprocess, 'Popen', side_effect=lambda *a, **kw: Process()), \
             patch.object(b.os, 'killpg'), patch.object(b.os, 'kill'):
            sent = request('/threads/' + tid + '/turns', {'text': '整理交易日志\n按日期', 'confirmed': True, 'mode': 'queue'})[1]
            b.execute(b.STATE['jobs'][sent['job_id']])
        methods = [m.get('method') for m in written]
        self.assertIn('thread/start', methods)
        self.assertNotIn('thread/resume', methods)
        turn = next(m for m in written if m.get('method') == 'turn/start')['params']
        self.assertEqual(turn['input'], [{'type': 'text', 'text': '整理交易日志\n按日期'}])
        self.assertEqual(b.STATE['jobs'][sent['job_id']]['status'], 'completed')
        self.assertEqual(b.STATE['threads'][tid]['native_id'], native_id)
        with patch.object(b.native_sessions, 'codex_binary', return_value='codex'), \
                patch.object(b.codex_native, 'rpc_call') as rpc:
            b.sync_codex_names()
            rpc.assert_called_once_with('codex', 'thread/name/set',
                                        {'threadId':native_id, 'name':'交易日志'}, timeout=6)
        self._discover(self._native_source('codex', native_id, rollout))
        self.assertEqual(list(b.STATE['threads']), [tid], 'the Codex thread is not listed twice')
        self.assertEqual(b.STATE['threads'][tid]['title'], '交易日志')
        self.assertEqual(b.STATE['threads'][tid]['native_path'], str(rollout))

    def test_first_message_in_an_unnamed_new_session_starts_a_new_gemini_conversation(self):
        b = self.bridge
        b.MULTI = b.GEMINI = True
        b.CONFIG['gemini'] = 'agy'
        home = Path(self.tmp.name) / 'home'
        request = self._bridge_server()
        tid = self._new_session(request, 'gemini', {'title': ''})[1]['thread_id']
        commands = []
        def process(command, **kwargs):
            commands.append(command)
            conversation = home / '.gemini/antigravity-cli/conversations/gemini-new.db'
            conversation.parent.mkdir(parents=True, exist_ok=True)
            conversation.touch()
            class Process:
                pid = 2 ** 22 + 1  # no such process (pid_max is 2 ** 22); the tests patch os.killpg and os.kill as well
                stdin = io.StringIO()
                stdout = io.StringIO('\n'.join(json.dumps(e) for e in [
                    {'event': 'init', 'conversation_id': 'gemini-new'},
                    {'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'ok'}}]))
                def wait(self): return 0
            return Process()
        with patch.object(b.native_sessions, 'HOME', home), patch.object(b.subprocess, 'Popen', side_effect=process), \
             patch.object(b.os, 'killpg'), patch.object(b.os, 'kill'):
            sent = request('/threads/' + tid + '/turns', {'text': '查一下天气\n明天的', 'confirmed': True, 'mode': 'queue'})[1]
            self.assertEqual(b.STATE['threads'][tid]['title'], '查一下天气')
            b.execute(b.STATE['jobs'][sent['job_id']])
            self.assertNotIn('--conversation', commands[-1])
            self.assertEqual(b.STATE['jobs'][sent['job_id']]['status'], 'completed')
            self.assertEqual(b.STATE['threads'][tid]['native_id'], 'gemini-new')
            self._discover(self._native_source('gemini', 'gemini-new', home / '.gemini/antigravity-cli/conversations/gemini-new.db'))
            self.assertEqual(list(b.STATE['threads']), [tid], 'the conversation is not listed twice')
            self.assertEqual(b.STATE['threads'][tid]['title'], '查一下天气')
            again = request('/threads/' + tid + '/turns', {'text': '后天呢', 'confirmed': True, 'mode': 'queue'})[1]
            b.execute(b.STATE['jobs'][again['job_id']])
            self.assertEqual(commands[-1][commands[-1].index('--conversation') + 1], 'gemini-new')
        self.assertEqual(b.STATE['threads'][tid]['title'], '查一下天气')

    def test_new_session_survives_a_bridge_restart_and_discovery(self):
        b = self.bridge
        b.MULTI = True
        home = Path(self.tmp.name) / 'home'
        request = self._bridge_server()
        named = self._new_session(request, 'claude', {'title': '重启后还在'})[1]['thread_id']
        unnamed = self._new_session(request, 'codex', {'title': ''})[1]['thread_id']
        with patch.dict(os.environ, WORKANYWHERE_CONFIG=str(Path(self.tmp.name) / 'config.json')):
            spec = importlib.util.spec_from_file_location('bridge_restarted', Path(__file__).resolve().parents[1] / 'services/bridge/claude_bridge.py')
            restarted = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(restarted)
        restarted.MULTI = True
        self.bridge = restarted
        restarted.fail_interrupted_jobs()
        self._discover()  # nothing on disk yet: an empty session has no CLI session to find, and is kept
        for tid, title, provider in ((named, '重启后还在', 'claude'), (unnamed, '新会话', 'codex')):
            item = restarted.STATE['threads'][tid]
            self.assertEqual((item['title'], item['provider'], item['messages'], item['resumable']), (title, provider, [], False))
            self.assertEqual(next(t for p in restarted.snapshot()['projects'] for t in p['threads'] if t['id'] == tid)['title'], title)
        self.assertEqual(restarted.STATE['jobs'], {})
        commands = []
        with patch.object(restarted.native_sessions, 'HOME', home), \
             patch.object(restarted.subprocess, 'Popen', side_effect=self._claude_cli(home, commands)), \
             patch.object(restarted.os, 'killpg'), patch.object(restarted.os, 'kill'):
            with restarted.LOCK:
                sent = restarted.submit(named, {'text': '重启后的第一条', 'confirmed': True})
            restarted.execute(restarted.STATE['jobs'][sent['job_id']])
            with restarted.LOCK:
                restarted.submit(unnamed, {'text': '重启后起名', 'confirmed': True})
        self.assertEqual(commands[-1][commands[-1].index('--session-id') + 1], named)
        self.assertEqual(restarted.STATE['threads'][named]['title'], '重启后还在')
        self.assertEqual(restarted.STATE['threads'][unnamed]['title'], '重启后起名', 'an unnamed session is still named by its first message')

    def test_imported_claude_and_gemini_models_survive_native_refresh(self):
        b = self.bridge
        b.MULTI = b.GEMINI = True
        home = Path(self.tmp.name) / 'home'
        c_path = home / '.claude/projects/p/c.jsonl'
        g_path = home / '.gemini/antigravity-cli/conversations/gem-1.db'
        x_path = home / '.codex/sessions/t.jsonl'
        for path in (c_path, g_path, x_path):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('ok')
        claude_src = self._native_source('claude', str(b.uuid.uuid4()), c_path)
        gemini_src = self._native_source('gemini', 'gem-1', g_path)
        codex_src = {**self._native_source('codex', str(b.uuid.uuid4()), x_path), 'model': 'gpt-5.4'}
        self._discover(claude_src, gemini_src, codex_src)
        by_prov = {t['provider']: t for t in b.STATE['threads'].values()}
        by_prov['claude']['model'] = 'opus'
        by_prov['gemini']['model'] = 'gemini-3-pro'
        codex_src_updated = {**codex_src, 'model': 'gpt-5.3-codex', 'updated_at': codex_src['updated_at'] + 5}
        self._discover(claude_src, gemini_src, codex_src_updated)
        self.assertEqual(by_prov['claude']['model'], 'opus')
        self.assertEqual(by_prov['gemini']['model'], 'gemini-3-pro')
        self.assertEqual(by_prov['codex']['model'], 'gpt-5.3-codex')

    def test_model_or_thinking_change_during_running_turn_queues_instead_of_steering(self):
        b = self.bridge
        models = [
            {'id': 'default', 'provider': 'codex'},
            {'id': 'codex-a', 'provider': 'codex', 'reasoning_efforts': ['low', 'high']},
            {'id': 'codex-b', 'provider': 'codex', 'reasoning_efforts': ['high']},
        ]
        steers = []
        with patch.object(b, 'model_catalog', return_value=models), b.LOCK:
            first = b.submit(None, {'text': 'first', 'confirmed': True, 'model': 'codex-a', 'thinking': 'low'},
                             {'provider': 'codex', 'root': str(b.ROOT)})
            job = b.STATE['jobs'][first['job_id']]
            job['status'] = 'running'
            b.RUNNING[job['id']] = {'steer': lambda text, mid: steers.append((text, mid)) or True}
            same = b.submit(first['thread_id'], {'text': 'same', 'confirmed': True, 'mode': 'steer', 'model': 'codex-a', 'thinking': 'low'})
            self.assertEqual(same['status'], 'steered')
            diff_model = b.submit(first['thread_id'], {'text': 'switch model', 'confirmed': True, 'mode': 'steer', 'model': 'codex-b', 'thinking': 'high'})
            self.assertEqual(diff_model['status'], 'waiting')
            self.assertEqual(b.STATE['jobs'][diff_model['job_id']]['model'], 'codex-b')
            diff_effort = b.submit(first['thread_id'], {'text': 'switch effort', 'confirmed': True, 'mode': 'steer', 'model': 'codex-a', 'thinking': 'high'})
            self.assertEqual(diff_effort['status'], 'waiting')
            self.assertEqual(b.STATE['jobs'][diff_effort['job_id']]['thinking'], 'high')
            b.RUNNING.pop(job['id'], None)

    def test_post_turn_refreshes_codex_models_on_catalog_miss(self):
        b = self.bridge
        b.MULTI = True
        catalog = [[{'id': 'default', 'provider': 'codex'}]]
        refreshed = []
        def do_refresh():
            refreshed.append(True)
            catalog[0] = [{'id': 'default', 'provider': 'codex'}, {'id': 'fresh-codex', 'provider': 'codex'}]
        with patch.object(b.native_sessions, 'models', side_effect=lambda: catalog[0]), \
             patch.object(b.native_sessions, 'refresh_codex_models', side_effect=do_refresh):
            res = b.post_turn(None, {'text': 'hi', 'confirmed': True, 'model': 'fresh-codex'},
                              {'provider': 'codex', 'root': str(b.ROOT)})
        self.assertEqual(len(refreshed), 1)
        self.assertEqual(b.STATE['jobs'][res['job_id']]['model'], 'fresh-codex')

    def test_gemini_emits_live_stage_status_and_bypasses_locked_dbus_keyring(self):
        b = self.bridge
        b.GEMINI = True
        b.CONFIG['gemini'] = 'agy'
        token = Path(self.tmp.name) / '.gemini' / 'antigravity-cli' / 'antigravity-oauth-token'
        token.parent.mkdir(parents=True, exist_ok=True)
        token.write_text('{}')
        with b.LOCK:
            new = b.submit(None, {'text': 'hello', 'confirmed': True}, {'provider': 'gemini', 'root': str(b.ROOT)})
        tid = new['thread_id']
        sub = b.subscribe_events(tid)
        def process(*args, **kwargs):
            class Process:
                stdin = io.StringIO()
                stdout = io.StringIO('\n'.join(json.dumps(e) for e in [
                    {'event': 'init', 'conversation_id': 'gem-status-1'},
                    {'event': 'step_update', 'step_update': {'step_index': 0, 'state': 'DONE', 'step_type': 'user_input'}},
                    {'event': 'step_update', 'step_update': {'step_index': 2, 'state': 'ACTIVE', 'step_type': 'agent_response', 'text_delta': 'Hi'}},
                    {'event': 'step_update', 'step_update': {'step_index': 2, 'state': 'DONE', 'step_type': 'agent_response', 'text_delta': '!'}},
                    {'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'Hi!'}},
                ]))
                def wait(self, timeout=None): return 0
            return Process()
        try:
            with patch.object(b.native_sessions, 'HOME', Path(self.tmp.name)), \
                 patch('claude_account.sys.platform', 'linux'), \
                 patch.object(b.subprocess, 'Popen', side_effect=process) as run:
                b.execute(b.STATE['jobs'][new['job_id']])
                self.assertEqual(run.call_args.kwargs['env']['DBUS_SESSION_BUS_ADDRESS'], 'disabled:')
            statuses = [p['text'] for k, p in sub.drain(0.1) if k == 'stream' and p.get('op') == 'status']
            self.assertIn('正在启动 Gemini…', statuses)
            self.assertIn('Gemini 思考中…', statuses)
            self.assertEqual(statuses[-1], '')
            self.assertFalse(any(m.get('phase') == 'live_status' for m in b.STATE['threads'][tid]['messages']))
        finally:
            b.unsubscribe_events(sub)

    def _make_warm_gemini_factory(self, *, fail_write_on_second=False, eof_on_second=False, error_result=False):
        """Build a stateful fake Popen factory mimicking persistent agy --input-format stream-json."""
        b = self.bridge
        created = []

        class WarmStdin:
            def __init__(self, proc):
                self.proc = proc
                self.closed = False
                self.writes = []

            def write(self, data):
                if self.closed:
                    raise ValueError('I/O operation on closed file')
                if fail_write_on_second and len(self.writes) >= 1:
                    raise BrokenPipeError('simulated dead worker')
                self.writes.append(data)
                self.proc.on_write(json.loads(data))
                return len(data)

            def flush(self):
                pass

            def close(self):
                if not self.closed:
                    self.closed = True
                    self.proc.returncode = 0
                    self.proc._lines.put('')

        class WarmStdout:
            def __init__(self, lines):
                self._lines = lines

            def readline(self):
                return self._lines.get()

        class WarmProcess:
            def __init__(self, conv_id):
                self.pid = 90000 + len(created)
                self.conv_id = conv_id
                self.returncode = None
                self.terminated = False
                self._lines = b.queue.Queue()
                self.stdin = WarmStdin(self)
                self.stdout = WarmStdout(self._lines)
                self.stderr = io.StringIO('')
                self.turns = 0

            def on_write(self, msg):
                self.turns += 1
                text = msg['message']['content']
                if eof_on_second and self.turns >= 2:
                    self.returncode = 1
                    self._lines.put('')
                    return
                if self.turns == 1:
                    self._lines.put(json.dumps({'event': 'init', 'conversation_id': self.conv_id}) + '\n')
                if error_result:
                    self._lines.put(json.dumps({'event': 'result', 'result': {'status': 'ERROR', 'error': 'boom'}}) + '\n')
                    return
                reply = f'reply:{text}'
                self._lines.put(json.dumps({'event': 'step_update', 'step_update': {
                    'step_index': self.turns * 2, 'state': 'DONE', 'step_type': 'agent_response', 'text_delta': reply}}) + '\n')
                self._lines.put(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': reply}}) + '\n')

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                if self.returncode is None:
                    self.returncode = 0
                return self.returncode

            def terminate(self):
                self.terminated = True
                self.returncode = -15
                self._lines.put('')

        def factory(*args, **kwargs):
            cmd = args[0]
            conv_id = cmd[cmd.index('--conversation') + 1] if '--conversation' in cmd else f'warm-conv-{len(created) + 1}'
            proc = WarmProcess(conv_id)
            created.append(proc)
            return proc

        return factory, created

    def test_gemini_warm_pool_reuses_live_process_across_turns(self):
        b = self.bridge
        b.GEMINI = True
        b.CONFIG['gemini'] = 'agy'
        home = Path(self.tmp.name)
        factory, created = self._make_warm_gemini_factory()
        with b.LOCK:
            first = b.submit(None, {'text': 'hello-1', 'confirmed': True}, {'provider': 'gemini', 'root': str(b.ROOT)})
        tid = first['thread_id']
        try:
            with patch.object(b.native_sessions, 'HOME', home), \
                 patch.object(b, 'GEMINI_POOL_MAX_IDLE', 2), \
                 patch.object(b, 'GEMINI_POOL_IDLE_SECONDS', 60), \
                 patch.object(b.subprocess, 'Popen', side_effect=factory) as run:
                b.execute(b.STATE['jobs'][first['job_id']])
                self.assertEqual(run.call_count, 1)
                self.assertEqual(b.STATE['jobs'][first['job_id']]['status'], 'completed')
                self.assertIn(tid, b.GEMINI_POOL)
                self.assertFalse(created[0].stdin.closed)
                # Persist fake db file so resume check passes on Turn 2
                db = home / '.gemini' / b.native_sessions.GEMINI_CLI_STORE / 'conversations' / f'{created[0].conv_id}.db'
                db.parent.mkdir(parents=True, exist_ok=True)
                db.write_bytes(b'')
                second = self.submit(tid, text='hello-2')
                sub = b.subscribe_events(tid)
                try:
                    b.execute(b.STATE['jobs'][second['job_id']])
                    statuses = [p['text'] for k, p in sub.drain(0.1) if k == 'stream' and p.get('op') == 'status']
                finally:
                    b.unsubscribe_events(sub)
                self.assertEqual(run.call_count, 1, 'second turn must reuse the warm agy process')
                self.assertEqual(len(created[0].stdin.writes), 2)
                self.assertEqual(b.STATE['jobs'][second['job_id']]['status'], 'completed')
                self.assertIn('Gemini 思考中…', statuses)
                self.assertNotIn('正在启动 Gemini…', statuses)
                self.assertIn(tid, b.GEMINI_POOL)
        finally:
            b._gemini_pool_close_all()

    def test_gemini_warm_pool_invalidates_on_model_change_and_lru_evicts(self):
        b = self.bridge
        b.GEMINI = True
        b.CONFIG['gemini'] = 'agy'
        b.CONFIG['gemini_models'] = [
            {'id': 'm1', 'name': 'M1', 'provider': 'gemini'},
            {'id': 'm2', 'name': 'M2', 'provider': 'gemini'},
        ]
        home = Path(self.tmp.name)
        factory, created = self._make_warm_gemini_factory()
        try:
            with patch.object(b.native_sessions, 'HOME', home), \
                 patch.object(b, 'GEMINI_POOL_MAX_IDLE', 2), \
                 patch.object(b, 'GEMINI_POOL_IDLE_SECONDS', 60), \
                 patch.object(b.subprocess, 'Popen', side_effect=factory) as run:
                tids = []
                for idx in range(3):
                    with b.LOCK:
                        sub = b.submit(None, {'text': f't{idx}', 'model': 'm1', 'confirmed': True},
                                       {'provider': 'gemini', 'root': str(b.ROOT)})
                    tids.append(sub['thread_id'])
                    b.execute(b.STATE['jobs'][sub['job_id']])
                    time.sleep(0.01)
                self.assertEqual(len(b.GEMINI_POOL), 2)
                self.assertNotIn(tids[0], b.GEMINI_POOL, 'oldest idle worker must be LRU-evicted')
                self.assertIn(tids[1], b.GEMINI_POOL)
                self.assertIn(tids[2], b.GEMINI_POOL)
                # Wait briefly for async eviction close
                deadline = time.monotonic() + 2
                while not created[0].stdin.closed and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(created[0].stdin.closed)
                # Model change on tids[2] must invalidate pooled m1 worker and spawn a fresh one
                db2 = home / '.gemini' / b.native_sessions.GEMINI_CLI_STORE / 'conversations' / f'{created[2].conv_id}.db'
                db2.parent.mkdir(parents=True, exist_ok=True)
                db2.write_bytes(b'')
                changed = self.submit(tids[2], text='switch-model', model='m2')
                b.execute(b.STATE['jobs'][changed['job_id']])
                self.assertEqual(run.call_count, 4)
                deadline = time.monotonic() + 2
                while not created[2].stdin.closed and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(created[2].stdin.closed)
        finally:
            b._gemini_pool_close_all()

    def test_gemini_warm_pool_idle_ttl_and_stop_thread_discard(self):
        b = self.bridge
        b.GEMINI = True
        b.CONFIG['gemini'] = 'agy'
        home = Path(self.tmp.name)
        factory, created = self._make_warm_gemini_factory()
        try:
            with patch.object(b.native_sessions, 'HOME', home), \
                 patch.object(b, 'GEMINI_POOL_MAX_IDLE', 2), \
                 patch.object(b, 'GEMINI_POOL_IDLE_SECONDS', 0.08), \
                 patch.object(b.subprocess, 'Popen', side_effect=factory):
                with b.LOCK:
                    first = b.submit(None, {'text': 'ttl', 'confirmed': True}, {'provider': 'gemini', 'root': str(b.ROOT)})
                b.execute(b.STATE['jobs'][first['job_id']])
                self.assertIn(first['thread_id'], b.GEMINI_POOL)
                deadline = time.monotonic() + 2
                while (first['thread_id'] in b.GEMINI_POOL or not created[0].stdin.closed) and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertNotIn(first['thread_id'], b.GEMINI_POOL)
                self.assertTrue(created[0].stdin.closed)
            with patch.object(b.native_sessions, 'HOME', home), \
                 patch.object(b, 'GEMINI_POOL_MAX_IDLE', 2), \
                 patch.object(b, 'GEMINI_POOL_IDLE_SECONDS', 60), \
                 patch.object(b.subprocess, 'Popen', side_effect=factory):
                with b.LOCK:
                    second = b.submit(None, {'text': 'stop-me', 'confirmed': True}, {'provider': 'gemini', 'root': str(b.ROOT)})
                b.execute(b.STATE['jobs'][second['job_id']])
                self.assertIn(second['thread_id'], b.GEMINI_POOL)
                b.stop_thread(second['thread_id'])
                self.assertNotIn(second['thread_id'], b.GEMINI_POOL)
                deadline = time.monotonic() + 2
                while not created[1].stdin.closed and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(created[1].stdin.closed)
        finally:
            b._gemini_pool_close_all()

    def test_gemini_warm_pool_recovers_from_dead_worker_and_rejects_errors(self):
        b = self.bridge
        b.GEMINI = True
        b.CONFIG['gemini'] = 'agy'
        home = Path(self.tmp.name)
        for mode in ('broken_pipe', 'eof'):
            with self.subTest(mode=mode):
                factory, created = self._make_warm_gemini_factory(
                    fail_write_on_second=(mode == 'broken_pipe'),
                    eof_on_second=(mode == 'eof'),
                )
                try:
                    with patch.object(b.native_sessions, 'HOME', home), \
                         patch.object(b, 'GEMINI_POOL_MAX_IDLE', 2), \
                         patch.object(b, 'GEMINI_POOL_IDLE_SECONDS', 60), \
                         patch.object(b.subprocess, 'Popen', side_effect=factory) as run:
                        with b.LOCK:
                            first = b.submit(None, {'text': 'one', 'confirmed': True}, {'provider': 'gemini', 'root': str(b.ROOT)})
                        tid = first['thread_id']
                        b.execute(b.STATE['jobs'][first['job_id']])
                        db = home / '.gemini' / b.native_sessions.GEMINI_CLI_STORE / 'conversations' / f'{created[0].conv_id}.db'
                        db.parent.mkdir(parents=True, exist_ok=True)
                        db.write_bytes(b'')
                        second = self.submit(tid, text='two')
                        b.execute(b.STATE['jobs'][second['job_id']])
                        self.assertEqual(run.call_count, 2, 'must fall back cleanly to a fresh cold process')
                        self.assertEqual(b.STATE['jobs'][second['job_id']]['status'], 'completed')
                        self.assertEqual(b.GEMINI_POOL[tid]['process'], created[1])
                finally:
                    b._gemini_pool_close_all()
        err_factory, err_created = self._make_warm_gemini_factory(error_result=True)
        try:
            with patch.object(b.native_sessions, 'HOME', home), \
                 patch.object(b, 'GEMINI_POOL_MAX_IDLE', 2), \
                 patch.object(b, 'GEMINI_POOL_IDLE_SECONDS', 60), \
                 patch.object(b.subprocess, 'Popen', side_effect=err_factory):
                with b.LOCK:
                    bad = b.submit(None, {'text': 'boom', 'confirmed': True}, {'provider': 'gemini', 'root': str(b.ROOT)})
                b.execute(b.STATE['jobs'][bad['job_id']])
                self.assertEqual(b.STATE['jobs'][bad['job_id']]['status'], 'failed')
                self.assertNotIn(bad['thread_id'], b.GEMINI_POOL)
                self.assertTrue(err_created[0].stdin.closed)
        finally:
            b._gemini_pool_close_all()

    def test_gemini_warm_pool_recovers_from_hung_worker_via_watchdog(self):
        b = self.bridge
        b.GEMINI = True
        b.CONFIG['gemini'] = 'agy'
        home = Path(self.tmp.name)
        factory, created = self._make_warm_gemini_factory()

        def wrapped_factory(*args, **kwargs):
            proc = factory(*args, **kwargs)
            if len(created) == 1:
                orig_on_write = proc.on_write
                def hung_second_turn(msg):
                    if proc.turns >= 1:
                        proc.turns += 1
                        return  # simulate a silently wedged warm worker
                    return orig_on_write(msg)
                proc.on_write = hung_second_turn
            return proc

        try:
            with patch.object(b.native_sessions, 'HOME', home), \
                 patch.object(b, 'GEMINI_POOL_MAX_IDLE', 2), \
                 patch.object(b, 'GEMINI_POOL_IDLE_SECONDS', 60), \
                 patch.object(b, 'GEMINI_WARM_FIRST_EVENT_TIMEOUT', 0.1), \
                 patch.object(b.subprocess, 'Popen', side_effect=wrapped_factory) as run:
                with b.LOCK:
                    first = b.submit(None, {'text': 'first', 'confirmed': True}, {'provider': 'gemini', 'root': str(b.ROOT)})
                tid = first['thread_id']
                b.execute(b.STATE['jobs'][first['job_id']])
                db = home / '.gemini' / b.native_sessions.GEMINI_CLI_STORE / 'conversations' / f'{created[0].conv_id}.db'
                db.parent.mkdir(parents=True, exist_ok=True)
                db.write_bytes(b'')
                second = self.submit(tid, text='second-after-hang')
                b.execute(b.STATE['jobs'][second['job_id']])
                self.assertEqual(run.call_count, 2, 'watchdog must kill wedged warm worker and retry cold')
                self.assertEqual(b.STATE['jobs'][second['job_id']]['status'], 'completed')
                self.assertEqual(b.GEMINI_POOL[tid]['process'], created[1])
        finally:
            b._gemini_pool_close_all()

    def test_configured_external_symlink_project_root_is_registered_for_discovery(self):
        import sqlite3
        import uuid
        b = self.bridge
        with tempfile.TemporaryDirectory() as outer, tempfile.TemporaryDirectory() as fake_home_str:
            fake_home = Path(fake_home_str)
            external_target = Path(outer) / 'mat_llm_real'
            external_target.mkdir()
            symlink_root = fake_home / 'mat_llm'
            symlink_root.symlink_to(external_target)
            secondary = fake_home / 'work-anywhere'
            secondary.mkdir()
            conv_dir = fake_home / '.gemini' / b.native_sessions.GEMINI_CLI_STORE / 'conversations'
            conv_dir.mkdir(parents=True)
            conv_id = str(uuid.uuid4())
            (conv_dir / f'{conv_id}.db').write_bytes(b'')
            sdb = fake_home / '.gemini' / b.native_sessions.GEMINI_CLI_STORE / 'conversation_summaries.db'
            with sqlite3.connect(sdb) as db:
                db.execute('''CREATE TABLE conversation_summaries (
                    conversation_id TEXT, title TEXT, workspace_uris TEXT, last_modified_time INTEGER,
                    status TEXT, parent_conversation_id TEXT, nesting_depth INTEGER,
                    last_user_input_time INTEGER, source TEXT
                )''')
                uris = json.dumps([symlink_root.as_uri(), external_target.as_uri(), secondary.as_uri()])
                db.execute(
                    'INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?)',
                    (conv_id, '数据飞轮', uris, int(time.time()), 'CASCADE_RUN_STATUS_IDLE', '', 0, int(time.time()), 'cli'),
                )
            # Bridge registration makes the symlinked external project_root discoverable instead of falling back to secondary.
            self.assertIn(b.CONFIG['project_root'], b.native_sessions.CONFIGURED_PROJECT_ROOTS)
            with patch.object(b.native_sessions, 'HOME', fake_home), \
                 patch.object(b.native_sessions, 'CONFIGURED_PROJECT_ROOTS', (str(symlink_root), str(secondary))):
                found = {row['native_id']: row for row in b.native_sessions.gemini_discover(home=fake_home)}
                self.assertIn(conv_id, found)
                self.assertEqual(found[conv_id]['cwd'], str(external_target.resolve()))

if __name__ == '__main__':
    unittest.main()
