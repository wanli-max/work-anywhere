"""Transactional forward packages, private copies, receipts and recipient frequency."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid

MAX_BYTES = 20 * 1024 * 1024
MAX_TEXT = 32000
ID = re.compile(r'^[0-9a-f]{32}$')
IMAGE_TYPES = {'image/png', 'image/jpeg', 'image/gif', 'image/webp'}
_SCHEMA_LOCK = threading.Lock()
_INITIALIZED_DBS: set[str] = set()


class ForwardError(ValueError):
    def __init__(self, status, message, issues=None):
        self.status, self.issues = status, issues or []
        super().__init__(message)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()


def identifier(value):
    if not isinstance(value, str) or not ID.fullmatch(value): raise ForwardError(400, '无效的转发标识')
    return value


class ForwardStore:
    def __init__(self, directory, retention_days=30):
        self.directory = Path(directory)
        self.database = self.directory / 'forwards.sqlite3'
        self.retention = max(1, min(365, int(retention_days))) * 86400

    @contextmanager
    def _db(self, write=False):
        if write:
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not self.database.exists():
                fd = os.open(self.database, os.O_CREAT | os.O_RDWR, 0o600)
                os.close(fd)
            db = sqlite3.connect(self.database, timeout=10)
            db_key = str(self.database.resolve())
            if db_key not in _INITIALIZED_DBS:
                with _SCHEMA_LOCK:
                    if db_key not in _INITIALIZED_DBS:
                        try:
                            os.chmod(self.database, 0o600)
                        except OSError:
                            pass
                        try:
                            db.execute('PRAGMA journal_mode=WAL')
                        except sqlite3.Error:
                            pass
                        db.executescript('''CREATE TABLE IF NOT EXISTS drafts(
                            id TEXT PRIMARY KEY,sender TEXT NOT NULL,request_id TEXT NOT NULL,fingerprint TEXT NOT NULL,
                            payload TEXT NOT NULL,created REAL NOT NULL,expires REAL NOT NULL,UNIQUE(sender,request_id));
                            CREATE TABLE IF NOT EXISTS messages(id TEXT PRIMARY KEY,recipient TEXT NOT NULL,
                            sender TEXT NOT NULL,payload TEXT NOT NULL,created REAL NOT NULL,expires REAL NOT NULL);
                            CREATE TABLE IF NOT EXISTS assets(owner_kind TEXT NOT NULL,owner_id TEXT NOT NULL,
                            id TEXT NOT NULL,metadata TEXT NOT NULL,body BLOB NOT NULL,PRIMARY KEY(owner_kind,owner_id,id));
                            CREATE TABLE IF NOT EXISTS receipts(sender TEXT NOT NULL,request_id TEXT NOT NULL,
                            fingerprint TEXT NOT NULL,message_id TEXT NOT NULL,recipient TEXT NOT NULL,created REAL NOT NULL,
                            PRIMARY KEY(sender,request_id));
                            CREATE TABLE IF NOT EXISTS recipient_stats(sender TEXT NOT NULL,recipient TEXT NOT NULL,
                            successes INTEGER NOT NULL,last_success REAL NOT NULL,PRIMARY KEY(sender,recipient));
                            CREATE TABLE IF NOT EXISTS dispatches(recipient TEXT NOT NULL,request_id TEXT NOT NULL,
                            message_id TEXT NOT NULL,fingerprint TEXT NOT NULL,delivery_id TEXT NOT NULL UNIQUE,
                            target TEXT NOT NULL,route_binding TEXT NOT NULL,expected TEXT NOT NULL,packet BLOB,
                            state TEXT NOT NULL,result TEXT,error TEXT,code INTEGER,created REAL NOT NULL,expires REAL NOT NULL,
                            PRIMARY KEY(recipient,request_id));
                            CREATE INDEX IF NOT EXISTS dispatch_message ON dispatches(recipient,message_id);
                            CREATE INDEX IF NOT EXISTS dispatch_expires ON dispatches(expires);
                            CREATE TABLE IF NOT EXISTS reply_plans(sender TEXT NOT NULL,request_id TEXT NOT NULL,
                            context TEXT NOT NULL,selection TEXT NOT NULL,created REAL NOT NULL,PRIMARY KEY(sender,request_id));
                            CREATE TABLE IF NOT EXISTS reply_actions(sender TEXT NOT NULL,request_id TEXT NOT NULL,
                            message_id TEXT NOT NULL,watch TEXT NOT NULL,repeat_of TEXT,operation_id TEXT NOT NULL,
                            created REAL NOT NULL,PRIMARY KEY(sender,request_id));
                            CREATE INDEX IF NOT EXISTS reply_action_message ON reply_actions(sender,message_id);
                            CREATE TABLE IF NOT EXISTS inbox_routes(recipient TEXT NOT NULL,message_id TEXT NOT NULL,
                            lease_until REAL NOT NULL DEFAULT 0,lease_id TEXT,PRIMARY KEY(recipient,message_id));
                            CREATE INDEX IF NOT EXISTS receipt_rate ON receipts(sender,created);
                            CREATE INDEX IF NOT EXISTS recipient_messages ON messages(recipient,created);
                            CREATE INDEX IF NOT EXISTS draft_expires ON drafts(expires);
                            CREATE INDEX IF NOT EXISTS message_expires ON messages(expires);''')
                        _INITIALIZED_DBS.add(db_key)
        else:
            if not self.database.is_file(): raise ForwardError(404, '转发记录不存在')
            db = sqlite3.connect(self.database.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA foreign_keys=ON')
            if write:
                db.execute('PRAGMA secure_delete=ON')
                db.execute('BEGIN IMMEDIATE')
            yield db
            if write: db.commit()
        except BaseException:
            if write: db.rollback()
            raise
        finally: db.close()

    @staticmethod
    def _cleanup(db, now):
        db.execute("DELETE FROM assets WHERE owner_kind='draft' AND owner_id IN (SELECT id FROM drafts WHERE expires<=?)", (now,))
        db.execute("DELETE FROM assets WHERE owner_kind='message' AND owner_id IN (SELECT id FROM messages WHERE expires<=?)", (now,))
        db.execute('DELETE FROM drafts WHERE expires<=?', (now,))
        db.execute('UPDATE dispatches SET packet=NULL WHERE packet IS NOT NULL AND (expires<=? OR NOT EXISTS '
                   '(SELECT 1 FROM messages WHERE messages.id=dispatches.message_id AND messages.recipient=dispatches.recipient))', (now,))
        # Attachment retention must not silently shorten the existing text inbox.

    def cleanup(self, now=None):
        if self.database.is_file():
            with self._db(write=True) as db: self._cleanup(db, time.time() if now is None else now)

    @staticmethod
    def _validate_package(package, assets):
        if not isinstance(package, dict) or type(package.get('version')) is not int or package['version'] != 1: raise ForwardError(400, '不支持的消息包版本')
        messages, issues = package.get('messages'), package.get('issues', [])
        if not isinstance(messages, list) or not 1 <= len(messages) <= 100 or not isinstance(issues, list):
            raise ForwardError(400, '请选择有效消息')
        ids, refs, total_text = set(), set(), 0
        for message in messages:
            if not isinstance(message, dict) or message.get('role') not in ('user', 'assistant'):
                raise ForwardError(400, '消息包角色无效')
            mid, text, attached = message.get('id'), message.get('text'), message.get('attachments', [])
            if not isinstance(mid, str) or not mid or len(mid) > 256 or mid in ids or not isinstance(text, str) or not isinstance(attached, list):
                raise ForwardError(400, '消息包关联无效')
            text.encode('utf-8'); ids.add(mid); total_text += len(text)
            for aid in attached: refs.add(identifier(aid))
            links = message.get('links', [])
            if not isinstance(links, list): raise ForwardError(400, '文件链接关联无效')
            for link in links:
                if (not isinstance(link, dict) or not isinstance(link.get('href'), str) or not 1 <= len(link['href']) <= 4096
                        or identifier(link.get('attachment_id')) not in attached): raise ForwardError(400, '文件链接关联无效')
        if total_text > MAX_TEXT: raise ForwardError(413, '所选消息正文合计超过 32000 字，请减少选择')
        unavailable = set()
        for issue in issues:
            if not isinstance(issue, dict) or issue.get('message_id') not in ids: raise ForwardError(400, '附件失败记录无效')
            unavailable.add(identifier(issue.get('id')))
        found, budget, metadata = set(), 0, []
        for meta, raw in assets:
            aid = identifier(meta.get('id')); name = meta.get('name')
            if aid in found or not isinstance(raw, bytes) or not isinstance(name, str) or not name or len(name) > 255:
                raise ForwardError(400, '附件记录无效')
            if any(ord(char) < 32 for char in name) or '/' in name or '\\' in name: raise ForwardError(400, '附件名称无效')
            if meta.get('kind') not in ('file', 'image') or (meta['kind'] == 'image' and meta.get('mime_type') not in IMAGE_TYPES):
                raise ForwardError(400, '附件类型无效')
            if not isinstance(meta.get('mime_type'), str) or len(meta['mime_type']) > 120 or any(ord(char) < 32 for char in meta['mime_type']):
                raise ForwardError(400, '附件类型无效')
            digest = hashlib.sha256(raw).hexdigest()
            if type(meta.get('size')) is not int or meta['size'] != len(raw) or meta.get('sha256') != digest:
                raise ForwardError(409, '附件字节校验失败')
            budget += len(raw); found.add(aid)
            metadata.append({key: meta[key] for key in ('id', 'name', 'kind', 'mime_type', 'size', 'sha256')})
        if budget > MAX_BYTES: raise ForwardError(413, '转发附件合计超过 20 MiB，请减少选择')
        if found & unavailable or refs != found | unavailable: raise ForwardError(400, '消息与附件关联不完整')
        return metadata

    def create_draft(self, sender, request_id, selection, package, assets, now=None):
        identifier(request_id); metadata = self._validate_package(package, assets)
        now = time.time() if now is None else now
        intent = fingerprint(selection)
        with self._db(write=True) as db:
            self._cleanup(db, now)
            prior = db.execute('SELECT * FROM drafts WHERE sender=? AND request_id=?', (sender, request_id)).fetchone()
            if prior:
                if prior['fingerprint'] != intent: raise ForwardError(409, '选择已变化，请重新准备转发包')
                return self._draft_result(prior)
            draft_id = uuid.uuid4().hex
            # A source adapter may carry private bookkeeping. Only the forwarding
            # schema crosses into a preview or recipient's inbox.
            source = {}
            for key, limit in (('source_title', 120), ('source_thread_id', 64), ('source_machine_id', 128)):
                value = package.get(key, '')
                if not isinstance(value, str) or len(value) > limit: raise ForwardError(400, '消息包来源无效')
                source[key] = value
            messages = [{'id': item['id'], 'role': item['role'], 'text': item['text'],
                         'attachments': list(item.get('attachments', [])),
                         'links': [{'href': link['href'], 'attachment_id': link['attachment_id']} for link in item.get('links', [])]}
                        for item in package['messages']]
            issues = []
            for issue in package.get('issues', []):
                name, error = issue.get('name', '不可用附件'), issue.get('error', '附件不可用')
                if not isinstance(name, str) or not isinstance(error, str): raise ForwardError(400, '附件失败记录无效')
                issues.append({'id': issue['id'], 'message_id': issue['message_id'], 'name': name[:255], 'error': error[:300]})
            payload = {'version': 1, **source, 'messages': messages, 'issues': issues, 'assets': metadata}
            db.execute('INSERT INTO drafts VALUES(?,?,?,?,?,?,?)',
                       (draft_id, sender, request_id, intent, json.dumps(payload, ensure_ascii=False), now, now + 3600))
            for meta, (_, raw) in zip(metadata, assets):
                db.execute('INSERT INTO assets VALUES(?,?,?,?,?)', ('draft', draft_id, meta['id'], json.dumps(meta, ensure_ascii=False), raw))
            return {'id': draft_id, 'package': payload, 'expires_at': now + 3600}

    @staticmethod
    def _draft_result(row):
        return {'id': row['id'], 'package': json.loads(row['payload']), 'expires_at': row['expires']}

    def draft(self, sender, draft_id, now=None):
        identifier(draft_id); now = time.time() if now is None else now
        with self._db() as db:
            row = db.execute('SELECT * FROM drafts WHERE sender=? AND id=? AND expires>?', (sender, draft_id, now)).fetchone()
            if row is None: raise ForwardError(404, '预览不存在或已过期，请重新准备')
            return self._draft_result(row)

    def draft_for_request(self, sender, request_id, selection, now=None):
        identifier(request_id); now = time.time() if now is None else now
        if not self.database.is_file(): return None
        with self._db() as db:
            row = db.execute('SELECT * FROM drafts WHERE sender=? AND request_id=? AND expires>?', (sender, request_id, now)).fetchone()
            if row is None: return None
            if row['fingerprint'] != fingerprint(selection): raise ForwardError(409, '选择已变化，请重新准备转发包')
            return self._draft_result(row)

    def receipt(self, sender, request_id, intent=None):
        identifier(request_id)
        if not self.database.is_file(): return None
        with self._db() as db: return self._receipt(db, sender, request_id, intent)

    @staticmethod
    def _receipt(db, sender, request_id, intent=None):
        row = db.execute('SELECT * FROM receipts WHERE sender=? AND request_id=?', (sender, request_id)).fetchone()
        if row is None: return None
        if intent is not None and row['fingerprint'] != intent: raise ForwardError(409, '同一次转发的内容已变化，请先核对原请求结果')
        exists = db.execute('SELECT 1 FROM messages WHERE id=?', (row['message_id'],)).fetchone()
        return {'id': row['message_id'], 'to': row['recipient'], 'created_at': row['created'],
                'replayed': True, 'deleted': exists is None}

    @staticmethod
    def _update_stats(db, sender, recipient, now):
        db.execute('INSERT INTO recipient_stats VALUES(?,?,1,?) ON CONFLICT(sender,recipient) DO UPDATE SET '
                   'successes=successes+1,last_success=excluded.last_success', (sender, recipient, now))

    def _insert_message(self, db, sender, recipient, request_id, intent, message, now, *, automation=None):
        count = db.execute('SELECT COUNT(*) FROM receipts WHERE sender=? AND created>?', (sender, now - 60)).fetchone()[0]
        if count >= 30: raise ForwardError(429, '转发过于频繁，请稍后再试')
        message = {**message, 'id': str(uuid.uuid4()), 'from': sender, 'created_at': now,
                   'read': False, 'collab_id': str(uuid.uuid4()),
                   'collab_round': 1, '_forward_store': True, **(automation or {})}
        if message.get('forward_package', {}).get('assets'):
            message['attachments_expires_at'] = now + self.retention
        db.execute('INSERT INTO messages VALUES(?,?,?,?,?,?)', (message['id'], recipient, sender,
                   json.dumps(message, ensure_ascii=False), now, now + self.retention))
        db.execute('INSERT INTO receipts VALUES(?,?,?,?,?,?)', (sender, request_id, intent, message['id'], recipient, now))
        if message.get('forward_package', {}).get('version') == 1:
            db.execute('INSERT INTO inbox_routes(recipient,message_id) VALUES(?,?)', (recipient, message['id']))
        self._update_stats(db, sender, recipient, now)
        old = db.execute('SELECT id FROM messages WHERE recipient=? AND id<>? ORDER BY created DESC,rowid DESC LIMIT -1 OFFSET 49', (recipient, message['id'])).fetchall()
        for row in old:
            db.execute("DELETE FROM assets WHERE owner_kind='message' AND owner_id=?", (row['id'],))
            db.execute('DELETE FROM messages WHERE id=?', (row['id'],))
            db.execute('UPDATE dispatches SET packet=NULL WHERE message_id=?', (row['id'],))
            db.execute('DELETE FROM inbox_routes WHERE message_id=?', (row['id'],))
        return message

    def send_text(self, sender, recipient, request_id, message, now=None, eligible=None):
        identifier(request_id)
        text = message.get('text')
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT: raise ForwardError(400, '转发内容不能为空或超过长度限制')
        intent = fingerprint({'to': recipient, 'message': message})
        with self._db(write=True) as db:
            now = time.time() if now is None else now
            self._cleanup(db, now)
            prior = self._receipt(db, sender, request_id, intent)
            if prior: return prior, False
            if eligible is not None and recipient not in eligible: raise ForwardError(400, '请选择有效的接收用户')
            return self._insert_message(db, sender, recipient, request_id, intent, message, now), True

    @staticmethod
    def _automation(value):
        if value is None: return None
        keys = {'auto_reply', 'reply_to_msg_id', 'collab_id', 'collab_round', 'return_thread_id', 'return_machine_id'}
        if not isinstance(value, dict) or set(value) != keys or value['auto_reply'] is not True:
            raise ForwardError(400, '自动回复关联无效')
        uuid_pattern = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
        for key in ('reply_to_msg_id', 'collab_id', 'return_thread_id'):
            if not isinstance(value[key], str) or (value[key] or key != 'return_thread_id') and not re.fullmatch(uuid_pattern, value[key]):
                raise ForwardError(400, '自动回复会话关联无效')
        machine = value['return_machine_id']
        if (type(value['collab_round']) is not int or not 1 <= value['collab_round'] <= 100
                or not isinstance(machine, str) or len(machine) > 128 or any(ord(char) < 32 for char in machine)):
            raise ForwardError(400, '自动回复轮次或机器关联无效')
        return dict(value)

    def send_draft(self, sender, recipient, request_id, draft_id, note='', omit=(), now=None, eligible=None, *, automation=None):
        identifier(request_id); identifier(draft_id)
        if not isinstance(note, str) or len(note) > 500 or not isinstance(omit, (list, tuple)):
            raise ForwardError(400, '附言或移除记录无效')
        omit = {identifier(value) for value in omit}
        automation = self._automation(automation)
        selection = {'to': recipient, 'draft_id': draft_id, 'note': note, 'omit': sorted(omit)}
        if automation is not None: selection['automation'] = automation
        intent = fingerprint(selection)
        with self._db(write=True) as db:
            now = time.time() if now is None else now
            self._cleanup(db, now)
            prior = self._receipt(db, sender, request_id, intent)
            if prior: return prior, False
            if eligible is not None and recipient not in eligible: raise ForwardError(400, '请选择有效的接收用户')
            row = db.execute('SELECT * FROM drafts WHERE id=? AND sender=? AND expires>?', (draft_id, sender, now)).fetchone()
            if row is None: raise ForwardError(404, '预览不存在或已过期，请重新准备')
            package = json.loads(row['payload'])
            issues = package.get('issues', [])
            all_ids = {meta['id'] for meta in package['assets']} | {issue['id'] for issue in issues}
            if not omit <= all_ids: raise ForwardError(400, '移除记录与预览不一致')
            unresolved = [issue for issue in issues if issue['id'] not in omit]
            if unresolved: raise ForwardError(422, '部分附件不可用；请重试或明确移除后继续', unresolved)
            remap = {meta['id']: uuid.uuid4().hex for meta in package['assets'] if meta['id'] not in omit}
            messages = [{**message, 'attachments': [remap[aid] for aid in message.get('attachments', []) if aid in remap],
                         'links': [{'href': link['href'], 'attachment_id': remap[link['attachment_id']]}
                                   for link in message.get('links', []) if link['attachment_id'] in remap]}
                        for message in package['messages']]
            if not remap and not any(message['text'].strip() for message in messages): raise ForwardError(400, '没有可转发的正文或附件')
            metadata = [{**meta, 'id': remap[meta['id']]} for meta in package['assets'] if meta['id'] in remap]
            public_package = {**package, 'messages': messages, 'assets': metadata, 'issues': [], 'omitted_count': len(omit)}
            text = '\n\n'.join('[消息 %d · %s]\n%s' % (index + 1, '用户' if message['role'] == 'user' else '助手', message['text'])
                               for index, message in enumerate(messages))
            if len(text) > MAX_TEXT: raise ForwardError(413, '转发正文与消息标记合计超过长度限制，请减少选择')
            message = self._insert_message(db, sender, recipient, request_id, intent, {
                'text': text, 'note': note, 'source_title': package.get('source_title', ''),
                'source_thread_id': package.get('source_thread_id', ''), 'source_machine_id': package.get('source_machine_id', ''),
                'forward_package': public_package}, now, automation=automation)
            for old, new in remap.items():
                asset = db.execute("SELECT * FROM assets WHERE owner_kind='draft' AND owner_id=? AND id=?", (draft_id, old)).fetchone()
                if asset is None: raise ForwardError(409, '预览附件已变化，请重新准备')
                saved, raw = json.loads(asset['metadata']), bytes(asset['body'])
                preview = next(meta for meta in package['assets'] if meta['id'] == old)
                if saved != preview or len(raw) != saved['size'] or hashlib.sha256(raw).hexdigest() != saved['sha256']:
                    raise ForwardError(409, '预览附件校验失败，请重新准备')
                meta = {**saved, 'id': new}
                db.execute('INSERT INTO assets VALUES(?,?,?,?,?)', ('message', message['id'], new, json.dumps(meta, ensure_ascii=False), raw))
            db.execute("DELETE FROM assets WHERE owner_kind='draft' AND owner_id=?", (draft_id,))
            db.execute('DELETE FROM drafts WHERE id=?', (draft_id,))
            return message, True

    @staticmethod
    def _reply_action(row):
        if row is None: return None
        result = dict(row)
        result['watch'] = json.loads(result['watch'])
        result['state'] = 'accepted' if result.get('reply_msg_id') else 'pending'
        return result

    def reply_action(self, sender, message_id, request_id=None):
        if request_id is not None: identifier(request_id)
        if not self.database.is_file(): return None
        with self._db() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_actions'").fetchone(): return None
            extra = ' AND a.request_id=?' if request_id else ''
            row = db.execute('SELECT a.*,r.message_id AS reply_msg_id FROM reply_actions a LEFT JOIN receipts r '
                'ON r.sender=a.sender AND r.request_id=a.operation_id WHERE a.sender=? AND a.message_id=?' + extra
                + ' ORDER BY a.rowid DESC LIMIT 1', (sender, message_id, request_id) if request_id else (sender, message_id)).fetchone()
        return self._reply_action(row)

    def begin_reply_action(self, sender, message_id, request_id, watch, *, repeat_of=None, prior_reply=None, operation_id):
        identifier(request_id); identifier(operation_id)
        with self._db(write=True) as db:
            prior = db.execute('SELECT a.*,r.message_id AS reply_msg_id FROM reply_actions a LEFT JOIN receipts r '
                'ON r.sender=a.sender AND r.request_id=a.operation_id WHERE a.sender=? AND a.request_id=?', (sender, request_id)).fetchone()
            if prior:
                saved = self._reply_action(prior)
                if saved['message_id'] != message_id or saved['watch']['reply_to'] != watch['reply_to'] or saved['repeat_of'] != repeat_of:
                    raise ForwardError(409, '同一回复操作不能更改原消息、接收人或再次发送依据')
                return saved
            latest = db.execute('SELECT a.*,r.message_id AS reply_msg_id FROM reply_actions a LEFT JOIN receipts r '
                'ON r.sender=a.sender AND r.request_id=a.operation_id WHERE a.sender=? AND a.message_id=? '
                'ORDER BY a.rowid DESC LIMIT 1', (sender, message_id)).fetchone()
            predecessor = latest['reply_msg_id'] if latest else prior_reply
            if latest and not predecessor:
                raise ForwardError(409, '已有回复操作尚未确认，请核对原操作，不要另建一次发送')
            if predecessor != repeat_of:
                raise ForwardError(409, '回复记录已变化，请核对后明确选择再次发送')
            db.execute('INSERT INTO reply_actions VALUES(?,?,?,?,?,?,?)',
                (sender, request_id, message_id, json.dumps(watch, ensure_ascii=False), repeat_of, operation_id, time.time()))
            return {'sender': sender, 'request_id': request_id, 'message_id': message_id, 'watch': dict(watch),
                    'repeat_of': repeat_of, 'operation_id': operation_id, 'created': time.time(), 'reply_msg_id': None, 'state': 'pending'}

    def reply_selection(self, sender, request_id, context, selection=None, *, allow_saved_thread=False):
        identifier(request_id); intent = fingerprint(context)
        if selection is None and not self.database.is_file(): return None
        if selection is not None:
            if (not isinstance(selection, dict) or set(selection) != {'source_machine_id', 'source_thread_id', 'message_ids'}
                    or not isinstance(selection['source_machine_id'], str) or not 1 <= len(selection['source_machine_id']) <= 128
                    or any(ord(c) < 32 for c in selection['source_machine_id'])
                    or not isinstance(selection['source_thread_id'], str)
                    or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', selection['source_thread_id'])
                    or not isinstance(selection['message_ids'], list) or len(selection['message_ids']) != 1
                    or not isinstance(selection['message_ids'][0], str) or not 1 <= len(selection['message_ids'][0]) <= 256
                    or any(ord(c) < 32 for c in selection['message_ids'][0])):
                raise ForwardError(400, '回复消息关联无效')
        with self._db(write=selection is not None) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_plans'").fetchone(): return None
            row = db.execute('SELECT context,selection FROM reply_plans WHERE sender=? AND request_id=?', (sender, request_id)).fetchone()
            if row:
                frozen = json.loads(row['selection'])
                # An asynchronous create may have frozen the actual thread
                # before its watcher acknowledgement persisted. Only this same
                # job/machine/recipient/metadata can recover that saved thread;
                # it never replaces the frozen source selection.
                recovered = (allow_saved_thread and bool(context.get('job'))
                    and context.get('machine') == frozen['source_machine_id']
                    and row['context'] == fingerprint({**context, 'thread': frozen['source_thread_id']}))
                if row['context'] != intent and not recovered:
                    raise ForwardError(409, '同一回复操作不能更改接收方或协作关联')
                return frozen
            if selection is not None:
                db.execute('INSERT INTO reply_plans VALUES(?,?,?,?,?)',
                           (sender, request_id, intent, json.dumps(selection, ensure_ascii=False), time.time()))
                return selection
        return None

    def sent_message(self, sender, request_id):
        identifier(request_id)
        if not self.database.is_file(): return None
        with self._db() as db:
            receipt = self._receipt(db, sender, request_id)
            if receipt is None: return None
            if receipt.get('deleted'): return receipt
            row = db.execute('SELECT payload,expires FROM messages WHERE id=? AND recipient=?', (receipt['id'], receipt['to'])).fetchone()
            if row is None: return {**receipt, 'deleted': True}
            message = json.loads(row['payload'])
            if message.get('forward_package', {}).get('assets'): message['attachments_expired'] = row['expires'] <= time.time()
            return {**message, 'replayed': True}

    def clear_sent_reply_staging(self, sender, request_id):
        identifier(request_id)
        with self._db(write=True) as db:
            if self._receipt(db, sender, request_id) is None: return
            rows = db.execute('SELECT id FROM drafts WHERE sender=? AND request_id=?', (sender, request_id)).fetchall()
            for row in rows:
                db.execute("DELETE FROM assets WHERE owner_kind='draft' AND owner_id=?", (row['id'],))
                db.execute('DELETE FROM drafts WHERE id=?', (row['id'],))

    def clear_failed_reply_staging(self, sender, request_id):
        identifier(request_id)
        with self._db(write=True) as db:
            if self._receipt(db, sender, request_id) is not None: return
            rows = db.execute('SELECT id,payload FROM drafts WHERE sender=? AND request_id=?', (sender, request_id)).fetchall()
            for row in rows:
                if not json.loads(row['payload']).get('issues'): continue
                db.execute("DELETE FROM assets WHERE owner_kind='draft' AND owner_id=?", (row['id'],))
                db.execute('DELETE FROM drafts WHERE id=?', (row['id'],))

    def list_messages(self, recipient, now=None):
        now = time.time() if now is None else now
        if not self.database.is_file(): return []
        with self._db() as db:
            messages = []
            for row in db.execute('SELECT payload,expires FROM messages WHERE recipient=? ORDER BY created DESC,rowid DESC LIMIT 50', (recipient,)):
                message = json.loads(row['payload'])
                if message.get('forward_package', {}).get('assets'): message['attachments_expired'] = row['expires'] <= now
                messages.append(message)
            return messages

    def update_messages(self, recipient, messages):
        if not self.database.is_file(): return
        with self._db(write=True) as db:
            for update in messages:
                row = db.execute('SELECT payload FROM messages WHERE recipient=? AND id=?', (recipient, update.get('id'))).fetchone()
                if row is None: continue
                original = json.loads(row['payload'])
                for key in ('read', 'agent', 'collab_id', 'collab_round', 'return_thread_id', 'return_machine_id'):
                    if key in update: original[key] = update[key]
                if isinstance(update.get('agent'), dict) and update['agent'].get('status') not in (None, 'routing'):
                    db.execute('DELETE FROM inbox_routes WHERE recipient=? AND message_id=?', (recipient, update['id']))
                db.execute('UPDATE messages SET payload=? WHERE recipient=? AND id=?', (json.dumps(original, ensure_ascii=False), recipient, update['id']))

    def pending_inbox_routes(self, *, limit=3, now=None):
        if not self.database.is_file(): return []
        with self._db() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='inbox_routes'").fetchone(): return []
            rows = db.execute('SELECT r.recipient,m.payload FROM inbox_routes r JOIN messages m '
                'ON m.id=r.message_id AND m.recipient=r.recipient WHERE r.lease_until<=? ORDER BY m.created,r.rowid LIMIT ?',
                (time.time() if now is None else now, max(1, min(50, limit)))).fetchall()
        return [(row['recipient'], json.loads(row['payload'])) for row in rows]

    def claim_inbox_route(self, recipient, message_id, *, lease_seconds=600, now=None):
        now = time.time() if now is None else now
        with self._db(write=True) as db:
            row = db.execute('SELECT m.payload FROM inbox_routes r JOIN messages m ON m.id=r.message_id '
                'AND m.recipient=r.recipient WHERE r.recipient=? AND r.message_id=? AND r.lease_until<=?',
                (recipient, message_id, now)).fetchone()
            if row is None: return None
            lease = uuid.uuid4().hex
            db.execute('UPDATE inbox_routes SET lease_until=?,lease_id=? WHERE recipient=? AND message_id=?',
                       (now + max(1, lease_seconds), lease, recipient, message_id))
        return json.loads(row['payload']), lease

    def release_inbox_route(self, recipient, message_id, lease):
        with self._db(write=True) as db:
            db.execute('UPDATE inbox_routes SET lease_until=0,lease_id=NULL WHERE recipient=? AND message_id=? AND lease_id=?',
                       (recipient, message_id, lease))

    def finish_inbox_route(self, recipient, message_id):
        if self.database.is_file():
            with self._db(write=True) as db:
                db.execute('DELETE FROM inbox_routes WHERE recipient=? AND message_id=?', (recipient, message_id))

    def delete(self, recipient, message_id):
        if not self.database.is_file(): return False
        with self._db(write=True) as db:
            row = db.execute('SELECT 1 FROM messages WHERE recipient=? AND id=?', (recipient, message_id)).fetchone()
            if row is None: return False
            db.execute("DELETE FROM assets WHERE owner_kind='message' AND owner_id=?", (message_id,))
            db.execute('DELETE FROM messages WHERE recipient=? AND id=?', (recipient, message_id))
            db.execute('DELETE FROM inbox_routes WHERE recipient=? AND message_id=?', (recipient, message_id))
            db.execute('UPDATE dispatches SET packet=NULL WHERE recipient=? AND message_id=?', (recipient, message_id))
            return True

    _DISPATCH_COLUMNS = ('recipient,request_id,message_id,fingerprint,delivery_id,target,route_binding,expected,'
                         'state,result,error,code,created,expires')

    @staticmethod
    def _dispatch_result(row):
        if row is None: return None
        result = dict(row)
        for key in ('target', 'expected', 'result'):
            if result.get(key) is not None: result[key] = json.loads(result[key])
        if result.get('packet') is not None: result['packet'] = bytes(result['packet'])
        return result

    def dispatch_attempt(self, recipient, request_id, *, packet=False):
        identifier(request_id)
        if not self.database.is_file(): return None
        with self._db() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dispatches'").fetchone(): return None
            columns = self._DISPATCH_COLUMNS + (',packet' if packet else '')
            return self._dispatch_result(db.execute('SELECT ' + columns + ' FROM dispatches WHERE recipient=? AND request_id=?',
                                                   (recipient, request_id)).fetchone())

    def delivery_attempt(self, recipient, delivery_id):
        identifier(delivery_id)
        if not self.database.is_file(): return None
        with self._db() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dispatches'").fetchone(): return None
            row = db.execute('SELECT ' + self._DISPATCH_COLUMNS + ' FROM dispatches WHERE recipient=? AND delivery_id=?',
                             (recipient, delivery_id)).fetchone()
        return self._dispatch_result(row)

    def confirm_dispatch_thread(self, recipient, request_id, thread_id):
        identifier(request_id)
        if not isinstance(thread_id, str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', thread_id):
            raise ForwardError(400, '创建会话身份无效')
        with self._db(write=True) as db:
            row = db.execute('SELECT state,target,result FROM dispatches WHERE recipient=? AND request_id=?',
                             (recipient, request_id)).fetchone()
            if not row or row['state'] != 'accepted': raise ForwardError(409, '创建任务尚未确认受理')
            result, target = json.loads(row['result']), json.loads(row['target'])
            if target['resolved']['kind'] == 'thread' or result.get('thread_id') not in (None, thread_id):
                raise ForwardError(409, '已受理任务不能改变原会话')
            result['thread_id'] = thread_id
            db.execute('UPDATE dispatches SET result=? WHERE recipient=? AND request_id=?',
                       (json.dumps(result, ensure_ascii=False), recipient, request_id))

    def message_dispatches(self, recipient, message_id):
        # Read-only recovery must not contact a bridge or load pending packet bytes.
        if not self.database.is_file(): raise ForwardError(404, 'Message not found')
        with self._db() as db:
            if not db.execute('SELECT 1 FROM messages WHERE recipient=? AND id=?', (recipient, message_id)).fetchone():
                raise ForwardError(404, 'Message not found')
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dispatches'").fetchone(): return []
            rows = db.execute('SELECT ' + self._DISPATCH_COLUMNS + ' FROM dispatches '
                              'WHERE recipient=? AND message_id=? ORDER BY rowid DESC LIMIT 10',
                              (recipient, message_id)).fetchall()
            return [self._dispatch_result(row) for row in rows]

    def begin_dispatch(self, recipient, request_id, message_id, selection, target, route_binding, builder, now=None):
        identifier(request_id); intent = fingerprint(selection)
        with self._db(write=True) as db:
            now = time.time() if now is None else now
            self._cleanup(db, now)
            prior = db.execute('SELECT ' + self._DISPATCH_COLUMNS + ' FROM dispatches WHERE recipient=? AND request_id=?',
                               (recipient, request_id)).fetchone()
            if prior:
                if prior['fingerprint'] != intent: raise ForwardError(409, '同一续投操作不能更改消息、机器或目标')
                if prior['state'] == 'rejected':
                    active = db.execute("SELECT request_id,state FROM dispatches WHERE recipient=? AND message_id=? AND state!='rejected' AND request_id!=? ORDER BY rowid DESC LIMIT 1",
                                        (recipient, message_id, request_id)).fetchone()
                    if active and (active['state'] != 'accepted' or active['request_id'] != selection.get('repeat_of')):
                        error = ForwardError(409, '另一交付操作已经开始，请刷新核对')
                        error.uncertain = True
                        raise error
                    db.execute("UPDATE dispatches SET state='prepared',error=NULL,code=NULL WHERE recipient=? AND request_id=?", (recipient, request_id))
                    prior = db.execute('SELECT ' + self._DISPATCH_COLUMNS + ' FROM dispatches WHERE recipient=? AND request_id=?', (recipient, request_id)).fetchone()
                return self._dispatch_result(prior)
            latest = db.execute('SELECT request_id,state FROM dispatches WHERE recipient=? AND message_id=? '
                                "AND state!='rejected' ORDER BY rowid DESC LIMIT 1", (recipient, message_id)).fetchone()
            repeat = selection.get('repeat_of')
            if (latest and (latest['state'] != 'accepted' or repeat != latest['request_id'])) or (repeat and not latest):
                error = ForwardError(409, '此消息已有交付操作，请刷新收件箱核对；另发一次须明确确认已接受的前序操作')
                error.uncertain = True
                raise error
            row = db.execute('SELECT payload,expires FROM messages WHERE recipient=? AND id=?', (recipient, message_id)).fetchone()
            if row is None: raise ForwardError(404, '收到的消息不存在或已删除')
            message = json.loads(row['payload']); package = message.get('forward_package')
            if not isinstance(package, dict): raise ForwardError(400, '此消息不是可完整交付的消息包')
            if package.get('assets') and row['expires'] <= now: raise ForwardError(410, '收到的附件已过保留期，请联系发送者重新转发')
            assets, budget = [], 0
            for metadata in package.get('assets', []):
                aid = identifier(metadata.get('id'))
                stored = db.execute("SELECT metadata,length(body) AS size FROM assets WHERE owner_kind='message' AND owner_id=? AND id=?",
                                    (message_id, aid)).fetchone()
                if stored is None: raise ForwardError(409, '收到的附件副本缺失，未仅交付正文')
                if stored['size'] > MAX_BYTES - budget: raise ForwardError(413, '收到的附件合计超过 20 MiB')
                saved = json.loads(stored['metadata'])
                if saved != metadata: raise ForwardError(409, '收到的附件元数据已变化，请重新打开核对')
                raw = bytes(db.execute("SELECT body FROM assets WHERE owner_kind='message' AND owner_id=? AND id=?",
                                       (message_id, aid)).fetchone()['body'])
                budget += len(raw); assets.append((saved, raw))
            self._validate_package(package, assets)
            delivery_id = uuid.uuid4().hex
            packet, expected = builder(message, assets, delivery_id)
            if not isinstance(packet, bytes) or len(packet) > 32 * 1024 * 1024: raise ForwardError(413, '完整交付请求超过传输预算，请减少附件')
            target = {**target, 'packet_sha256': hashlib.sha256(packet).hexdigest()}
            expires = min(now + 3600, row['expires']) if assets else now + 3600
            db.execute('INSERT INTO dispatches VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (recipient, request_id, message_id, intent, delivery_id, json.dumps(target, ensure_ascii=False), route_binding,
                 json.dumps(expected, ensure_ascii=False), packet, 'prepared', None, None, None, now, expires))
            return self._dispatch_result(db.execute('SELECT ' + self._DISPATCH_COLUMNS + ' FROM dispatches WHERE recipient=? AND request_id=?',
                                                   (recipient, request_id)).fetchone())

    def finish_dispatch(self, recipient, request_id, state, *, result=None, error=None, code=None):
        if state not in ('accepted', 'rejected', 'uncertain'): raise ValueError('Invalid delivery state')
        with self._db(write=True) as db:
            row = db.execute('SELECT state FROM dispatches WHERE recipient=? AND request_id=?', (recipient, request_id)).fetchone()
            if row is None: raise ForwardError(404, '续投操作不存在')
            if row['state'] != 'accepted':
                db.execute('UPDATE dispatches SET state=?,result=?,error=?,code=?,packet=CASE WHEN ? THEN NULL ELSE packet END '
                    'WHERE recipient=? AND request_id=?', (state, json.dumps(result, ensure_ascii=False) if result else None,
                    error, code, state == 'accepted', recipient, request_id))
        return self.dispatch_attempt(recipient, request_id)

    def delivery_provider(self, recipient, delivery_id):
        if not self.database.is_file(): return None
        with self._db() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dispatches'").fetchone(): return None
            row = db.execute('SELECT target FROM dispatches WHERE recipient=? AND delivery_id=?',
                             (recipient, delivery_id)).fetchone()
            return json.loads(row['target']).get('provider') if row else None

    def asset(self, user, owner_kind, owner_id, asset_id, now=None):
        identifier(asset_id); now = time.time() if now is None else now
        if owner_kind not in ('draft', 'message'): raise ForwardError(404, '附件不存在')
        table, identity = ('drafts', 'sender') if owner_kind == 'draft' else ('messages', 'recipient')
        with self._db() as db:
            row = db.execute(f'SELECT 1 FROM {table} WHERE id=? AND {identity}=? AND expires>?', (owner_id, user, now)).fetchone()
            if row is None: raise ForwardError(404, '附件不存在或已过期')
            asset = db.execute('SELECT metadata,body FROM assets WHERE owner_kind=? AND owner_id=? AND id=?', (owner_kind, owner_id, asset_id)).fetchone()
            if asset is None: raise ForwardError(404, '附件不存在或已过期')
            meta, raw = json.loads(asset['metadata']), bytes(asset['body'])
            if len(raw) != meta['size'] or hashlib.sha256(raw).hexdigest() != meta['sha256']: raise ForwardError(409, '附件字节校验失败')
            return meta, raw

    def recipients(self, sender, eligible):
        if not self.database.is_file(): return []
        with self._db() as db:
            return [dict(row) for row in db.execute('SELECT recipient,successes,last_success FROM recipient_stats WHERE sender=? ORDER BY successes DESC,last_success DESC,recipient', (sender,)) if row['recipient'] in eligible]
