"""Read-only presentation of replies associated with recorded native question calls."""
import html
import json
import re
import sqlite3
from contextlib import closing
from functools import lru_cache
from pathlib import Path

OPEN = '<send_user_message_question_reply>'
CLOSE = '</send_user_message_question_reply>'
NOTICE = '未确认内部问答的关联或格式，以下保留原文。'


def is_reply(text):
    return isinstance(text, str) and text.strip().startswith(OPEN) and text.strip().endswith(CLOSE)


class QuestionReplies:
    def __init__(self):
        self.calls = {}
        self.renderings = {}

    def observe(self, item):
        """Only native function-call records, never JSON pasted inside user content."""
        if not isinstance(item, dict) or item.get('type') not in ('function_call', 'functionCall'):
            return
        if item.get('role') in ('user', 'system'): return
        name = item.get('name')
        namespace = item.get('namespace')
        if name not in ('request_user_input_async', 'functions.request_user_input_async'):
            return
        if namespace not in (None, '', 'functions'):
            return
        call_id = item.get('call_id') or item.get('callId')
        if not isinstance(call_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,160}', call_id):
            return
        args = item.get('arguments')
        try:
            if isinstance(args, str):
                if len(args) > 32000: return
                args = json.loads(args)
            questions = args.get('questions') if isinstance(args, dict) else None
            if not isinstance(questions, list) or not 1 <= len(questions) <= 3: return
            titles = [question.get('title') for question in questions if isinstance(question, dict)]
            if len(titles) != len(questions) or any(not isinstance(title, str) or not title or len(title) > 8000 for title in titles): return
            for title in titles: title.encode('utf-8')
            self.calls[call_id] = tuple(titles)
            while len(self.calls) > 128 or sum(len(title) for values in self.calls.values() for title in values) > 32768:
                self.calls.pop(next(iter(self.calls)))
        except (ValueError, TypeError):
            return

    def render(self, text):
        if text in self.renderings: return self.renderings[text]
        if not is_reply(text): return text
        inner = text.strip()[len(OPEN):-len(CLOSE)].strip()
        if len(inner) > 30000: return text
        try:
            # Decode JSON's own layers; entity decoding is only for an encoded envelope
            # that could not be parsed as JSON, never blindly for answer strings.
            try: answers = json.loads(inner)
            except ValueError:
                unescaped = html.unescape(inner)
                if unescaped == inner: return text
                answers = json.loads(unescaped)
            if isinstance(answers, str): answers = json.loads(answers)
            if not isinstance(answers, list) or not 1 <= len(answers) <= 3: return text
            result, seen = [], set()
            for item in answers:
                if not isinstance(item, dict) or set(item) != {'questionItemId', 'question', 'answer'}: return text
                reference = json.loads(item['questionItemId'])
                if not isinstance(reference, list) or len(reference) != 3: return text
                tool, call_id, index = reference
                if tool != 'request_user_input_async' or not isinstance(call_id, str) or type(index) is not int: return text
                titles = self.calls.get(call_id)
                if not titles or not 0 <= index < len(titles) or (call_id, index) in seen: return text
                if item['question'] != titles[index]: return text
                answer = item['answer']
                if isinstance(answer, list):
                    if not answer or any(not isinstance(value, str) for value in answer): return text
                    answer = '、'.join(answer)
                if not isinstance(answer, str) or not answer: return text
                answer.encode('utf-8')
                result.append('问题：' + titles[index] + '\n你的回答：' + answer)
                seen.add((call_id, index))
            return '\n\n'.join(result)
        except (ValueError, TypeError, KeyError):
            return text


def from_rollout(path, before=None):
    context = QuestionReplies()
    with path.open(encoding='utf-8') as handle:
        for index, line in enumerate(handle):
            if before is not None and index >= before: break
            if len(line) > 64000 or 'request_user_input_async' not in line: continue
            try: row = json.loads(line)
            except ValueError: continue
            if isinstance(row, dict) and row.get('type') == 'response_item': context.observe(row.get('payload'))
    return context


