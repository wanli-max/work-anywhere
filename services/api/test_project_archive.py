import hashlib
import http.client
import json
import socket
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import app
from project_archive import MAX_ARCHIVED, ArchiveFull, ArchiveStore


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name) / "preferences"
        self.store = ArchiveStore(self.directory)

    def test_add_remove_keep_order_and_are_idempotent(self):
        self.assertEqual(self.store.get("alice"), [])
        self.assertEqual(self.store.set("alice", "p2", True), ["p2"])
        self.assertEqual(self.store.set("alice", "folder:/home/u/x", True), ["p2", "folder:/home/u/x"])
        self.assertEqual(self.store.set("alice", "p2", True), ["p2", "folder:/home/u/x"])
        self.assertEqual(self.store.set("alice", "p1", True), ["p2", "folder:/home/u/x", "p1"])
        self.assertEqual(self.store.set("alice", "p2", False), ["folder:/home/u/x", "p1"])
        self.assertEqual(self.store.set("alice", "missing", False), ["folder:/home/u/x", "p1"])
        self.assertEqual(ArchiveStore(self.directory).get("alice"), ["folder:/home/u/x", "p1"])

    def test_accounts_are_separate_files_named_by_hash(self):
        self.store.set("alice", "p1", True)
        self.store.set("张三", "p9", True)
        self.assertEqual(self.store.get("bob"), [])
        self.assertEqual(self.store.get("alice"), ["p1"])
        self.assertEqual(self.store.get("张三"), ["p9"])
        name = hashlib.sha256("张三".encode("utf-8")).hexdigest()[:32] + ".json"
        self.assertEqual(json.loads((self.directory / name).read_text(encoding="utf-8")),
                         {"archived_projects": ["p9"]})
        self.assertEqual(sorted(p.name for p in self.directory.iterdir()),
                         sorted([name, hashlib.sha256(b"alice").hexdigest()[:32] + ".json"]))

    def test_damaged_files_read_as_empty_and_are_not_overwritten(self):
        self.directory.mkdir()
        for content in ("{", "[]", '{"archived_projects": "p1"}', '{"archived_projects": ["p1", 2]}', "\xff"):
            self.store.path("alice").write_text(content, encoding="utf-8")
            self.assertEqual(self.store.get("alice"), [])
            with self.assertRaises((ValueError, KeyError, TypeError)):
                self.store.set("alice", "p1", True)
            self.assertEqual(self.store.path("alice").read_text(encoding="utf-8"), content)

    def test_limit_counts_new_keys_only(self):
        keys = [f"p{n}" for n in range(MAX_ARCHIVED)]
        self.directory.mkdir()
        self.store.path("alice").write_text(json.dumps({"archived_projects": keys}), encoding="utf-8")
        with self.assertRaises(ArchiveFull):
            self.store.set("alice", "one-more", True)
        self.assertEqual(self.store.set("alice", "p0", True), keys)
        self.assertEqual(len(self.store.set("alice", "p0", False)), MAX_ARCHIVED - 1)


