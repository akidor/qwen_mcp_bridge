# tests/test_tool_scoping.py
# Task 4: 레버 A — intent-스코프 도구 검증 테스트
from qwen_mcp_bridge.mcp_pool import McpPool


class _Tool:
    def __init__(self, name): self.name = name; self.description = ""; self.inputSchema = {}


def _pool_with(domain_tools):
    p = McpPool.__new__(McpPool)          # start() 없이 내부 상태만 주입
    p._tools_by_domain = {d: [_Tool(n) for n in names] for d, names in domain_tools.items()}
    return p


def test_no_scope_returns_all_plus_ui():
    p = _pool_with({"locate": ["search_address"], "estimate": ["unit_estimate"]})
    names = [t["function"]["name"] for t in p.list_openai_tools()]
    assert "locate__search_address" in names and "estimate__unit_estimate" in names
    assert any(n.startswith("ui__") for n in names)          # UI 도구 포함


def test_scope_filters_domains_keeps_ui():
    p = _pool_with({"locate": ["search_address"], "estimate": ["unit_estimate"]})
    names = [t["function"]["name"] for t in p.list_openai_tools(domains=frozenset({"locate"}))]
    assert "locate__search_address" in names
    assert "estimate__unit_estimate" not in names            # 스코프 밖 도메인 제외
    assert any(n.startswith("ui__") for n in names)          # UI는 항상 포함


import qwen_mcp_bridge.chat_loop_streaming as cls


async def _collect(gen):
    out = []
    async for _ in gen:
        out.append(_)
    return out


def test_scoping_reduces_tools_passed_to_vllm(monkeypatch):
    captured = {}

    async def fake_iter(client, base_url, api_key, model, messages, tools, extra_body=None):
        captured["names"] = [t["function"]["name"] for t in tools]
        yield {"_finish_reason": "stop", "_assistant_msg_for_history": {"role": "assistant", "content": "끝"}, "_content": "끝"}

    monkeypatch.setattr(cls, "_stream_vllm_iter", fake_iter)
    # 분류 로직과 격리 — intent를 고정(스코핑 배선만 검증). 로컬 import이므로 원 모듈을 패치.
    monkeypatch.setattr("qwen_mcp_bridge.routing_debug.build_routing_debug",
                        lambda *a, **k: {"intent": "locate_show"})

    class _P:
        def __init__(self): self._tools_by_domain = {
            "locate": [type("T", (), {"name": "search_address", "description": "", "inputSchema": {}})()],
            "estimate": [type("T", (), {"name": "unit_estimate", "description": "", "inputSchema": {}})()]}

        def list_openai_tools(self, domains=None):
            return McpPool.list_openai_tools(self, domains)

    import asyncio
    msgs = [{"role": "user", "content": "역삼동 826-1 어디야"}]  # intent는 위 패치로 locate_show 고정
    gen = cls.run_chat_streaming(messages=msgs, pool=_P(), vllm_base_url="x", vllm_api_key="x",
                                 model="m", max_iterations=1, tool_scoping="intent")
    asyncio.run(_collect(gen))
    assert "locate__search_address" in captured["names"]
    assert "estimate__unit_estimate" not in captured["names"]     # locate_show 스코프에서 estimate 제외
