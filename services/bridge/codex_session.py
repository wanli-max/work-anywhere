"""Bounded RPC multiplexing for one bridge-owned native stdio connection.

Owns stdout, not the process lifecycle. Closing the transport never kills a
native turn. A timeout is an unknown result, never permission to resend.
"""
import json
import queue
import threading
import time


class SessionError(RuntimeError):
    pass


class NativeSession:
    def __init__(self, process, *, max_pending=32, max_events=256):
        self.process = process
        self.events = queue.Queue(maxsize=max_events)
        self._limit = max_pending
        self._pending = {}
        self._deadlines = {}
        self._guard = threading.Lock()
        self._send_lock = threading.Lock()
        self._next_id = 0
        self._failure = None
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _fail(self, error):
        with self._guard:
            if self._failure is None:
                self._failure = error
            waiters = list(self._pending.values())
            self._pending.clear()
            self._deadlines.clear()
        for waiter in waiters:
            if waiter is not None:
                waiter.put_nowait(error)

    def _read(self):
        try:
            for line in self.process.stdout:
                try:
                    message = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if not isinstance(message, dict):
                    continue
                # Server requests also have IDs. They belong to the owner event
                # handler, never to the response matcher.
                if 'id' in message and 'method' not in message:
                    if type(message['id']) is not int:
                        continue
                    with self._guard:
                        registered = message['id'] in self._pending
                        waiter = self._pending.pop(message['id'], None)
                        self._deadlines.pop(message['id'], None)
                    if registered and waiter is None:
                        try:
                            self.events.put_nowait(message)
                        except queue.Full:
                            self._fail(SessionError('Native event backlog exceeded; state requires readback'))
                            return
                    elif waiter is not None:
                        waiter.put_nowait(message)
                else:
                    try:
                        self.events.put_nowait(message)
                    except queue.Full:
                        self._fail(SessionError('Native event backlog exceeded; state requires readback'))
                        return
        except (OSError, ValueError) as exc:
            self._fail(SessionError(str(exc)))
        finally:
            self._fail(SessionError('Native connection closed; operation result may be unknown'))

    def send(self, message):
        with self._send_lock:
            with self._guard:
                if self._failure:
                    raise self._failure
            try:
                self.process.stdin.write(json.dumps(message, ensure_ascii=False) + '\n')
                self.process.stdin.flush()
            except (OSError, ValueError) as exc:
                error = SessionError('Native send failed; operation result may be unknown')
                self._fail(error)
                raise error from exc

    def call(self, method, params, *, timeout=12):
        waiter = queue.Queue(maxsize=1)
        with self._guard:
            if self._failure:
                raise self._failure
            if len(self._pending) >= self._limit:
                raise SessionError('Too many pending native requests')
            self._next_id += 1
            request_id = self._next_id
            self._pending[request_id] = waiter
        try:
            self.send({'jsonrpc': '2.0', 'id': request_id, 'method': method, 'params': params})
            try:
                reply = waiter.get(timeout=timeout)
            except queue.Empty as exc:
                raise SessionError('Native response timed out; read back before retrying') from exc
            if isinstance(reply, Exception):
                raise reply
            if 'error' in reply:
                error = reply['error']
                raise SessionError(str(error.get('message', error) if isinstance(error, dict) else error))
            return reply.get('result')
        finally:
            with self._guard:
                self._pending.pop(request_id, None)

    def request(self, method, params, *, timeout=12):
        """Owner-loop request; its response is dispatched on the event queue."""
        with self._guard:
            if self._failure:
                raise self._failure
            if len(self._pending) >= self._limit:
                raise SessionError('Too many pending native requests')
            self._next_id += 1
            request_id = self._next_id
            self._pending[request_id] = None
            self._deadlines[request_id] = time.monotonic() + timeout
        try:
            self.send({'jsonrpc': '2.0', 'id': request_id, 'method': method, 'params': params})
        except SessionError:
            with self._guard:
                self._pending.pop(request_id, None)
            raise
        return request_id

    @property
    def connected(self):
        with self._guard:
            expired = any(deadline <= time.monotonic() for deadline in self._deadlines.values())
        if expired:
            self._fail(SessionError('Native owner request timed out; readback required'))
        with self._guard:
            return self._failure is None and self.process.poll() is None

    def detach(self):
        """Reject new work and wake waiters without killing the owned process."""
        self._fail(SessionError('Native session detached; readback required'))
