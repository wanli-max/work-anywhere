"""Read the Linux user's native Claude/Codex sessions without modifying their stores."""
import copy
import codex_native
import gemini_links
import question_replies
import json
from image_attachments import attachment_message_id
from collections import ChainMap, OrderedDict, defaultdict
from contextlib import closing
from functools import lru_cache
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import weakref
from datetime import datetime
from urllib.request import url2pathname
from urllib.parse import urlsplit, unquote

HOME = Path.home()
# Trusted launcher configuration only; never populated from an HTTP request.
CONFIGURED_PROJECT_ROOTS = ()
CACHE = {}
HISTORY_CACHE = OrderedDict()
HISTORY_CACHE_LOCK = threading.Lock()
HISTORY_CACHE_LIMIT = 32
HISTORY_CACHE_BYTES = 64 * 1024 * 1024
# Large session files are parsed a piece at a time, so a first read does not hold the whole file twice.
READ_CHUNK = 2 * 1024 * 1024
# Claude parse states still in use, so a request and the pre-read thread share one
# state (and its lock) even after the cache has evicted it.
CLAUDE_STATES = weakref.WeakValueDictionary()
CODEX_STATES = weakref.WeakValueDictionary()
USER_REQUEST_RE = re.compile(r'<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>', re.DOTALL)
# An unfinished Codex turn, or a Gemini conversation marked running, whose transcript has been
# silent this long is taken to have died. The longest silence measured inside a live Codex turn was ~36 minutes.
CODEX_TURN_SILENCE_LIMIT = 2 * 3600


def format_tool_summary(name, args=None):
    tool = str(name or 'tool')
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = {'raw': args}
    if not isinstance(args, dict):
        return f'▶ {tool}'
    cmd = args.get('command') or args.get('CommandLine') or args.get('cmd')
    if isinstance(cmd, list):
        cmd = ' '.join(str(x) for x in cmd)
    if isinstance(cmd, str) and cmd.strip():
        return '$ ' + cmd.strip()[:1200]
    path = args.get('file_path') or args.get('path') or args.get('Path') or args.get('AbsolutePath') or args.get('TargetFile')
    if isinstance(path, str) and path.strip():
        return f'▶ {tool} · {Path(path.strip()).name}'
    query = args.get('pattern') or args.get('query') or args.get('Query') or args.get('description') or args.get('toolSummary')
    if isinstance(query, str) and query.strip():
        return f'▶ {tool} · {query.strip()[:180]}'
    return f'▶ {tool}'


def extract_antigravity_user_text(content):
    if not isinstance(content, str):
        return ''
    match = USER_REQUEST_RE.search(content)
    return (match.group(1) if match else content).strip()


def antigravity_transcript_path(item):
    native_path = item.get('native_path')
    native_id = item.get('native_id') or item.get('id')
    if not native_path or not native_id:
        return None
    base = Path(native_path).parent.parent
    return base / 'brain' / str(native_id) / '.system_generated' / 'logs' / 'transcript.jsonl'


def _is_truncated(row):
    """transcript.jsonl shortens long prompts, replies and tool arguments; transcript_full.jsonl keeps them whole."""
    return (row.get('type') in ('USER_INPUT', 'PLANNER_RESPONSE')
            and bool({'content', 'tool_calls'} & set(row.get('truncated_fields') or [])))


def _full_transcript_rows(transcript_path, wanted):
    """The rows of transcript_full.jsonl at {line: step} of transcript.jsonl.

    Antigravity writes the two files line for line; the step check guards against a pair that is not.
    """
    found = {}
    full_path = transcript_path.with_name('transcript_full.jsonl')
    if not wanted or not full_path.is_file():
        return found
    last = max(wanted)
    try:
        with full_path.open(encoding='utf-8', errors='replace') as handle:
            for index, text in enumerate(handle):
                if index in wanted:
                    try:
                        row = json.loads(text)
                    except ValueError:
                        row = None
                    if isinstance(row, dict) and row.get('step_index') == wanted[index]:
                        found[index] = row
                if index >= last:
                    break
    except OSError:
        pass
    return found


def _unquote_tool_args(args):
    """transcript.jsonl stores each tool argument JSON-encoded: "\\"/etc/hostname\\"", or "[{...}]" for a list."""
    if not isinstance(args, dict):
        return args
    decoded = {}
    for name, value in args.items():
        if isinstance(value, str) and value[:1] in ('"', '[', '{'):
            try:
                parsed = json.loads(value)
            except ValueError:
                parsed = None
            if isinstance(parsed, (str, list, dict)):
                value = parsed
        decoded[name] = value
    return decoded


def _ask_question_text(args):
    """What Gemini asked with ask_question. The web cannot answer it; agy then goes on by itself."""
    questions = args.get('questions') if isinstance(args, dict) else None
    lines = []
    for question in questions if isinstance(questions, list) else []:
        if isinstance(question, dict) and str(question.get('question') or '').strip():
            options = question.get('options')
            lines.append(str(question['question']).strip())
            lines += ['- ' + str(option).strip() for option in (options if isinstance(options, list) else []) if str(option).strip()]
    return 'Gemini 提问：' + '\n'.join(lines) + '\n（网页上无法作答，Gemini 会自行继续）' if lines else None


GEMINI_NOTICE = re.compile(r'\[Message\] timestamp=\S* sender=(\S*) priority=\S* content=')
GEMINI_TASK = re.compile(r'background task with task id: (\S+)\nTask Description: ([^\n]*)')


def _first_line(text, limit=120):
    """The first line with text in it, cut to limit characters."""
    line = str(text or '').lstrip().partition('\n')[0].strip()
    return line if len(line) <= limit else line[:limit] + '…'


def _gemini_notices(content):
    """(sender, content) of each notice in a SYSTEM_MESSAGE row."""
    heads = list(GEMINI_NOTICE.finditer(content))
    ends = [head.start() for head in heads[1:]] + [len(content)]
    return [(head.group(1), content[head.end():end].partition('</SYSTEM_MESSAGE>')[0].strip()) for head, end in zip(heads, ends)]


def _gemini_notice(sender, content, tasks):
    """A one-line note for a notice agy hands Gemini: from a background task or a timer (sender <conv>/task-N),
    from agy itself (system), or from another conversation, which is a subagent. tasks: {task id: command}."""
    if sender == 'system':
        if 'stopped due to server restart' in content:
            return '服务重启，后台任务已停止'
        idle = re.match(r'\[Notice\] The conversation has been idle for (\S+)', content)
        if idle:
            return f'对话空闲 {idle.group(1)}，仍有后台任务或子代理在运行'
        return '系统通知：' + _first_line(re.sub(r'^\[Notice\]\s*', '', content))
    if '/task-' not in sender:
        return '子代理消息：' + _first_line(content)
    task = tasks.get(sender) or sender.rsplit('/', 1)[-1]
    if re.match(r'Task id "[^"]*" finished', content):
        code = re.search(r'Command exited with code (\d+)', content)
        return f'后台任务失败（退出码 {code.group(1)}）：{task}' if code and code.group(1) != '0' else '后台任务完成：' + task
    if re.match(r'Task id "[^"]*" was canceled', content):
        return '后台任务已取消：' + task
    running = re.match(r'Background command is still running after (\S+?):(.*)', content, re.S)
    if running:
        return f'后台任务仍在运行（{running.group(1)}）：{_first_line(running.group(2)) or task}'
    # What a timer set with the schedule tool hands back is the prompt it was given.
    return '定时检查：' + _first_line(content)


# Gemini's own progress bookkeeping (the focus line and step list agy shows): not shown as commands.
GEMINI_HIDDEN_TOOLS = ('update_focus', 'update_steps')
GEMINI_ACTIONS = {'status': '查看状态', 'kill': '停止', 'list': '列表'}


def gemini_tool_summary(name, args):
    """A command row for an agy tool call: what agy's own tools (background tasks, timers, subagents) do,
    and the shared summary for the rest."""
    fields = args if isinstance(args, dict) else {}
    if name in ('manage_task', 'manage_subagents'):
        action = str(fields.get('Action') or '')
        target = next((str(value).rsplit('/', 1)[-1] for key, value in fields.items() if key.endswith('Id') and value), '')
        parts = ['后台任务' if name == 'manage_task' else '子代理', GEMINI_ACTIONS.get(action, action), _first_line(target, 60)]
    elif name == 'schedule':
        try:
            seconds = int(float(fields.get('DurationSeconds')))
        except (TypeError, ValueError):
            seconds = None
        when = None if seconds is None else f'{seconds // 60} 分钟后' if seconds >= 600 and seconds % 60 == 0 else f'{seconds} 秒后'
        parts = ['定时检查', when, _first_line(fields.get('Prompt'))]
    elif name == 'invoke_subagent':
        kind = fields.get('Role') or (fields.get('TypeName') if fields.get('TypeName') != 'self' else '')
        parts = ['派出子代理', _first_line(kind, 60), _first_line(fields.get('Prompt'))]
    elif name == 'send_message':
        parts = ['发送消息', _first_line(fields.get('Message'))]
    else:
        return format_tool_summary(name, args)
    return '▶ ' + ' · '.join(part for part in parts if part)


def _gemini_tool_record(name, args, key, order):
    """A tool call as a page message: a question Gemini asks is shown to the user, other tools fold as commands."""
    question = _ask_question_text(args) if name == 'ask_question' else None
    if question:
        return {'id': key, 'role': 'assistant', 'phase': 'commentary', 'text': question, '_order': order, '_tool': name}
    return {'id': key, 'role': 'command', 'phase': 'command', 'text': gemini_tool_summary(name, args), '_order': order, '_tool': name}


def _parse_antigravity_transcript_row(row, thread_id, line, full, tasks):
    """Page messages for one transcript.jsonl row. Step numbers repeat (a background task's notice is
    filed under the step that started it), so ids and order follow the row's line in the file."""
    records = []
    if row.get('step_index') is None:
        return records
    key = f'{thread_id}:line:{line}'
    whole = full.get(line) or {}
    content = whole.get('content') or row.get('content')
    # transcript.jsonl JSON-encodes each tool argument and may cut it; the full file keeps them as they are.
    tool_calls = whole.get('tool_calls') or [{**tc, 'args': _unquote_tool_args(tc.get('args'))}
                                             for tc in row.get('tool_calls') or [] if isinstance(tc, dict)]
    typ = row.get('type')
    if typ == 'USER_INPUT':
        text = extract_antigravity_user_text(content)
        if text:
            records.append({'id': key, 'role': 'user', 'text': text[:30000], 'phase': None, '_order': line})
    elif typ == 'PLANNER_RESPONSE':
        if isinstance(content, str) and content.strip():
            has_tools = bool(tool_calls)
            records.append({'id': key, 'role': 'assistant', 'text': content.strip()[:30000],
                            'phase': 'commentary' if has_tools else 'final_answer', '_order': line})
        for idx, tc in enumerate(tool_calls):
            if not isinstance(tc, dict) or tc.get('name') in GEMINI_HIDDEN_TOOLS:
                continue
            records.append(_gemini_tool_record(tc.get('name'), tc.get('args'), f'{key}:tool:{idx}', line + 0.001 * (idx + 1)))
    elif typ == 'ERROR_MESSAGE':
        err = row.get('content') or row.get('error') or ''
        if isinstance(err, str) and err.strip():
            records.append({'id': f'{key}:err', 'role': 'system', 'text': err.strip()[:1000], 'phase': 'turn_failed', '_order': line})
    elif typ == 'SYSTEM_MESSAGE':
        # Background tasks, timers and subagents report back this way; Gemini goes on without a prompt.
        notes = [_gemini_notice(sender, body, tasks) for sender, body in _gemini_notices(str(row.get('content') or ''))]
        if notes:
            records.append({'id': key, 'role': 'system', 'text': '；'.join(notes), 'phase': None, '_order': line, '_notice': True})
    elif typ == 'CHECKPOINT' and str(row.get('content') or '').startswith('# Resuming from a compaction'):
        records.append({'id': key, 'role': 'system', 'text': COMPACTED, 'phase': None, '_order': line})
    for record in records:
        record['_step'] = row['step_index']
        record.update(message_time(row.get('created_at')))
    return records


def _parse_antigravity_lines(lines, thread_id, transcript_path, tasks=None):
    """Messages for (line number, text) pairs of transcript.jsonl, with shortened content restored.
    tasks collects {task id: command} of the background tasks started, which their notices name."""
    rows = []
    tasks = {} if tasks is None else tasks
    for line, text in lines:
        try:
            row = json.loads(text)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append((line, row))
            started = GEMINI_TASK.search(str(row.get('content') or '')) if row.get('type') == 'GENERIC' else None
            if started:
                tasks[started.group(1)] = _first_line(started.group(2))
    full = _full_transcript_rows(transcript_path, {line: row.get('step_index') for line, row in rows if _is_truncated(row)})
    return [rec for line, row in rows for rec in _parse_antigravity_transcript_row(row, thread_id, line, full, tasks)]


def timestamp(value):
    try:
        if isinstance(value, (int, float)):
            return value / 1000 if value > 1e12 else value
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    except (ValueError, TypeError, AttributeError):
        return 0


def message_time(value):
    """A source timestamp in epoch seconds; missing/invalid dates stay unknown."""
    if isinstance(value, bool):
        return {}
    stamp = timestamp(value)
    return {'timestamp': stamp} if 0 < stamp < 253402300800 else {}


def stamp_messages(messages, value):
    fields = message_time(value)
    if fields:
        for message in messages:
            if not message.get('timestamp'):
                message.update(fields)


