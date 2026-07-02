# tests/test_scoping_fallback.py
# Task 6: 레버 A 폴백 — 스코프 미완료 시 전체 도구 재시도 회귀 테스트
import asyncio
import qwen_mcp_bridge.chat_loop_streaming as cls


async def _collect(gen):
    out = []
    async for c in gen:
        out.append(c.decode() if isinstance(c, (bytes, bytearray)) else c)
    return out


def test_fallback_reruns_with_full_tools_when_scoped_run_incomplete(monkeypatch):
    calls = {"n": 0, "tool_counts": []}
    async def fake_iter(client, base_url, api_key, model, messages, tools, extra_body=None):
        calls["n"] += 1
        calls["tool_counts"].append(len(tools))
        if calls["n"] == 1:
            # 1st pass(스코프): 도구만 부르다 최종답변 없이 tool_calls로 끝 → 미완료 유발
            yield {"_finish_reason": "tool_calls", "_content": "",
                   "_assistant_msg_for_history": {"role": "assistant", "tool_calls": []}}
        else:
            # 2nd pass(전체): 정상 최종답변
            fake_chunk = {"choices": [{"delta": {"content": "최종 답변"}}]}
            yield {"_chunk": fake_chunk, "_choice": fake_chunk["choices"][0],
                   "_delta": fake_chunk["choices"][0]["delta"]}
            yield {"_finish_reason": "stop", "_content": "최종 답변",
                   "_assistant_msg_for_history": {"role": "assistant", "content": "최종 답변"}}
    monkeypatch.setattr(cls, "_stream_vllm_iter", fake_iter)
    # intent 고정(폴백 배선만 검증) — new_build_candidates는 scoped_domains가 non-None이라 폴백 자격.
    monkeypatch.setattr("qwen_mcp_bridge.routing_debug.build_routing_debug",
                        lambda *a, **k: {"intent": "new_build_candidates"})

    class _P:
        _tools_by_domain = {"locate": [], "estimate": []}
        def list_openai_tools(self, domains=None):
            # 스코프면 1개, 전체면 2개 (도구 수 차이로 pass 구분)
            return [{"function": {"name": "x"}}] if domains else [{"function": {"name": "x"}}, {"function": {"name": "y"}}]

    msgs = [{"role": "user", "content": "역삼동 826-1로 신축 매스"}]  # intent는 위 패치로 고정
    gen = cls.run_chat_streaming(messages=msgs, pool=_P(), vllm_base_url="x", vllm_api_key="x",
                                 model="m", max_iterations=1, tool_scoping="intent")
    out = "".join(str(x) for x in asyncio.run(_collect(gen)))
    assert calls["n"] == 2                       # 폴백 재시도 발생
    assert calls["tool_counts"][1] > calls["tool_counts"][0]   # 2nd는 전체 도구
    assert "최종 답변" in out and "[DONE]" in out
    assert out.count("[DONE]") == 1              # [DONE] 정확히 1회 보장


def test_empty_stream_noop_no_friendly_failure(monkeypatch):
    """empty-stream(sentinel=None) 경로: '비어있음' 상태 + [DONE] 1회만, friendly/max_iterations 없음.

    vLLM 이터레이터가 아무것도 yield하지 않으면 sentinel이 None으로 남아
    _tool_loop 내부의 empty-stream 분기가 실행된다. 이 때 호출부가
    friendly 실패 메시지·max_iterations 상태를 추가로 emit하면 안 된다.
    """
    async def fake_empty_iter(
        client, base_url, api_key, model, messages, tools, extra_body=None
    ):
        # sentinel이 None이 되도록 아무것도 yield하지 않는 async generator
        return
        yield  # async generator 문법 요건 (도달 불가)

    monkeypatch.setattr(cls, "_stream_vllm_iter", fake_empty_iter)

    class _P:
        _tools_by_domain = {}
        def list_openai_tools(self, domains=None):
            return [{"function": {"name": "x"}}]

    msgs = [{"role": "user", "content": "테스트"}]
    gen = cls.run_chat_streaming(
        messages=msgs, pool=_P(), vllm_base_url="x", vllm_api_key="x",
        model="m", max_iterations=1, tool_scoping="off",  # domains=None — default-OFF 경로
    )
    out = "".join(str(x) for x in asyncio.run(_collect(gen)))
    # empty-stream 상태 메시지는 있어야 함
    assert "비어있음" in out
    # [DONE] 정확히 1회
    assert out.count("[DONE]") == 1
    # friendly 실패 메시지·max_iterations 상태는 없어야 함
    assert "max_iterations" not in out
    assert "도구를" not in out
