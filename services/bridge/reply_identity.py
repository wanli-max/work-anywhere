"""Private desktop transport receipts bind tasks to exact native input and reply IDs."""
from contextlib import contextmanager
import hashlib
import json
import re
import sqlite3
import time
import uuid
from pathlib import Path


class ReplyIdentityError(ValueError):
    pass


class ReplyIdentityStore:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.database = self.directory / 'reply-identities.sqlite3'

    @contextmanager
    def _db(self, write=False):
        if write:
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            db = sqlite3.connect(self.database, timeout=10); self.database.chmod(0o600)
        else:
            db = sqlite3.connect(self.database.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            if write:
                db.execute('CREATE TABLE IF NOT EXISTS receipts(job_id TEXT PRIMARY KEY,expected_thread TEXT NOT NULL,'
                           'actual_thread TEXT,mode TEXT NOT NULL,public_text TEXT NOT NULL,base_sha TEXT NOT NULL,'
                           'wire_sha TEXT NOT NULL,nonce TEXT NOT NULL,native_id TEXT,turn_id TEXT,reply TEXT,created REAL NOT NULL)')
                db.execute('CREATE INDEX IF NOT EXISTS receipt_native_target ON receipts(actual_thread,mode,wire_sha)')
                db.execute('CREATE TABLE IF NOT EXISTS created_deliveries(job_id TEXT PRIMARY KEY,intent TEXT NOT NULL,thread_id TEXT)')
                db.execute('BEGIN IMMEDIATE')
            yield db
            if write: db.commit()
        except BaseException:
            if write: db.rollback()
            raise
        finally: db.close()

    @staticmethod
    def _wire(text, nonce):
        return text + '\n\n<work_anywhere_delivery>\n' + json.dumps({'receipt': nonce}, separators=(',', ':')) + '\n</work_anywhere_delivery>'

    def prepare(self, job_id, thread_id, public_text, model_text, *, delivery_intent=None):
        if not re.fullmatch(r'[0-9a-f]{32}', job_id) or not isinstance(public_text, str) or len(public_text) > 32000:
            raise ReplyIdentityError('无效任务回复关联')
        expected = thread_id or ''; mode = 'file_tool' if thread_id else 'file_tool_create'
        digest = hashlib.sha256(model_text.encode()).hexdigest()
        with self._db(write=True) as db:
            prior = db.execute('SELECT * FROM receipts WHERE job_id=?', (job_id,)).fetchone()
            if prior:
                if (prior['expected_thread'], prior['mode'], prior['public_text'], prior['base_sha']) != (expected, mode, public_text, digest):
                    raise ReplyIdentityError('已登记任务不能更改目标或正文，未重新发送')
                nonce = prior['nonce']
            else:
                nonce = uuid.uuid4().hex
                wire = self._wire(model_text, nonce)
                db.execute('INSERT INTO receipts VALUES(?,?,?,?,?,?,?,?,NULL,NULL,NULL,?)',
                    (job_id, expected, thread_id, mode, public_text, digest, hashlib.sha256(wire.encode()).hexdigest(), nonce, time.time()))
            if not thread_id and delivery_intent is not None:
                if not isinstance(delivery_intent, str) or not re.fullmatch(r'[0-9a-f]{64}', delivery_intent):
                    raise ReplyIdentityError('创建任务交付身份无效')
                previous = db.execute('SELECT intent FROM created_deliveries WHERE job_id=?', (job_id,)).fetchone()
                if previous and previous['intent'] != delivery_intent:
                    raise ReplyIdentityError('创建任务不能更改交付身份')
                db.execute('INSERT OR IGNORE INTO created_deliveries VALUES(?,?,NULL)', (job_id, delivery_intent))
        return self._wire(model_text, nonce)

    def confirm(self, job_id, thread_id):
        if not isinstance(thread_id, str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', thread_id):
            raise ReplyIdentityError('桌面尚未确认目标会话')
        with self._db(write=True) as db:
            row = db.execute('SELECT actual_thread FROM receipts WHERE job_id=?', (job_id,)).fetchone()
            if row is None or row['actual_thread'] and row['actual_thread'] != thread_id:
                raise ReplyIdentityError('桌面确认的会话与任务不一致')
            db.execute('UPDATE receipts SET actual_thread=? WHERE job_id=?', (thread_id, job_id))
            db.execute('UPDATE created_deliveries SET thread_id=? WHERE job_id=?', (thread_id, job_id))

    def confirmed_creation(self, job_id, intent):
        if not self.database.is_file(): return None
        with self._db() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='created_deliveries'").fetchone(): return None
            row = db.execute('SELECT thread_id FROM created_deliveries WHERE job_id=? AND intent=?', (job_id, intent)).fetchone()
        return row['thread_id'] if row else None

    def get(self, job_id):
        if not self.database.is_file(): return None
        with self._db() as db:
            row = db.execute('SELECT job_id,actual_thread,public_text,native_id,turn_id,reply FROM receipts WHERE job_id=?', (job_id,)).fetchone()
        if row is None: return None
        result = dict(row)
        if result['reply'] is not None: result['reply'] = json.loads(result['reply'])
        return result

    def snapshots(self, thread_id, wanted):
        if not self.database.is_file(): return {}
        result = {}
        with self._db() as db:
            for row in db.execute('SELECT reply FROM receipts WHERE actual_thread=? AND reply IS NOT NULL', (thread_id,)):
                snapshot = json.loads(row['reply'])
                if snapshot.get('id') in wanted and not snapshot.get('error'):
                    result[snapshot['id']] = snapshot
        return result

    def enrich(self, thread_id, messages, assets):
        rows = [dict(row) for row in messages]; known = {}
        if self.database.is_file():
            candidates = {}
            with self._db() as db:
                for row in rows:
                    mode = 'file_tool' if row.get('_bridge_delivery') else 'file_tool_create' if row.get('_bridge_creation') else None
                    if not mode or row.get('role') != 'user' or not isinstance(row.get('text'), str): continue
                    digest = hashlib.sha256(row['text'].encode()).hexdigest()
                    matches = db.execute('SELECT * FROM receipts WHERE actual_thread=? AND mode=? AND wire_sha=?',
                                         (thread_id, mode, digest)).fetchall()
                    if len(matches) != 1: continue
                    entry = dict(matches[0]); known[row.get('id')] = entry
                    candidates.setdefault(entry['job_id'], []).append(row)
            with self._db(write=True) as db:
                for job_id, found in candidates.items():
                    entry = db.execute('SELECT * FROM receipts WHERE job_id=?', (job_id,)).fetchone()
                    ids = {row.get('id') for row in found if isinstance(row.get('id'), str) and 1 <= len(row['id']) <= 256}
                    if entry['native_id']:
                        match = next((row for row in found if row.get('id') == entry['native_id']), None)
                    else:
                        match = found[0] if len(ids) == 1 and len(found) == 1 else None
                    if match is None: continue
                    turn = match.get('_bridge_turn_id')
                    if not isinstance(turn, str) or not turn: continue
                    db.execute('UPDATE receipts SET native_id=?,turn_id=? WHERE job_id=?', (match['id'], turn, job_id))
                    if entry['reply'] is None and match.get('_bridge_turn_ended') is True and match.get('_bridge_turn_status') in ('interrupted', 'failed'):
                        db.execute('UPDATE receipts SET reply=? WHERE job_id=?',
                                   (json.dumps({'error': 410, 'state': match['_bridge_turn_status']}), job_id))
                        continue
                    if entry['reply'] is not None or match.get('_bridge_turn_completed') is not True: continue
                    start = next(index for index, row in enumerate(rows) if row.get('id') == match['id']) + 1
                    end = next((index for index in range(start, len(rows)) if rows[index].get('role') == 'user'
                                and rows[index].get('_bridge_question_reply') is not True), len(rows))
                    answers = [row for row in rows[start:end] if row.get('_bridge_turn_id') == turn and row.get('role') == 'assistant'
                               and isinstance(row.get('id'), str) and 1 <= len(row['id']) <= 256
                               and (row.get('text') or row.get('attachments'))]
                    finals = [row for row in answers if row.get('phase') == 'final_answer']
                    unphased = [row for row in answers if not row.get('phase')]
                    chosen = finals[-1] if finals else unphased[0] if len(unphased) == 1 else None
                    if chosen is None: continue
                    snapshot = {key: chosen[key] for key in ('id', 'role', 'phase', 'text', 'attachments') if key in chosen}
                    text = chosen.get('_bridge_reply_text', snapshot.get('text')) or ''
                    snapshot['text'] = text; snapshot['phase'] = 'final_answer'
                    reply = ({'error': 409} if not isinstance(text, str) else {'error': 413}
                             if len(text) > 32000 or chosen.get('_bridge_reply_oversize') is True else snapshot)
                    db.execute('UPDATE receipts SET reply=? WHERE job_id=?', (json.dumps(reply, ensure_ascii=False), job_id))
        rows = assets.enrich_delivery(thread_id, rows)
        for row in rows:
            for key in ('_bridge_turn_id', '_bridge_turn_completed', '_bridge_turn_ended', '_bridge_turn_status',
                        '_bridge_reply_text', '_bridge_reply_oversize', '_bridge_question_reply'):
                row.pop(key, None)
            entry = known.get(row.get('id'))
            if entry: row['text'] = entry['public_text']
        return rows