def allowed_root(value):
    if not value:
        return None
    root = Path(value).resolve()
    # Retain existing Linux installations' explicit grants as well as configured projects.
    configured = [*CONFIGURED_PROJECT_ROOTS, *os.environ.get('WORKANYWHERE_ALLOWED_ROOTS', '').split(os.pathsep)]
    roots = [HOME.resolve(), *(Path(value).resolve() for value in configured if value and Path(value).is_absolute())]
    return str(root) if any(root.is_relative_to(base) for base in roots) else None


def project_root(value):
    # A session whose project folder was deleted is no longer listed.
    try:
        root = allowed_root(value)
        return root if root and Path(root).is_dir() else None
    except OSError:
        # An inaccessible/stale source must not hide unrelated projects.
        return None


def text_parts(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(p.get('text', '') for p in content if isinstance(p, dict) and p.get('type') in ('text', 'input_text', 'output_text'))
    return ''


ANSI = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
COMMAND_TOOLS = ('Bash', 'bash', 'run_command')


def tool_output(part):
    """(output, is_error) of a tool_result part, as the command row shows it."""
    return ANSI.sub('', text_parts(part.get('content'))).strip()[-2000:], bool(part.get('is_error'))


def command_text(summary, name, result=None):
    """A tool call's command row: its summary, plus the output for shell commands and failures."""
    out, error = result or ('', False)
    return (summary + '\n' + out)[:4000] if out and (name in COMMAND_TOOLS or error) else summary


def codex_command(item):
    """The command row of a Codex command or file change: an app-server item in a live run, or the item of a
    rollout item_completed record. Both give the same text, shown under the id cmd:<item id>."""
    kind = str(item.get('type') or '').lower()
    if kind == 'commandexecution':
        cmd = item.get('command') or ''
        if isinstance(cmd, list):
            cmd = ' '.join(str(x) for x in cmd)
        out = ANSI.sub('', item.get('aggregatedOutput') or item.get('aggregated_output') or '').strip()
        code = item.get('exitCode', item.get('exit_code'))
        parts = (['$ ' + str(cmd).strip()[:1000]] if cmd else []) + ([out[-3000:]] if out else []) + (
            [f'[exit {code}]'] if code not in (None, 0) else [])
        return '\n'.join(parts)[:4000] or None
    if kind == 'filechange':
        return format_tool_summary('fileChange', item)
    return None


@lru_cache(maxsize=4)
def _has_codex_queue(binary, _modified):
    # This API is experimental. Check the installed binary, not a version threshold.
    try:
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run([binary, 'app-server', 'generate-json-schema', '--experimental', '--out', folder],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            schema = json.loads((Path(folder) / 'v2/ThreadQueueAddParams.json').read_bytes())
            return {'threadId', 'clientUserMessageId', 'input'} <= schema.get('properties', {}).keys()
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def codex_queue_available():
    home = HOME / '.codex'
    try:
        if (Path(os.environ.get('CODEX_HOME') or home).resolve() != home.resolve()
                or not all((home / db).is_file() for db in ('thread_history_1.sqlite', 'queue_1.sqlite'))):
            return False
        binary = codex_binary()
        return _has_codex_queue(binary, Path(binary).stat().st_mtime_ns)
    except (OSError, RuntimeError):
        return False


class _CodexReceipts:
    """Tail a single append-only rollout. Cache IDs and statuses only, never user text."""

    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.signature = self.current = None
        self.offset = 0
        self.clients = {}
        self.turns = {}
        self.foreign = False

    def observe(self, row, thread_id):
        kind, event = row.get('type'), row.get('payload')
        if not isinstance(event, dict):
            return
        if kind == 'session_meta':
            self.foreign = event.get('id') != thread_id
            if self.foreign:
                self.current = None
            return
        if self.foreign or kind not in ('turn_context', 'event_msg'):
            return
        typ, turn = event.get('type'), event.get('turn_id')
        if not isinstance(turn, str) or not turn:
            turn = None
        if kind == 'turn_context' or typ in ('task_started', 'turn_started'):
            self.current = turn
        elif typ in ('user_message', 'item_completed'):
            item = event if typ == 'user_message' else event.get('item')
            if not isinstance(item, dict) or item.get('type') not in ('user_message', 'UserMessage'):
                return
            client = item.get('client_id')
            turn = turn or self.current
            # Duplicate emission of one user item must not move its receipt to a later turn.
            if turn and attachment_message_id(client) and client not in self.clients:
                self.clients[client] = turn
                self.turns.setdefault(turn, 'inProgress')
        elif typ in ('task_complete', 'turn_aborted', 'turn_failed'):
            # Only an explicit end of the matching turn can confirm its outcome.
            if self.turns.get(turn) == 'inProgress':
                self.turns[turn] = {'task_complete': 'completed', 'turn_aborted': 'interrupted',
                                    'turn_failed': 'failed'}[typ]
            if not turn or turn == self.current:
                self.current = None

    def read(self, path, thread_id, client_id, turn_id):
        with self.lock, path.open('rb') as f:
            stat = os.fstat(f.fileno())
            sig = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
            if self.signature != sig:
                if self.signature and (self.signature[:2] != sig[:2] or stat.st_size <= self.signature[2]):
                    self.reset()
                f.seek(self.offset)
                for line in f:
                    if not line.endswith(b'\n'):
                        break  # The writer may still be appending this record.
                    self.offset += len(line)
                    if not any(key in line for key in (b'"session_meta"', b'"turn_context"', b'"event_msg"')):
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict):
                        self.observe(row, thread_id)
                self.signature = sig
            turn = self.clients.get(client_id)
            if turn and (not turn_id or turn_id == turn):
                return self.turns[turn], turn


@lru_cache(maxsize=32)
def _codex_receipts(path, thread_id):
    return _CodexReceipts()


def codex_queue_status(thread_id, client_id, turn_id=None, rollout_path=None):
    """Some Codex owners consume queued messages but record turns only in JSONL."""
    try:
        state, turn = _codex_sqlite_status(thread_id, client_id, turn_id)
    except (OSError, sqlite3.Error):
        state, turn = 'unavailable', None
    if rollout_path and state in ('missing', 'unavailable', 'inProgress'):
        path = Path(rollout_path)
        try:
            receipt = _codex_receipts(path, thread_id).read(path, thread_id, client_id, turn or turn_id)
        except OSError:
            receipt = None
        if receipt:
            return receipt
    return state, turn


def _codex_sqlite_status(thread_id, client_id, turn_id=None):
    """Read the owner's receipt. The most recent turn could belong to the local user."""
    home = HOME / '.codex'
    with closing(sqlite3.connect((home / 'thread_history_1.sqlite').as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
        if turn_id:
            row = db.execute('SELECT status,turn_id FROM thread_turns WHERE thread_id=? AND turn_id=?',
                             (thread_id, turn_id)).fetchone()
        else:
            row = db.execute(
                "SELECT t.status,t.turn_id FROM thread_items i JOIN thread_turns t "
                "ON t.thread_id=i.thread_id AND t.turn_id=i.turn_id "
                "WHERE i.thread_id=? AND i.item_type='userMessage' AND json_extract(i.item_json,'$.clientId')=? "
                "ORDER BY i.rollout_ordinal DESC LIMIT 1", (thread_id, client_id)).fetchone()
        if row:
            return row
    with closing(sqlite3.connect((home / 'queue_1.sqlite').as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
        queued = db.execute("SELECT 1 FROM queued_items WHERE thread_id=? "
                            "AND json_extract(payload_json,'$.UserInput.client_id')=? LIMIT 1",
                            (thread_id, client_id)).fetchone()
    # Taking an item and persisting its turn are separate commits in different databases.
    return ('queued' if queued else 'missing'), None


def _is_codex_terminal(pid, shared_socket):
    # An editor can also start an independently installed binary. Only allow
    # ordinary terminal clients and the exact app-server launched by wa-codex.
    proc = Path('/proc') / str(pid)
    try:
        exe = (proc / 'exe').resolve(strict=True)
        if proc.stat().st_uid != os.getuid() or _extension_binary(exe):
            return False
        if exe.name != 'codex' and not exe.name.startswith('codex-'):
            return False
        command = (proc / 'cmdline').read_bytes()
        if not command:
            return False
        args = command.rstrip(b'\0').split(b'\0')[1:]
        if b'app-server' in args:
            return args == [b'app-server', b'--listen', os.fsencode('unix://' + str(shared_socket))]
        return b'--stdio' not in args
    except (OSError, RuntimeError):
        return False


def codex_terminal_writers(thread_ids, shared_socket):
    """Identify the current Linux lock holder, independently of who created the history."""
    if os.name != 'posix' or sys.platform == 'darwin':
        # Do not try to enqueue into a terminal without Linux lock-owner proof.
        return set()
    targets = {}
    for tid in thread_ids:
        if not isinstance(tid, str) or not re.fullmatch(r'[0-9a-f-]{36}', tid):
            continue
        try:
            lock = (HOME / '.codex/thread-writer-locks' / (tid + '.lock')).lstat()
            targets[(os.major(lock.st_dev), os.minor(lock.st_dev), lock.st_ino)] = tid
        except OSError:
            continue
    if not targets:
        return set()
    allowed = set()
    try:
        with open('/proc/locks', encoding='ascii') as locks:
            for line in locks:
                fields = line.split()
                if len(fields) != 8 or fields[1:4] != ['FLOCK', 'ADVISORY', 'WRITE']:
                    continue
                major, minor, inode = fields[5].split(':')
                tid = targets.get((int(major, 16), int(minor, 16), int(inode)))
                if tid and _is_codex_terminal(int(fields[4]), shared_socket):
                    allowed.add(tid)
    except (OSError, ValueError):
        return set()
    return allowed


def codex_thread_open(thread_id):
    """Probe an existing OS writer lock; the native RPC remains authoritative.

    Never delete a lock or treat its filename as proof of ownership. Inspection
    failures fail closed rather than promising that a thread can be written.
    """
    if not isinstance(thread_id, str) or not thread_id or '/' in thread_id or '\\' in thread_id:
        return False
    path = HOME / '.codex/thread-writer-locks' / (thread_id + '.lock')
    try:
        if path.is_symlink():
            return True
        with path.open('r+b', buffering=0) as handle:
            if os.name == 'nt':
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                try:
                    opened, current = os.fstat(handle.fileno()), path.stat()
                    return (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
                finally:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    opened, current = os.fstat(handle.fileno()), path.stat()
                    return (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except FileNotFoundError:
        return False
    except OSError:
        return True


IDE_CONTEXT = re.compile(r'<(ide_opened_file|ide_selection)>.*</\1>', re.S)


def claude_text(row):
    """The text a Claude user or assistant row shows. The VS Code extension sends the open file or selection as its
    own text part before what the user typed, and --resume adds a synthetic 'No response requested.' reply."""
    message = row.get('message') if isinstance(row.get('message'), dict) else {}
    content = message.get('content')
    if row.get('type') == 'user' and isinstance(content, list):
        content = [p for p in content if not (isinstance(p, dict) and IDE_CONTEXT.fullmatch((p.get('text') or '').strip()))]
    text = text_parts(content)
    if row.get('type') == 'assistant' and message.get('model') == '<synthetic>' and text.strip() == 'No response requested.':
        return ''
    return text


TASK_STATUS = {'completed': '后台任务已完成', 'stopped': '后台任务已停止', 'failed': '后台任务失败'}
COMPACTED = '对话较长，已自动压缩上下文'


def claude_notice(row, text):
    """A one-line note for a user row Claude Code wrote itself, '' to hide it, None for what the user typed."""
    if row.get('isCompactSummary'):
        return COMPACTED
    if (row.get('origin') or {}).get('kind') == 'task-notification' or text.startswith('<task-notification>'):
        status = re.search(r'<status>\s*(\w+)', text)
        note = TASK_STATUS.get(status.group(1) if status else '', '后台任务有更新')
        count = text.count('<task-id>')
        name = re.search(r'<summary>[^<"]*"([^"<]{1,80})"', text)
        return note + (f' · {count} 个' if count > 1 else '：' + name.group(1) if name else '')
    if text.startswith(('<local-command', '<command-name', '<system-reminder')):
        return ''
    return None


SUBAGENT_MESSAGE = re.compile(r'Message Type:\s*(\w+)\s+Task name:\s*(\S+)')
CITATION = re.compile(r'\s*<oai-mem-citation>.*?</oai-mem-citation>\s*', re.S)


def codex_subagent_note(text):
    """A one-line note for a message between Codex and one of its subagents, None for anything else."""
    match = SUBAGENT_MESSAGE.search(text or '')
    if not match:
        return None
    name = match.group(2).rstrip('/').rsplit('/', 1)[-1]
    return {'NEW_TASK': '派出子代理：', 'FINAL_ANSWER': '子代理完成：'}.get(match.group(1), '子代理消息：') + name


def codex_answer(text):
    """An answer as shown: older Codex versions append a memory citation block to the stored copy."""
    return CITATION.sub('\n', text).strip() if '<oai-mem-citation>' in text else text


IDE_REQUEST = re.compile(r'^## My request[^\n]*:[ \t]*$', re.M)
CODEX_CONTEXT_TAGS = ('environment_context', 'recommended_plugins', 'external_codex_apps_open_page', 'user_instructions', 'turn_aborted')


_CODEX_IMAGE_OPEN = re.compile(r'<image(?: name=\[Image #\d+\])?(?: path="[^"]*")?>')


def _codex_text_parts(content):
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        return []
    # The model sees three items per local image. The receipt contains only
    # local_image. Ignore the two delimiters only around a real image item.
    wrappers = set()
    for i, item in enumerate(content):
        if not isinstance(item, dict) or item.get('type') != 'input_image' or not 0 < i < len(content) - 1:
            continue
        start, end = content[i - 1], content[i + 1]
        if (isinstance(start, dict) and isinstance(end, dict)
                and start.get('type') == end.get('type') == 'input_text'
                and _CODEX_IMAGE_OPEN.fullmatch(start.get('text', '').strip())
                and end.get('text', '').strip() == '</image>'):
            wrappers.update((i - 1, i + 1))
    return [p.get('text', '') for i, p in enumerate(content) if i not in wrappers
            and isinstance(p, dict) and p.get('type') in ('text', 'input_text', 'output_text')]


def _codex_has_image(content):
    return isinstance(content, list) and any(isinstance(p, dict) and p.get('type') == 'input_image' for p in content)


def codex_user_text(content, questions=None):
    """What the user typed in a Codex user message, without the context Codex and its IDE plugins add to it."""
    kept = []
    for part in _codex_text_parts(content):
        text = part.strip()
        tag = re.match(r'<([a-z_]+)>', text)
        name = tag.group(1) if tag and text.endswith(f'</{tag.group(1)}>') else None
        if name in CODEX_CONTEXT_TAGS or text.startswith('# AGENTS.md instructions'):
            continue
        if name == 'send_user_message_question_reply':
            part = questions.render(part) if questions is not None else part
        elif text.startswith('# Context from my IDE setup:') and IDE_REQUEST.search(text):
            part = text[[m.end() for m in IDE_REQUEST.finditer(text)][-1]:].strip()
        kept.append(part)
    return '\n'.join(kept)


def _message_row_time(row, provider):
    kind = row.get('type')
    if provider == 'gemini':
        if kind in ('USER_INPUT', 'PLANNER_RESPONSE'):
            messages = _parse_antigravity_transcript_row(row, '', 0, {}, {})
            if any(m['role'] in ('user', 'assistant') for m in messages):
                return timestamp(row.get('created_at'))
    elif provider == 'claude':
        if row.get('isSidechain') or row.get('isMeta'):
            return 0
        text = claude_text(row)
        if kind == 'assistant' and text.strip():
            return timestamp(row.get('timestamp'))
        if kind == 'user' and text.strip() and claude_notice(row, text) is None:
            return timestamp(row.get('timestamp'))
        if row.get('uuid') and claude_queued_prompt(row):
            return timestamp(row.get('timestamp'))
    else:
        payload = row.get('payload')
        if not isinstance(payload, dict):
            return 0
        item, role = payload.get('type'), payload.get('role')
        if kind == 'event_msg' and item in ('user_message', 'agent_message'):
            text = payload.get('message') or ''
            if isinstance(text, str) and (codex_user_text(text) if item == 'user_message' else text.strip()):
                return timestamp(row.get('timestamp'))
        if kind == 'response_item' and item in ('message', 'agent_message'):
            content = payload.get('content')
            if role == 'user' and (_codex_has_image(content) or codex_user_text(content)):
                return timestamp(row.get('timestamp'))
            if role == 'assistant' or item == 'agent_message':
                text = codex_answer(text_parts(content)).strip()
                if text and not codex_subagent_note(text):
                    return timestamp(row.get('timestamp'))
    return 0


def _reverse_lines(handle):
    end = handle.seek(0, os.SEEK_END)
    # A single row (e.g. a tool result) can span many blocks. Join its fragments only once.
    fragments = []
    while end:
        start = max(0, end - 65536)
        handle.seek(start)
        lines = handle.read(end - start).split(b'\n')
        end = start
        fragments.append(lines.pop())
        if not lines and start:
            continue
        yield b''.join(reversed(fragments))
        fragments = [lines[0]] if lines and start else []
        yield from reversed(lines[1:] if start else lines)


@lru_cache(maxsize=4096)
def _last_transcript_message(path, provider, signature):
    with path.open('rb') as handle:
        for raw in _reverse_lines(handle):
            if not raw:
                continue
            try:
                row = json.loads(raw)
                stamp = _message_row_time(row, provider) if isinstance(row, dict) else 0
            except (ValueError, AttributeError, TypeError, KeyError):
                continue
            if stamp > 0:
                return stamp
    return 0


def last_transcript_message(path, provider):
    if not path:
        return 0
    path = Path(path)
    try:
        stat = path.stat()
        return _last_transcript_message(path, provider, (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
    except OSError:
        return 0


PASTED = re.compile(r'</?pasted_content[^>]*>')
CLAUDE_ORIGINS = {
    'claude-vscode': 'plugin', 'vscode': 'plugin', 'claude-jetbrains': 'jetbrains',
    'cli': 'cli', 'sdk-cli': 'cli',
    'desktop': 'desktop', 'claude-desktop': 'desktop', 'claude-code-desktop': 'desktop',
}
CLAUDE_META = {}  # path -> what has been read of a session file so far, see claude_metadata()


def claude_metadata(path):
    stat = path.stat()
    signature = (stat.st_mtime_ns, stat.st_size)
    cached = CACHE.get(str(path))
    if cached and cached[0] == signature:
        value, first = dict(cached[1]), CLAUDE_META.get(str(path), {}).get('cwd')
        if first and value['cwd'] != first and not Path(value['cwd']).is_dir():
            value['cwd'] = first  # the worktree it moved into is gone
        return value
    # /rename appends a custom-title row and moving into a worktree a relocated row, anywhere in the file, so the
    # whole file counts; only what was appended since the last call is read, and once the first folder and question
    # are known only lines that can carry those two rows are parsed.
    state = CLAUDE_META.get(str(path))
    if not state or state['file'] != (stat.st_dev, stat.st_ino) or stat.st_size < state['offset']:
        state = {'file': (stat.st_dev, stat.st_ino), 'offset': 0, 'cwd': None, 'title': None, 'custom': None, 'relocated': None}
    def _iter_complete_lines(file_path, start_offset):
        consumed = 0
        carry = b''
        with file_path.open('rb') as handle:
            handle.seek(start_offset)
            while True:
                chunk = handle.read(256 * 1024)
                if not chunk:
                    break
                buf = carry + chunk
                cut = buf.rfind(b'\n')
                if cut < 0:
                    carry = buf
                    continue
                complete = buf[:cut + 1]
                carry = buf[cut + 1:]
                consumed += len(complete)
                for raw in complete.splitlines():
                    yield raw, consumed
        state['offset'] += consumed

    for raw, _ in _iter_complete_lines(path, state['offset']):
        if state['cwd'] and state['title'] and b'"custom-title"' not in raw and b'"relocated"' not in raw:
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        kind = row.get('type')
        if kind == 'custom-title' and isinstance(row.get('customTitle'), str) and row['customTitle'].strip():
            state['custom'] = row['customTitle'].strip().splitlines()[0][:100]
        elif kind == 'relocated':
            state['relocated'] = allowed_root(row.get('relocatedCwd')) or state['relocated']
        if row.get('isSidechain'):
            continue
        # Freeze the first real turn even when an old log has no origin information.
        if kind in ('user', 'assistant') and not row.get('isMeta') and 'session_origin' not in state:
            state['session_origin'] = CLAUDE_ORIGINS.get(str(row.get('entrypoint') or '').lower())
        state['cwd'] = state['cwd'] or allowed_root(row.get('cwd'))
        if kind == 'user' and not row.get('isMeta') and not state['title']:
            text = claude_text(row)
            if text and claude_notice(row, text) is None:
                title = PASTED.sub('', text).strip()
                state['title'] = title.splitlines()[0][:100] if title else None
    CLAUDE_META[str(path)] = state
    relocated = state['relocated'] if state['relocated'] and Path(state['relocated']).is_dir() else None
    cwd, title = relocated or state['cwd'], state['custom'] or state['title']
    if not cwd or not title:
        return None
    value = {'id': path.stem, 'native_id': path.stem, 'provider': 'claude', 'cwd': cwd,
             'title': title, 'updated_at': stat.st_mtime, 'model': 'default', 'resumable': True,
             'native_path': str(path), 'archived': False}
    if state.get('session_origin'):
        value['session_origin'] = state['session_origin']
    CACHE[str(path)] = (signature, value)
    return dict(value)


def local_claude_sessions():
    """Sessions open on this computer, from Claude Code's own registry (~/.claude/sessions/<pid>.json): session id ->
    whether it says it is busy. Only live processes count, and not this bridge's own `claude -p` runs (its children).
    None when this Claude Code keeps no registry."""
    if sys.platform in ('darwin', 'win32'):
        import macos_sessions
        active, uncertain = macos_sessions.claude_sessions(HOME)
        return None if uncertain else active
    registry = HOME / '.claude/sessions'
    if not registry.is_dir():
        return None
    found, me = {}, os.getpid()
    for path in registry.glob('*.json'):
        try:
            entry = json.loads(path.read_text())
            pid, session = int(entry['pid']), str(entry['sessionId'])
            fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            continue
        if int(fields[1]) == me or str(entry.get('procStart')) != fields[19]:
            continue  # this bridge's own run, or the pid now belongs to another process
        found[session] = found.get(session, False) or entry.get('status') == 'busy'
    return found


@lru_cache(maxsize=2)
def _codex_index_names(path, signature):
    # Legacy rollouts keep explicit names in this append-only index, not threads.name.
    names = {}
    with path.open(encoding='utf-8', errors='replace') as handle:
        for line in handle:
            try:
                entry = json.loads(line)
            except ValueError:
                continue  # including a partial last line during a rename
            if isinstance(entry, dict) and isinstance(entry.get('id'), str) and isinstance(entry.get('thread_name'), str):
                names[entry['id']] = entry['thread_name'].strip()
    return names


def discover():
    found = []
    seen_claude = set()
    local = local_claude_sessions()
    for path in (HOME / '.claude/projects').glob('*/*.jsonl'):
        seen_claude.add(str(path))
        try:
            uuid.UUID(path.stem)
            item = claude_metadata(path)
            if item and project_root(item['cwd']):
                item['native_last_message_at'] = last_transcript_message(path, 'claude')
                written = time.time() - item['updated_at'] < 12
                if local is None:  # no registry: a recent write is all there is to go on
                    item['external_active'] = written
                else:
                    # Open in a terminal or VS Code. Busy if it says so or just wrote (a long command writes nothing).
                    item['local_open'] = item['native_id'] in local
                    item['external_active'] = item['local_open'] and (local[item['native_id']] or written)
                found.append(item)
        except (OSError, ValueError):
            continue
    for stale in list(CACHE):
        if stale not in seen_claude:
            CACHE.pop(stale, None)
    for stale in list(CLAUDE_META):
        if stale not in seen_claude:
            CLAUDE_META.pop(stale, None)
    state = HOME / '.codex/state_5.sqlite'
    if state.exists():
        index = state.with_name('session_index.jsonl')
        try:
            stamp = index.stat()
            indexed_names = _codex_index_names(index, (stamp.st_ino, stamp.st_size, stamp.st_mtime_ns))
        except OSError:
            indexed_names = {}
        try:
            with closing(sqlite3.connect(state.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
                db.row_factory = sqlite3.Row
                columns = {column[1] for column in db.execute('PRAGMA table_info(threads)')}
                optional = ''.join(',' + key for key in ('name', 'originator') if key in columns)
                for row in db.execute('SELECT id,cwd,title,updated_at,model,archived,source,rollout_path'
                                      + optional + ' FROM threads'):
                    cwd = project_root(row['cwd'])
                    # Hide spawned helper threads; include all user conversations, including archived ones.
                    if not cwd or 'subagent' in (row['source'] or ''):
                        continue
                    updated = timestamp(row['updated_at'])
                    rollout_path = row['rollout_path']
                    if rollout_path:
                        try:
                            updated = max(updated, Path(rollout_path).stat().st_mtime)
                        except OSError:
                            pass
                    name = (('name' in columns and row['name']) or indexed_names.get(row['id']) or '').strip()
                    origin = codex_native.session_origin(row['id'], row['source'], rollout_path,
                                                         row['originator'] if 'originator' in columns else None)
                    title = name or codex_user_text(row['title'] or '').strip()
                    found.append({'id': row['id'], 'native_id': row['id'], 'provider': 'codex', 'cwd': cwd,
                                  'title': title.splitlines()[0][:200 if name else 100] if title else 'Codex 会话',
                                  'session_origin': origin,
                                  'codex_named': bool(name), 'updated_at': updated,
                                  'model': row['model'] or 'default', 'resumable': True, 'archived': bool(row['archived']),
                                  'native_path': rollout_path, 'external_active': False,
                                  'native_last_message_at': last_transcript_message(rollout_path, 'codex'),
                                  'local_open': codex_thread_open(row['id'])})
        except (OSError, sqlite3.Error):
            pass
        history_db = HOME / '.codex/thread_history_1.sqlite'
        if history_db.exists():
            try:
                with closing(sqlite3.connect(history_db.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
                    # Codex can leave a turn 'inProgress' forever when it is killed mid-turn.
                    # A thread runs one turn at a time, so only its newest turn can be live.
                    active = {r[0] for r in db.execute(
                        "SELECT thread_id FROM thread_turns t WHERE status='inProgress' AND completed_at IS NULL"
                        " AND rollout_ordinal=(SELECT MAX(rollout_ordinal) FROM thread_turns WHERE thread_id=t.thread_id)")}
                now = time.time()
                for item in found:
                    if item['provider'] == 'codex':
                        item['external_active'] = (item['id'] in active
                                                   and now - item['updated_at'] < CODEX_TURN_SILENCE_LIMIT)
            except (OSError, sqlite3.Error):
                pass
    return found


def history(item):
    # SQLite-backed histories (including Gemini's live bridge messages) must be
    # read afresh. File histories can reuse parsed messages while unchanged.
    path = Path(item.get('native_path', ''))
    key = (item['provider'], item.get('native_id'), str(path))
    if item.get('codex_parents'):
        key += (tuple((p['id'], p['path'], p['lines']) for p in item['codex_parents']),)
    if item['provider'] not in ('claude', 'codex') or not path.is_file():
        if item['provider'] in ('claude', 'codex'):
            forget(path)
        return _read_history(item)
    def signature():
        stat = path.stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
    if item['provider'] == 'claude':
        return _claude_history(key, path)
    if not item.get('codex_parents'):
        return _codex_history(key, path, item['native_id'])
    stamp = signature()
    with HISTORY_CACHE_LOCK:
        cached = HISTORY_CACHE.get(key)
        if cached and cached[0] == stamp:
            HISTORY_CACHE.move_to_end(key)
            return cached[1]
    messages = _read_history(item)
    # Do not cache a partial snapshot if the CLI appended while we were reading.
    if signature() == stamp:
        weight = sum(4 * (len(m.get('text', '')) + len(m['id'])) + 512 for m in messages)
        _cache_history(key, (stamp, messages, weight), weight)
    return messages


def forget(path):
    """Drop what is cached for a session file and close it, so a deleted file frees its disk space."""
    path = str(path)
    with HISTORY_CACHE_LOCK:
        for key in [key for key in HISTORY_CACHE if key[2] == path]:
            del HISTORY_CACHE[key]
        states = [state for registry in (CLAUDE_STATES, CODEX_STATES)
                  for key, state in list(registry.items()) if key[2] == path]
    for state in states:
        with state.lock:
            state.reset(None)


def _cache_history(key, entry, weight):
    with HISTORY_CACHE_LOCK:
        HISTORY_CACHE.pop(key, None)
        if weight <= HISTORY_CACHE_BYTES:
            HISTORY_CACHE[key] = entry
        while (len(HISTORY_CACHE) > HISTORY_CACHE_LIMIT or
               sum(e.weight if isinstance(e, (_ClaudeHistory, _CodexHistory)) else e[2] for e in HISTORY_CACHE.values()) > HISTORY_CACHE_BYTES):
            HISTORY_CACHE.popitem(last=False)


class _ClaudeHistory:
    """What has been parsed so far of one Claude session file.

    The file stays open between reads: on 217 an on-access virus scanner makes the
    first open of a large file after each change take about half a second.
    """
    __slots__ = ('lock', 'ident', 'offset', 'head', 'tail', 'nodes', 'outputs', 'last', 'stamp', 'messages', 'weight',
                 'handle', 'closer', '__weakref__')

    def __init__(self):
        self.lock = threading.Lock()
        self.handle = self.closer = None
        self.reset(None)

    def reset(self, ident):
        if self.closer:
            self.closer()
        self.handle = self.closer = None
        self.ident, self.offset, self.head, self.tail, self.nodes, self.outputs, self.last = ident, 0, b'', b'', {}, {}, None
        self.stamp, self.messages, self.weight = None, [], 0

    def resume(self, path):
        """The first chunk of bytes after what was parsed, or None when the parsed part was rewritten in place.

        Only the first and the last 64 parsed bytes are compared, so a rewrite that keeps
        both is not noticed; Claude Code only appends, so this guards against accidents.
        """
        if self.handle is None:
            # Reset states start at offset 0, so a file replaced since the stat is read whole.
            self.handle = path.open('rb')
            self.closer = weakref.finalize(self, self.handle.close)
            stat = os.fstat(self.handle.fileno())
            self.ident = (stat.st_dev, stat.st_ino)
        handle = self.handle
        handle.seek(0)
        if handle.read(len(self.head)) != self.head:
            return None
        handle.seek(self.offset - len(self.tail))
        if handle.read(len(self.tail)) != self.tail:
            return None
        return handle.read(READ_CHUNK)


def _claude_history(key, path):
    with HISTORY_CACHE_LOCK:
        state = CLAUDE_STATES.get(key)
        if state is None:
            state = CLAUDE_STATES[key] = _ClaudeHistory()
    with state.lock:
        stat = path.stat()
        stamp = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        if state.stamp != stamp:
            try:
                end = _claude_update(state, path, stat)
            except BaseException:
                state.reset(None)
                raise
            # Remember the signature only for a snapshot read exactly as it was stat'ed.
            state.stamp = stamp if end == stat.st_size else None
        msg_weight = sum(4 * len(m.get('text') or '') + 256 for m in state.messages)
        messages, weight = state.messages, state.weight + msg_weight
    _cache_history(key, state, weight)
    return messages


def claude_queued_prompt(row):
    """(id, text) of a message the user sent while Claude was working and that it took into the running turn, else None.
    Claude Code records it as a queued_command attachment, not as a user row; its id is the one it was sent with."""
    attachment = row.get('attachment') if row.get('type') == 'attachment' else None
    if not isinstance(attachment, dict) or attachment.get('type') != 'queued_command' or attachment.get('commandMode', 'prompt') != 'prompt':
        return None
    # Claude queues what it hands itself the same way (a subagent's report, another session's message, notices):
    # those are isMeta or come from someone other than a person. Typed ones have no origin, or origin human.
    origin = attachment.get('origin')
    kind = origin.get('kind') if isinstance(origin, dict) else None
    if attachment.get('isMeta') or (kind and kind != 'human'):
        return None
    text = text_parts(attachment.get('prompt'))
    return (str(attachment.get('source_uuid') or row['uuid']), text[:30000]) if text else None


def _claude_node(row):
    """uuid and (parentUuid, type, isMeta, text, stop_reason, shown role, tool calls, written by the web, timestamp, shown id)
    of a row history keeps, else None. Tool calls are (id, name, summary)."""
    if row.get('isSidechain') or not row.get('uuid'):
        return None
    role, meta, text, stop, shown, tools, shown_id = row.get('type'), bool(row.get('isMeta')), '', None, row.get('type'), (), None
    queued = claude_queued_prompt(row)
    if queued:
        role = shown = 'user'
        shown_id, text = queued
    elif role == 'system' and row.get('subtype') == 'local_command' and not meta:
        content = row.get('content') or ''
        match = re.fullmatch(r'<local-command-(?:stdout|stderr)>([\s\S]*)</local-command-(?:stdout|stderr)>', content.strip()) if isinstance(content, str) else None
        if match:
            role = shown = 'assistant'
            text, stop = match[1][:30000], 'end_turn'
    elif role in ('user', 'assistant') and not meta:
        message = row.get('message', {})
        if isinstance(message, dict):
            text, stop = claude_text(row)[:30000], message.get('stop_reason')
            command_name = re.search(r'<command-name>(/[^<]+)</command-name>', text) if role == 'user' and row.get('entrypoint') == 'sdk-cli' else None
            if command_name:
                command_args = re.search(r'<command-args>([\s\S]*?)</command-args>', text)
                text = command_name[1] + (' ' + command_args[1].strip() if command_args and command_args[1].strip() else '')
            note = claude_notice(row, text) if role == 'user' else None
            if note is not None:
                text, shown = note, 'system'
            if role == 'assistant' and isinstance(message.get('content'), list):
                tools = tuple((part['id'], part.get('name'), format_tool_summary(part.get('name'), part.get('input')))
                              for part in message['content'] if isinstance(part, dict) and part.get('type') == 'tool_use' and part.get('id'))
    content = (row.get('message') or {}).get('content') if isinstance(row.get('message'), dict) else None
    has_image = role == 'user' and shown == 'user' and isinstance(content, list) and any(
        isinstance(part, dict) and part.get('type') == 'image' for part in content)
    if has_image and not text:
        shown_id = row['uuid']  # Keep an image-only user row without retaining image bytes in the node cache.
    return row['uuid'], (row.get('parentUuid'), role, meta, text, stop, shown, tools,
                         row.get('entrypoint') == 'sdk-cli', str(row.get('timestamp') or ''), shown_id)


def _claude_ingest(lines, nodes, last, outputs, weights=None):
    # Decoding errors are raised outside the JSON try block, so a broken UTF-8 line fails the read.
    for raw in lines:
        line = raw.decode('utf-8')
        try:
            row = json.loads(line)
        except ValueError:
            continue
        content = (row.get('message') or {}).get('content') if isinstance(row.get('message'), dict) else None
        if row.get('type') == 'user' and isinstance(content, list) and not row.get('isSidechain'):
            for part in content:
                if isinstance(part, dict) and part.get('type') == 'tool_result' and part.get('tool_use_id'):
                    outputs[part['tool_use_id']] = tool_output(part)
                    if weights is not None:
                        weights[0] += 4 * len(outputs[part['tool_use_id']][0])
        node = _claude_node(row)
        if node is None:
            continue
        uid, value = node
        if value[0] is None and row.get('subtype') == 'compact_boundary':
            # A compaction's boundary row has no parent: the conversation before it hangs off logicalParentUuid,
            # or off the last message written before the boundary when that row is not in the file.
            logical = row.get('logicalParentUuid')
            value = (logical if logical in nodes else last,) + value[1:]
        if weights is not None:
            old = nodes.get(uid)
            weights[0] += _node_weight(value) - (_node_weight(old) if old else 0)
        nodes[uid] = value
        if value[1] in ('user', 'assistant'):
            last = uid
    return last


def _node_weight(node):
    return 4 * (len(node[3]) + sum(len(tool[2]) for tool in node[6])) + 400


def _claude_update(state, path, stat):
    """Parse what was appended since the last call; return the byte offset read up to."""
    ident = (stat.st_dev, stat.st_ino)
    if ident != state.ident or stat.st_size < state.offset:
        state.reset(ident)
    chunk = state.resume(path)
    if chunk is None:
        # Rewritten in place: what was read before is no longer there.
        state.reset(ident)
        chunk = state.resume(path)
    pieces = []  # what follows the last newline read so far
    while chunk:
        cut = chunk.rfind(b'\n') + 1
        if cut:
            _claude_commit(state, b''.join(pieces) + chunk[:cut])
            pieces = []
        pieces.append(chunk[cut:])
        chunk = state.handle.read(READ_CHUNK)
    partial = b''.join(pieces)
    nodes, outputs, last = state.nodes, state.outputs, state.last
    if partial:
        # A full read also parses the unfinished last line; it may already be a whole row.
        overlay, overlay_outputs = {}, {}
        try:
            last = _claude_ingest(partial.splitlines(), overlay, last, overlay_outputs)
        except UnicodeDecodeError:
            overlay, overlay_outputs = {}, {}
            last = state.last
        if overlay:
            nodes = ChainMap(overlay, nodes)
        if overlay_outputs:
            outputs = ChainMap(overlay_outputs, outputs)
    state.messages = _claude_messages(nodes, last, outputs)
    return state.offset + len(partial)


def _claude_commit(state, complete):
    """Parse whole lines into the node table and move the offset past them."""
    weights = [state.weight]
    state.last = _claude_ingest(complete.splitlines(), state.nodes, state.last, state.outputs, weights)
    state.weight = weights[0]
    state.offset += len(complete)
    if len(state.head) < 64:
        state.head = (state.head + complete)[:64]
    state.tail = (state.tail + complete)[-64:]


def _claude_messages(nodes, last, outputs):
    # Follow the current leaf's parent chain so rewound branches are not duplicated.
    chain = []
    visited = set()
    while last and last in nodes and last not in visited:
        visited.add(last)
        chain.append(last)
        last = nodes[last][0]
    chain.reverse()
    # A window left open on the computer continues from what it last saw, so turns the web wrote meanwhile end up on
    # a side branch. Put those back in by time; side branches written locally were rewound on purpose and stay out.
    on_chain, extra = set(chain), []
    for uid, node in nodes.items():
        if uid in on_chain or not node[7] or node[1] not in ('user', 'assistant') or node[2]:
            continue
        parent, seen = node[0], set()
        while parent and parent in nodes and parent not in on_chain and parent not in seen:
            seen.add(parent)
            parent = nodes[parent][0]
        if parent in on_chain:
            extra.append(uid)
    order = chain
    if extra:
        extra.sort(key=lambda uid: (nodes[uid][8], uid))
        order, waiting = [], extra
        for uid in chain:
            stamp = nodes[uid][8]
            while waiting and stamp and nodes[waiting[0]][8] < stamp:
                order.append(waiting.pop(0))
            order.append(uid)
        order += waiting
    messages = []
    for uid in order:
        _, role, meta, text, stop, shown, tools, _, stamp, shown_id = nodes[uid]
        if role not in ('user', 'assistant') or meta:
            continue
        if text or shown_id:
            phase = 'final_answer' if stop == 'end_turn' else 'commentary'
            messages.append({'id': shown_id or uid, 'role': shown, 'text': text, 'phase': phase if shown == 'assistant' else None, **message_time(stamp)})
        for tool_id, name, summary in tools:
            messages.append({'id': 'tool:' + tool_id, 'role': 'command', 'text': command_text(summary, name, outputs.get(tool_id)),
                             'phase': 'command', **message_time(stamp)})
    return messages


def _read_history(item):
    if item['provider'] == 'gemini':
        return gemini_history(item)
    if item['provider'] == 'claude':
        # The whole file at once through the same row rules as history(), which reads only what was appended:
        # comparing the two checks the incremental reading.
        nodes, outputs = {}, {}
        with Path(item['native_path']).open('rb') as handle:
            last = _claude_ingest(handle.read().splitlines(), nodes, None, outputs)
        return _claude_messages(nodes, last, outputs)
    rollout = Path(item.get('native_path', ''))
    if rollout.is_file():
        rows = []
        for parent in item.get('codex_parents', []):
            try:
                rows.extend(codex_rollout(Path(parent['path']), parent['id'], parent['lines']))
            except OSError:
                rows.append({'id': parent['id'] + ':missing', 'role': 'system', 'text': '部分原会话历史暂不可读取'})
        return rows + codex_rollout(rollout, item['native_id'])
    dbpath = HOME / '.codex/thread_history_1.sqlite'
    with closing(sqlite3.connect(dbpath.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
        items = {}
        questions = question_replies.QuestionReplies()
        for turn, raw in db.execute('SELECT turn_id,item_json FROM thread_items WHERE thread_id=? ORDER BY rollout_ordinal', (item['native_id'],)):
            row = json.loads(raw)
            questions.observe(row)
            typ = row.get('type')
            if typ == 'contextCompaction':
                items.setdefault(turn, []).append({'id': turn + ':' + row['id'], 'role': 'system',
                                                   'text': '已压缩上下文', 'phase': None})
                continue
            if typ in ('commandExecution', 'fileChange'):
                text = codex_command(row)
                if text and row.get('id'):
                    items.setdefault(turn, []).append({'id': 'cmd:' + row['id'], 'role': 'command',
                                                       'text': text, 'phase': 'command'})
                continue
            if typ not in ('userMessage', 'agentMessage'):
                continue
            text = codex_user_text(row.get('content'), questions) if typ == 'userMessage' else row.get('text', '')
            receipt = attachment_message_id(row.get('clientId')) if typ == 'userMessage' else None
            if text or receipt:
                items.setdefault(turn, []).append({'id': receipt or turn + ':' + row['id'], 'role': 'user' if typ == 'userMessage' else 'assistant',
                                                  'text': text[:30000], 'phase': row.get('phase')})
        result = []
        for turn, status, completed in db.execute('SELECT turn_id,status,completed_at FROM thread_turns WHERE thread_id=? ORDER BY rollout_ordinal', (item['native_id'],)):
            result.extend(items.get(turn, []))
            if completed is not None and status in ('completed', 'failed', 'interrupted'):
                result.append({'id': turn + ':end', 'role': 'system', 'phase': 'turn_' + status,
                               'text': {'completed': '本轮已完成', 'failed': '本轮执行失败', 'interrupted': '本轮已中断'}[status], 'completed_at': completed})
        return question_replies.annotate(result)


def codex_fork_history(source, branch):
    """Pin only the inherited prefix. Modern Codex stores a reference, not copied rows."""
    with Path(branch['path']).open(encoding='utf-8') as stream:
        meta = json.loads(stream.readline()).get('payload', {})
    boundary = meta.get('forked_from_ordinal_exclusive')
    if boundary is None:
        return []  # Older CLI builds materialize the fork in its own rollout.
    native_id = source.get('native_id') or source['id']
    if (meta.get('id') != branch['id'] or meta.get('forked_from_id') != native_id
            or type(boundary) is not int or boundary < 1):
        raise ValueError('无法核实 Codex 分支的历史范围')
    # The ordinal is cumulative for nested forks. Never follow a path supplied by the client.
    parents = list(source.get('codex_parents', []))
    remaining = boundary - sum(parent['lines'] for parent in parents)
    if remaining < 0 or not source.get('native_path'):
        raise ValueError('无法核实 Codex 来源会话')
    parents.append({'id': native_id, 'path': source['native_path'], 'lines': remaining})
    return parents


def codex_completed_user(done, messages, questions, at=None):
    # Newer Codex writes the receipt on item_completed after the response_item.
    # Keep separate submissions with identical text and handle image-only input.
    if done.get('type') != 'UserMessage':
        return False
    receipt = attachment_message_id(done.get('client_id'))
    if not receipt:
        return False
    text = codex_user_text(done.get('content'), questions)[:30000]
    last = messages[-1] if messages else {}
    if last.get('id') == receipt:
        return True
    if last.get('role') == 'user' and ':line:' in last['id'] and last.get('text') == text:
        at = last.get('timestamp') or at
        messages.pop()
    messages.append({'id': receipt, 'role': 'user', 'text': text, 'phase': None, **message_time(at)})
    return True


def _codex_compacted(records, message_id, payload):
    # Some providers persist the summary as an unphased assistant response
    # immediately before the compacted record. It isn't a reply to the user.
    last = records[-1] if records else {}
    summary = payload.get('message')
    if (last.get('role') == 'assistant' and not last.get('phase') and last.get('text')
            and isinstance(summary, str) and (summary == last['text'] or summary.rstrip().endswith('\n' + last['text']))):
        records.pop()
    records.append({'id': message_id, 'role': 'system', 'text': '已压缩上下文', 'phase': None})


class _CodexCommands:
    """Join legacy shell calls across polls. Prefer actual command items over wrappers."""

    def __init__(self):
        self.pending = OrderedDict()
        self.seen = set()

    def observe(self, kind, payload):
        typ = payload.get('type')
        call = payload.get('call_id')
        if kind == 'event_msg' and typ in ('task_started', 'task_complete', 'turn_aborted'):
            self.pending.clear()
            self.seen.clear()
            return
        if not isinstance(call, str):
            call = None
        if kind == 'event_msg' and typ in ('item_completed', 'exec_command_end'):
            item = payload.get('item') if typ == 'item_completed' else payload
            if not isinstance(item, dict):
                return
            item_id = item.get('id') or call
            if typ == 'exec_command_end':
                item = dict(item, type='commandExecution', aggregated_output=(
                    item.get('aggregated_output') or item.get('stdout') or item.get('stderr') or ''))
            text = codex_command(item)
            if not text or not isinstance(item_id, str) or not item_id:
                return
            # Nested commands have distinct IDs. The surrounding exec is not another command.
            for key, (name, _) in list(self.pending.items()):
                if name == 'exec' or key in (item_id, call, item.get('call_id')):
                    del self.pending[key]
        elif kind == 'response_item' and call:
            if typ in ('function_call', 'custom_tool_call', 'local_shell_call'):
                name = payload.get('name') if typ != 'local_shell_call' else 'shell'
                if name not in ('exec_command', 'shell_command', 'shell', 'exec'):
                    return
                args = payload.get('arguments') or payload.get('action')
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        return
                cmd = (args.get('cmd') or args.get('command')) if isinstance(args, dict) else None
                if name == 'exec':
                    # A JS dispatcher may contain unrelated tools and private intermediate data.
                    # Do not run or echo its JavaScript, nor show its raw result.
                    source = payload.get('input')
                    if not isinstance(source, str) or not re.search(r'\btools\.exec_command\s*\(', source):
                        return
                    cmd = None
                    literal = re.search(r'\btools\.exec_command\s*\(\s*\{\s*"?cmd"?\s*:\s*(")', source)
                    if literal:
                        try:
                            value, end = json.JSONDecoder().raw_decode(source, literal.start(1))
                            if source[end:].lstrip().startswith((',', '}')):
                                cmd = value[:1000]
                        except ValueError:
                            pass
                elif not isinstance(cmd, (list, str)) or not cmd:
                    return
                self.pending[call] = (name, cmd)
                if len(self.pending) > 256:
                    self.pending.popitem(last=False)
                return
            if typ not in ('function_call_output', 'custom_tool_call_output'):
                return
            entry = self.pending.pop(call, None)
            if not entry:
                return
            name, cmd = entry
            item_id = call
            if name == 'exec':
                text = codex_command({'type': 'commandExecution', 'command': cmd}) if cmd else '▶ exec · 终端命令'
            else:
                out = payload.get('output')
                text = codex_command({'type': 'commandExecution', 'command': cmd,
                                      'aggregatedOutput': out if isinstance(out, str) else ''})
        else:
            return
        if not text or item_id in self.seen:
            return
        self.seen.add(item_id)
        return {'id': 'cmd:' + str(item_id), 'role': 'command', 'phase': 'command', 'text': text}


def _codex_reply_boundary(kind, payload):
    if kind == 'response_item':
        return payload.get('type') == 'message' and payload.get('role') == 'user'
    return kind == 'event_msg' and payload.get('type') in (
        'task_started', 'user_message', 'turn_aborted', 'turn_failed')


def _codex_complete(records, message_id, payload, last_reply):
    # task_complete can echo the answer without its citation but with the
    # blank lines preceding it. Compare only this turn, keeping the original
    # message ID and Markdown exactly as delivered.
    final = payload.get('last_agent_message')
    if isinstance(final, str) and final:
        final = codex_answer(final)[:30000]
        if last_reply and last_reply['text'].strip() == final.strip():
            last_reply['phase'] = 'final_answer'
        elif final.strip():
            records.append({'id': message_id + ':final', 'role': 'assistant',
                            'text': final, 'phase': 'final_answer'})
    records.append({'id': message_id + ':end', 'role': 'system', 'text': '本轮已完成',
                    'phase': 'turn_completed', 'completed_at': payload.get('completed_at')})


class _CodexRollout:
    """Keep only display records and the native parser context, never raw tool output."""

    def __init__(self, session_id):
        self.session_id = session_id
        self.index = 0
        self.commands = _CodexCommands()
        self.records = []
        self.last_reply = None
        self.user_events = False
        self.phases = {}
        self.questions = question_replies.QuestionReplies()

    def ingest(self, line):
        self.index += 1
        try:
            row = json.loads(line)
        except ValueError:
            return
        records, commands, phases, questions = self.records, self.commands, self.phases, self.questions
        start = len(records)
        payload = row.get('payload', {})
        typ = payload.get('type')
        if _codex_reply_boundary(row.get('type'), payload):
            self.last_reply = None
        command = commands.observe(row.get('type'), payload)
        if command:
            records.append(command)
        if row.get('type') == 'response_item': questions.observe(payload)
        message_id = self.session_id + ':line:' + str(self.index - 1)
        if row.get('type') == 'response_item' and typ in ('message', 'agent_message'):
            role = payload.get('role') or ('assistant' if typ == 'agent_message' else '')
            text = codex_user_text(payload.get('content'), questions) if role == 'user' else codex_answer(text_parts(payload.get('content')))
            note = codex_subagent_note(text) if typ == 'agent_message' else None
            if note:
                records.append({'id': message_id, 'role': 'system', 'text': note, 'phase': None})
            elif role in ('user', 'assistant') and text:
                records.append({'id': message_id, 'role': role, 'text': text[:30000], '_source': 'response', 'phase': payload.get('phase')})
                if role == 'assistant':
                    self.last_reply = records[-1]
        elif row.get('type') == 'event_msg' and typ == 'user_message':
            self.user_events = True
            text = codex_user_text(payload.get('message') or '', questions)
            receipt = attachment_message_id(payload.get('client_id'))
            if text or receipt:
                records.append({'id': receipt or message_id, 'role': 'user', 'text': text[:30000], '_source': 'event'})
        elif row.get('type') == 'event_msg' and typ == 'agent_message':
            phases[codex_answer(payload.get('message', ''))[:30000]] = payload.get('phase')
        elif row.get('type') == 'compacted':
            self.last_reply = None
            _codex_compacted(records, message_id, payload)
        elif row.get('type') == 'event_msg' and typ == 'turn_aborted':
            records.append({'id': message_id + ':end', 'role': 'system', 'text': '本轮已中断', 'phase': 'turn_interrupted'})
        elif row.get('type') == 'event_msg' and typ == 'item_completed':
            done = payload.get('item') or {}
            codex_completed_user(done, records, questions, row.get('timestamp'))
        elif row.get('type') == 'event_msg' and typ == 'task_complete':
            _codex_complete(records, message_id, payload, self.last_reply)
            self.last_reply = None
        stamp_messages(records[start:], row.get('timestamp'))

    def snapshot(self):
        result = []
        for record in self.records:
            record = dict(record)
            source = record.pop('_source', '')
            if self.user_events and record['role'] == 'user' and source == 'response':
                continue
            if record['role'] == 'assistant' and not record.get('phase'):
                record['phase'] = self.phases.get(record['text']) or 'final_answer'
            result.append(record)
        return question_replies.annotate(result)


def codex_rollout(path, session_id, limit=None):
    parser = _CodexRollout(session_id)
    with path.open(encoding='utf-8') as handle:
        for index, line in enumerate(handle):
            if limit is not None and index >= limit:
                break
            parser.ingest(line)
    return parser.snapshot()


class _CodexHistory:
    """Serialize readers and retain the parsed prefix of an append-only native rollout."""

    def __init__(self, session_id):
        self.session_id = session_id
        self.lock = threading.Lock()
        self.handle = self.closer = None
        self.reset(None)

    def reset(self, ident):
        if self.closer:
            self.closer()
        self.handle = self.closer = None
        self.ident, self.offset, self.head, self.tail = ident, 0, b'', b''
        self.parser = _CodexRollout(self.session_id)
        self.stamp, self.messages, self.weight = None, [], 0

    def resume(self, path):
        if self.handle is None:
            self.handle = path.open('rb')
            self.closer = weakref.finalize(self, self.handle.close)
            stat = os.fstat(self.handle.fileno())
            self.ident = (stat.st_dev, stat.st_ino)
        handle = self.handle
        # Guard replacement/truncation and common in-place rewrites, as for Claude.
        handle.seek(0)
        if handle.read(len(self.head)) != self.head:
            return False
        handle.seek(self.offset - len(self.tail))
        return handle.read(len(self.tail)) == self.tail


def _codex_history(key, path, session_id):
    with HISTORY_CACHE_LOCK:
        state = CODEX_STATES.get(key)
        if state is None:
            state = CODEX_STATES[key] = _CodexHistory(session_id)
    with state.lock:
        stat = path.stat()
        stamp = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        if state.stamp != stamp:
            try:
                _codex_update(state, path, stat)
            except BaseException:
                state.reset(None)
                raise
            # Windows Python file handles deny replacement while open. Retain the
            # parsed prefix, but let the native process rotate the rollout between reads.
            if os.name == 'nt' and state.closer:
                state.closer()
                state.handle = state.closer = None
            # Bytes appended during this read are picked up by the next request.
            state.stamp = stamp
        messages, weight = state.messages, state.weight
    _cache_history(key, state, weight)
    return messages


def _codex_update(state, path, stat):
    ident = (stat.st_dev, stat.st_ino)
    if ident != state.ident or stat.st_size < state.offset or (state.stamp and stat.st_size == state.stamp[2]):
        state.reset(ident)
    if not state.resume(path):
        state.reset(ident)
        state.resume(path)
    # Bound this snapshot: a constantly writing CLI must not keep a read alive forever.
    remaining = max(0, stat.st_size - state.offset)
    pieces = []
    while remaining:
        chunk = state.handle.read(min(READ_CHUNK, remaining))
        if not chunk:
            break
        remaining -= len(chunk)
        cut = chunk.rfind(b'\n') + 1
        if cut:
            complete = b''.join(pieces) + chunk[:cut]
            for line in complete.splitlines():
                state.parser.ingest(line.decode('utf-8', errors='replace'))
            state.offset += len(complete)
            state.head = (state.head + complete)[:64]
            state.tail = (state.tail + complete)[-64:]
            pieces = []
        pieces.append(chunk[cut:])
    partial = b''.join(pieces)
    parser = state.parser
    if partial:
        # A valid JSON row without a newline is visible, but it is never committed:
        # the CLI may still finish or change that line on the next append.
        try:
            line = partial.decode('utf-8')
            json.loads(line)
        except (ValueError, UnicodeDecodeError):
            pass
        else:
            parser = copy.deepcopy(parser)
            parser.ingest(line)
    state.messages = parser.snapshot()
    # Snapshots copy dictionaries but share text strings with parser records. Count
    # retained objects once so long transcripts fit the same bounded cache budget.
    seen = set()
    def retained_size(value):
        if id(value) in seen:
            return 0
        seen.add(id(value))
        size = sys.getsizeof(value)
        if isinstance(value, dict):
            size += sum(retained_size(k) + retained_size(v) for k, v in value.items())
        elif isinstance(value, (tuple, list, set)):
            size += sum(map(retained_size, value))
        return size
    state.weight = retained_size([state.parser.__dict__, state.parser.commands.__dict__,
                                  state.parser.questions.__dict__, state.messages])


@lru_cache(maxsize=4)
def _has_turn_speed(binary, _modified):
    # Older app-servers silently ignore unknown turn/start fields. Probe this build once.
    try:
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run([binary, 'app-server', 'generate-json-schema', '--out', folder],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            schema = Path(folder) / 'v2/TurnStartParams.json'
            return 'serviceTierForTurn' in json.loads(schema.read_bytes()).get('properties', {})
    except (OSError, ValueError, subprocess.SubprocessError):
        return False



@lru_cache(maxsize=4)
def _has_attachment_client_ids(binary, _modified):
    try:
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run([binary, 'app-server', 'generate-json-schema', '--out', folder],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            return all('clientUserMessageId' in json.loads((Path(folder) / ('v2/' + name + '.json')).read_bytes()).get('properties', {})
                       for name in ('TurnStartParams', 'TurnSteerParams'))
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def codex_attachment_ids_available():
    try:
        binary = codex_binary()
        return _has_attachment_client_ids(binary, Path(binary).stat().st_mtime_ns)
    except (OSError, RuntimeError):
        return False


def codex_turn_speed_available():
    try:
        binary = codex_binary()
        return _has_turn_speed(binary, Path(binary).stat().st_mtime_ns)
    except (OSError, RuntimeError):
        return False


_MODEL_REFRESH = threading.Lock()
_MODEL_SNAPSHOT = None


def _codex_local_config():
    path = HOME / '.codex/config.toml'
    try:
        text = path.read_text(encoding='utf-8')
    except OSError:
        return {}
    try:
        import tomllib
        data = tomllib.loads(text)
        return data if isinstance(data, dict) else {}
    except ImportError:
        pass
    except ValueError:
        return {}
    result = {}
    for raw in text.splitlines():
        line = raw.split('#', 1)[0].strip()
        if not line:
            continue
        if line.startswith('['):
            break
        match = re.fullmatch(r'([A-Za-z0-9_]+)\s*=\s*"([^"]*)"', line)
        if match:
            result[match.group(1)] = match.group(2)
    return result


def _codex_model_entry(model, speed, configured_effort=None, configured_fast=False):
    slug = model.get('model') or model.get('slug') or model.get('id')
    if (not isinstance(slug, str) or not slug or slug == 'default'
            or model.get('hidden') or model.get('visibility', 'list') != 'list'):
        return None
    entry = {'id': slug, 'name': model.get('displayName') or model.get('display_name') or slug, 'provider': 'codex'}
    tiers = model.get('serviceTiers', model.get('service_tiers'))
    if isinstance(tiers, list):
        fast = next((t['id'] for t in tiers if isinstance(t, dict) and t.get('id') in ('priority', 'fast')), None)
    else:
        fast = 'fast' if 'fast' in (model.get('additionalSpeedTiers') or model.get('additional_speed_tiers') or []) else None
    if fast and speed:
        entry['fast_tier'] = fast
        entry['default_speed'] = 'fast' if configured_fast else 'standard'
    choices = []
    for option in model.get('supportedReasoningEfforts') or model.get('supported_reasoning_levels') or []:
        if isinstance(option, dict):
            effort = option.get('reasoningEffort') or option.get('effort')
            if isinstance(effort, str) and effort and effort not in choices:
                choices.append(effort)
    if choices:
        default = model.get('defaultReasoningEffort') or model.get('default_reasoning_level')
        entry['reasoning_efforts'] = choices
        entry['default_effort'] = configured_effort if configured_effort in choices else default if default in choices else choices[0]
    return entry


def _codex_catalog(rows, config):
    speed = codex_turn_speed_available()
    configured_fast = config.get('service_tier') in ('fast', 'priority')
    entries = {}
    for row in rows:
        if isinstance(row, dict):
            entry = _codex_model_entry(row, speed, config.get('model_reasoning_effort'), configured_fast)
            if entry:
                entries[entry['id']] = entry
    default = {'id': 'default', 'name': 'Codex 默认', 'provider': 'codex'}
    configured = config.get('model') or next((r.get('model') or r.get('id') for r in rows
                                             if isinstance(r, dict) and r.get('isDefault')), None)
    if configured in entries:
        default.update(cli_model=configured)
    default_entry = entries.get(configured) if configured in entries else None
    if (default_entry and default_entry.get('fast_tier')) or (default_entry is None and any(e.get('fast_tier') for e in entries.values())):
        default['default_speed'] = 'fast' if configured_fast else 'standard'
    return [default, *entries.values()]


def refresh_codex_models():
    """Refresh outside the bridge lock. Never block turns on starting a CLI for discovery."""
    import codex_native
    global _MODEL_SNAPSHOT
    try:
        binary = codex_binary()
        config_path = HOME / '.codex/config.toml'
        key = (HOME, binary, Path(binary).stat().st_mtime_ns,
               config_path.stat().st_mtime_ns if config_path.exists() else None)
    except (RuntimeError, OSError):
        _MODEL_SNAPSHOT = None
        return
    with _MODEL_REFRESH:
        if _MODEL_SNAPSHOT and _MODEL_SNAPSHOT[0] == key and _MODEL_SNAPSHOT[1] > time.monotonic():
            return
        try:
            params = {'includeHidden': False, 'limit': 100}
            (page, error), (settings, _) = codex_native.rpc_batch(
                binary, [('model/list', params), ('config/read', {'includeLayers': False})], timeout=4)
            if error or not isinstance(page, dict):
                raise ValueError('model/list unavailable')
            rows = list(page.get('data') or [])
            for _ in range(3):
                if not page.get('nextCursor'):
                    break
                page = codex_native.rpc_call(binary, 'model/list', {**params, 'cursor': page['nextCursor']}, timeout=2)
                rows.extend(page.get('data') or [])
            result = _codex_catalog(rows, (settings or {}).get('config') or {})
            if page.get('nextCursor') or len(result) == 1:
                raise ValueError('incomplete model/list')
        except (OSError, TypeError, ValueError, RuntimeError, AttributeError, codex_native.CodexRpcError):
            _MODEL_SNAPSHOT = (key, time.monotonic() + 60, None)
            return
        _MODEL_SNAPSHOT = (key, time.monotonic() + 1800, result)


def models():
    snapshot = _MODEL_SNAPSHOT
    if snapshot and snapshot[0][0] == HOME and snapshot[2]:
        return snapshot[2]
    try:
        data = json.loads((HOME / '.codex/models_cache.json').read_text())
        return _codex_catalog(data.get('models') or [], _codex_local_config())
    except (OSError, ValueError, TypeError, AttributeError):
        return [{'id': 'default', 'name': 'Codex 默认', 'provider': 'codex'}]


def _extension_binary(path):
    return any(part.lower().startswith('openai.chatgpt-') for part in path.parts)


def codex_binary():
    """Find the standalone CLI even for bridge services with a minimal PATH."""
    if sys.platform == 'win32':
        from windows_cli import binary
        result = binary('codex', HOME)
        if result:
            return result
        raise codex_native.CodexRpcError('请在当前 Windows 账号安装独立的 Codex CLI。')
    for folder in [*os.get_exec_path(), HOME / '.local/bin']:
        candidate = Path(folder) / 'codex'
        if not candidate.is_absolute() or not candidate.is_file() or not os.access(candidate, os.X_OK):
            continue
        try:
            if not _extension_binary(candidate) and not _extension_binary(candidate.resolve(strict=True)):
                return str(candidate)
        except (OSError, RuntimeError):
            continue
    raise codex_native.CodexRpcError('未找到独立的 Codex CLI，请在服务器安装 codex 并加入 PATH 或 ~/.local/bin')


GEMINI_CLI_STORE = 'antigravity-cli'
# Listed with every Gemini thread. Bump it when Gemini history ids or contents change shape:
# the page then replaces its saved copies instead of mixing them with the new ones.
MESSAGE_HISTORY_REV = 100  # Message times and sender metadata change the cached presentation.
GEMINI_HISTORY_REV = 6


_GEMINI_FIRST_PROMPT_CACHE = {}  # str(path) -> ((ino, size, mtime_ns), title_or_none)


def _gemini_first_prompt(transcript):
    """First line of a conversation's first prompt, the way Claude sessions are titled."""
    key = str(transcript)
    try:
        st = transcript.stat()
        sig = (st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        _GEMINI_FIRST_PROMPT_CACHE.pop(key, None)
        return None
    cached = _GEMINI_FIRST_PROMPT_CACHE.get(key)
    if cached is not None and cached[0] == sig:
        return cached[1]
    result = None
    try:
        with transcript.open(encoding='utf-8', errors='replace') as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get('type') == 'USER_INPUT':
                    text = extract_antigravity_user_text(row.get('content'))
                    result = text.splitlines()[0][:100] if text else None
                    break
    except OSError:
        return None
    if len(_GEMINI_FIRST_PROMPT_CACHE) > 2048:
        _GEMINI_FIRST_PROMPT_CACHE.clear()
    _GEMINI_FIRST_PROMPT_CACHE[key] = (sig, result)
    return result


def gemini_discover(home=None):
    found = {}
    aliases = {}
    # Desktop and CLI share IDs, but have separate on-disk stores. The agy CLI the bridge
    # runs can only resume its own store's conversations ("trajectory not found" otherwise).
    for directory in ['antigravity', GEMINI_CLI_STORE]:
        base = (Path(home) if home is not None else HOME) / '.gemini' / directory
        path = base / 'conversation_summaries.db'
        if not path.exists():
            continue
        try:
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
                db.row_factory = sqlite3.Row
                for row in db.execute('SELECT * FROM conversation_summaries'):
                    if row['parent_conversation_id'] or row['nesting_depth']:
                        continue
                    native = base / 'conversations' / (row['conversation_id'] + '.db')
                    if not native.exists():
                        continue
                    roots = [project_root(url2pathname(urlsplit(uri).path)) for uri in json.loads(row['workspace_uris'])]
                    cwd = next((root for root in roots if root), None)
                    if not cwd:
                        continue
                    updated = timestamp(row['last_modified_time'])
                    # Ignore the editor's mirrored summary for a shared CLI file, but
                    # retain its latest activity so the web cannot race an editor turn.
                    if directory != GEMINI_CLI_STORE and gemini_links.alias_target(native):
                        aliases[row['conversation_id']] = (updated, row['status'])
                        continue
                    desktop = directory != GEMINI_CLI_STORE
                    transcript = base / 'brain' / row['conversation_id'] / '.system_generated' / 'logs' / 'transcript.jsonl'
                    try:
                        if transcript.is_file():
                            updated = max(updated, transcript.stat().st_mtime)
                    except OSError:
                        pass
                    # The desktop app or a terminal agy that went away can leave a conversation marked running. agy
                    # writes the transcript at every step: inside a live turn on 217 and 218 it was silent for up to
                    # 48 minutes, or longer only while the desktop app waited for the user to allow a command.
                    running = (row['status'] in ('CASCADE_RUN_STATUS_RUNNING', 'CASCADE_RUN_STATUS_PENDING')
                               and time.time() - updated < CODEX_TURN_SILENCE_LIMIT)
                    value = {'id': str(uuid.uuid5(uuid.NAMESPACE_URL, 'gemini-desktop:' + row['conversation_id'])) if desktop else row['conversation_id'], 'native_id': row['conversation_id'], 'provider': 'gemini',
                             'cwd': cwd, 'title': row['title'] or _gemini_first_prompt(transcript) or 'Gemini 会话', 'updated_at': updated,
                             'model': 'default', 'resumable': not desktop, 'native_path': str(native), 'archived': False,
                             'native_last_message_at': max(last_transcript_message(transcript, 'gemini'),
                                                           timestamp(row['last_user_input_time']) if 'last_user_input_time' in row.keys() else 0),
                             'gemini_origin': gemini_links.origin(native, row['source'] if 'source' in row.keys() else ''),
                             'desktop_only': desktop, 'native_store': 'desktop' if desktop else 'cli',
                             'external_active': running}
                    alias = aliases.get(value['id'])
                    if alias and alias[0] >= timestamp(row['last_modified_time']):
                        value['updated_at'] = max(updated, alias[0])
                        value['external_active'] = running or (
                            alias[1] in ('CASCADE_RUN_STATUS_RUNNING', 'CASCADE_RUN_STATUS_PENDING')
                            and time.time() - value['updated_at'] < CODEX_TURN_SILENCE_LIMIT)
                    previous = found.get(value['id'])
                    if previous is None or previous['updated_at'] < value['updated_at']:
                        found[value['id']] = value
        except (OSError, ValueError, sqlite3.Error):
            continue
    return list(found.values())


def _gemini_indexed_records(item):
    """Each turn's text from Antigravity's search index: no tool calls, and only the reply that ends the turn."""
    path = Path(item['native_path']).parent.parent / 'conversation_summaries.db'
    records = []
    if not path.exists():
        return records
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
        rows = db.execute('SELECT user_body,agent_body,user_step_byte_offsets,agent_step_byte_offsets FROM conversations_fts WHERE conversation_id=? ORDER BY CAST(chunk_index AS INTEGER)', (item['native_id'],))
        for user, assistant, user_offsets, assistant_offsets in rows:
            for role, body, offsets in [('user', user, user_offsets), ('assistant', assistant, assistant_offsets)]:
                raw = (body or '').encode('utf-8')
                positions = json.loads(offsets or '[]')
                for index, (step, start) in enumerate(positions):
                    end = positions[index + 1][1] if index + 1 < len(positions) else len(raw)
                    text = raw[start:end].decode('utf-8').strip()
                    if text:
                        records.append({'id': item['id'] + ':step:' + str(step), 'role': role, 'text': text[:30000], 'phase': 'final_answer' if role == 'assistant' else None, '_step': step})
    return records


_GEMINI_TRANSCRIPT_CACHE = OrderedDict()  # (item_id, str(path)) -> (sig, records, first)
_GEMINI_TRANSCRIPT_CACHE_LOCK = threading.Lock()
_GEMINI_TRANSCRIPT_CACHE_LIMIT = 128


def _gemini_transcript_records(item, transcript):
    """Every row of the live transcript.jsonl in file order, and the first step it holds (None when empty)."""
    cache_key = (item['id'], str(transcript))
    try:
        st = transcript.stat()
        sig = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        with _GEMINI_TRANSCRIPT_CACHE_LOCK:
            _GEMINI_TRANSCRIPT_CACHE.pop(cache_key, None)
        return [], None
    with _GEMINI_TRANSCRIPT_CACHE_LOCK:
        cached = _GEMINI_TRANSCRIPT_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig:
            _GEMINI_TRANSCRIPT_CACHE.move_to_end(cache_key)
            return [dict(r) for r in cached[1]], cached[2]
    try:
        with transcript.open(encoding='utf-8', errors='replace') as handle:
            lines = list(enumerate(handle))
    except OSError:
        return [], None
    records = sorted(_parse_antigravity_lines(lines, item['id'], transcript), key=lambda r: r['_order'])
    # Only the last reply of a turn ends it; the ones before it are notes between steps. An error that
    # more work follows was retried (agy logs each failed API attempt), so it is a plain note. A notice
    # wakes Gemini up as a prompt does, so the reply to it ends the notice's part, not the turn before.
    last, errors = None, []
    for rec in records:
        if rec['role'] == 'user' or rec.get('_notice'):
            last, errors = None, []
        elif rec['role'] == 'system' and rec.get('phase') == 'turn_failed':
            errors.append(rec)
        elif rec['role'] in ('assistant', 'command'):
            for error in errors:
                error['phase'] = None
            errors = []
            if rec['role'] == 'assistant':
                if last is not None and last['phase'] == 'final_answer':
                    last['phase'] = 'commentary'
                last = rec
    first = None
    for _, text in lines:
        try:
            first = json.loads(text).get('step_index')
        except (ValueError, AttributeError):
            continue
        if first is not None:
            break
    with _GEMINI_TRANSCRIPT_CACHE_LOCK:
        _GEMINI_TRANSCRIPT_CACHE[cache_key] = (sig, records, first)
        _GEMINI_TRANSCRIPT_CACHE.move_to_end(cache_key)
        while len(_GEMINI_TRANSCRIPT_CACHE) > _GEMINI_TRANSCRIPT_CACHE_LIMIT:
            _GEMINI_TRANSCRIPT_CACHE.popitem(last=False)
    return [dict(r) for r in records], first


HANDOFF_SEPARATOR = '\n\n---\n新消息：\n'


def _visible_prompt(message):
    """A handoff prompt carries a long note for the agent before what the user typed: show the typed part."""
    text = message.get('text') or ''
    if message.get('role') == 'user' and text.startswith('【接续说明】') and HANDOFF_SEPARATOR in text:
        return {**message, 'text': text.rsplit(HANDOFF_SEPARATOR, 1)[1], 'prompt': message.get('prompt') or text}
    return message


def _drop_joined_finals(messages):
    """Before 2026-12-06 a web turn with several replies also saved agy's response, which joins them all,
    as one more reply. Drop that copy and let the turn end on its last reply."""
    messages = list(messages)
    for final in [m for m in messages if m['role'] == 'assistant' and m['id'].endswith(':final')]:
        job = final['id'][:-len(':final')]
        replies = [i for i, m in enumerate(messages) if m is not final and m['role'] == 'assistant' and m['id'].startswith(job + ':')]
        if replies and '\n'.join(messages[i]['text'].strip() for i in replies).strip() == final['text'].strip():
            messages[replies[-1]] = {**messages[replies[-1]], 'phase': 'final_answer'}
            messages.remove(final)
    return messages


def _split_turns(messages):
    """Messages before the first prompt, and the turns: each one a prompt and what follows it."""
    head, turns = [], []
    for message in messages:
        if message['role'] == 'user':
            turns.append([message])
        elif turns:
            turns[-1].append(message)
        else:
            head.append(message)
    return head, turns


def _turn_ran(turn):
    return any(message['role'] in ('assistant', 'command') for message in turn[1:])


def _turn_ended(turn):
    """The bridge closes each web turn it ran with a note: completed, stopped or failed."""
    return any(message['role'] == 'system' and str(message.get('phase') or '').startswith('turn_') for message in turn[1:])


BARE_ROW = re.compile(r'▶ (\w+)')


def _fill_bare_rows(own, turn):
    """A web turn the bridge saved before 2026-12-06 has its tool steps by name only ("▶ run_command") and
    agy's notices as slots. When its steps line up with those of the transcript turn it pairs with (same
    number, and the same tool wherever a row has only a name), they take the transcript's text and keep
    their ids. Rows with content are left as they are; so is every row of a turn that does not line up."""
    steps = [m for m in own if m['role'] == 'command' or ':ask:' in m['id']]
    tools = [m for m in turn if m.get('_tool')]
    bare = [BARE_ROW.fullmatch(m.get('text') or '') if m['role'] == 'command' else None for m in steps]
    # agy streamed some steps, such as ask_question, as "unknown".
    lined_up = len(steps) == len(tools) and all(
        match is None or match.group(1) in ('unknown', tool['_tool']) for match, tool in zip(bare, tools))
    filled = {step['id']: {'id': step['id'], 'role': tool['role'], 'phase': tool['phase'], 'text': tool['text']}
              for step, match, tool in zip(steps, bare, tools) if match and lined_up}
    slots, notices = [m for m in own if m.get('_slot')], [m for m in turn if m.get('_notice')]
    if len(slots) == len(notices):
        filled.update((slot['id'], {'id': slot['id'], 'role': 'system', 'phase': None, 'text': note['text']})
                      for slot, note in zip(slots, notices))
    return [filled.get(m['id'], m) for m in own] if filled else own


def _merge_bridge_turns(records, own, desktop_only=False):
    """Put the bridge's copy of each web-run turn (it has the command output) in place of that turn as
    read from Antigravity.

    Turns pair one by one from the newest back, so terminal turns between web turns stay where they are
    and a repeated short prompt like "继续" pairs with its latest occurrence. agy records a prompt before
    answering, so a web turn with no reply pairs too: while it runs, with the newest transcript turn; once
    it failed or was stopped, only with a transcript turn that has no reply either (never with an earlier
    answered turn of the same prompt). One with nothing to pair with stays next to the web turns around
    it, and is left out of a desktop-app session, which the web cannot run at all.
    """
    head, turns = _split_turns(records)
    own_head, own_turns = _split_turns(own)
    keys = [_prompt_key(turn[0].get('prompt') or turn[0]['text']) for turn in turns]
    match, limit = [None] * len(own_turns), len(turns)
    for index in range(len(own_turns) - 1, -1, -1):
        turn = own_turns[index]
        ran, ended = _turn_ran(turn), _turn_ended(turn)
        key = _prompt_key(turn[0].get('prompt') or turn[0]['text'])
        def fits(i):
            if keys[i] != key:
                return False
            if ran:
                return True
            return i == len(turns) - 1 if not ended else not _turn_ran(turns[i])
        found = next((i for i in range(limit - 1, -1, -1) if fits(i)), None)
        if found is not None:
            match[index] = limit = found
    before, after, tail = defaultdict(list), defaultdict(list), []
    for index, turn in enumerate(own_turns):
        if match[index] is not None:
            continue
        later = next((match[n] for n in range(index + 1, len(own_turns)) if match[n] is not None), None)
        earlier = next((match[n] for n in range(index - 1, -1, -1) if match[n] is not None), None)
        if later is not None:
            before[later].append(turn)
        elif earlier is not None:
            after[earlier].append(turn)
        elif not (desktop_only and not _turn_ran(turn)):
            tail.append(turn)
    replaced = {found: _fill_bare_rows(own_turns[index], turns[found]) for index, found in enumerate(match) if found is not None}
    merged = list(head)
    for index, turn in enumerate(turns):
        for extra in before[index]:
            merged += extra
        merged += replaced.get(index, turn)
        for extra in after[index]:
            merged += extra
    for extra in tail:
        merged += extra
    return merged + own_head


def _prompt_key(text):
    """Copies of one prompt differ in whitespace, zero-width spaces and where a long one was cut."""
    return re.sub(r'[\s\u200b-\u200d\ufeff]+', '', text or '')[:2000]


def gemini_history(item):
    # The transcript also has the tool calls and the notes between them, so it is the source from
    # its first step on; the search index only fills in steps from before the transcript began.
    transcript = antigravity_transcript_path(item)
    live, first = _gemini_transcript_records(item, transcript) if transcript is not None and transcript.is_file() else ([], None)
    imported, imported_first = [], None
    if transcript is not None:
        archive = transcript.parent.parent.parent / '.workanywhere-import' / 'transcript.jsonl'
        if archive.is_file():
            imported, imported_first = _gemini_transcript_records({**item, 'id': item['id'] + ':import'}, archive)
            imported = [r for r in imported if first is None or r['_step'] < first]
    starts = [i for i in (first, imported_first) if i is not None]
    earliest = min(starts) if starts else None
    earlier = [] if earliest == 0 else sorted((r for r in _gemini_indexed_records(item) if earliest is None or r['_step'] < earliest),
                                              key=lambda r: r['_step'])
    records = [_visible_prompt(r) for r in earlier + imported + live]
    # Before 2026-12-06 the bridge saved agy's prompt and notice steps as commands too: the prompt is left
    # out, a notice is a slot for _fill_bare_rows. Gemini's progress bookkeeping is left out as in the transcript.
    dropped = ('▶ user_input',) + tuple('▶ ' + name for name in GEMINI_HIDDEN_TOOLS)
    slot = lambda m: {'id': m['id'], 'role': 'system', 'phase': None, 'text': '', '_slot': True}
    own = _drop_joined_finals([slot(m) if m['role'] == 'command' and m.get('text') == '▶ system_message' else _visible_prompt(m)
                               for m in item.get('messages', []) if not (m['role'] == 'command' and m.get('text') in dropped)])
    merged = _merge_bridge_turns(records, own, bool(item.get('desktop_only')))
    return visible_messages([{k: v for k, v in m.items() if not k.startswith('_')} for m in merged if not m.get('_slot')])


def visible_messages(messages):
    """Messages as the page shows them: a handoff prompt as what the user typed, without the agent's copy."""
    return [{k: v for k, v in m.items() if k != 'prompt'} if 'prompt' in m else m for m in map(_visible_prompt, messages)]


def gemini_pending_question(native_id):
    """The question Gemini asked in the current turn of a CLI conversation, as a page message, or None.
    agy streams ask_question as step_type 'unknown' with neither name nor arguments; the transcript has them."""
    transcript = HOME / '.gemini' / GEMINI_CLI_STORE / 'brain' / str(native_id) / '.system_generated' / 'logs' / 'transcript.jsonl'
    try:
        with transcript.open(encoding='utf-8', errors='replace') as handle:
            lines = list(enumerate(handle))
    except OSError:
        return None
    for line, text in reversed(lines):
        try:
            row = json.loads(text)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if row.get('type') == 'USER_INPUT':
            return None
        if row.get('type') != 'PLANNER_RESPONSE' or '"ask_question"' not in text:
            continue
        questions = [r for r in _parse_antigravity_lines([(line, text)], str(native_id), transcript)
                     if ':tool:' in r['id'] and r['role'] == 'assistant']
        if questions:
            return {k: v for k, v in questions[-1].items() if not k.startswith('_')}
    return None


def _sqlite_stamp(dbpath):
    stamps = []
    for candidate in (dbpath, Path(str(dbpath) + '-wal')):
        try:
            st = candidate.stat()
            stamps.append((st.st_mtime_ns, st.st_size))
        except OSError:
            stamps.append(None)
    return tuple(stamps)


def _read_new_complete_lines(path, state):
    """Tail complete newline-terminated lines from a growing JSONL file without re-parsing old bytes."""
    try:
        stat = path.stat()
    except OSError:
        return [], False
    sig = (stat.st_dev, stat.st_ino)
    if not state.get('initialized'):
        line_count = 0
        offset = 0
        try:
            remaining = stat.st_size
            pos = 0
            with path.open('rb') as handle:
                while remaining > 0:
                    chunk = handle.read(min(65536, remaining))
                    if not chunk:
                        break
                    nl = chunk.rfind(b'\n')
                    if nl >= 0:
                        offset = pos + nl + 1
                    line_count += chunk.count(b'\n')
                    pos += len(chunk)
                    remaining -= len(chunk)
        except OSError:
            pass
        state.update(initialized=True, sig=sig, offset=offset, line_count=line_count)
        return [], False
    if state.get('sig') != sig or stat.st_size < state.get('offset', 0):
        # File was replaced or truncated; reset baseline and let client refresh history.
        state.clear()
        _read_new_complete_lines(path, state)
        return [], True
    if stat.st_size == state.get('offset', 0):
        return [], False
    lines = []
    start_line = state.get('line_count', 0)
    try:
        with path.open('rb') as handle:
            handle.seek(state['offset'])
            raw = handle.read(stat.st_size - state['offset'])
    except OSError:
        return [], False
    last_nl = raw.rfind(b'\n')
    if last_nl < 0:
        return [], False
    complete = raw[:last_nl + 1]
    state['offset'] += len(complete)
    for offset_idx, raw_line in enumerate(complete.splitlines()):
        lines.append((start_line + offset_idx, raw_line.decode('utf-8', errors='replace')))
    state['line_count'] = start_line + len(lines)
    return lines, False


def _parse_claude_tail_lines(lines):
    messages = []
    for _, line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get('isSidechain') or row.get('isMeta') or not row.get('uuid'):
            continue
        queued = claude_queued_prompt(row)
        if queued:
            messages.append({'id': queued[0], 'role': 'user', 'text': queued[1], 'phase': None, **message_time(row.get('timestamp'))})
            continue
        role = row.get('type')
        if role not in ('user', 'assistant'):
            continue
        content = (row.get('message') or {}).get('content')
        text = claude_text(row)[:30000]
        note = claude_notice(row, text) if role == 'user' else None
        has_image = role == 'user' and isinstance(content, list) and any(
            isinstance(part, dict) and part.get('type') == 'image' for part in content)
        if (text or has_image) and note != '':
            phase = ('final_answer' if (row.get('message') or {}).get('stop_reason') == 'end_turn' else 'commentary') if role == 'assistant' else None
            messages.append({'id': row['uuid'], 'role': 'system' if note else role, 'text': note or text, 'phase': phase, **message_time(row.get('timestamp'))})
        if role == 'assistant' and isinstance(content, list):
            for idx, part in enumerate(content):
                if isinstance(part, dict) and part.get('type') == 'tool_use':
                    tid = part.get('id') or str(idx)
                    messages.append({'id': 'tool:' + tid, 'role': 'command',
                                     'text': format_tool_summary(part.get('name'), part.get('input')), 'phase': 'command', **message_time(row.get('timestamp'))})
    return messages


def _parse_codex_tail_lines(lines, session_id, questions=None, commands=None, *, state=None):
    commands = commands or _CodexCommands()
    questions = questions if questions is not None else question_replies.QuestionReplies()
    # A poll can end between the image prompt and its UserMessage receipt.
    # Carry just the caption forward, never the embedded image bytes.
    image_prompt = state.pop('pending_image', None) if state is not None else None
    messages = [image_prompt] if image_prompt else []
    last_reply = state.pop('last_reply', None) if state is not None else None
    seen_user_texts = set()
    for line_idx, line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        start = len(messages)
        payload = row.get('payload') or {}
        typ = payload.get('type')
        if _codex_reply_boundary(row.get('type'), payload):
            last_reply = None
        command = commands.observe(row.get('type'), payload)
        if command:
            messages.append(command)
        msg_id = f'{session_id}:line:{line_idx}'
        rtype = row.get('type')
        if rtype == 'response_item': questions.observe(payload)
        if rtype == 'event_msg' and typ == 'user_message':
            text = codex_user_text(payload.get('message') or '', questions)[:30000]
            receipt = attachment_message_id(payload.get('client_id'))
            if text or receipt:
                if messages and messages[-1] is image_prompt and image_prompt['text'] == text:
                    messages.pop()
                seen_user_texts.add(text)
                messages.append({'id': receipt or msg_id, 'role': 'user', 'text': text, 'phase': None})
        elif rtype == 'response_item' and typ in ('message', 'agent_message'):
            role = payload.get('role') or ('assistant' if typ == 'agent_message' else '')
            text = (codex_user_text(payload.get('content'), questions) if role == 'user' else codex_answer(text_parts(payload.get('content'))))[:30000]
            note = codex_subagent_note(text) if typ == 'agent_message' else None
            if note:
                messages.append({'id': msg_id, 'role': 'system', 'text': note, 'phase': None})
            elif role == 'user' and text:
                image = _codex_has_image(payload.get('content'))
                if not image and text in seen_user_texts:
                    continue
                messages.append({'id': msg_id, 'role': 'user', 'text': text, 'phase': None})
                if image:
                    image_prompt = messages[-1]
                else:
                    seen_user_texts.add(text)
            elif role == 'assistant' and text:
                messages.append({'id': msg_id, 'role': 'assistant', 'text': text,
                                 'phase': payload.get('phase')})
                last_reply = messages[-1]
        elif rtype == 'compacted':
            last_reply = None
            _codex_compacted(messages, msg_id, payload)
        elif rtype == 'event_msg' and typ == 'item_completed':
            done = payload.get('item') or {}
            if done.get('type') == 'UserMessage':
                image_prompt = None
            codex_completed_user(done, messages, questions, row.get('timestamp'))
        elif rtype == 'event_msg' and typ == 'task_complete':
            _codex_complete(messages, msg_id, payload, last_reply)
            last_reply = None
        stamp_messages(messages[start:], row.get('timestamp'))
    if state is not None and last_reply:
        # The receipt may arrive on a later poll. Do not retain a mutable
        # reference to an already emitted message.
        state['last_reply'] = {'text': last_reply['text']}
    if state is not None and messages and messages[-1] is image_prompt:
        state['pending_image'] = messages.pop()
    for message in messages:
        if message['role'] == 'assistant' and not message.get('phase'):
            message['phase'] = 'final_answer'
    return question_replies.annotate(messages)


def tail_native(item, state):
    """Incrementally poll a watched native session for newly appended output.

    Returns (new_messages, needs_full_refresh). Runs without holding bridge LOCK.
    """
    provider = item.get('provider')
    if provider == 'claude':
        native_path = item.get('native_path')
        if not native_path:
            return [], False
        path = Path(native_path)
        if not path.is_file():
            return [], False
        lines, reset = _read_new_complete_lines(path, state)
        if reset:
            return [], True
        return (_parse_claude_tail_lines(lines) if lines else []), False

    if provider == 'codex':
        native_path = item.get('native_path')
        if native_path:
            path = Path(native_path)
            if path.is_file():
                initial = not state.get('initialized')
                lines, reset = _read_new_complete_lines(path, state)
                if initial or reset:
                    # The browser can subscribe after a shell call but before its result.
                    # Seed only a bounded suffix, without replaying it to the browser.
                    commands = state['commands'] = _CodexCommands()
                    end = state.get('offset', 0)
                    try:
                        with path.open('rb') as stream:
                            stream.seek(max(0, end - 262144))
                            raw_lines = stream.read(min(end, 262144)).splitlines()
                    except OSError:
                        raw_lines = []
                    for raw in raw_lines:
                            try:
                                row = json.loads(raw)
                            except (ValueError, UnicodeError):
                                continue
                            if isinstance(row, dict) and isinstance(row.get('payload'), dict):
                                commands.observe(row.get('type'), row['payload'])
                if reset:
                    state.pop('question_calls', None)
                    return [], True
                questions = state.setdefault('question_calls', question_replies.QuestionReplies())
                if not state.get('question_seeded') and any(question_replies.OPEN in line for _, line in lines):
                    prior = question_replies.from_rollout(path, before=lines[0][0])
                    prior.calls.update(questions.calls)
                    questions = state['question_calls'] = prior
                    state['question_seeded'] = True
                if not lines:
                    return [], False
                commands = state.setdefault('commands', _CodexCommands())
                return _parse_codex_tail_lines(lines, item.get('native_id') or item['id'], questions, commands, state=state), False
        dbpath = HOME / '.codex/thread_history_1.sqlite'
        if not dbpath.is_file():
            return [], False
        stamp = _sqlite_stamp(dbpath)
        # SQLite can commit within the same filesystem timestamp quantum without
        # changing file size. Query the indexed ordinal instead of treating a
        # matching stat as proof that this thread has no new native items.
        try:
            with closing(sqlite3.connect(dbpath.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
                if 'question_calls' not in state:
                    state['question_calls'] = question_replies.from_items(db, item.get('native_id') or item['id'])
                if not state.get('initialized'):
                    row = db.execute('SELECT COALESCE(MAX(rollout_ordinal), -1) FROM thread_items WHERE thread_id=?',
                                     (item.get('native_id') or item['id'],)).fetchone()
                    state.update(initialized=True, stamp=stamp, last_ordinal=row[0] if row else -1)
                    return [], False
                state['stamp'] = stamp
                last_ord = state.get('last_ordinal', -1)
                new_msgs = []
                for turn, ordinal, raw in db.execute(
                    'SELECT turn_id, rollout_ordinal, item_json FROM thread_items WHERE thread_id=? AND rollout_ordinal>? ORDER BY rollout_ordinal',
                    (item.get('native_id') or item['id'], last_ord),
                ):
                    state['last_ordinal'] = max(state['last_ordinal'], ordinal)
                    row = json.loads(raw)
                    state['question_calls'].observe(row)
                    typ = row.get('type')
                    if typ == 'userMessage':
                        text = codex_user_text(row.get('content'), state['question_calls'])
                        receipt = attachment_message_id(row.get('clientId'))
                        if text or receipt:
                            new_msgs.append({'id': receipt or turn + ':' + row['id'], 'role': 'user', 'text': text[:30000], 'phase': None})
                    elif typ == 'agentMessage':
                        text = row.get('text') or ''
                        if text:
                            new_msgs.append({'id': turn + ':' + row['id'], 'role': 'assistant', 'text': text[:30000], 'phase': row.get('phase') or 'final_answer'})
                    elif typ == 'contextCompaction':
                        new_msgs.append({'id': turn + ':' + row['id'], 'role': 'system', 'text': '已压缩上下文', 'phase': None})
                    elif typ in ('commandExecution', 'fileChange'):
                        text = codex_command(row)
                        if text and row.get('id'):
                            new_msgs.append({'id': 'cmd:' + row['id'], 'role': 'command', 'text': text, 'phase': 'command'})
                return question_replies.annotate(new_msgs), False
        except (OSError, ValueError, sqlite3.Error):
            return [], False

    if provider == 'gemini':
        transcript = antigravity_transcript_path(item)
        if transcript is not None and transcript.is_file():
            lines, reset = _read_new_complete_lines(transcript, state)
            if reset:
                return [], True
            if not lines:
                return [], False
            tasks_map = state.setdefault('tasks', {})
            records = _parse_antigravity_lines(lines, item['id'], transcript, tasks_map)
            if len(tasks_map) > 256:
                for old_k in list(tasks_map)[:-256]:
                    tasks_map.pop(old_k, None)
            return [{k: v for k, v in rec.items() if not k.startswith('_')} for rec in records], False
        native_path = item.get('native_path')
        if not native_path:
            return [], False
        dbpath = Path(native_path).parent.parent / 'conversation_summaries.db'
        if not dbpath.is_file():
            return [], False
        stamp = _sqlite_stamp(dbpath)
        if not state.get('initialized'):
            state.update(initialized=True, stamp=stamp)
            return [], False
        if state.get('stamp') != stamp:
            state['stamp'] = stamp
            return [], True
    return [], False
