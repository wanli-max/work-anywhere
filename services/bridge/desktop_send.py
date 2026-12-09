"""Deliver a user-confirmed message through the running desktop app's tool pipe.

Invoked in a short-lived process so the bridge can bound the IPC wait.
"""
import json
import os
import struct
import sys
import uuid


def call_tool(thread_id: str, tool: str, arguments: dict) -> dict:
    pipes = [name for name in os.listdir(r"\\.\pipe") if name.startswith("codex-app-tools-")]
    if len(pipes) != 1:
        raise RuntimeError("请打开一个 Codex 桌面窗口后重试")
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "namespace": "codex_app", "tool": tool,
        "threadId": thread_id, "callerSource": "codex",
        "callId": "working996-" + uuid.uuid4().hex,
        "turnId": "working996-" + uuid.uuid4().hex,
        "arguments": arguments}}
    with open("\\\\.\\pipe\\" + pipes[0], "r+b", buffering=0) as pipe:
        def read_exact(size: int) -> bytes:
            data = b""
            while len(data) < size:
                part = pipe.read(size - len(data))
                if not part:
                    raise RuntimeError("Codex 桌面连接已关闭")
                data += part
            return data
        body = json.dumps(request, ensure_ascii=False).encode("utf-8")
        pipe.write(struct.pack("<I", len(body)) + body)
        size = struct.unpack("<I", read_exact(4))[0]
        if size > 4_000_000:
            raise RuntimeError("Codex 桌面响应过大")
        response = json.loads(read_exact(size))
    if "error" in response:
        raise RuntimeError(response["error"].get("message", "桌面发送失败"))
    result = response["result"]
    if not result.get("success"):
        raise RuntimeError(" ".join(item.get("text", "") for item in result.get("contentItems", []))[:1500])
    return result


def send(thread_id: str, prompt: str, model: str | None = None) -> dict:
    call_tool(thread_id, "send_message_to_thread", {"threadId": thread_id, "prompt": prompt,
              **({"model": model} if model else {})})
    return {"delivered": True}


def result_data(result):
    return json.loads(next(item['text'] for item in result['contentItems'] if item.get('text')))


def create(thread_id: str, cwd: str, prompt: str, model: str | None = None, title: str | None = None) -> dict:
    from pathlib import Path
    projects = result_data(call_tool(thread_id, 'list_projects', {}))['projects']
    target = next((p for p in projects if p.get('projectKind') == 'local'
                   and p.get('path') and Path(p['path']).resolve() == Path(cwd).resolve()), None)
    if target is None:
        raise RuntimeError('桌面中找不到对应项目，请在电脑端打开该项目后重试')
    data = result_data(call_tool(thread_id, 'create_thread', {
        'prompt': prompt, **({'model': model} if model else {}),
        **({'title': title} if title else {}),
        'target': {'type': 'project', 'projectId': target['projectId'],
                   'environment': {'type': 'local'}}}))
    if not data.get('threadId'):
        raise RuntimeError('桌面未返回会话编号，请先检查桌面是否已创建，勿重复提交')
    return {'delivered': True, 'thread_id': data['threadId']}


def rename(thread_id: str, title: str) -> dict:
    call_tool(thread_id, "set_thread_title", {"threadId": thread_id, "title": title})
    return {"renamed": True, "title": title}


def statuses(thread_id: str) -> dict:
    result = call_tool(thread_id, "list_threads", {"limit": 50})
    data = json.loads(next(item["text"] for item in result["contentItems"] if item.get("text")))
    return {"threads": [{"id": t["id"], "status": t.get("status"),
                         "updated_at": t.get("updatedAt"), "unread": t.get("isUnread", False)}
                        for t in data.get("pinnedThreads", []) + data.get("threads", [])
                        if t.get("kind") == "codex" and t.get("hostId") in (None, "local")]}


if __name__ == "__main__":
    try:
        request = json.loads(sys.stdin.buffer.read())
        result = (create(request["thread_id"], request["cwd"], request["text"], request.get("model"), request.get('title')) if request.get("action") == "create"
                  else rename(request["thread_id"], request["title"]) if request.get("action") == "rename"
                  else statuses(request["thread_id"]) if request.get("action") == "statuses"
                  else send(request["thread_id"], request["text"], request.get("model")))
    except Exception as error:
        result = {"error": str(error)}
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))