class FakeBridge(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"projects": [{"id": "p1", "name": "P1", "threads": []}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def unused_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        token = root / "bridge-token"
        token.write_text("secret", encoding="ascii")
        cls.bridge = app.ApiHTTPServer(("127.0.0.1", 0), FakeBridge)
        threading.Thread(target=cls.bridge.serve_forever, daemon=True).start()
        cls.previous = app.WORKSPACES, app.Handler.archive_store, app.Handler.team_store
        # Team sharing keeps its grants under /var/lib/voiceide on the cloud; here they live in the test's directory.
        app.Handler.team_store = app.TeamShareStore(root / "team-shares.sqlite3")
        app.WORKSPACES = root / "workspaces.json"
        app.WORKSPACES.write_text(json.dumps({
            "alice": {"bridge_port": cls.bridge.server_address[1], "bridge_token_file": str(token)},
            "bob": {"bridge_port": unused_port(), "bridge_token_file": str(token)},
            "carol": {}, "erin": {},
            "gina": {"machines": [
                {"id": "217", "bridge_port": cls.bridge.server_address[1], "bridge_token_file": str(token)},
                {"id": "218", "label": "GPU", "bridge_port": unused_port(), "bridge_token_file": str(token)}]}}))
        app.Handler.archive_store = ArchiveStore(root / "preferences")
        cls.server = app.ApiHTTPServer(("127.0.0.1", 0), app.Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        for server in (cls.server, cls.bridge):
            server.shutdown()
            server.server_close()
        app.WORKSPACES, app.Handler.archive_store, app.Handler.team_store = cls.previous
        cls.tmp.cleanup()

    def request(self, path, method="GET", body=None, user="alice", **headers):
        if user is not None:
            headers["X-WorkAnywhere-User"] = user
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        conn.request(method, path, body, headers)
        response = conn.getresponse()
        result = response.status, json.loads(response.read() or b"null")
        conn.close()
        return result

    def archive(self, payload, user="alice", path="/api/codex/archive", **headers):
        headers = {"Origin": app.ALLOWED_ORIGIN, "Content-Type": "application/json", **headers}
        body = payload if isinstance(payload, (str, bytes)) else json.dumps(payload)
        return self.request(path, "POST", body, user, **headers)

    def test_project_listing_carries_the_archive_even_when_offline(self):
        app.Handler.archive_store.set("bob", "folder:/home/bob/x", True)
        status, data = self.request("/api/codex/projects")
        self.assertEqual(status, 200)
        self.assertEqual(data["projects"][0]["id"], "p1")
        self.assertEqual(data["archived_projects"], [])
        status, data = self.request("/api/codex/projects", user="bob")
        self.assertEqual(status, 503)
        self.assertEqual(data["archived_projects"], ["folder:/home/bob/x"])
        status, data = self.request("/api/codex/projects", user="carol")
        self.assertEqual(status, 503)
        self.assertEqual(data["archived_projects"], [])

    def test_archive_and_unarchive(self):
        self.assertEqual(self.archive({"project": "p1", "archived": True}, user="erin"),
                         (200, {"archived_projects": ["p1"]}))
        self.assertEqual(self.archive({"project": "x" * 512, "archived": True}, user="erin"),
                         (200, {"archived_projects": ["p1", "x" * 512]}))
        self.assertEqual(self.archive({"project": "p1", "archived": False}, user="erin",
                                      **{"Content-Type": "application/json; charset=utf-8"}),
                         (200, {"archived_projects": ["x" * 512]}))
        # As on the other POST routes, a request without an Origin header is accepted.
        status, _ = self.request("/api/codex/archive", "POST", json.dumps({"project": "p2", "archived": True}),
                                 "erin", **{"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        self.assertEqual(self.request("/api/codex/projects", user="erin")[1]["archived_projects"],
                         ["x" * 512, "p2"])

    def test_rejects_invalid_requests(self):
        for payload in ("{", "[]", '"p1"', {}, {"project": "", "archived": True},
                        {"project": "x" * 513, "archived": True}, {"project": 1, "archived": True},
                        {"project": "p1"}, {"project": "p1", "archived": 1},
                        {"project": "p1", "archived": "true"}, {"project": "p1", "archived": True, "pad": "x" * 2048}):
            self.assertEqual(self.archive(payload)[0], 400, payload)
        self.assertEqual(self.archive({"project": "p1", "archived": True}, Origin="https://evil.example")[0], 403)
        self.assertEqual(self.archive({"project": "p1", "archived": True}, Origin="")[0], 403)
        self.assertEqual(self.archive({"project": "p1", "archived": True}, **{"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.archive({"project": "p1", "archived": True}, user=None)[0], 401)
        self.assertEqual(self.archive({"project": "p1", "archived": True}, user="mallory")[0], 401)
        self.assertEqual(app.Handler.archive_store.get("alice"), [])

    def test_archive_is_per_login_on_every_machine(self):
        machines = [{"id": "217", "label": "217"}, {"id": "218", "label": "GPU"}]
        self.assertEqual(self.archive({"project": "218:folder:/home/g/x", "archived": True}, user="gina",
                                      path="/api/codex/archive?machine=218"),
                         (200, {"archived_projects": ["218:folder:/home/g/x"]}))
        self.assertEqual(self.archive({"project": "folder:/home/g/y", "archived": True}, user="gina",
                                      path="/api/codex/archive?machine=217"),
                         (200, {"archived_projects": ["218:folder:/home/g/x", "folder:/home/g/y"]}))
        status, data = self.request("/api/codex/projects?machine=217", user="gina")
        self.assertEqual((status, data["machines"], data["machine"]), (200, machines, "217"))
        self.assertEqual(data["archived_projects"], ["218:folder:/home/g/x", "folder:/home/g/y"])
        status, data = self.request("/api/codex/projects?machine=218", user="gina")
        self.assertEqual((status, data["machines"], data["machine"]), (503, machines, "218"))
        self.assertEqual(data["archived_projects"], ["218:folder:/home/g/x", "folder:/home/g/y"])
        # An unknown machine is refused as on the other /api/codex/ routes, and changes nothing.
        self.assertEqual(self.archive({"project": "z", "archived": True}, user="gina",
                                      path="/api/codex/archive?machine=219"),
                         (404, {"error": "没有这台机器", "machines": machines}))
        self.assertEqual(app.Handler.archive_store.get("gina"), ["218:folder:/home/g/x", "folder:/home/g/y"])

    def test_damaged_archive_returns_retryable_error_without_overwriting(self):
        store = app.Handler.archive_store
        store.directory.mkdir(parents=True, exist_ok=True)
        path = store.path("alice")
        before = path.read_bytes() if path.exists() else None
        damaged = b'{"archived_projects": ["legacy", 2]}'
        path.write_bytes(damaged)
        try:
            status, _ = self.archive({"project": "new", "archived": True})
            self.assertEqual(status, 503)
            self.assertEqual(path.read_bytes(), damaged)
        finally:
            if before is None:
                path.unlink()
            else:
                path.write_bytes(before)

    def test_too_many_archived_projects(self):
        store = app.Handler.archive_store
        store.set("dave", "p0", True)
        store.path("dave").write_text(json.dumps({"archived_projects": [f"p{n}" for n in range(MAX_ARCHIVED)]}))
        workspaces = json.loads(app.WORKSPACES.read_text())
        app.WORKSPACES.write_text(json.dumps({**workspaces, "dave": {}}))
        try:
            self.assertEqual(self.archive({"project": "new", "archived": True}, user="dave"),
                             (409, {"error": "归档的项目太多"}))
            self.assertEqual(self.archive({"project": "p5", "archived": True}, user="dave")[0], 200)
            self.assertEqual(self.archive({"project": "p5", "archived": False}, user="dave")[0], 200)
            self.assertEqual(self.archive({"project": "new", "archived": True}, user="dave")[0], 200)
        finally:
            app.WORKSPACES.write_text(json.dumps(workspaces))


if __name__ == "__main__":
    unittest.main()
