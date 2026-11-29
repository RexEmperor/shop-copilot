"""SSE 断连协同取消测试：验证客户端断开时后台 run_graph_stream 任务被及时取消，避免继续消耗 Token。"""
import asyncio
from unittest.mock import patch

import pytest

from app.main import ChatRequest, agent_chat_stream


class _FakeRequest:
    def __init__(self):
        self.disconnected = False

    async def is_disconnected(self) -> bool:
        return self.disconnected


@pytest.mark.asyncio
async def test_sse_stream_cancels_producer_on_client_disconnect():
    req = ChatRequest(session_id="sess_cancel_01", message="推荐一款耳机")
    fake_request = _FakeRequest()

    cancelled_flag = asyncio.Event()
    chunks_yielded = 0

    async def _slow_graph_stream(session_id: str, message: str):
        nonlocal chunks_yielded
        try:
            yield {"type": "delta", "content": "第一段"}
            chunks_yielded += 1
            await asyncio.sleep(5.0)
            yield {"type": "delta", "content": "第二段（不该到达）"}
            chunks_yielded += 1
        except asyncio.CancelledError:
            cancelled_flag.set()
            raise

    with patch("app.main.run_graph_stream", side_effect=_slow_graph_stream):
        resp = await agent_chat_stream(req, fake_request)
        gen = resp.body_iterator
        first = await anext(gen)
        assert "第一段" in first

        # 模拟用户刷新页面或点击“停止生成”导致连接断开
        fake_request.disconnected = True
        await asyncio.wait_for(cancelled_flag.wait(), timeout=1.5)
        await gen.aclose()

    assert cancelled_flag.is_set()
    assert chunks_yielded == 1
