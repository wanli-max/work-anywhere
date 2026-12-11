"""Whether a finished session still needs its user, judged by hop-base's jev model.

The session listing only reads what is known and queues the rest; one background thread reads each queued session's
latest turn from its machine's bridge and asks jev, so listing never waits for either. Judgements are kept per bridge
and session; 完成 is kept per login, machine and session, for the turn it was given on (its rev).
"""

import hashlib
import json
import os
import queue
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

MODEL = "jev-1.14.0"
INSTRUCTIONS = "这一轮助手回复结束时处于哪种状态？"
CRITERIA = {"question": "在问用户问题，或请用户在几个方案里选择",
            "confirm": "等用户确认后才执行某个操作（部署、删除、发布等）",
            "blocked": "报告失败、出错或卡住，需要用户处理",
            "unfinished": "说明还有没做完的工作需要用户决定或提供信息",
            "done": "任务已完成并汇报结果，最多附带可选建议"}
KINDS = tuple(CRITERIA)
NEEDS_USER = frozenset(KINDS) - {"done"}
TURN_ENDS = ("turn_completed", "turn_failed", "turn_interrupted")
USER_CHARS, REPLY_CHARS = 2000, 4000
WINDOW = 7 * 86400  # only sessions active this recently are judged
KEEP = 30 * 86400  # judgements older than this are dropped
RETRY_AFTER = 600
QUEUE_LIMIT = 200
MAX_DONE = 2000
MAX_PAGES = 5
THREAD_ID = re.compile(r"[0-9a-f-]{36}")


class JudgeError(Exception):
    pass


def load_config(path):
    """{base_url, api_key, model} from the judge config, or None (the feature is off) when it is missing or bad."""
    try:
        config = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(config, dict):
        return None
    base_url, api_key, model = config.get("base_url"), config.get("api_key"), config.get("model")
    if not isinstance(base_url, str) or not base_url or not isinstance(api_key, str) or not api_key:
        return None
    return {"base_url": base_url, "api_key": api_key, "model": model if isinstance(model, str) and model else MODEL}


