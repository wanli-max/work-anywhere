import http.server
import json
import tempfile
import threading
import time
import unittest
import uuid
import urllib.request
from pathlib import Path
from unittest.mock import patch

import app as api_app
import inbox as inbox_mod
import super_agent
import team_share


class SuperAgentTests(unittest.TestCase):
    def test_peer_delegation_preserves_packages_in_original_inbox(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = super_agent.SuperAgentStore(Path(tmp) / "agent.sqlite3")
            store.set_config("carol", enabled=False, allow_new_thread=False, rules="")
            msg = {"id": "package-delegate", "from": "alice", "text": "请交给负责人处理", "collab_id": "package-collab",
                   "forward_package": {"version": 1, "messages": [{"id": "a1", "text": "文件在附件"}],
                                       "assets": [{"id": "asset1", "name": "report.pdf"}]}}
            with patch.object(super_agent, "collect_user_targets", return_value=([], [])), \
                 patch.object(super_agent, "_known_users", return_value={"alice", "bob", "carol"}), \
                 patch.object(super_agent, "_update_inbox_agent_state") as updated, \
                 patch.object(super_agent, "deliver_inbox_message") as deliver:
                info = super_agent.route_inbox_message("bob", msg, store=store,
                    lookup_workspace=lambda user: {"id": "synthetic"}, workspace_machines_fn=lambda entry: [{"id": "local"}],
                    bridge_request_fn=lambda *args, **kwargs: None, team_store=None, machine_names=None, archive_store=None,
                    package_dispatch_fn=lambda *args: None,
                    router_fn=lambda prompt: {"action": "delegate_peer", "delegate_to": "carol"})
            self.assertEqual(info["status"], "held")
            self.assertIn("完整消息包", info["reason"])
            deliver.assert_not_called()
            self.assertEqual(msg["forward_package"]["assets"][0]["name"], "report.pdf")
            self.assertTrue(any(call.args[2].get("status") == "held" for call in updated.call_args_list))

    def test_text_peer_delegation_advances_bounded_collaboration_round(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = super_agent.SuperAgentStore(Path(tmp) / "agent.sqlite3")
            store.set_config("carol", enabled=False, allow_new_thread=False, rules="")
            msg = {"id": "package-delegate", "from": "alice", "text": "请交给负责人处理", "collab_id": "package-collab", "collab_round": 7,
                   "forward_package": {"version": 1, "messages": [{"id": "a1", "text": "文件在附件"}],
                                       "assets": [{"id": "asset1", "name": "report.pdf"}]}}
            msg.pop("forward_package")
            with patch.object(super_agent, "collect_user_targets", return_value=([], [])), \
                 patch.object(super_agent, "_known_users", return_value={"alice", "bob", "carol"}), \
                 patch.object(super_agent, "_update_inbox_agent_state") as updated, \
                 patch.object(super_agent, "deliver_inbox_message") as deliver:
                info = super_agent.route_inbox_message("bob", msg, store=store,
                    lookup_workspace=lambda user: {"id": "synthetic"}, workspace_machines_fn=lambda entry: [{"id": "local"}],
                    bridge_request_fn=lambda *args, **kwargs: None, team_store=None, machine_names=None, archive_store=None,
                    package_dispatch_fn=lambda *args: None,
                    router_fn=lambda prompt: {"action": "delegate_peer", "delegate_to": "carol"})
            self.assertEqual(info["status"], "delegated")
            deliver.assert_called_once()
            self.assertEqual(deliver.call_args.kwargs["collab_round"], 8)
            self.assertEqual(deliver.call_args.kwargs["collab_id"], "package-collab")

    def test_store_config_and_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = super_agent.SuperAgentStore(Path(tmp) / "sa.sqlite3")
            cfg0 = store.get_config("wanli")
            # Default personal secretary is ON for every user
            self.assertTrue(cfg0["enabled"])
            self.assertTrue(cfg0["auto_reply"])
            self.assertTrue(cfg0["allow_new_thread"])

            cfg1 = store.set_config("wanli", enabled=False, allow_new_thread=False, rules="UI 问题发给 work-anywhere")
            self.assertFalse(cfg1["enabled"])
            self.assertFalse(cfg1["allow_new_thread"])
            self.assertEqual(cfg1["rules"], "UI 问题发给 work-anywhere")
            self.assertEqual(store.get_config("wanli")["rules"], "UI 问题发给 work-anywhere")

            store.upsert_summary("wanli", "default:name:knowyou", project_name="knowyou", summary="知识库仓库", keywords="知识库、笔记")
            store.upsert_summary("yuhao", "cbcr:name:atrec", project_name="atrec", summary="推荐系统实验", keywords="推荐、实验")
            self.assertEqual([s["project_name"] for s in store.list_summaries("wanli")], ["knowyou"])
            self.assertEqual([s["project_name"] for s in store.list_summaries("yuhao")], ["atrec"])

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
        job_state = {"status": "running", "final_message": ""}
        thread_history = [
            {"id": "u-old", "role": "user", "text": "旧问题"},
            {"id": "a-old", "role": "assistant", "phase": "final_answer", "text": "旧回复"},
        ]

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
                if self.path.startswith(f"/threads/{t_work}/file"):
                    if "README.md" in self.path:
                        return self._send(200, {"name": "README.md", "text": "# Work Anywhere\n手机端远程控制 Codex/Claude/Gemini 网页工作台。"})
                    return self._send(404, {"error": "No file"})
                if self.path.startswith(f"/threads/{t_work}"):
                    return self._send(200, {"messages": list(thread_history)})
                if self.path.startswith(f"/jobs/{'a' * 32}"):
                    return self._send(200, {
                        "id": "a" * 32,
                        "thread_id": t_work,
                        "status": job_state["status"],
                        "final_message": job_state["final_message"],
                        "reply_message_id": job_state.get("reply_message_id"),
                    })
                return self._send(404, {"error": "Not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length)) if length else {}
                if self.path == f"/threads/{t_work}/forward":
                    ids = body.get('message_ids') or []
                    selected = [row for row in thread_history if row['id'] in ids]
                    if len(selected) != len(ids): return self._send(409, {'error': 'Message unavailable'})
                    return self._send(200, {'version': 1, 'package': {'version': 1, 'source_thread_id': t_work,
                        'messages': [{key: row[key] for key in ('id', 'role', 'text')} | {'attachments': [], 'links': []}
                                     for row in selected], 'issues': []}, 'assets': []})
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
            # Verify project summaries are injected into the router prompt!
            self.assertIn("手机端远程控制网页工作台", prompt)
            if "按钮对齐" in prompt:
                return {"action": "route_thread", "target_index": 1, "reason": "匹配网页主题会话"}
            if "先这样吧" in prompt:
                return {"action": "no_action", "target_index": 0, "reason": "确认结果，无需继续执行"}
            return {"action": "hold", "target_index": 0, "reason": "意图不明确"}

        def fake_summarizer(prompt: str) -> dict:
            self.assertNotIn("wa-team-yuhao", prompt)
            return {
                "1": {"summary": "手机端远程控制网页工作台（含主题、收件箱与多设备桥接）", "keywords": "网页、主题、猫头鹰、收件箱"},
                "2": {"summary": "科研实验分析与论文写作知识库", "keywords": "实验、论文、知识库"},
            }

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
                 patch.object(super_agent, "call_router_llm", side_effect=fake_router), \
                 patch.object(super_agent, "call_summarizer_llm", side_effect=fake_summarizer):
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
                    self.assertEqual(routed_msg["agent"]["reply_status"], "watching")
                    self.assertEqual(routed_msg["agent"]["reply_to"], "yuhao")
                    self.assertTrue(routed_msg["read"])
                    # Verified 409 -> automatic retry with mode="queue"
                    self.assertEqual([r[0] for r in received_turns], ["409", "202"])
                    self.assertEqual(received_turns[1][1]["mode"], "queue")
                    self.assertIn("【来自 yuhao 的转发】急，手机端有点歪", received_turns[1][1]["text"])

                    # 2b. Disable Super Agent on yuhao for this single-hop test so we inspect raw auto-reply cleanly
                    req_json("yuhao", "/api/super-agent/config", {"enabled": False})
                    prompts_before_reply = len(seen_prompts)

                    # Simulate target thread completing its turn with a new assistant answer
                    watches = sa_store.list_active_watches()
                    self.assertEqual(len(watches), 1)
                    # While still running, poll keeps watching
                    st_w0 = super_agent.poll_watch_once(
                        watches[0],
                        store=sa_store,
                        lookup_workspace=api_app.Handler.lookup_workspace,
                        workspace_machines_fn=api_app.workspace_machines,
                        bridge_request_fn=api_app.bridge_request,
                        team_store=t_store,
                    )
                    self.assertEqual(st_w0, "watching")

                    thread_history.append({"id": "u-new", "role": "user", "text": received_turns[1][1]["text"]})
                    thread_history.append({"id": "a-new", "role": "assistant", "phase": "final_answer", "text": "猫头鹰按钮已居中修复并部署完成！"})
                    job_state["status"] = "completed"
                    job_state["final_message"] = "简短摘要"

                    st_w1 = super_agent.poll_watch_once(
                        watches[0],
                        store=sa_store,
                        lookup_workspace=api_app.Handler.lookup_workspace,
                        workspace_machines_fn=api_app.workspace_machines,
                        bridge_request_fn=api_app.bridge_request,
                        team_store=t_store,
                    )
                    self.assertEqual(st_w1, "replied")
                    self.assertEqual(len(sa_store.list_active_watches()), 0)

                    # Verify yuhao received the full assistant reply automatically with auto_reply=True & round=2
                    _, yuhao_ib = req_json("yuhao", "/api/inbox")
                    self.assertEqual(len(yuhao_ib["messages"]), 1)
                    reply_msg = yuhao_ib["messages"][0]
                    self.assertEqual(reply_msg["from"], "wanli")
                    self.assertEqual(reply_msg["text"], "猫头鹰按钮已居中修复并部署完成！")
                    self.assertTrue(reply_msg.get("auto_reply"))
                    self.assertEqual(reply_msg.get("collab_round"), 2)
                    self.assertFalse(reply_msg["read"])
                    time.sleep(0.05)
                    self.assertEqual(len(seen_prompts), prompts_before_reply)

                    # Verify wanli's original inbox message now shows reply_status == 'sent'
                    _, wanli_ib_after = req_json("wanli", "/api/inbox")
                    updated_orig = next(m for m in wanli_ib_after["messages"] if m["id"] == msg_id)
                    self.assertEqual(updated_orig["agent"]["reply_status"], "sent")
                    self.assertIn("猫头鹰按钮已居中修复", updated_orig["agent"]["reply_preview"])

                    # 2c. Manual one-click reply forward endpoint works too
                    thread_history.append({"id": "a-new-2", "role": "assistant", "phase": "final_answer", "text": "补充：手机端也已验证通过"})
                    job_state['reply_message_id'] = 'a-new-2'
                    st_man, man_res = req_json("wanli", f"/api/super-agent/reply/{msg_id}", {
                        'to': 'yuhao', 'request_id': uuid.uuid4().hex, 'repeat_of': reply_msg['id']})
                    self.assertEqual(st_man, 200)
                    self.assertTrue(man_res["ok"])
                    _, yuhao_ib2 = req_json("yuhao", "/api/inbox")
                    self.assertEqual(len(yuhao_ib2["messages"]), 2)
                    manual = yuhao_ib2['messages'][0]
                    self.assertEqual(manual['forward_package']['messages'][0]['text'], '补充：手机端也已验证通过')
                    self.assertEqual(manual['forward_package']['messages'][0]['id'], 'a-new-2')
                    self.assertEqual(manual['forward_package']['assets'], [])

                    # 3. Trivial confirmation message -> zero-token no_action, NOT dispatched!
                    prompts_before_ack = len(seen_prompts)
                    turns_before_ack = len(received_turns)
                    _, sent_ack = req_json("yuhao", "/api/inbox/send", {"to": "wanli", "text": "收到，谢谢！"})
                    ack_msg = None
                    for _ in range(40):
                        _, ib_ack = req_json("wanli", "/api/inbox")
                        ack_msg = next((m for m in ib_ack["messages"] if m["id"] == sent_ack["id"]), None)
                        if ack_msg and ack_msg.get("agent", {}).get("status") == "no_action":
                            break
                        time.sleep(0.05)
                    self.assertEqual(ack_msg["agent"]["status"], "no_action")
                    self.assertFalse(ack_msg["read"])
                    self.assertEqual(len(seen_prompts), prompts_before_ack)
                    self.assertEqual(len(received_turns), turns_before_ack)

                    # 3b. Nuanced confirmation -> LLM decides no_action, NOT dispatched!
                    _, sent_ack2 = req_json("yuhao", "/api/inbox/send", {"to": "wanli", "text": "这个方案我觉得可以，先这样吧"})
                    ack_msg2 = None
                    for _ in range(40):
                        _, ib_ack2 = req_json("wanli", "/api/inbox")
                        ack_msg2 = next((m for m in ib_ack2["messages"] if m["id"] == sent_ack2["id"]), None)
                        if ack_msg2 and ack_msg2.get("agent", {}).get("status") == "no_action":
                            break
                        time.sleep(0.05)
                    self.assertEqual(ack_msg2["agent"]["status"], "no_action")
                    self.assertEqual(len(received_turns), turns_before_ack)

                    # 4. Ambiguous message -> held unread in inbox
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

                    # 5. Route history & per-user summaries strictly isolated
                    _, sa_state = req_json("wanli", "/api/super-agent")
                    self.assertEqual(len(sa_state["routes"]), 4)
                    self.assertEqual(len(sa_state["summaries"]), 2)
                    self.assertTrue(any(s["project_name"] == "work-anywhere" for s in sa_state["summaries"]))
                    # yuhao MUST NOT see wanli's project summaries
                    _, yuhao_sa = req_json("yuhao", "/api/super-agent")
                    self.assertEqual(yuhao_sa["summaries"], [])
                    # Also verify refresh endpoint works for wanli
                    st_ref, ref_res = req_json("wanli", "/api/super-agent/summaries/refresh", {"force": False})
                    self.assertEqual(st_ref, 200)
                    self.assertEqual(len(ref_res["summaries"]), 2)
                finally:
                    api_srv.shutdown()
                    api_srv.server_close()
        bridge.shutdown()
        bridge.server_close()

    def test_watch_failure_marks_unread_and_no_reply_sent(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ws_file = tmp_path / "ws.json"
            ws_file.write_text(json.dumps({
                "wanli": {"machines": [{"id": "default", "label": "我的电脑", "bridge_port": 19999, "bridge_token_file": str(tmp_path / "t")}]},
                "yuhao": {"machines": []},
            }), encoding="utf-8")
            inbox_dir = tmp_path / "inbox"
            sa_store = super_agent.SuperAgentStore(tmp_path / "sa.sqlite3")
            with patch.object(inbox_mod, "WORKSPACES_FILE", ws_file), \
                 patch.object(inbox_mod, "INBOX_DIR", inbox_dir):
                orig = inbox_mod.deliver_inbox_message("yuhao", "wanli", "请跑一下单测")
                super_agent._update_inbox_agent_state("wanli", orig["id"], {"status": "routed", "reply_status": "watching"}, mark_read=True)
                watch = sa_store.create_watch(
                    user="wanli",
                    msg_id=orig["id"],
                    from_user="yuhao",
                    reply_to="yuhao",
                    machine_id="default",
                    thread_id="11111111-1111-4111-8111-111111111111",
                    job_id="b" * 32,
                )
                def fake_bridge(path, payload=None, base=None, token_file=None):
                    if path.startswith("/jobs/"):
                        return 200, {"status": "failed", "error": "命令执行异常"}
                    return 404, {}
                res = super_agent.poll_watch_once(
                    watch,
                    store=sa_store,
                    lookup_workspace=lambda u: {"machines": [{"id": "default", "label": "我的电脑", "bridge_port": 19999, "bridge_token_file": str(tmp_path / "t")}]} if u == "wanli" else None,
                    workspace_machines_fn=api_app.workspace_machines,
                    bridge_request_fn=fake_bridge,
                    team_store=None,
                )
                self.assertEqual(res, "failed")
                # yuhao gets a human_notice alert (NOT a broken auto-reply turn)
                yuhao_msgs = inbox_mod._load_inbox("yuhao")
                self.assertEqual(len(yuhao_msgs), 1)
                self.assertTrue(yuhao_msgs[0].get("human_notice"))
                self.assertIn("需要人类处理", yuhao_msgs[0]["text"])
                # wanli's message must be flipped back to unread with need_human + error
                wanli_msg = inbox_mod._load_inbox("wanli")[0]
                self.assertFalse(wanli_msg["read"])
                self.assertEqual(wanli_msg["agent"]["status"], "need_human")
                self.assertEqual(wanli_msg["agent"]["reply_status"], "failed")
                self.assertIn("命令执行异常", wanli_msg["agent"]["reply_error"])

    def test_multi_round_autonomous_iteration_until_concluded_and_need_human(self):
        t_wanli = "11111111-1111-4111-8111-111111111111"
        t_yuhao = "22222222-2222-4222-8222-222222222222"
        p_wanli = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        p_yuhao = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        histories = {t_wanli: [], t_yuhao: []}
        jobs = {}
        prompts = []

        def fake_bridge(path, payload=None, base=None, token_file=None):
            if path == "/projects":
                if base == "wanli-b":
                    return 200, {"online": True, "provider": "codex", "projects": [{"id": p_wanli, "name": "backend", "provider": "codex", "threads": [{"id": t_wanli, "title": "修复后端接口", "updated_at": 100}]}]}
                return 200, {"online": True, "provider": "codex", "projects": [{"id": p_yuhao, "name": "frontend", "provider": "codex", "threads": [{"id": t_yuhao, "title": "联调登录页", "updated_at": 100}]}]}
            if path.startswith("/threads/") and path.endswith("/turns"):
                tid = path.split("/")[2]
                jid = ("c" if tid == t_wanli else "d") + f"{len(jobs):031d}"
                histories[tid].append({"id": f"u-{jid}", "role": "user", "text": payload["text"]})
                if tid == t_wanli:
                    histories[tid].append({"id": f"a-{jid}", "role": "assistant", "phase": "final_answer", "text": "后端已查到 500 原因，请前端把 token 放进 Authorization 头后复测"})
                else:
                    histories[tid].append({"id": f"a-{jid}", "role": "assistant", "phase": "final_answer", "text": "前端已改用 Authorization 头并复测通过，问题已彻底解决！"})
                jobs[jid] = {"id": jid, "thread_id": tid, "status": "completed", "final_message": ""}
                return 202, {"job_id": jid, "thread_id": tid, "status": "running"}
            if path.startswith("/jobs/"):
                jid = path.split("/")[2].split("?")[0]
                return 200, jobs[jid]
            if path.startswith("/threads/"):
                tid = path.split("/")[2].split("?")[0]
                if "/file" in path:
                    return 404, {}
                return 200, {"messages": list(histories.get(tid, []))}
            return 404, {}

        def fake_router(prompt: str) -> dict:
            prompts.append(prompt)
            if "彻底解决" in prompt:
                return {"action": "concluded", "target_index": 0, "reason": "双方联调验证通过，已得出最终结论"}
            if "需要人类提供生产密码" in prompt:
                return {"action": "need_human", "target_index": 0, "reason": "缺少生产环境密钥，需人类提供"}
            return {"action": "route_thread", "target_index": 1, "reason": "继续在对应仓库推进"}

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ws_file = tmp_path / "ws.json"
            ws_data = {
                "wanli": {"machines": [{"id": "m-w", "label": "W", "base": "wanli-b", "token_file": "t"}]},
                "yuhao": {"machines": [{"id": "m-y", "label": "Y", "base": "yuhao-b", "token_file": "t"}]},
            }
            ws_file.write_text(json.dumps(ws_data), encoding="utf-8")
            inbox_dir = tmp_path / "inbox"
            sa_store = super_agent.SuperAgentStore(tmp_path / "sa.sqlite3")
            sa_store.upsert_summary("wanli", "m-w:name:backend", project_name="backend", summary="后端API")
            sa_store.upsert_summary("yuhao", "m-y:name:frontend", project_name="frontend", summary="前端Web")

            def lookup(u):
                return ws_data.get(u)

            def wm(entry):
                return entry["machines"]

            with patch.object(inbox_mod, "WORKSPACES_FILE", ws_file), \
                 patch.object(inbox_mod, "INBOX_DIR", inbox_dir), \
                 patch.object(super_agent, "call_router_llm", side_effect=fake_router):
                # Round 1: yuhao (from t_yuhao) sends bug report to wanli
                m1 = inbox_mod.deliver_inbox_message(
                    "yuhao", "wanli", "登录接口返回 500，帮忙排查一下",
                    source_thread_id=t_yuhao, source_machine_id="m-y",
                )
                cid = m1["collab_id"]
                r1 = super_agent.route_inbox_message(
                    "wanli", m1, store=sa_store, lookup_workspace=lookup, workspace_machines_fn=wm,
                    bridge_request_fn=fake_bridge, team_store=None, machine_names=None, archive_store=None,
                )
                self.assertEqual(r1["status"], "routed")
                self.assertEqual(r1["reply_status"], "watching")

                # Poll synchronously until no active watches remain (Round 1 -> Round 2 -> Round 3 concluded!)
                def sync_spawn(peer, delivered_msg):
                    super_agent.route_inbox_message(
                        peer, delivered_msg, store=sa_store, lookup_workspace=lookup, workspace_machines_fn=wm,
                        bridge_request_fn=fake_bridge, team_store=None, machine_names=None, archive_store=None,
                    )

                steps = 0
                while sa_store.list_active_watches() and steps < 5:
                    for w in sa_store.list_active_watches():
                        super_agent.poll_watch_once(
                            w, store=sa_store, lookup_workspace=lookup, workspace_machines_fn=wm,
                            bridge_request_fn=fake_bridge, team_store=None, spawn_route_fn=sync_spawn,
                        )
                    steps += 1

                # Verify Round 2 prompt on yuhao highlighted ★原协作会话 (t_yuhao)!
                self.assertTrue(any("★原协作会话" in p for p in prompts))
                # Verify collaboration converged & stopped automatically on Round 3!
                self.assertEqual(len(sa_store.list_active_watches()), 0)
                self.assertTrue(sa_store.is_collab_stopped(cid))
                wanli_latest = inbox_mod._load_inbox("wanli")[0]
                self.assertEqual(wanli_latest["collab_round"], 3)
                self.assertEqual(wanli_latest["agent"]["status"], "concluded")
                self.assertFalse(wanli_latest["read"])

                # Scenario B: need_human stops iteration & notifies BOTH humans
                m_blk = inbox_mod.deliver_inbox_message("yuhao", "wanli", "这里卡住了，需要人类提供生产密码")
                r_blk = super_agent.route_inbox_message(
                    "wanli", m_blk, store=sa_store, lookup_workspace=lookup, workspace_machines_fn=wm,
                    bridge_request_fn=fake_bridge, team_store=None, machine_names=None, archive_store=None,
                )
                self.assertEqual(r_blk["status"], "need_human")
                self.assertTrue(sa_store.is_collab_stopped(m_blk["collab_id"]))
                wanli_blk = next(m for m in inbox_mod._load_inbox("wanli") if m["id"] == m_blk["id"])
                self.assertFalse(wanli_blk["read"])
                yuhao_notice = inbox_mod._load_inbox("yuhao")[0]
                self.assertTrue(yuhao_notice.get("human_notice"))
                self.assertIn("缺少生产环境密钥", yuhao_notice["text"])

    def test_team_roles_and_developer_delegates_to_project_manager(self):
        t_mgr = "55555555-5555-4555-8555-555555555555"
        p_mgr = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
        dispatched = []
        seen_prompts = []

        def fake_bridge(path, payload=None, base=None, token_file=None):
            if path == "/projects":
                if base == "mgr-b":
                    return 200, {"online": True, "provider": "codex", "projects": [{"id": p_mgr, "name": "work-anywhere", "provider": "codex", "threads": [{"id": t_mgr, "title": "Work Anywhere 需求池", "updated_at": 500}]}]}
                return 200, {"online": True, "provider": "codex", "projects": []}
            if path == f"/threads/{t_mgr}/turns":
                dispatched.append(payload["text"])
                return 202, {"job_id": "e" * 32, "thread_id": t_mgr, "status": "running"}
            if path.startswith("/threads/"):
                return 200, {"messages": []}
            return 404, {}

        def fake_router(prompt: str) -> dict:
            seen_prompts.append(prompt)
            if "【当前用户自身角色】yuhao" in prompt:
                self.assertIn("Work Anywhere 项目管理者", prompt)
                return {"action": "delegate_peer", "target_index": 0, "delegate_to": "lipengwan267", "reason": "Work Anywhere 需求转交项目管理者万里"}
            if "【当前用户自身角色】lipengwan267" in prompt:
                return {"action": "route_thread", "target_index": 1, "reason": "由项目管理者在 work-anywhere 仓库处理"}
            return {"action": "hold", "target_index": 0, "reason": "other"}

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ws_file = tmp_path / "ws.json"
            ws_data = {
                "lipengwan267": {"machines": [{"id": "default", "label": "W", "base": "mgr-b", "token_file": "t"}]},
                "yuhao": {"machines": []},
                "jontyhuang": {"machines": []},
            }
            ws_file.write_text(json.dumps(ws_data), encoding="utf-8")
            inbox_dir = tmp_path / "inbox"
            sa_store = super_agent.SuperAgentStore(tmp_path / "sa.sqlite3")
            sa_store.upsert_summary("lipengwan267", "default:name:work-anywhere", project_name="work-anywhere", summary="Work Anywhere 远程协作工作台")

            with patch.object(api_app, "WORKSPACES", ws_file), \
                 patch.object(inbox_mod, "WORKSPACES_FILE", ws_file), \
                 patch.object(inbox_mod, "INBOX_DIR", inbox_dir), \
                 patch.object(api_app.Handler, "team_store", api_app.TeamShareStore(tmp_path / "team.sqlite3")), \
                 patch.object(api_app.Handler, "machine_names", api_app.MachineNames(tmp_path / "preferences")), \
                 patch.object(api_app.Handler, "archive_store", api_app.ArchiveStore(tmp_path / "preferences")), \
                 patch.object(api_app.Handler, "super_agent_store", sa_store), \
                 patch.object(api_app.Handler, "super_agent_bridge_request", staticmethod(fake_bridge)), \
                 patch.object(api_app.Handler, "super_agent_workspace_machines", staticmethod(lambda e: e["machines"])), \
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

                    # Verify team directory & inbox user labels expose role positioning
                    _, st_y = req_json("yuhao", "/api/super-agent")
                    self.assertIn("联合开发者", st_y["config"]["role"])
                    self.assertEqual(len(st_y["team_directory"]), 3)
                    _, ulist = req_json("yuhao", "/api/inbox/users")
                    mgr_u = next(u for u in ulist["users"] if u["id"] == "lipengwan267")
                    self.assertIn("项目管理者", mgr_u["label"])

                    # yuhao asks yuhao's Super Agent about a Work Anywhere feature -> delegates to lipengwan267 -> dispatched to work-anywhere!
                    code, ask_res = req_json("yuhao", "/api/super-agent/ask", {
                        "text": "Work Anywhere 手机端希望加一个导出对话按钮，帮忙推进一下",
                    })
                    self.assertEqual(code, 200)
                    self.assertTrue(ask_res["ok"])
                    self.assertEqual(ask_res["agent"]["status"], "delegated")
                    self.assertEqual(ask_res["agent"]["delegate_to"], "lipengwan267")

                    # Wait briefly for lipengwan267's Super Agent to automatically route to work-anywhere
                    for _ in range(40):
                        if dispatched:
                            break
                        time.sleep(0.05)
                    self.assertEqual(len(dispatched), 1)
                    self.assertIn("导出对话按钮", dispatched[0])
                finally:
                    api_srv.shutdown()
                    api_srv.server_close()


if __name__ == "__main__":
    unittest.main()
