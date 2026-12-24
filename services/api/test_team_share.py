import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import team_share


class FakeMachineNames:
    def get(self, login):
        return {"default": "我的电脑"} if login == "wanli" else {}


class DummyHandler(team_share.TeamShareMixin):
    allowed_origin = "https://example.test"

    def __init__(self, user, store, body=None, own=None):
        self._user = user
        self.team_store = store
        self.machine_names = FakeMachineNames()
        self._own = own if own is not None else ([{"id": "default", "label": "default"}] if user == "wanli" else [])
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        self.rfile = io.BytesIO(raw)
        self.headers = {"Content-Type": "application/json", "Content-Length": str(len(raw))}
        self.last = None

    def workspace(self):
        return (self._user, {})

    def own_machines(self):
        return list(self._own)

    def send_json(self, status, data):
        self.last = (status, data)
        return status, data


class TeamShareTests(unittest.TestCase):
    def test_guest_listing_hides_native_project_roots_and_identity(self):
        import app as api_app

        with tempfile.TemporaryDirectory() as tmp:
            store = team_share.TeamShareStore(Path(tmp) / "team.sqlite3")
            share = store.upsert_share("wanli", "default", "yuhao", ["codex"], "Shared Codex")
            handler = DummyHandler("yuhao", store)
            data = {"provider": "codex", "projects": [{
                "id": "bridge-project",
                "name": share["project_name"],
                "root": "/private/primary",
                "roots": ["/private/primary", "/private/secondary"],
                "native_project_id": "private-native-id",
                "threads": [],
            }]}
            code, result = api_app.Handler._prepare_guest_projects(
                handler, "yuhao", {"shared_share": share}, 200, data, provision=False)
            self.assertEqual(code, 200)
            self.assertEqual(len(result["projects"]), 1)
            project = result["projects"][0]
            self.assertEqual(project["root"], "")
            self.assertNotIn("roots", project)
            self.assertNotIn("native_project_id", project)

    def test_store_lifecycle_and_host_invisibility(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = team_share.TeamShareStore(Path(tmp) / "team.sqlite3")
            share = store.upsert_share("wanli", "default", "yuhao", ["gemini"], "Wanli Gemini")
            self.assertEqual(share["host_user"], "wanli")
            self.assertEqual(share["guest_user"], "yuhao")
            self.assertEqual(share["providers"], ["gemini"])
            self.assertEqual(share["project_name"], "wa-team-yuhao")
            self.assertTrue(share["machine_id"].startswith("team-"))

            # Thread & job ownership isolation
            tid = "11111111-1111-4111-8111-111111111111"
            other_tid = "22222222-2222-4222-8222-222222222222"
            jid = "a" * 32
            store.record_thread(tid, share, "gemini")
            store.record_job(jid, share, tid)

            self.assertTrue(store.owns_thread("yuhao", share["id"], tid))
            self.assertFalse(store.owns_thread("jianguo", share["id"], tid))
            self.assertFalse(store.owns_thread("yuhao", share["id"], other_tid))
            self.assertTrue(store.owns_job("yuhao", share["id"], jid))
            self.assertFalse(store.owns_job("jianguo", share["id"], jid))

            # Host completely hides guest threads and sandbox project
            self.assertIn(tid, store.host_hidden_thread_ids("wanli", "default"))
            self.assertIn("wa-team-yuhao", store.host_hidden_project_names("wanli", "default"))

            # Revoke share: guest loses access immediately, host STILL hides historical guest threads/folder
            self.assertTrue(store.revoke_share("wanli", share["id"]))
            self.assertIsNone(store.get_share_for_guest("yuhao", share["id"]))
            self.assertIn(tid, store.host_hidden_thread_ids("wanli", "default"))
            self.assertIn("wa-team-yuhao", store.host_hidden_project_names("wanli", "default"))

    def test_api_grant_list_and_revoke(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = team_share.TeamShareStore(Path(tmp) / "team.sqlite3")
            known = {"wanli": {}, "yuhao": {}, "jianguo": {}}
            with patch.object(DummyHandler, "_team_known_users", return_value=known):
                # Cannot share to self
                h = DummyHandler("wanli", store, {"guest_user": "wanli", "host_machine": "default", "providers": ["gemini"]})
                self.assertTrue(h.team_post("/api/team/shares"))
                self.assertEqual(h.last[0], 400)

                # Valid share
                h = DummyHandler("wanli", store, {"guest_user": "yuhao", "host_machine": "default", "providers": ["gemini", "codex"], "label": "Wanli Team"})
                self.assertTrue(h.team_post("/api/team/shares"))
                self.assertEqual(h.last[0], 200)
                share_id = h.last[1]["share"]["id"]
                self.assertEqual(len(h.last[1]["outgoing"]), 1)

                # Guest sees it in incoming
                g = DummyHandler("yuhao", store)
                self.assertTrue(g.team_get("/api/team/shares"))
                self.assertEqual(g.last[0], 200)
                self.assertEqual(len(g.last[1]["incoming"]), 1)
                self.assertEqual(g.last[1]["incoming"][0]["label"], "Wanli Team")

                # Guest cannot revoke host's share
                g_rev = DummyHandler("yuhao", store, {})
                self.assertTrue(g_rev.team_post(f"/api/team/shares/{share_id}/revoke"))
                self.assertEqual(g_rev.last[0], 404)

                # Host revokes share
                h_rev = DummyHandler("wanli", store, {})
                self.assertTrue(h_rev.team_post(f"/api/team/shares/{share_id}/revoke"))
                self.assertEqual(h_rev.last[0], 200)
                self.assertEqual(len(h_rev.last[1]["outgoing"]), 0)

    def test_wildcard_all_users_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = team_share.TeamShareStore(Path(tmp) / "team.sqlite3")
            share = store.upsert_share("wanli", "default", "*", ["gemini"], "Team Gemini")
            self.assertEqual(share["guest_user"], "*")
            self.assertEqual(team_share.effective_project_name(share, "yuhao"), "wa-team-yuhao")
            self.assertEqual(team_share.effective_project_name(share, "jontyhuang"), "wa-team-jontyhuang")

            # All other users see it; host does not see own share in incoming
            self.assertEqual(len(store.list_incoming("yuhao")), 1)
            self.assertEqual(len(store.list_incoming("jontyhuang")), 1)
            self.assertEqual(len(store.list_incoming("wanli")), 0)

            # Separate thread isolation between two guests under the same '*' share
            t_y = "11111111-1111-4111-8111-111111111111"
            t_j = "22222222-2222-4222-8222-222222222222"
            store.record_thread(t_y, share, "gemini", guest_user="yuhao")
            store.record_thread(t_j, share, "gemini", guest_user="jontyhuang")
            self.assertTrue(store.owns_thread("yuhao", share["id"], t_y))
            self.assertFalse(store.owns_thread("yuhao", share["id"], t_j))
            self.assertTrue(store.owns_thread("jontyhuang", share["id"], t_j))
            self.assertFalse(store.owns_thread("jontyhuang", share["id"], t_y))

            # Host hides all wa-team-* projects and both guest threads
            hidden_p = store.host_hidden_project_names("wanli", "default")
            self.assertTrue(store.is_hidden_host_project("wa-team-yuhao", hidden_p))
            self.assertTrue(store.is_hidden_host_project("wa-team-yuhao-paper", hidden_p))
            self.assertTrue(store.is_hidden_host_project("wa-team-someone-new", hidden_p))
            self.assertFalse(store.is_hidden_host_project("knowyou", hidden_p))
            hidden_t = store.host_hidden_thread_ids("wanli", "default")
            self.assertEqual(hidden_t, {t_y, t_j})

    def test_older_bridge_fallback_virtual_workspace_and_host_isolation(self):
        import http.server
        import threading
        import urllib.request
        import app as api_app

        guest_tid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        host_tid = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        host_proj_id = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
        chat_proj_id = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
        bridge_state = {"quick_chats": [], "created_guest_thread": False}

        class OldBridgeHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, data):
                raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/projects":
                    projs = [
                        {
                            "id": host_proj_id,
                            "name": "secret-host-repo",
                            "root": "C:/Users/yuhao/secret-host-repo",
                            "provider": "claude",
                            "threads": [{"id": host_tid, "title": "host secret"}],
                        }
                    ]
                    if bridge_state["created_guest_thread"]:
                        projs.append({
                            "id": chat_proj_id,
                            "name": "普通对话",
                            "root": "C:/Users/yuhao/.workanywhere-chat",
                            "provider": "claude",
                            "plain_chat": True,
                            "threads": [{"id": guest_tid, "title": "guest cc chat",
                                         "can_queue_codex": True, "codex_terminal": True, "codex_local_state": "queued", "can_check_codex_settings": True,
                                         "cli_resume": {"command": "cd /host/private && codex resume local-id"}}],
                        })
                    return self._send(200, {
                        "online": True,
                        "provider": "multi",
                        "device": "CBCR-C14",
                        "providers": [
                            {"id": "codex", "name": "Codex", "ready": True},
                            {"id": "claude", "name": "Claude Code", "ready": True},
                            {"id": "gemini", "name": "Gemini", "ready": False},
                        ],
                        "projects": projs,
                    })
                return self._send(404, {"error": "Not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length)) if length else {}
                if self.path == "/projects":
                    return self._send(404, {"error": "Not found"})
                if self.path == "/quick-chat":
                    bridge_state["quick_chats"].append(body)
                    bridge_state["created_guest_thread"] = True
                    return self._send(202, {"job_id": "1" * 32, "thread_id": guest_tid, "status": "queued"})
                return self._send(404, {"error": "Not found"})

        bridge = http.server.ThreadingHTTPServer(("127.0.0.1", 0), OldBridgeHandler)
        b_port = bridge.server_address[1]
        threading.Thread(target=bridge.serve_forever, daemon=True).start()

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tok_file = tmp_path / "tok"
            tok_file.write_text("test-tok", encoding="ascii")
            ws_file = tmp_path / "ws.json"
            ws_file.write_text(json.dumps({
                "yuhao": {"machines": [{"id": "CBCR-C14", "label": "CBCR-C14", "bridge_port": b_port, "bridge_token_file": str(tok_file)}]},
                "wanli": {"machines": []},
            }), encoding="utf-8")
            store = team_share.TeamShareStore(tmp_path / "team.sqlite3")
            share = store.upsert_share("yuhao", "CBCR-C14", "wanli", ["claude"], "yuhao-cc")

            api_app.NO_CREATE_PROJECTS.clear()
            with patch.object(api_app, "WORKSPACES", ws_file), \
                 patch.object(api_app.Handler, "team_store", store):
                api_srv = api_app.ApiHTTPServer(("127.0.0.1", 0), api_app.Handler)
                a_port = api_srv.server_address[1]
                threading.Thread(target=api_srv.serve_forever, daemon=True).start()
                try:
                    def req_json(user, path, body=None):
                        data = json.dumps(body).encode("utf-8") if body is not None else None
                        headers = {"X-WorkAnywhere-User": user}
                        if data is not None:
                            headers["Content-Type"] = "application/json"
                        req = urllib.request.Request(f"http://127.0.0.1:{a_port}{path}", data=data, headers=headers)
                        with urllib.request.urlopen(req, timeout=10) as r:
                            return r.status, json.loads(r.read())

                    # The task view also supports old bridges that reject /projects?tasks=1.
                    # Reading it must not bootstrap a project or expose the host's tasks.
                    st, tasks = req_json("wanli", f"/api/codex/projects?tasks=1&machine={share['machine_id']}")
                    self.assertEqual(st, 200)
                    self.assertNotIn('secret-host-repo', json.dumps(tasks))
                    self.assertNotIn(host_tid, json.dumps(tasks))
                    self.assertFalse(api_app.NO_CREATE_PROJECTS)

                    # 1. Guest gets a virtual Claude 团队工作区 project without leaking host repos
                    st, g_data = req_json("wanli", f"/api/codex/projects?machine={share['machine_id']}")
                    self.assertEqual(st, 200)
                    self.assertEqual(len(g_data["projects"]), 1)
                    vproj = g_data["projects"][0]
                    self.assertEqual(vproj["name"], "团队工作区")
                    self.assertEqual(vproj["provider"], "claude")
                    self.assertEqual(vproj["root"], "")
                    self.assertEqual(vproj["id"], team_share.virtual_team_project_id(share["id"], "claude"))
                    self.assertFalse(g_data.get("can_create_team_project"))

                    # 2. Guest creates a new Claude thread via virtual project -> routed to /quick-chat with provider=claude
                    st2, c_data = req_json(
                        "wanli",
                        f"/api/codex/projects/{vproj['id']}/threads?machine={share['machine_id']}",
                        {"confirmed": True, "text": "hello claude", "mode": "immediate"},
                    )
                    self.assertEqual(st2, 202)
                    self.assertEqual(c_data["thread_id"], guest_tid)
                    self.assertEqual(len(bridge_state["quick_chats"]), 1)
                    self.assertEqual(bridge_state["quick_chats"][0]["provider"], "claude")

                    # 3. Guest sees their created thread under 团队工作区; never sees host secret repo/thread
                    st3, g_data2 = req_json("wanli", f"/api/codex/projects?machine={share['machine_id']}")
                    self.assertEqual(st3, 200)
                    self.assertEqual(len(g_data2["projects"]), 1)
                    self.assertEqual([t["id"] for t in g_data2["projects"][0]["threads"]], [guest_tid])
                    self.assertNotIn("secret-host-repo", json.dumps(g_data2))
                    for key in ("cli_resume", "can_queue_codex", "codex_terminal", "codex_local_state", "can_check_codex_settings"):
                        self.assertNotIn(key, g_data2["projects"][0]["threads"][0])
                    with self.assertRaises(urllib.error.HTTPError) as denied:
                        req_json("wanli", f"/api/codex/threads/{guest_tid}/turns?machine={share['machine_id']}",
                                 {"confirmed": True, "text": "local", "mode": "queue", "codex_local": True})
                    self.assertEqual(denied.exception.code, 403)
                    denied.exception.close()

                    for change in (None, {"changes": {"access": "full"}}):
                        with self.assertRaises(urllib.error.HTTPError) as settings_denied:
                            req_json("wanli", f"/api/codex/threads/{guest_tid}/settings?machine={share['machine_id']}", change)
                        self.assertEqual(settings_denied.exception.code, 403)
                        settings_denied.exception.close()

                    # 4. Host sees ONLY own repo/thread; guest thread AND empty 普通对话 container are completely hidden
                    st4, h_data = req_json("yuhao", "/api/codex/projects?machine=CBCR-C14")
                    self.assertEqual(st4, 200)
                    self.assertEqual([p["id"] for p in h_data["projects"]], [host_proj_id])
                    self.assertNotIn(guest_tid, json.dumps(h_data))
                finally:
                    api_srv.shutdown()
                    api_srv.server_close()
        bridge.shutdown()
        bridge.server_close()


if __name__ == "__main__":
    unittest.main()
