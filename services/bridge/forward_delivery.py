"""Private bridge delivery receipts: accepted work is never blindly submitted twice."""
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time

ID = re.compile(r'^[0-9a-f]{32}$')
ROUTE = re.compile(r'^/forward-deliveries/([0-9a-f]{32})$')
MAX_REQUEST_BYTES = 32 * 1024 * 1024


class DeliveryError(ValueError):
    def __init__(self, status, message, *, uncertain=False):
        self.status, self.uncertain = status, uncertain
        super().__init__(message)


def fingerprint(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False,
        separators=(',', ':'), allow_nan=False).encode('utf-8')).hexdigest()


def validate(payload):
    if not isinstance(payload, dict) or type(payload.get('version')) is not int or payload['version'] != 1:
        raise DeliveryError(400, '不支持此附件交付协议')
    target, turn = payload.get('target'), payload.get('turn')
    if not isinstance(target, dict) or target.get('kind') not in ('thread', 'project', 'quick') or not isinstance(turn, dict):
        raise DeliveryError(400, '请明确选择目标会话或项目')
    allowed = {'kind', 'thread_id'} if target['kind'] == 'thread' else ({'kind', 'project_id'} if target['kind'] == 'project' else {'kind', 'provider'})
    if set(target) - allowed: raise DeliveryError(400, '目标参数无效')
    key = {'thread': 'thread_id', 'project': 'project_id', 'quick': 'provider'}[target['kind']]
    value = target.get(key)
    if key == 'provider':
        if value not in ('claude', 'codex', 'gemini'): raise DeliveryError(400, '目标模型工具无效')
    elif not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', value):
        raise DeliveryError(400, '目标标识无效')
    if set(turn) - {'text', 'images', 'files', 'model'} or not isinstance(turn.get('text'), str):
        raise DeliveryError(400, '交付内容格式无效')
    if not turn['text'].strip() and not turn.get('images') and not turn.get('files'):
        raise DeliveryError(400, '交付内容不能为空')
    if len(turn['text'].encode('utf-8')) > 32000: raise DeliveryError(413, '交付正文超过 32000 字节，请减少所选内容')
    model = turn.get('model')
    if model is not None and (not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9._:-]{1,100}', model)):
        raise DeliveryError(400, '所选模型标识无效')


class DeliveryStore:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.database = self.directory / 'deliveries.sqlite3'

    @contextmanager
    def _db(self):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        db = sqlite3.connect(self.database, timeout=10)
        self.database.chmod(0o600); db.row_factory = sqlite3.Row
        try:
            db.execute('CREATE TABLE IF NOT EXISTS deliveries(id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,'
                       'state TEXT NOT NULL,result TEXT,error TEXT,code INTEGER,created REAL NOT NULL)')
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except BaseException:
            db.rollback(); raise
        finally: db.close()

    @staticmethod
    def _result(result, ident):
        if not isinstance(result, dict) or result.get('job_id') != ident:
            raise DeliveryError(503, '目标任务身份未确认，请先核对交付回执', uncertain=True)
        return {key: result[key] for key in ('job_id', 'thread_id', 'status', 'attachments', 'attachment_schema') if key in result}

    def _accepted(self, ident, result, intent=None):
        result = self._result(result, ident)
        with self._db() as db:
            row = db.execute('SELECT fingerprint FROM deliveries WHERE id=?', (ident,)).fetchone()
            if row is None or (intent is not None and row['fingerprint'] != intent):
                raise DeliveryError(409, '持久任务与交付操作身份不一致，未重新投递', uncertain=True)
            db.execute("UPDATE deliveries SET state='accepted',result=?,error=NULL,code=202 WHERE id=?",
                       (json.dumps(result, ensure_ascii=False), ident))
        return result

    def admitted(self, ident, intent):
        with self._db() as db:
            row = db.execute('SELECT fingerprint,state FROM deliveries WHERE id=?', (ident,)).fetchone()
            return bool(row and row['fingerprint'] == intent and row['state'] == 'accepted')

    def receipt(self, ident, lookup):
        with self._db() as db: row = db.execute('SELECT * FROM deliveries WHERE id=?', (ident,)).fetchone()
        if row is None: raise DeliveryError(404, '此交付尚无受理记录')
        if row['state'] == 'accepted': return {**json.loads(row['result']), 'replayed': True}
        if row['state'] == 'rejected': raise DeliveryError(row['code'], row['error'])
        recovered = lookup(ident, row['fingerprint'])
        if recovered is not None: return {**self._accepted(ident, recovered), 'replayed': True}
        raise DeliveryError(409, '交付结果尚未确认；未重复提交，请稍后核对回执', uncertain=True)

    def submit(self, ident, payload, callback, lookup):
        if not isinstance(ident, str) or not ID.fullmatch(ident): raise DeliveryError(400, '交付操作标识无效')
        validate(payload); intent = fingerprint(payload)
        replay = False
        with self._db() as db:
            row = db.execute('SELECT * FROM deliveries WHERE id=?', (ident,)).fetchone()
            if row:
                if row['fingerprint'] != intent: raise DeliveryError(409, '同一交付操作不能更改目标或内容')
                if row['state'] != 'rejected': replay = True
                else: db.execute("UPDATE deliveries SET state='sending',error=NULL,code=NULL WHERE id=?", (ident,))
            else:
                db.execute('INSERT INTO deliveries VALUES(?,?,?,NULL,NULL,NULL,?)', (ident, intent, 'sending', time.time()))
        if replay: return self.receipt(ident, lookup)
        try:
            result = callback(ident, intent, payload)
            return {**self._accepted(ident, result), 'replayed': False}
        except DeliveryError as error:
            if not error.uncertain:
                with self._db() as db:
                    db.execute("UPDATE deliveries SET state='rejected',error=?,code=? WHERE id=?", (str(error), error.status, ident))
            raise
        except (OSError, RuntimeError, sqlite3.Error, ValueError, KeyError, TypeError):
            # The adapter may have accepted and persisted work before reporting
            # an error. Only an independently identified durable job can resolve it.
            raise DeliveryError(503, '交付结果尚未确认，请核对回执；未自动重投', uncertain=True) from None


def handle(handler, path, store, callback, lookup, method='POST', schedule=None):
    match = ROUTE.fullmatch(path)
    if not match: return False
    try:
        if method == 'GET': result = store.receipt(match[1], lookup)
        else:
            if handler.headers.get('Content-Type', '').split(';')[0] != 'application/json': raise DeliveryError(415, 'JSON required')
            length = int(handler.headers.get('Content-Length', '0'))
            if handler.headers.get('Transfer-Encoding') or not 1 <= length <= MAX_REQUEST_BYTES:
                raise DeliveryError(413, '交付请求过大或长度无效')
            payload = json.loads(handler.rfile.read(length))
            result = store.submit(match[1], payload, callback, lookup)
        if schedule is not None: schedule(match[1])
        handler.send_json(200 if method == 'GET' else 202, result)
    except DeliveryError as error: handler.send_json(error.status, {'error': str(error), 'uncertain': error.uncertain})
    except (ValueError, TypeError, UnicodeError): handler.send_json(400, {'error': '交付请求格式无效'})
    except (OSError, RuntimeError, sqlite3.Error): handler.send_json(503, {'error': '交付回执暂不可用', 'uncertain': True})
    return True
