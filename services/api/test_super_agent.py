import http.server
import json
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

import app as api_app
import inbox as inbox_mod
import super_agent
import team_share


class SuperAgentTests(unittest.TestCase):
    def test_store_config_and_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = super_agent.SuperAgentStore(Path(tmp) / "sa.sqlite3")
            cfg0 = store.get_config("wanli")
            self.assertFalse(cfg0["enabled"])
            self.assertTrue(cfg0["allow_new_thread"])

            cfg1 = store.set_config("wanli", enabled=True, allow_new_thread=False, rules="UI 问题发给 work-anywhere")
            self.assertTrue(cfg1["enabled"])
            self.assertFalse(cfg1["allow_new_thread"])
            self.assertEqual(cfg1["rules"], "UI 问题发给 work-anywhere")
            self.assertEqual(store.get_config("wanli")["rules"], "UI 问题发给 work-anywhere")

            store.record_route("wanli", "m1", "yuhao", "routed", thread_id="t1", project_name="knowyou", reason="匹配项目")
            routes = store.list_routes("wanli")
            self.assertEqual(len(routes), 1)
            self.assertEqual(routes[0]["action"], "routed")
            self.assertEqual(routes[0]["project_name"], "knowyou")

    def test_e2e_inbox_auto_route_and_team_isolation(self):
        t_work = "11111111-1111-4111-8111-111111111111"
        t_know = "22222222-2222-4222-8222-222222222222"
        t_hidden_guest = "33333333-3333-4333-8333-333333333333"
        p_work = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        p_know = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        p_guest_sb = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
        received_turns = []
        seen_prompts = []

        class MockBridge(http.server.BaseHTTPRequestHandler):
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
                    return self._send(200, {
                        "online": True,
                        "provider": "multi",
                        "projects": [
                            {
                                "id": p_work,
                                "name": "work-anywhere",
                                "provider": "codex",
                                "threads": [{"id": t_work, "title": "修复网页主题与分享按钮", "updated_at": 200}],
                            },
                            {
                                "id": p_know,
                                "name": "knowyou",
                                "provider": "gemini",
                                "threads": [{"id": t_know, "title": "实验分析与论文写作", "updated_at": 150}],
                            },
                            {
                                "id": p_guest_sb,
                                "name": "wa-team-yuhao",
                                "provider": "gemini",
                                "threads": [{"id": t_hidden_guest, "title": "yuhao secret guest thread", "updated_at": 999}],
                            },
                        ],
                    })
                return self._send(404, {"error": "Not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length)) if length else {}
                if self.path == f"/threads/{t_work}/turns":
                    # Simulate a 409 race on immediate -> Super Agent must auto-retry with queue!
                    if body.get("mode") == "immediate" and not received_turns:
                        received_turns.append(("409", body))
                        return self._send(409, {"error": "Busy"})
                    received_turns.append(("202", body))
                    return self._send(202, {"job_id": "a" * 32, "thread_id": t_work, "status": "waiting"})
                return self._send(404, {"error": "Not found"})

        bridge = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockBridge)
        b_port = bridge.server_address[1]
        threading.Thread(target=bridge.serve_forever, daemon=True).start()

        def fake_router(prompt: str) -> dict:
            seen_prompts.append(prompt)
            # Verify guest hidden thread & sandbox folder were NEVER exposed to host's router!
            self.assertNotIn("yuhao secret guest thread", prompt)
            self.assertNotIn("wa-team-yuhao", prompt)
            if "猫头鹰" in prompt:
                return {"action": "route_thread", "target_index": 1, "reason": "匹配网页主题会话"}
            return {"action": "hold", "target_index": 0, "reason": "意图不明确"}

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tok_file = tmp_path / "tok"
            tok_file.write_text("secret", encoding="ascii")
            ws_file = tmp_path / "ws.json"
            ws_file.write_text(json.dumps({
                "wanli": {"machines": [{"id": "default", "label": "我的电脑", "bridge_port": b_port, "bridge_token_file": str(tok_file)}]},
                "yuhao": {"machines": []},
            }), encoding="utf-8")
            t_store = team_share.TeamShareStore(tmp_path / "team.sqlite3")
            share = t_store.upsert_share("wanli", "default", "yuhao", ["gemini"], "wanli-gemini")
            t_store.record_thread(t_hidden_guest, share, "gemini", guest_user="yuhao")

            sa_store = super_agent.SuperAgentStore(tmp_path / "sa.sqlite3")
            inbox_dir = tmp_path / "inbox"

            with patch.object(api_app, "WORKSPACES", ws_file), \
                 patch.object(inbox_mod, "WORKSPACES_FILE", ws_file), \
                 patch.object(inbox_mod, "INBOX_DIR", inbox_dir), \
                 patch.object(api_app.Handler, "team_store", t_store), \
                 patch.object(api_app.Handler, "super_agent_store", sa_store), \
                 patch.object(super_agent, "call_router_llm", side_effect=fake_router):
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

                    # 1. Enable Super Agent for wanli
                    st, cfg = req_json("wanli", "/api/super-agent/config", {"enabled": True, "rules": "网页改版找 work-anywhere"})
                    self.assertEqual(st, 200)
                    self.assertTrue(cfg["config"]["enabled"])

                    # 2. yuhao forwards a team collaboration message about 主题 -> auto-routed in background!
                    st2, sent = req_json("yuhao", "/api/inbox/send", {
                        "to": "wanli",
                        "text": "帮我看下猫头鹰主题的按钮对齐问题",
                        "note": "急，手机端有点歪",
                    })
                    self.assertEqual(st2, 200)
                    msg_id = sent["id"]

                    # Wait briefly for background router thread to complete
                    routed_msg = None
                    for _ in range(40):
                        _, ib = req_json("wanli", "/api/inbox")
                        routed_msg = next((m for m in ib["messages"] if m["id"] == msg_id), None)
                        if routed_msg and routed_msg.get("agent", {}).get("status") == "routed":
                            break
                        time.sleep(0.05)

                    self.assertIsNotNone(routed_msg)
                    self.assertEqual(routed_msg["agent"]["status"], "routed")
                    self.assertEqual(routed_msg["agent"]["thread_id"], t_work)
                    self.assertTrue(routed_msg["read"])
                    # Verified 409 -> automatic retry with mode="queue"
                    self.assertEqual([r[0] for r in received_turns], ["409", "202"])
                    self.assertEqual(received_turns[1][1]["mode"], "queue")
                    self.assertIn("【来自 yuhao 的转发】急，手机端有点歪", received_turns[1][1]["text"])

                    # 3. Ambiguous message -> held unread in inbox
                    _, sent2 = req_json("yuhao", "/api/inbox/send", {"to": "wanli", "text": "在吗"})
                    held_msg = None
                    for _ in range(40):
                        _, ib2 = req_json("wanli", "/api/inbox")
                        held_msg = next((m for m in ib2["messages"] if m["id"] == sent2["id"]), None)
                        if held_msg and held_msg.get("agent", {}).get("status") == "held":
                            break
                        time.sleep(0.05)
                    self.assertEqual(held_msg["agent"]["status"], "held")
                    self.assertFalse(held_msg["read"])

                    # 4. Route history logged cleanly
                    _, sa_state = req_json("wanli", "/api/super-agent")
                    self.assertEqual(len(sa_state["routes"]), 2)
                finally:
                    api_srv.shutdown()
                    api_srv.server_close()
        bridge.shutdown()
        bridge.server_close()


if __name__ == "__main__":
    unittest.main()
