"""Trusted question association without writes, model calls or replayed approvals."""
import html
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from contextlib import closing
import test_native_sessions as fixture
import native_sessions as native
from question_replies import QuestionReplies, from_codex

TID = '11111111-1111-4111-a111-111111111111'
QUESTIONS = ['保留 C:\\temp\\_cache\\file.md 吗？', '第一行\n第二行 "引号" &amp; 原样']
CALL = {'type': 'function_call', 'call_id': 'call_synthetic', 'name': 'request_user_input_async',
        'arguments': json.dumps({'questions': [{'title': title} for title in QUESTIONS]})}


def reply(answers=None):
    answers = answers or ['允许，但保留 C:\\temp\\_cache\\file.md', ['选项一', '换行\n回答 <script>not executed</script>']]
    return '<send_user_message_question_reply>\n' + json.dumps([
        {'questionItemId': json.dumps(['request_user_input_async', CALL['call_id'], index]),
         'question': title, 'answer': answers[index]} for index, title in enumerate(QUESTIONS)], ensure_ascii=False) + '\n</send_user_message_question_reply>'


def expected():
    return '问题：' + QUESTIONS[0] + '\n你的回答：允许，但保留 C:\\temp\\_cache\\file.md\n\n问题：' + QUESTIONS[1] + '\n你的回答：选项一、换行\n回答 <script>not executed</script>'