def from_items(db, thread_id):
    context = QuestionReplies()
    for raw, in db.execute('SELECT item_json FROM thread_items WHERE thread_id=? AND item_json LIKE ? ORDER BY rollout_ordinal',
                          (thread_id, '%request_user_input_async%')):
        if len(raw) > 64000: continue
        try: context.observe(json.loads(raw))
        except ValueError: continue
    return context


def _stamp(path):
    try:
        stat = path.stat()
        return stat.st_size, stat.st_mtime_ns
    except OSError: return None


def _remember(context, item, wanted, found):
    context.observe(item)
    if not isinstance(item, dict): return
    parts = []
    if item.get('type') == 'user_message': parts = [item.get('message')]
    elif item.get('type') == 'userMessage' or (item.get('type') == 'message' and item.get('role') == 'user'):
        content = item.get('content')
        if isinstance(content, str): parts = [content]
        elif isinstance(content, list): parts = [part.get('text') for part in content if isinstance(part, dict)]
    texts = [part for part in parts if isinstance(part, str)]
    if len(texts) > 1: texts.append('\n'.join(texts))
    for raw in texts:
        if not is_reply(raw) or (wanted and raw not in wanted): continue
        shown = context.render(raw)
        if shown != raw: found[raw] = shown
        if not wanted:
            while len(found) > 128: found.pop(next(iter(found)))


@lru_cache(maxsize=8)
def _native_context(home, thread_id, db_stamp, wal_stamp, rollout, rollout_stamp, wanted):
    # Store verified presentations, not every call forever. Each reply is matched
    # at its original ordinal, so future calls cannot rewrite an earlier record.
    found = {}
    dbpath = Path(home) / 'thread_history_1.sqlite'
    if db_stamp:
        try:
            context = QuestionReplies()
            with closing(sqlite3.connect(dbpath.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
                for raw, in db.execute('SELECT item_json FROM thread_items WHERE thread_id=? AND item_json LIKE ? ORDER BY rollout_ordinal',
                                      (thread_id, '%request_user_input_async%')):
                    if len(raw) <= 64000:
                        try: _remember(context, json.loads(raw), wanted, found)
                        except ValueError: continue
        except (OSError, sqlite3.Error): pass
    if rollout and rollout_stamp:
        try:
            context = QuestionReplies()
            with Path(rollout).open(encoding='utf-8') as handle:
                for line in handle:
                    if len(line) > 64000 or 'request_user_input_async' not in line: continue
                    try: row = json.loads(line)
                    except ValueError: continue
                    if isinstance(row, dict) and row.get('type') in ('response_item', 'event_msg'):
                        _remember(context, row.get('payload'), wanted, found)
        except (OSError, UnicodeError): pass
    return found


def from_codex(home, thread_id, needed=()):
    """Page-independent, chronological evidence for this authorized thread only."""
    home = Path(home).resolve()
    rollout = None
    state = home / 'state_5.sqlite'
    if state.is_file():
        try:
            with closing(sqlite3.connect(state.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
                row = db.execute('SELECT rollout_path FROM threads WHERE id=?', (thread_id,)).fetchone()
            if row and row[0]:
                candidate = Path(row[0]).resolve()
                if candidate.is_relative_to(home / 'sessions'): rollout = candidate
        except (OSError, ValueError, sqlite3.Error): pass
    dbpath = home / 'thread_history_1.sqlite'
    context = QuestionReplies()
    wanted = tuple(sorted({raw for raw in needed if is_reply(raw) and len(raw) <= 30000}))
    context.renderings = dict(_native_context(str(home), thread_id, _stamp(dbpath), _stamp(Path(str(dbpath) + '-wal')),
                                         str(rollout) if rollout else None, _stamp(rollout) if rollout else None, wanted))
    return context


def annotate(messages):
    for message in messages:
        if message.get('role') == 'user' and is_reply(message.get('text')):
            message['phase'] = 'question_reply_unrecognized'
    return messages
