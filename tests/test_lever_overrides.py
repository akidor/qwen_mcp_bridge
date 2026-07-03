# tests/test_lever_overrides.py
from qwen_mcp_bridge.server import split_lever_overrides, _RESERVED_BODY_KEYS
from qwen_mcp_bridge.config import Settings


def _settings(**kw):
    return Settings(_env_file=None, **kw)  # env 무시하고 기본/명시값만


def test_defaults_when_request_omits():
    s = _settings()
    eb, ts, tm, dmt = split_lever_overrides({"messages": [], "temperature": 0.2}, s)
    assert ts == s.tool_scoping == "off"
    assert tm == s.thinking_mode == "intent_conditional"
    assert dmt == s.default_max_tokens == 0
    assert eb == {"temperature": 0.2}                # 예약키 제거, 나머지 passthrough


def test_request_overrides_win():
    s = _settings()
    body = {"messages": [], "tool_scoping": "intent", "thinking_mode": "off", "max_tokens": 512}
    eb, ts, tm, dmt = split_lever_overrides(body, s)
    assert ts == "intent" and tm == "off"
    assert "tool_scoping" not in eb and "thinking_mode" not in eb   # 예약키는 extra_body로 안 샘
    assert eb["max_tokens"] == 512                    # max_tokens는 passthrough(vLLM 전달)


def test_reserved_keys_include_new_fields():
    assert {"tool_scoping", "thinking_mode"} <= _RESERVED_BODY_KEYS
