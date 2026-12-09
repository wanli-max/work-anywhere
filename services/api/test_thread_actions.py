"""The admin's conversation and queue actions: 重命名/分叉 (/threads/<id>/rename|fork) and 取消排队/立即执行 (/jobs/<id>/cancel|run).

The cloud checks the request and hands it to the login's bridge (of the machine asked for); the bridge does the work.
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

THREAD = "0f6c7d9e-1a2b-4c3d-8e9f-0a1b2c3d4e5f"
JOB = "b" * 32


class FakeBridge(BaseHTTPRequestHandler):
    """Answers like the admin's Windows bridge and records what it was asked."""

    seen = []

    def do_GET(self):
        FakeBridge.seen.append((self.path, self.headers.get("X-Voiceide-Bridge-Token"), None))
        data = json.dumps({'native_commands': {'state': 'ready', 'commands': [{'name': 'compact'}]}}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"null")
        FakeBridge.seen.append((self.path, self.headers.get("X-Voiceide-Bridge-Token"), body))
        if self.path.endswith("/fork"):
            reply = {"thread_id": "11111111-2222-4333-8444-555555555555", "title": body["title"]}
        elif self.path.endswith("/rename"):
            reply = {"ok": True, "title": body["title"]}
        else:
            reply = {"status": "cancelled" if self.path.endswith("/cancel") else "queued"}
        data = json.dumps(reply).encode()
        self.send_response(200)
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


class ThreadAndQueueActionTests(unittest.TestCase):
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
            "admin": {"bridge_port": cls.bridge.server_address[1], "bridge_token_file": str(token)},
            "offline": {"bridge_port": unused_port(), "bridge_token_file": str(token)},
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

    def post(self, path, payload, user="admin", **headers):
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

    def test_native_commands_follow_selected_machine_and_require_login(self):
        for user, expected in [('gina', 200), (None, 401)]:
            conn = http.client.HTTPConnection(*self.server.server_address, timeout=5)
            headers = {'X-WorkAnywhere-User': user} if user else {}
            conn.request('GET', f'/api/codex/threads/{THREAD}?commands=1&limit=1&machine=218', headers=headers)
            response = conn.getresponse()
            self.assertEqual(response.status, expected)
            data = json.loads(response.read())
            if user: self.assertEqual(data['native_commands']['commands'][0]['name'], 'compact')
            conn.close()
        self.assertEqual(FakeBridge.seen, [(f'/threads/{THREAD}?limit=1&commands=1', 'secret', None)])

    def test_rename_and_fork_go_to_the_bridge_with_the_trimmed_title(self):
        self.assertEqual(self.post(f"/api/codex/threads/{THREAD}/rename", {"title": "  首页布局  "}),
                         (200, {"ok": True, "title": "首页布局"}))
        self.assertEqual(self.post(f"/api/codex/threads/{THREAD}/fork", {"title": "首页布局 · 分叉", "extra": 1}),
                         (200, {"thread_id": "11111111-2222-4333-8444-555555555555", "title": "首页布局 · 分叉"}))
        # Only the title is passed on, with the bridge's token.
        self.assertEqual(FakeBridge.seen, [(f"/threads/{THREAD}/rename", "secret", {"title": "首页布局"}),
                                           (f"/threads/{THREAD}/fork", "secret", {"title": "首页布局 · 分叉"})])

    def test_rename_and_fork_refuse_a_bad_title_without_asking_the_bridge(self):
        for action in ("rename", "fork"):
            for payload in ("{", "[]", '"title"', "null", {}, {"title": ""}, {"title": "   "}, {"title": 7},
                            {"title": None}, {"title": "x" * 201}, {"title": "x", "pad": "y" * 4096}):
                self.assertEqual(self.post(f"/api/codex/threads/{THREAD}/{action}", payload),
                                 (400, {"error": "请输入 1 至 200 字的会话名称"}), (action, payload))
            self.assertEqual(self.post(f"/api/codex/threads/{THREAD}/{action}", {"title": "x" * 200})[0], 200)
        self.assertEqual([path for path, _, _ in FakeBridge.seen], [f"/threads/{THREAD}/rename", f"/threads/{THREAD}/fork"])

    def test_queue_cancel_and_run_go_to_the_bridge(self):
        self.assertEqual(self.post(f"/api/codex/jobs/{JOB}/cancel", {}), (200, {"status": "cancelled"}))
        self.assertEqual(self.post(f"/api/codex/jobs/{JOB}/run", "{}"), (200, {"status": "queued"}))
        self.assertEqual(FakeBridge.seen, [(f"/jobs/{JOB}/cancel", "secret", {}), (f"/jobs/{JOB}/run", "secret", {})])

    def test_guards_like_the_other_actions(self):
        for path, payload in ((f"/api/codex/threads/{THREAD}/rename", {"title": "t"}),
                              (f"/api/codex/threads/{THREAD}/fork", {"title": "t"}),
                              (f"/api/codex/threads/{THREAD}/delete", {}),
                              (f"/api/codex/jobs/{JOB}/cancel", {}), (f"/api/codex/jobs/{JOB}/run", {})):
            self.assertEqual(self.post(path, payload, Origin="https://evil.example")[0], 403, path)
            self.assertEqual(self.post(path, payload, **{"Content-Type": "text/plain"})[0], 415, path)
            self.assertEqual(self.post(path, payload, user=None)[0], 401, path)
            self.assertEqual(self.post(path, payload, user="mallory")[0], 401, path)
        self.assertEqual(FakeBridge.seen, [])
        # Malformed ids match no route.
        for path in ("/api/codex/threads/not-a-thread/rename", "/api/codex/threads/not-a-thread/delete",
                     f"/api/codex/threads/{THREAD}/archive", "/api/codex/jobs/" + "B" * 32 + "/cancel", "/api/codex/jobs/" + "b" * 31 + "/run",
                     f"/api/codex/jobs/{JOB}/delete"):
            self.assertEqual(self.post(path, {"title": "t"})[0], 404, path)
        self.assertEqual(FakeBridge.seen, [])

    def test_the_dropped_followup_route_is_gone(self):
        self.assertEqual(self.post(f"/api/codex/threads/{THREAD}/followup", {"rev": "1"}), (404, {"error": "Not found"}))
        self.assertFalse(hasattr(app.Handler, "followups"))

    def test_an_offline_bridge_and_the_machine_asked_for(self):
        status, data = self.post(f"/api/codex/threads/{THREAD}/rename", {"title": "t"}, user="offline")
        self.assertEqual((status, data.get("online")), (503, False))
        self.assertEqual(self.post(f"/api/codex/jobs/{JOB}/cancel", {}, user="offline")[0], 503)
        self.assertEqual(self.post(f"/api/codex/jobs/{JOB}/cancel?machine=218", {}, user="gina"), (200, {"status": "cancelled"}))
        self.assertEqual(self.post(f"/api/codex/jobs/{JOB}/cancel?machine=217", {}, user="gina")[0], 503)
        self.assertEqual(self.post(f"/api/codex/jobs/{JOB}/cancel?machine=219", {}, user="gina")[0], 404)
        self.assertEqual(FakeBridge.seen, [(f"/jobs/{JOB}/cancel", "secret", {})])


if __name__ == "__main__":
    unittest.main()
