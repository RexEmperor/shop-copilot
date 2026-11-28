"""Phase 6 S1 会话列表、历史消息与 CORS 跨域接口单元测试。"""
from fastapi.testclient import TestClient

from app import main as main_mod


def test_health_cors_and_session_endpoints(monkeypatch):
    async def fake_list_sessions(limit: int = 30, include_eval: bool = False):
        return [
            {
                "session_id": "web-abc12345",
                "title": "有什么电子产品卖吗？",
                "message_count": 2,
                "created_at": "2026-11-28T14:20:00",
                "last_active_at": "2026-11-28T14:21:00",
            }
        ]

    async def fake_get_messages(session_id: str):
        assert session_id == "web-abc12345"
        return [
            {"id": 1, "role": "user", "content": "有什么电子产品卖吗？"},
            {"id": 2, "role": "assistant", "content": "店里数码类有 4 款在售商品。"},
        ]

    monkeypatch.setattr(main_mod, "list_sessions", fake_list_sessions)
    monkeypatch.setattr(main_mod, "get_session_messages", fake_get_messages)

    client = TestClient(main_mod.app)

    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    assert r_health.json()["status"] == "UP"

    r_sessions = client.get("/api/sessions")
    assert r_sessions.status_code == 200
    assert r_sessions.json()["count"] == 1
    assert r_sessions.json()["items"][0]["title"] == "有什么电子产品卖吗？"

    r_msgs = client.get("/api/sessions/web-abc12345/messages")
    assert r_msgs.status_code == 200
    assert r_msgs.json()["count"] == 2

    # CORS 预检放行 Vue3 Vite 开发端口
    r_opt = client.options(
        "/api/agent-chat/stream",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert r_opt.status_code == 200
    assert r_opt.headers.get("access-control-allow-origin") == "http://localhost:5173"
