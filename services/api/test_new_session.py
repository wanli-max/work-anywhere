"""新建会话 in the CLI workspace: POST /api/codex/projects/<id>/threads with a name and no text creates an empty session.

The cloud checks the name and hands it to the login's bridge (of the machine asked for); a request with text is still a task.
"""
import http.client
import json
import socket
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import app

PROJECT = "0f6c7d9e-1a2b-4c3d-8e9f-0a1b2c3d4e5f"
THREAD = "11111111-2222-4333-8444-555555555555"


class FakeBridge(BaseHTTPRequestHandler):
    """Answers like claude_bridge.py and records what it was asked."""

    seen = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"null")
        FakeBridge.seen.append((self.path, self.headers.get("X-Voiceide-Bridge-Token"), body))
        if "text" in body:
            status, reply = 202, {"job_id": "a" * 32, "thread_id": THREAD, "status": "waiting"}
        else:
            status, reply = 201, {"thread_id": THREAD, "title": body["title"] or "新会话", "status": "idle"}
        data = json.dumps(reply).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def unused_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class NewSessionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        token = root / "bridge-token"
        token.write_text("secret", encoding="ascii")
        cls.bridge = app.ApiHTTPServer(("127.0.0.1", 0), FakeBridge)
        threading.Thread(target=cls.bridge.serve_forever, daemon=True).start()
        cls.previous = app.WORKSPACES, app.Handler.team_store
        # Team sharing keeps its grants under /var/lib/voiceide on the cloud; here they live in the test's directory.
        app.Handler.team_store = app.TeamShareStore(root / "team-shares.sqlite3")
        app.WORKSPACES = root / "workspaces.json"
        app.WORKSPACES.write_text(json.dumps({
            "jonty": {"bridge_port": cls.bridge.server_address[1], "bridge_token_file": str(token)},
            "gina": {"machines": [
                {"id": "217", "bridge_port": unused_port(), "bridge_token_file": str(token)},
                {"id": "218", "bridge_port": cls.bridge.server_address[1], "bridge_token_file": str(token)}]}}))
        cls.server = app.ApiHTTPServer(("127.0.0.1", 0), app.Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        for server in (cls.server, cls.bridge):
            server.shutdown()
            server.server_close()
        app.WORKSPACES, app.Handler.team_store = cls.previous
        cls.tmp.cleanup()

    def setUp(self):
        FakeBridge.seen.clear()

    def post(self, path, payload, user="jonty", **headers):
        headers = {"Origin": app.ALLOWED_ORIGIN, "Content-Type": "application/json", **headers}
        if user is not None:
            headers["X-WorkAnywhere-User"] = user
        body = payload if isinstance(payload, (str, bytes)) else json.dumps(payload)
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        conn.request("POST", path, body, headers)
        response = conn.getresponse()
        result = response.status, json.loads(response.read() or b"null")
        conn.close()
        return result

    def test_a_name_without_text_creates_an_empty_session_on_the_bridge(self):
        path = f"/api/codex/projects/{PROJECT}/threads"
        self.assertEqual(self.post(path, {"title": "  整理交易日志  ", "model": "sonnet", "permission": "auto", "extra": 1}),
                         (201, {"thread_id": THREAD, "title": "整理交易日志", "status": "idle"}))
        self.assertEqual(self.post(path, {"title": ""}), (201, {"thread_id": THREAD, "title": "新会话", "status": "idle"}))
        self.assertEqual(self.post(path, {"title": "x" * 80})[0], 201)
        # Only the trimmed name and the session's model and permission go on, with the bridge's token.
        self.assertEqual(FakeBridge.seen, [
            (f"/projects/{PROJECT}/threads", "secret", {"title": "整理交易日志", "model": "sonnet", "permission": "auto"}),
            (f"/projects/{PROJECT}/threads", "secret", {"title": ""}),
            (f"/projects/{PROJECT}/threads", "secret", {"title": "x" * 80})])

    def test_a_bad_name_is_refused_without_asking_the_bridge(self):
        path = f"/api/codex/projects/{PROJECT}/threads"
        for payload in ({"title": "x" * 81}, {"title": "两行\n名称"}, {"title": "tab\there"}, {"title": 7},
                        {"title": None}, {"title": ["x"]}):
            self.assertEqual(self.post(path, payload), (400, {"error": "会话名称最多 80 字，且只能一行"}), payload)
        self.assertEqual(FakeBridge.seen, [])

    def test_tasks_and_other_routes_keep_their_checks(self):
        # With text a create is a task, confirmed as before; a reply and a quick chat always need their text.
        path = f"/api/codex/projects/{PROJECT}/threads"
        for target, payload in ((path, {"text": "first task"}), (path, {"title": "名称", "text": 7, "confirmed": True}), (path, {}), (path, []),
                                (f"/api/codex/threads/{THREAD}/turns", {"title": "名称"}), ("/api/codex/quick-chat", {"title": "名称"})):
            self.assertEqual(self.post(target, payload), (400, {"error": "Invalid task"}), (target, payload))
        self.assertEqual(FakeBridge.seen, [])
        task = {"text": "first task", "confirmed": True, "mode": "immediate"}
        self.assertEqual(self.post(path, task), (202, {"job_id": "a" * 32, "thread_id": THREAD, "status": "waiting"}))
        self.assertEqual(FakeBridge.seen, [(f"/projects/{PROJECT}/threads", "secret", task)])

    def test_guards_and_the_machine_asked_for(self):
        path = f"/api/codex/projects/{PROJECT}/threads"
        self.assertEqual(self.post(path, {"title": "t"}, Origin="https://evil.example")[0], 403)
        self.assertEqual(self.post(path, {"title": "t"}, **{"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.post(path, {"title": "t"}, user=None)[0], 401)
        self.assertEqual(self.post(path, {"title": "t"}, user="mallory")[0], 401)
        self.assertEqual(FakeBridge.seen, [])
        self.assertEqual(self.post(path + "?machine=218", {"title": "t"}, user="gina")[0], 201)
        self.assertEqual(self.post(path + "?machine=217", {"title": "t"}, user="gina")[0], 503)
        self.assertEqual(FakeBridge.seen, [(f"/projects/{PROJECT}/threads", "secret", {"title": "t"})])


if __name__ == "__main__":
    unittest.main()
