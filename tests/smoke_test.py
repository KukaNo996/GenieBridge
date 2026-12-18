"""端到端冒烟测试（不依赖外网）：启动本地 Mock 大模型，通过 TestClient 验证网关与管理后台。

运行：.venv/Scripts/python tests/smoke_test.py
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TEST_API_KEY = "test-key-abcd1234-AGNES"

# ---------------------------------------------------------------------------
# 1. 测试环境变量必须在导入 app 之前设置
# ---------------------------------------------------------------------------
TMP_DATA = tempfile.mkdtemp(prefix="geniebridge-test-")
os.environ.update(
    {
        "ENV_FILE": str(Path(TMP_DATA) / "no-such.env"),
        "DATA_DIR": TMP_DATA,
        "ADMIN_USERNAME": "admin",
        "ADMIN_PASSWORD": "TestPass#2026x",
        "SESSION_SECRET": secrets.token_urlsafe(48),
        "APP_ENCRYPTION_KEY": base64.b64encode(secrets.token_bytes(32)).decode(),
        "COOKIE_SECURE": "false",
        "LLM_TIMEOUT_MS": "1200",
        "HARD_DEADLINE_MS": "1700",
        "CALL_LOG_RETENTION_DAYS": "3",
        "LOG_QUERY_TEXT": "true",
    }
)


class MockLLMHandler(BaseHTTPRequestHandler):
    calls: list[dict] = []
    lock = threading.Lock()

    def log_message(self, fmt, *args):  # noqa: A002
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        auth = self.headers.get("Authorization", "")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            payload = {}
        with self.lock:
            self.calls.append({"path": self.path, "auth": auth, "payload": payload})

        if auth != f"Bearer {TEST_API_KEY}":
            self._json(401, {"error": {"message": "invalid api key"}})
            return

        messages = payload.get("messages") or []
        last = messages[-1].get("content", "") if messages else ""
        if "慢" in last:
            time.sleep(3)
        if "错误" in last:
            self._json(500, {"error": {"message": "upstream boom"}})
            return
        if "格式" in last:
            content = "**重点**\n- 第一项\n- 第二项"
        elif "长文" in last:
            content = "这是一段很长的回答。" * 40
        else:
            content = "杭州今天晴，12到20度。"

        self._json(
            200,
            {
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "model": payload.get("model") or "mock",
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 21, "completion_tokens": 9, "total_tokens": 30},
            },
        )

    def _json(self, status: int, data: dict) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


def start_mock_server() -> tuple[ThreadingHTTPServer, int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), MockLLMHandler)
    server.daemon_threads = True
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, port


def build_payload(query: str, *, request_id: str, session_id: str = "sess-1", skill_id: str = "skill-001") -> dict:
    return {
        "version": "2.0",
        "session": {"new": False, "sessionId": session_id},
        "context": {
            "System": {
                "application": {"genieAppId": "app-test", "skillId": skill_id},
                "user": {"userOpenId": "user-openid-abcdef", "accessToken": "dummy-token"},
                "device": {"deviceOpenId": "device-openid-123"},
            },
            "extendInfo": {},
        },
        "request": {
            "type": "IntentRequest",
            "requestId": request_id,
            "timestamp": int(time.time()),
            "input": {"type": "TEXT", "value": query},
            "intent": {"name": "chat", "slots": {}, "confirmationStatus": "NONE"},
        },
    }


def main() -> None:
    server, port = start_mock_server()
    base_url = f"http://127.0.0.1:{port}/v1"

    from fastapi.testclient import TestClient

    from app.main import app

    csrf = {"X-Requested-With": "fetch"}
    checks = 0

    def check(condition: bool, label: str) -> None:
        nonlocal checks
        if not condition:
            raise AssertionError(f"FAILED: {label}")
        checks += 1
        print(f"  ok  {label}")

    with TestClient(app) as client:
        print("[1] 健康检查与登录鉴权")
        r = client.get("/healthz")
        check(r.status_code == 200 and r.json()["status"] == "ok", "GET /healthz 正常")
        check(client.get("/admin/api/providers").status_code == 401, "未登录访问管理接口返回 401")
        check(client.post("/admin/api/login", json={"username": "admin", "password": "wrong-pass"}).status_code == 401, "错误密码返回 401")
        r = client.post("/admin/api/login", json={"username": "admin", "password": "TestPass#2026x"})
        check(r.status_code == 200 and r.json()["username"] == "admin", "管理员登录成功并种下会话 Cookie")
        check("httponly" in r.headers.get("set-cookie", "").lower(), "会话 Cookie 为 HttpOnly")

        print("[2] 模型 API 配置与密钥保护")
        body = {
            "name": "Mock Agnes",
            "base_url": base_url,
            "api_key": TEST_API_KEY,
            "model": "mock-chat",
            "temperature": 0.4,
            "max_tokens": 128,
            "timeout_ms": 1000,
            "enabled": True,
            "notes": "smoke test provider",
        }
        check(client.post("/admin/api/providers", json=body).status_code == 403, "缺少防跨站请求头时写操作被拒绝")
        r = client.post("/admin/api/providers", json=body, headers=csrf)
        check(r.status_code == 201, "新增模型 API 成功")
        provider = r.json()
        provider_id = provider["id"]
        check(provider["api_key_masked"] == "••••••••GNES", "密钥仅返回末 4 位掩码")
        check(TEST_API_KEY not in json.dumps(r.json()), "响应中不含 API 密钥明文")
        check(client.post("/admin/api/providers", json=body, headers=csrf).status_code == 409, "同名模型 API 返回 409")

        r = client.post(f"/admin/api/providers/{provider_id}/test", json={}, headers=csrf)
        check(r.status_code == 200 and r.json()["ok"] is True, "连通性测试成功")
        check("杭州" in r.json()["reply"], "连通性测试返回模型回复")

        r = client.post("/admin/api/providers", json={**body, "name": "Bad Key LLM", "api_key": "wrong-key-000"}, headers=csrf)
        bad_id = r.json()["id"]
        r = client.post(f"/admin/api/providers/{bad_id}/test", json={}, headers=csrf)
        check(r.status_code == 200 and r.json()["ok"] is False and r.json()["error_code"] == "UPSTREAM_HTTP_401", "错误密钥的连通性测试返回失败原因")
        check("wrong-key-000" not in json.dumps(r.json()), "失败信息已脱敏，不含密钥")
        client.delete(f"/admin/api/providers/{bad_id}", headers=csrf)

        print("[3] 全局设置与技能路由")
        payload = {
            "default_provider_id": provider_id,
            "system_prompt": "你是测试助手，只输出纯文本。",
            "reply_max_chars": 60,
            "context_max_turns": 3,
            "fallback_reply": "稍后再试。",
        }
        r = client.put("/admin/api/settings", json=payload, headers=csrf)
        check(r.status_code == 200 and r.json()["default_provider_id"] == provider_id, "保存全局默认模型与提示词")

        r = client.post(
            "/admin/api/providers",
            json={**body, "name": "Mock Route B", "model": "mock-route-b"},
            headers=csrf,
        )
        route_provider_id = r.json()["id"]
        r = client.post(
            "/admin/api/routes",
            json={"skill_id": "skill-route", "provider_id": route_provider_id, "enabled": True},
            headers=csrf,
        )
        check(r.status_code == 201 and r.json()["provider_name"] == "Mock Route B", "创建技能级路由")

        print("[4] Webhook 协议 2.0：解析、路由与回复")
        MockLLMHandler.calls.clear()
        r = client.post("/skill/webhook", json=build_payload("今天天气怎么样", request_id="req-001"))
        data = r.json()
        check(r.status_code == 200 and data["returnCode"] == "0", "Webhook 返回 returnCode=0")
        check(data["returnValue"]["reply"] == "杭州今天晴，12到20度。", "默认模型回复正确")
        check(data["returnValue"]["resultType"] == "RESULT" and data["returnValue"]["executeCode"] == "SUCCESS", "resultType/executeCode 符合协议")
        last_call = MockLLMHandler.calls[-1]
        check(last_call["path"] == "/v1/chat/completions", "请求发往 /chat/completions")
        check(last_call["payload"]["model"] == "mock-chat", "命中默认模型")
        check(last_call["payload"]["messages"][0] == {"role": "system", "content": "你是测试助手，只输出纯文本。"}, "注入全局系统提示词")
        check(last_call["payload"]["messages"][-1]["content"] == "今天天气怎么样", "用户语句透传正确")
        check(last_call["payload"].get("temperature") == 0.4 and last_call["payload"].get("max_tokens") == 128, "模型参数生效")
        check(last_call["payload"].get("top_p") == 1.0, "未配置 top_p 时自动补协议默认值 1.0")
        check(str(last_call["payload"].get("user", "")).startswith("tg_"), "userOpenId 经假名化后传递")

        r = client.post("/skill/webhook", json=build_payload("帮我写首诗", request_id="req-002", skill_id="skill-route"))
        check(r.json()["returnValue"]["reply"] == "杭州今天晴，12到20度。", "技能路由请求成功")
        check(MockLLMHandler.calls[-1]["payload"]["model"] == "mock-route-b", "按 skillId 路由到指定模型")

        r = client.post("/skill/webhook", json=build_payload("随便聊聊", request_id="req-003", skill_id="skill-unknown"))
        check(MockLLMHandler.calls[-1]["payload"]["model"] == "mock-chat", "未命中路由时回退默认模型")

        print("[5] 幂等、超时降级与异常降级")
        call_count = len(MockLLMHandler.calls)
        p = build_payload("重复请求测试", request_id="req-idem-1")
        first = client.post("/skill/webhook", json=p).json()
        second = client.post("/skill/webhook", json=p).json()
        check(first == second, "同一 requestId 重试返回一致结果")
        check(len(MockLLMHandler.calls) == call_count + 1, "同一 requestId 仅调用一次模型（幂等）")

        started = time.perf_counter()
        r = client.post("/skill/webhook", json=build_payload("请慢一点回答", request_id="req-timeout"))
        elapsed = time.perf_counter() - started
        check(r.json()["returnValue"]["reply"] == "稍后再试。", "超时返回固定降级话术")
        check(r.json()["returnCode"] == "0", "降级响应的 returnCode 仍为 0")
        check(elapsed < 1.85, f"超时降级在硬截止前返回（{elapsed:.2f}s）")

        r = client.post("/skill/webhook", json=build_payload("错误测试", request_id="req-http500"))
        check(r.json()["returnValue"]["reply"] == "稍后再试。", "模型 HTTP 500 时返回降级话术")

        r = client.post("/skill/webhook", content=b"not-json", headers={"Content-Type": "application/json"})
        check(r.status_code == 200 and r.json()["returnCode"] == "0", "非法 JSON 也返回协议合法响应")

        print("[6] 回复清洗、截断与多轮上下文")
        r = client.post("/skill/webhook", json=build_payload("测试格式清洗", request_id="req-fmt", session_id="sess-fmt"))
        reply = r.json()["returnValue"]["reply"]
        check("*" not in reply and "\n" not in reply and "-" not in reply, "Markdown 标记与换行被清理")
        check("重点" in reply, "正文内容保留")

        r = client.post("/skill/webhook", json=build_payload("来一段长文", request_id="req-long", session_id="sess-long"))
        reply = r.json()["returnValue"]["reply"]
        check(len(reply) <= 60 and reply.endswith("。"), "回复截断到字数上限并保留句末标点")

        client.post("/skill/webhook", json=build_payload("第一轮问题", request_id="req-mt-1", session_id="sess-mt"))
        client.post("/skill/webhook", json=build_payload("第二轮问题", request_id="req-mt-2", session_id="sess-mt"))
        mt_messages = MockLLMHandler.calls[-1]["payload"]["messages"]
        check([m["role"] for m in mt_messages] == ["system", "user", "assistant", "user"], "多轮上下文按 sessionId 携带历史")
        check(mt_messages[1]["content"] == "第一轮问题" and mt_messages[3]["content"] == "第二轮问题", "历史消息内容与顺序正确")

        print("[7] 未配置模型时的兜底与在线测试空输入")
        client.put(
            "/admin/api/settings",
            json={**payload, "default_provider_id": None},
            headers=csrf,
        )
        r = client.post("/skill/webhook", json=build_payload("没有默认模型", request_id="req-noprov", skill_id="skill-none"))
        check(r.json()["returnValue"]["reply"] == "稍后再试。", "无可用模型时返回降级话术")
        r = client.post(
            "/skill/webhook",
            json={**build_payload("", request_id="req-empty"), "request": {"type": "IntentRequest", "requestId": "req-empty", "input": {"type": "TEXT", "value": ""}}},
        )
        check(r.json()["returnValue"]["resultType"] == "ASK_INF", "空输入返回 ASK_INF 追问")
        client.put("/admin/api/settings", json=payload, headers=csrf)

        print("[8] 调用日志、统计与脱敏")
        r = client.get("/admin/api/logs?limit=100")
        logs = r.json()["items"]
        check(r.status_code == 200 and len(logs) >= 10, "调用日志可查询")
        check(any(x["status"] == "success" for x in logs) and any(x["status"] == "fallback" for x in logs), "日志包含成功与降级记录")
        timeout_log = next(x for x in logs if x["request_id"] == "req-timeout")
        check(timeout_log["error_code"] in ("UPSTREAM_TIMEOUT", "GATEWAY_DEADLINE_EXCEEDED"), "超时日志记录错误码")
        success_log = next(x for x in logs if x["request_id"] == "req-001")
        check(success_log["total_tokens"] == 30 and success_log["prompt_tokens"] == 21, "日志记录 Token 用量")
        check(success_log["provider_name"] == "Mock Agnes" and success_log["model"] == "mock-chat", "日志记录命中的提供方与模型")
        check(TEST_API_KEY not in json.dumps(logs, ensure_ascii=False), "日志不包含 API 密钥明文")
        check("user-openid-abcdef" not in json.dumps(logs, ensure_ascii=False), "日志不包含原始 userOpenId")
        r = client.get("/admin/api/logs?status=fallback&limit=10")
        check(all(x["status"] == "fallback" for x in r.json()["items"]), "日志状态筛选生效")
        r = client.get("/admin/api/stats")
        st = r.json()
        check(st["calls_24h"] >= 10 and st["success_24h"] >= 3 and st["call_log_retention_days"] == 3, "统计接口数据正确且日志保留 3 天")
        check(st["tokens_24h"] >= 60, "统计累计 Token 用量")

        print("[9] 认证文件输出与路径穿越防护")
        verify_dir = Path(TMP_DATA) / "aligenie"
        verify_dir.mkdir(parents=True, exist_ok=True)
        (verify_dir / "abc123hash.txt").write_text("verify-content-xyz", encoding="utf-8")
        r = client.get("/aligenie/abc123hash.txt")
        check(r.status_code == 200 and r.text == "verify-content-xyz", "认证文件可通过 /aligenie/<file>.txt 访问")
        check(client.get("/aligenie/notexist.txt").status_code == 404, "不存在的认证文件返回 404")
        check(client.get("/aligenie/..%2F..%2Fetc%2Fpasswd.txt").status_code == 404, "路径穿越请求被拒绝")
        r = client.get("/admin")
        check(r.status_code == 200 and "灵桥" in r.text, "管理后台页面可访问")
        check(client.get("/admin/assets/app.js").status_code == 200, "静态资源可访问")

        print("[10] 退出登录")
        client.post("/admin/api/logout", headers=csrf)
        check(client.get("/admin/api/me").status_code == 401, "退出后会话失效")

    server.shutdown()
    print(f"\n全部通过：{checks} 项检查")


if __name__ == "__main__":
    main()