class QuestionReplyTests(unittest.TestCase):
    def context(self):
        context = QuestionReplies(); context.observe(CALL); return context

    def test_trusted_association_preserves_order_path_and_literal_answer_entities(self):
        self.assertEqual(self.context().render(reply()), expected())
        self.assertEqual(native.codex_user_text(reply(), self.context()), expected())
        self.assertEqual(native.codex_user_text(reply()), reply())

    def test_envelope_layers_are_bounded_and_fields_not_blindly_unescaped(self):
        raw = reply(); inner = raw.split('>\n', 1)[1].rsplit('\n<', 1)[0]
        wrap = lambda value: '<send_user_message_question_reply>' + value + '</send_user_message_question_reply>'
        self.assertEqual(self.context().render(wrap(json.dumps(inner))), expected())
        self.assertEqual(self.context().render(wrap(html.escape(inner))), expected())
        too_deep = wrap(json.dumps(json.dumps(inner)))
        self.assertEqual(self.context().render(too_deep), too_deep)
        self.assertIn('&amp; 原样', self.context().render(raw))

    def test_unmatched_damaged_future_schema_and_pasted_code_are_lossless(self):
        for text in (reply(), '<send_user_message_question_reply>not json</send_user_message_question_reply>',
                     '```xml\n' + reply() + '\n```', 'plain C:\\temp\\_cache\\file.md',
                     reply().replace('call_synthetic', 'call_unknown'), reply().replace('保留 C:', '换了问题 C:'),
                     reply().replace('"answer":', '"future_answer":')):
            context = QuestionReplies() if text == reply() else self.context()
            self.assertEqual(context.render(text), text)
        context = QuestionReplies()
        context.observe({'type': 'userMessage', 'content': json.dumps(CALL)})
        self.assertEqual(context.render(reply()), reply())
        self.assertEqual(native.codex_user_text('<send_user_message_question_reply>broken</send_user_message_question_reply>'),
                         '<send_user_message_question_reply>broken</send_user_message_question_reply>')

    def test_full_rollout_and_append_tail_use_actual_prior_tool_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'rollout.jsonl'
            tool = {'type': 'response_item', 'payload': CALL}
            user = {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': reply()}}
            path.write_text(json.dumps(tool) + '\n', encoding='utf-8')
            item = {'id': TID, 'native_id': TID, 'provider': 'codex', 'native_path': str(path)}
            state = {}; self.assertEqual(native.tail_native(item, state), ([], False))
            with path.open('a', encoding='utf-8') as handle: handle.write(json.dumps(user) + '\n')
            self.assertEqual(native.tail_native(item, state)[0][0]['text'], expected())
            self.assertEqual(native.history(item)[0]['text'], expected())
            self.assertEqual(native._parse_codex_tail_lines([(0, json.dumps(tool)), (1, json.dumps(user))], TID)[0]['text'], expected())
            path.write_text(json.dumps(user) + '\n' + json.dumps(tool) + '\n', encoding='utf-8')
            self.assertEqual(native.codex_rollout(path, TID)[0]['text'], reply(), 'a later call does not authorize rewriting an earlier user record')

    def test_normalized_sqlite_history_tail_and_page_evidence_are_read_only(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(native, 'HOME', Path(directory)), \
                patch.object(native, '_sqlite_stamp', return_value=('unchanged synthetic filesystem stamp',)):
            home = Path(directory) / '.codex'; home.mkdir(); dbpath = home / 'thread_history_1.sqlite'
            with closing(sqlite3.connect(dbpath)) as db, db:
                db.execute('CREATE TABLE thread_items (thread_id TEXT,turn_id TEXT,rollout_ordinal INTEGER,item_json TEXT)')
                db.execute('CREATE TABLE thread_turns (thread_id TEXT,turn_id TEXT,rollout_ordinal INTEGER,status TEXT,completed_at INTEGER)')
                call = {**CALL, 'type': 'functionCall', 'namespace': 'functions', 'callId': CALL['call_id']}
                db.execute('INSERT INTO thread_items VALUES (?,?,?,?)', (TID, 'turn', 0, json.dumps(call)))
                db.execute('INSERT INTO thread_turns VALUES (?,?,?,?,?)', (TID, 'turn', 0, 'inProgress', None))
            item = {'id': TID, 'native_id': TID, 'provider': 'codex'}
            state = {}; native.tail_native(item, state)
            with closing(sqlite3.connect(dbpath)) as db, db:
                db.execute('INSERT INTO thread_items VALUES (?,?,?,?)', (TID, 'turn', 1,
                    json.dumps({'type': 'userMessage', 'id': 'user', 'content': [{'type': 'text', 'text': reply()}]})))
            before = dbpath.read_bytes()
            self.assertEqual(native.history(item)[0]['text'], expected())
            self.assertEqual(native.tail_native(item, state)[0][0]['text'], expected())
            self.assertEqual(from_codex(home, TID).render(reply()), expected())
            self.assertEqual(from_codex(home, 'another-thread').render(reply()), reply())
            self.assertEqual(dbpath.read_bytes(), before)
            # An old page still resolves after many later questions, but future
            # tool evidence cannot reinterpret a preceding user record.
            future = reply().replace('call_synthetic', 'call_future')
            with closing(sqlite3.connect(dbpath)) as db, db:
                for index in range(140):
                    later = {**call, 'call_id': 'later_' + str(index), 'callId': 'later_' + str(index)}
                    db.execute('INSERT INTO thread_items VALUES (?,?,?,?)', (TID, 'turn', index+2, json.dumps(later)))
                db.execute('INSERT INTO thread_items VALUES (?,?,?,?)', (TID, 'turn', 142, json.dumps({'type': 'userMessage', 'content': [{'type': 'text', 'text': future}]})))
                db.execute('INSERT INTO thread_items VALUES (?,?,?,?)', (TID, 'turn', 143, json.dumps({**call, 'call_id': 'call_future', 'callId': 'call_future'})))
            page = from_codex(home, TID, [reply(), future])
            self.assertEqual(page.render(reply()), expected())
            self.assertEqual(page.render(future), future)



class DesktopQuestionTests(unittest.TestCase):
    def test_real_desktop_http_pages_use_account_scoped_native_evidence_without_replay(self):
        import test_desktop_queue as desktop
        import urllib.request
        case = desktop.QueueTests(); case.setUp(); self.addCleanup(case.doCleanups)
        b = desktop.bridge
        home = case.root / '.codex'; home.mkdir(); dbpath = home / 'thread_history_1.sqlite'
        call = {**CALL, 'type': 'functionCall', 'namespace': 'functions', 'callId': CALL['call_id']}
        with closing(sqlite3.connect(dbpath)) as db, db:
            db.execute('CREATE TABLE thread_items (thread_id TEXT,rollout_ordinal INTEGER,item_json TEXT)')
            db.execute('INSERT INTO thread_items VALUES (?,?,?)', (desktop.THREAD, 0, json.dumps(call)))
        user = {'type': 'userMessage', 'id': 'user', 'content': [{'type': 'text', 'text': reply()}]}
        with closing(sqlite3.connect(dbpath)) as db, db:
            db.execute('INSERT INTO thread_items VALUES (?,?,?)', (desktop.THREAD, 1, json.dumps(user)))
        def rpc(method, params):
            self.assertEqual(method, 'thread/turns/list')
            items = [user] if params.get('cursor') else [call, user]
            return {'data': [{'id': 'turn', 'items': items, 'status': 'completed', 'completedAt': 1}],
                    'nextCursor': None if params.get('cursor') else 'older'}
        for target, value in (('HOME', case.root), ('CODEX_HOME', home), ('rpc', rpc),
                              ('visible_thread', lambda tid: {'id': tid})):
            active = patch.object(b, target, value); active.start(); self.addCleanup(active.stop)
        active = patch.object(b.GEMINI, 'has_thread', return_value=False); active.start(); self.addCleanup(active.stop)
        before = dbpath.read_bytes()
        for suffix in ('', '?cursor=older'):
            request = urllib.request.Request('http://127.0.0.1:%d/threads/%s%s' % (case.server.server_port, desktop.THREAD, suffix),
                headers={'X-Voiceide-Bridge-Token': 'test-token'})
            with urllib.request.urlopen(request, timeout=5) as response: data = json.load(response)
            self.assertEqual(data['messages'][0]['text'], expected())
            self.assertEqual(data['messages'][0]['role'], 'user')
        self.assertEqual(dbpath.read_bytes(), before)


def browser_fixture():
    import sys
    import test_goal_control
    case = test_goal_control.GoalHTTPTests()
    try:
        case.setUp()
        b = case.b
        for active in (
            patch.object(b.native_sessions, 'HOME', case.case.root),
            patch.object(b.native_sessions, 'discover', return_value=[]),
            patch.object(b, 'managed_project_paths', return_value=[]),
            patch.object(b, 'model_catalog', return_value=[{'id': 'default', 'provider': 'codex'}]),
            patch.object(b.codex_native, 'probe_capabilities', return_value={'codex': {'features': {'goals': {'supported': True}}}})):
            active.start(); case.addCleanup(active.stop)
        b.MULTI = True
        slash = chr(92)
        goal = [slash, '合成目标'+slash, '1'+slash+'. 检查问答'+slash, slash+'- 保留路径'+slash,
            '路径 C:'+slash+'temp'+slash+'_cache'+slash+'file.md'+slash,
            '不执行历史审批'+slash, '保留所有普通正文'+slash, '最后一行'+slash]
        case.goal['objective'] = '\n'.join(goal)
        b.STATE['threads'][case.case.thread]['goal'] = case.goal.copy()
        rows = [{'type': 'response_item', 'payload': CALL},
            {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': reply()}}]
        for index in range(74): rows.append({'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer',
            'content': [{'type': 'output_text', 'text': '合成历史填充 '+str(index)}]}})
        rows.extend([{'type': 'event_msg', 'payload': {'type': 'user_message', 'message': reply()}},
            {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': '<send_user_message_question_reply>broken</send_user_message_question_reply>'}},
            {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': '```xml\n'+reply()+'\n```'}}])
        path = case.case.root / 'question-history.jsonl'
        path.write_text(''.join(json.dumps(row)+'\n' for row in rows), encoding='utf-8')
        b.STATE['threads'][case.case.thread].update(native_path=str(path), native_id=case.case.thread)
        print(json.dumps({'port': case.case.api.server_port, 'thread': case.case.thread, 'expected': expected(), 'raw_reply': reply(),
            'goal_raw': case.goal['objective'], 'goal_display': '\n'.join(['', '合成目标', '1. 检查问答', '- 保留路径',
                '路径 C:'+slash+'temp'+slash+'_cache'+slash+'file.md', '不执行历史审批', '保留所有普通正文', '最后一行']),
            'session': case.case.api_module.Handler.session_store.create('alice', False)}), flush=True)
        for line in sys.stdin:
            if json.loads(line)['op'] == 'stop': break
            print(json.dumps({'writes': len(case.writes), 'starts': len(case.starts), 'goal': case.goal}), flush=True)
    finally: case.doCleanups()


if __name__ == '__main__':
    import sys
    if '--browser-fixture' in sys.argv: browser_fixture()
    else: unittest.main()
