# tests/test_gen_params.py
from qwen_mcp_bridge.gen_params import resolve_gen_extra_body


def test_max_tokens_default_when_absent():
    eb = resolve_gen_extra_body({}, "parcel_detail", thinking_mode="always_on", default_max_tokens=4096)
    assert eb["max_tokens"] == 4096


def test_client_max_tokens_wins():
    eb = resolve_gen_extra_body({"max_tokens": 512}, "parcel_detail", thinking_mode="always_on", default_max_tokens=4096)
    assert eb["max_tokens"] == 512


def test_max_tokens_zero_not_injected():
    eb = resolve_gen_extra_body({}, "parcel_detail", thinking_mode="always_on", default_max_tokens=0)
    assert "max_tokens" not in eb


def test_always_on_injects_no_thinking():
    eb = resolve_gen_extra_body({}, "parcel_detail", thinking_mode="always_on", default_max_tokens=0)
    assert "chat_template_kwargs" not in eb            # 모델 기본(ON) 유지


def test_off_disables_thinking():
    eb = resolve_gen_extra_body({}, "new_build_candidates", thinking_mode="off", default_max_tokens=0)
    assert eb["chat_template_kwargs"]["enable_thinking"] is False


def test_intent_conditional_uses_scope_table():
    simple = resolve_gen_extra_body({}, "parcel_detail", thinking_mode="intent_conditional", default_max_tokens=0)
    complex_ = resolve_gen_extra_body({}, "new_build_candidates", thinking_mode="intent_conditional", default_max_tokens=0)
    assert simple["chat_template_kwargs"]["enable_thinking"] is False    # 단순 intent → off
    assert complex_["chat_template_kwargs"]["enable_thinking"] is True   # 복잡 intent → on


def test_intent_conditional_nearby_context_thinking_on():
    """A/B 튜닝: nearby_context는 intent_conditional에서 thinking ON."""
    nearby = resolve_gen_extra_body({}, "nearby_context", thinking_mode="intent_conditional", default_max_tokens=0)
    assert nearby["chat_template_kwargs"]["enable_thinking"] is True


def test_client_raw_enable_thinking_wins():
    eb = resolve_gen_extra_body({"chat_template_kwargs": {"enable_thinking": True}},
                                "parcel_detail", thinking_mode="off", default_max_tokens=0)
    assert eb["chat_template_kwargs"]["enable_thinking"] is True         # raw가 mode를 이김
