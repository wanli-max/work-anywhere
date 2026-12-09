"""Watch local Codex database revisions; publish metadata, never transcript text."""
import json
import queue
import sqlite3
import threading
import time


def codex_last_message_ms(db, thread_id):
    row = db.execute("SELECT created_at_ms FROM thread_items WHERE thread_id=? "
                     "AND item_type IN ('userMessage','agentMessage') AND created_at_ms>0 "
                     "ORDER BY rollout_ordinal DESC LIMIT 1", (thread_id,)).fetchone()
    return row[0] if row else 0


class ChangeMonitor:
    def __init__(self, home, thread_ids, jobs):
        self.home, self.thread_ids, self.jobs = home, thread_ids, jobs
        self.lock = threading.Lock()
        self.clients = {}
        self.stopped = threading.Event()
        self.worker = threading.Thread(target=self.run, daemon=True)
        self.worker.start()

    def close(self):
        self.stopped.set()
        self.worker.join(timeout=5)

    def subscribe(self, thread_id):
        inbox = queue.Queue(maxsize=1)
        with self.lock:
            self.clients[inbox] = thread_id
        return inbox

    def unsubscribe(self, inbox):
        with self.lock:
            self.clients.pop(inbox, None)

    @staticmethod
    def publish(inbox, changes):
        try:
            previous = inbox.get_nowait()
        except queue.Empty:
            previous = {}
        inbox.put_nowait({**previous, **changes})

    def run(self):
        history = state = None
        versions = None
        previous_turns, previous_meta, previous_jobs = None, None, None
        previous_messages = None
        message_stamps = {}
        while not self.stopped.wait(0.4):
            with self.lock:
                clients = list(self.clients.items())
            if not clients:
                continue
            try:
                if history is None:
                    history = sqlite3.connect(f"file:{self.home / 'thread_history_1.sqlite'}?mode=ro", uri=True, timeout=2)
                    state = sqlite3.connect(f"file:{self.home / 'state_5.sqlite'}?mode=ro", uri=True, timeout=2)
                ids = self.thread_ids()
                current_versions = (history.execute('PRAGMA data_version').fetchone()[0],
                                    state.execute('PRAGMA data_version').fetchone()[0], tuple(ids))
                watched = {tid for _, tid in clients if tid}
                projects_changed = False
                changed_threads = set()
                if versions != current_versions or not watched.issubset(message_stamps):
                    has_times = 'created_at_ms' in {r[1] for r in history.execute('PRAGMA table_info(thread_items)')}
                    messages = {tid: codex_last_message_ms(history, tid) for tid in ids} if has_times else {}
                    turns = {tid: history.execute(
                        'SELECT turn_id,status,completed_at FROM thread_turns WHERE thread_id=? ORDER BY rollout_ordinal DESC LIMIT 1',
                        (tid,)).fetchone() for tid in ids}
                    meta = state.execute('SELECT id,name,title,archived,project_id,cwd,model FROM threads WHERE archived=0 ORDER BY id').fetchall()
                    projects_changed = turns != previous_turns or meta != previous_meta or messages != previous_messages
                    previous_messages = messages
                    previous_turns, previous_meta = turns, meta
                    for tid in watched:
                        item = history.execute(
                            "SELECT item_id,updated_at_ordinal FROM thread_items WHERE thread_id=? "
                            "AND item_type IN ('userMessage','agentMessage','functionCallOutput') "
                            'ORDER BY updated_at_ordinal DESC,rollout_ordinal DESC LIMIT 1', (tid,)).fetchone()
                        stamp = (item, turns.get(tid))
                        if message_stamps.get(tid) != stamp:
                            changed_threads.add(tid)
                        message_stamps[tid] = stamp
                    message_stamps = {tid: value for tid, value in message_stamps.items() if tid in watched}
                    versions = current_versions
                jobs = self.jobs()
                jobs_changed = jobs != previous_jobs
                previous_jobs = jobs
                for inbox, tid in clients:
                    changes = {}
                    if projects_changed:
                        changes['projects'] = True
                    if tid in changed_threads:
                        changes['history'] = True
                    if jobs_changed:
                        changes['jobs'] = True
                        changes['projects'] = True
                    if changes:
                        self.publish(inbox, changes)
            except (sqlite3.Error, OSError):
                for inbox, _ in clients:
                    self.publish(inbox, {'offline': True})
                if history is not None:
                    history.close()
                if state is not None:
                    state.close()
                history = state = None
                versions = None
        if history is not None:
            history.close()
            state.close()