class JudgeClient:
    def __init__(self, base_url, api_key, model=MODEL, timeout=30):
        self.url = base_url.rstrip("/") + "/v1/systemone"
        self.api_key, self.model, self.timeout = api_key, model, timeout

    def body(self, last_user, final_reply):
        # jev accepts model, state and questions only.
        return {"model": self.model,
                "state": {"last_user_message": last_user, "assistant_final_reply": final_reply},
                "questions": {"kind": {"type": "choice", "instructions": INSTRUCTIONS, "criteria": dict(CRITERIA)}}}

    def judge(self, last_user, final_reply):
        """(kind, probabilities); JudgeError when jev cannot answer. Errors never carry the key."""
        request = urllib.request.Request(
            self.url, data=json.dumps(self.body(last_user, final_reply), ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": "Bearer " + self.api_key, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                data = json.loads(response.read())
        except urllib.error.HTTPError as exc:
            raise JudgeError(f"jev HTTP {exc.code}") from None
        except (OSError, ValueError) as exc:
            raise JudgeError("jev unreachable: " + type(exc).__name__) from None
        answer = data.get("answers") if isinstance(data, dict) else None
        answer = answer.get("kind") if isinstance(answer, dict) else None
        kind = answer.get("choice") if isinstance(answer, dict) else None
        if kind not in KINDS:
            raise JudgeError("jev gave no usable answer")
        probabilities = answer.get("probabilities")
        return kind, probabilities if isinstance(probabilities, dict) else {}


def message_text(message):
    text = message.get("text")
    return text.strip() if isinstance(text, str) else ""


def said_by_user(message):
    return isinstance(message, dict) and message.get("role") == "user" and bool(message_text(message))


def reply_text(message):
    """An assistant message as jev reads it: its text, then any question form it carries."""
    parts = [message_text(message)]
    questions = message.get("questions")
    for question in questions if isinstance(questions, list) else []:
        if not isinstance(question, dict):
            continue
        title = question.get("question") or question.get("title")
        options = question.get("options") if isinstance(question.get("options"), list) else []
        labels = [o if isinstance(o, str) else o.get("label") for o in options if isinstance(o, (str, dict))]
        parts += [title if isinstance(title, str) else "", " / ".join(label for label in labels if isinstance(label, str))]
    return "\n".join(part.strip() for part in parts if part and part.strip())


def turn_inputs(messages):
    """What jev reads about a session's latest turn, from the bridge's /threads/<id> messages.

    {"user", "reply"}: the last message the user wrote and the assistant's last reply after it, final_answer
    preferred. {"kind", "turn", "user"}: the turn's own end decides — a failure needs the user, a stop was the
    user's own doing; turn is the end message's id, so each such turn is told apart. None: no reply to judge.
    """
    messages = [m for m in messages if isinstance(m, dict)] if isinstance(messages, list) else []
    last_user = max((i for i, m in enumerate(messages) if said_by_user(m)), default=-1)
    user_text = message_text(messages[last_user])[:USER_CHARS] if last_user >= 0 else ""
    tail = messages[last_user + 1:]
    replies = [i for i, m in enumerate(tail) if m.get("role") == "assistant" and reply_text(m)]
    ends = [i for i, m in enumerate(tail) if m.get("role") == "system" and m.get("phase") in TURN_ENDS]
    if ends and (not replies or ends[-1] > replies[-1]):
        end = tail[ends[-1]]
        if end["phase"] != "turn_completed":
            return {"kind": "blocked" if end["phase"] == "turn_failed" else "done", "turn": str(end.get("id") or ""),
                    "user": user_text}
    if not replies:
        return None
    finals = [i for i in replies if tail[i].get("phase") == "final_answer"]
    return {"user": user_text, "reply": reply_text(tail[(finals or replies)[-1]])[-REPLY_CHARS:]}


def epoch(value):
    """Seconds since 1970 from a listing's updated_at (seconds, milliseconds or ISO 8601), else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            try:
                return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
            except ValueError:
                return None
    if not isinstance(value, (int, float)) or not 0 < value < float("inf"):
        return None
    return value / 1000 if value > 1e12 else float(value)


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


class JudgementStore:
    """The latest judgement of each bridge session, {rev, kind, at, updated}, in one file. updated is the listing's
    updated_at it was made for; kind None means the turn had no reply to judge."""

    def __init__(self, directory, clock=time.time):
        self.path = Path(directory) / "judgements.json"
        self.clock = clock
        self.lock = threading.Lock()
        try:
            records = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            records = {}
        self.records = {key: record for key, record in records.items() if self.fresh(record)} if isinstance(records, dict) else {}

    def fresh(self, record):
        at = record.get("at") if isinstance(record, dict) else None
        return isinstance(at, (int, float)) and self.clock() - at <= KEEP

    def get(self, key):
        with self.lock:
            record = self.records.get(key)
        return record if self.fresh(record) else None

    def put(self, key, record):
        with self.lock:
            self.records[key] = record
            self.records = {k: r for k, r in self.records.items() if self.fresh(r)}
            write_json(self.path, self.records)


class DoneStore:
    """完成, one JSON file per login: {"machine/session": rev}, the newest MAX_DONE kept."""

    def __init__(self, directory):
        self.directory = Path(directory)
        # The API is one process with many threads, so a process lock serialises read-modify-write.
        self.lock = threading.Lock()

    def path(self, user):
        return self.directory / (hashlib.sha256(user.encode("utf-8")).hexdigest()[:32] + ".json")

    def get(self, user):
        try:
            done = json.loads(self.path(user).read_text(encoding="utf-8"))["done"]
        except (OSError, ValueError, KeyError, TypeError):
            return {}
        return done if isinstance(done, dict) and all(isinstance(rev, str) for rev in done.values()) else {}

    def set(self, user, key, rev):
        with self.lock:
            done = self.get(user)
            done.pop(key, None)
            done[key] = rev
            done = dict(list(done.items())[-MAX_DONE:])
            write_json(self.path(user), {"done": done})
            return done


class Followups:
    """The judgements, the logins' 完成 and the one worker thread that judges queued sessions.

    fetch(machine, path) asks the machine's bridge and returns (status, body); judge has judge(user, reply).
    """

    def __init__(self, directory, judge, fetch, clock=time.time, start=True):
        self.judge, self.fetch, self.clock = judge, fetch, clock
        self.judgements = JudgementStore(directory, clock)
        self.done = DoneStore(Path(directory) / "done")
        self.queue = queue.Queue(QUEUE_LIMIT)
        self.lock = threading.Lock()
        self.pending = {}  # key -> the newest job for it; a key is queued once
        self.failed = {}  # key -> when it last failed
        self.stopping = False
        if start:
            threading.Thread(target=self.run, name="followup-judge", daemon=True).start()

    @classmethod
    def from_config(cls, config_path, directory, fetch):
        """Running Followups, or None when there is no usable judge config."""
        config = load_config(config_path)
        if config is None and Path(config_path).exists():
            print(f"followup: {config_path} is unreadable or incomplete; the judgement stays off", file=sys.stderr)
        return cls(directory, JudgeClient(**config), fetch) if config else None

    def annotate(self, user, machine, data):
        """Add followup {kind, rev} to the listed sessions that need the user, and queue those not judged yet."""
        now, done, candidates = self.clock(), self.done.get(user), []
        projects = data.get("projects") if isinstance(data, dict) else None
        for project in projects if isinstance(projects, list) else []:
            threads = project.get("threads") if isinstance(project, dict) else None
            for thread in threads if isinstance(threads, list) else []:
                if (not isinstance(thread, dict) or not isinstance(thread.get("id"), str)
                        or not THREAD_ID.fullmatch(thread["id"]) or not isinstance(thread.get("status"), dict)
                        or thread["status"].get("type") != "idle"):
                    continue
                key = machine["base"] + "/" + thread["id"]
                record = self.judgements.get(key)
                if record and record.get("updated") == thread.get("updated_at"):
                    if record.get("kind") in NEEDS_USER and done.get(machine["id"] + "/" + thread["id"]) != record.get("rev"):
                        thread["followup"] = {"kind": record["kind"], "rev": record["rev"]}
                    continue
                updated = epoch(thread.get("updated_at"))
                if updated is not None and now - updated <= WINDOW:
                    candidates.append((updated, key, thread))
        for _, key, thread in sorted(candidates, key=lambda candidate: -candidate[0]):
            self.enqueue({"key": key, "machine": machine, "thread": thread["id"], "updated": thread.get("updated_at")})

    def enqueue(self, job):
        with self.lock:
            if job["key"] in self.pending:
                self.pending[job["key"]] = job
                return
            failed = self.failed.get(job["key"])
            if failed is not None and self.clock() - failed < RETRY_AFTER:
                return
            try:
                self.queue.put_nowait(job["key"])
            except queue.Full:
                return  # the next listing queues it again
            self.pending[job["key"]] = job

    def mark_done(self, user, machine_id, thread_id, rev):
        return self.done.set(user, machine_id + "/" + thread_id, rev)

    def run(self):
        while not self.stopping:
            self.process(self.queue.get())

    def drain(self):
        """Judge everything queued, on this thread."""
        while True:
            try:
                key = self.queue.get_nowait()
            except queue.Empty:
                return
            self.process(key)

    def stop(self):
        self.stopping = True
        try:
            self.queue.put_nowait(None)
        except queue.Full:
            pass

    def process(self, key):
        with self.lock:
            job = self.pending.pop(key, None)
        if job is None:
            return
        try:
            self.judge_job(job)
        except Exception as exc:  # the worker must outlive any one session
            with self.lock:
                self.failed[key] = self.clock()
            print(f"followup: {job['thread']}: {type(exc).__name__}: {exc}"[:300], file=sys.stderr)
        else:
            with self.lock:
                self.failed.pop(key, None)

    def judge_job(self, job):
        key, record = job["key"], self.judgements.get(job["key"])
        if record and record.get("updated") == job["updated"]:
            return  # judged while this job waited
        inputs = turn_inputs(self.read_turn(job))
        if inputs is None:
            self.judgements.put(key, {"rev": None, "kind": None, "at": self.clock(), "updated": job["updated"]})
            return
        # rev names the turn by its content, so a timestamp that moves without a new turn (a rename) keeps 完成.
        rev = hashlib.sha256(json.dumps(inputs, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]
        if record and record.get("rev") == rev and record.get("kind") in KINDS:
            kind = record["kind"]
        else:
            kind = inputs.get("kind") or self.judge.judge(inputs["user"], inputs["reply"])[0]
        self.judgements.put(key, {"rev": rev, "kind": kind, "at": self.clock(), "updated": job["updated"]})

    def read_turn(self, job):
        """The session's latest messages, reading back a few pages until one the user wrote is among them."""
        messages, cursor = [], None
        for _ in range(MAX_PAGES):
            query = {"limit": 20, **({"cursor": cursor} if cursor else {})}
            code, data = self.fetch(job["machine"], "/threads/" + job["thread"] + "?" + urlencode(query))
            page = data.get("messages") if isinstance(data, dict) else None
            if code != 200 or not isinstance(page, list):
                raise JudgeError(f"bridge HTTP {code}")
            messages = page + messages
            cursor = data.get("next_cursor")
            if not cursor or any(said_by_user(m) for m in page):
                break
        return messages
