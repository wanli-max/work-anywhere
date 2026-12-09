import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

import app as api_app
import inbox as inbox_mod
import plan_mode
import super_agent


class PlanModeTests(unittest.TestCase):
    def test_parse_lines_and_period_keys(self):
        lines = plan_mode.parse_plan_lines(
            "1. 修复登录页按钮样式\n"
            "- [ ] 跑完消融实验并整理表格\n"
            "• 下午3点开组会\n"
            "\n"
        )
        self.assertEqual(lines, ["修复登录页按钮样式", "跑完消融实验并整理表格", "下午3点开组会"])
        dk, dl = plan_mode.current_period_key("daily")
        wk, wl = plan_mode.current_period_key("weekly")
        self.assertRegex(dk, r"^\d{4}-\d{2}-\d{2}$")
        self.assertRegex(wk, r"^\d{4}-W\d{2}$")
        self.assertIn("周", dl)
        self.assertIn("第", wl)

    def test_e2e_plan_arrange_execute_progress_and_isolation(self):
        t_work = "11111111-1111-4111-8111-111111111111"
        t_new = "22222222-2222-4222-8222-222222222222"
        p_work = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        p_exp = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        job_states = {}
        histories = {t_work: [], t_new: []}

        def fake_bridge(path, payload=None, base=None, token_file=None):
            if path == "/projects":
                return 200, {
                    "online": True,
                    "provider": "multi",
                    "projects": [
                        {
                            "id": p_work,
                            "name": "work-anywhere",
                            "provider": "codex",
                            "threads": [{"id": t_work, "title": "网页主题与进度条", "updated_at": 300}],
                        },
                        {
                            "id": p_exp,
                            "name": "spark",
                            "provider": "gemini",
                            "threads": [],
                        },
                    ],
                }
            if path == f"/threads/{t_work}/turns":
                jid = "a" * 32
                histories[t_work].append({"id": "u1", "role": "user", "text": payload["text"]})
                job_states[jid] = {"id": jid, "thread_id": t_work, "status": "running", "events": [{"t": 1}, {"t": 2}, {"t": 3}]}
                return 202, {"job_id": jid, "thread_id": t_work, "status": "running"}
            if path == f"/projects/{p_exp}/threads":
                jid = "b" * 32
                histories[t_new].append({"id": "u2", "role": "user", "text": payload["text"]})
                job_states[jid] = {"id": jid, "thread_id": t_new, "status": "completed", "final_message": "消融实验汇总已完成"}
                histories[t_new].append({"id": "a2", "role": "assistant", "phase": "final_answer", "text": "消融实验汇总表格已生成并验证通过"})
                return 202, {"job_id": jid, "thread_id": t_new, "status": "running"}
            if path.startswith("/jobs/"):
                jid = path.split("/")[2].split("?")[0]
                return 200, job_states[jid]
            if path.startswith("/threads/"):
                tid = path.split("/")[2].split("?")[0]
                if "/file" in path:
                    return 404, {}
                return 200, {"messages": list(histories.get(tid, []))}
            return 404, {}

        def fake_arranger(prompt: str) -> dict:
            self.assertIn("work-anywhere", prompt)
            self.assertIn("spark", prompt)
            return {
                "1": {"action": "route_thread", "target_index": 1, "reason": "匹配网页主题会话", "exec_prompt": ""},
                "2": {"action": "new_thread", "target_index": 2, "reason": "在 spark 仓库新建实验会话", "exec_prompt": "运行消融实验并整理结果"},
                "3": {"action": "manual", "target_index": 0, "reason": "线下会议人工参与", "exec_prompt": ""},
            }

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ws_file = tmp_path / "ws.json"
            ws_data = {
                "wanli": {"machines": [{"id": "default", "label": "我的电脑", "base": "b1", "token_file": "t"}]},
                "yuhao": {"machines": []},
            }
            ws_file.write_text(json.dumps(ws_data), encoding="utf-8")
            inbox_dir = tmp_path / "inbox"
            sa_store = super_agent.SuperAgentStore(tmp_path / "sa.sqlite3")
            sa_store.upsert_summary("wanli", "default:name:work-anywhere", project_name="work-anywhere", summary="网页工作台")
            sa_store.upsert_summary("wanli", "default:name:spark", project_name="spark", summary="科研实验流水线")
            p_store = plan_mode.PlanStore(tmp_path / "plans.sqlite3")

            with patch.object(api_app, "WORKSPACES", ws_file), \
                 patch.object(inbox_mod, "WORKSPACES_FILE", ws_file), \
                 patch.object(inbox_mod, "INBOX_DIR", inbox_dir), \
                 patch.object(api_app.Handler, "team_store", api_app.TeamShareStore(tmp_path / "team.sqlite3")), \
                 patch.object(api_app.Handler, "machine_names", api_app.MachineNames(tmp_path / "preferences")), \
                 patch.object(api_app.Handler, "archive_store", api_app.ArchiveStore(tmp_path / "preferences")), \
                 patch.object(api_app.Handler, "super_agent_store", sa_store), \
                 patch.object(api_app.Handler, "plan_store", p_store), \
                 patch.object(api_app.Handler, "super_agent_bridge_request", staticmethod(fake_bridge)), \
                 patch.object(api_app.Handler, "super_agent_workspace_machines", staticmethod(lambda e: e["machines"])), \
                 patch.object(plan_mode, "call_plan_arranger_llm", side_effect=fake_arranger):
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

                    # 1. Batch add 3 weekly plan items
                    st, res = req_json("wanli", "/api/plans/tasks", {
                        "scope": "weekly",
                        "text": "1. 优化计划模式进度条\n2. 跑完 spark 消融实验\n3. 周五下午开组会",
                    })
                    self.assertEqual(st, 200)
                    self.assertEqual(res["stats"]["total"], 3)
                    self.assertEqual(res["stats"]["overall_progress"], 0)

                    # Strict isolation: yuhao sees 0 tasks
                    _, y_res = req_json("yuhao", "/api/plans?scope=weekly")
                    self.assertEqual(y_res["stats"]["total"], 0)

                    # 2. Arrange & execute all
                    st2, run_res = req_json("wanli", "/api/plans/run", {"scope": "weekly"})
                    self.assertEqual(st2, 200)
                    t1, t2, t3 = run_res["tasks"]
                    self.assertEqual(t1["status"], "running")
                    self.assertEqual(t1["project_name"], "work-anywhere")
                    self.assertEqual(t2["status"], "running")
                    self.assertEqual(t2["project_name"], "spark")
                    self.assertEqual(t3["status"], "need_human")
                    self.assertGreater(run_res["stats"]["overall_progress"], 0)

                    # 3. Poll watcher once: t1 climbs in progress while running, t2 completes at 100%!
                    for active_t in p_store.list_active_running_tasks():
                        plan_mode.poll_plan_task_once(
                            active_t,
                            plan_store=p_store,
                            lookup_workspace=api_app.Handler.lookup_workspace,
                            workspace_machines_fn=lambda e: e["machines"],
                            bridge_request_fn=fake_bridge,
                            team_store=None,
                        )
                    _, mid = req_json("wanli", "/api/plans?scope=weekly")
                    mt1, mt2, mt3 = mid["tasks"]
                    self.assertEqual(mt1["status"], "running")
                    self.assertGreaterEqual(mt1["progress"], 52)
                    self.assertEqual(mt2["status"], "done")
                    self.assertEqual(mt2["progress"], 100)
                    self.assertIn("消融实验汇总表格", mt2["result_summary"])

                    # 4. Complete t1 & toggle manual t3 -> 100% overall progress!
                    histories[t_work].append({"id": "a1", "role": "assistant", "phase": "final_answer", "text": "进度条样式已优化完成"})
                    job_states["a" * 32]["status"] = "completed"
                    for active_t in p_store.list_active_running_tasks():
                        plan_mode.poll_plan_task_once(
                            active_t,
                            plan_store=p_store,
                            lookup_workspace=api_app.Handler.lookup_workspace,
                            workspace_machines_fn=lambda e: e["machines"],
                            bridge_request_fn=fake_bridge,
                            team_store=None,
                        )
                    _, done_all = req_json("wanli", f"/api/plans/tasks/{mt3['id']}/toggle", {"scope": "weekly"})
                    self.assertEqual(done_all["stats"]["done"], 3)
                    self.assertEqual(done_all["stats"]["overall_progress"], 100)
                    self.assertEqual(done_all["stats"]["done_percent"], 100)
                finally:
                    api_srv.shutdown()
                    api_srv.server_close()


if __name__ == "__main__":
    unittest.main()
