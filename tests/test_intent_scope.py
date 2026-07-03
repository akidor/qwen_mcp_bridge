import re
import pytest
from qwen_mcp_bridge.intent import ALL_INTENTS, classify_intent
from qwen_mcp_bridge.query_policy import build_routing_hint
from qwen_mcp_bridge import intent_scope as isc

def test_covers_all_intents():
    assert set(isc.INTENT_SCOPE) == set(ALL_INTENTS)

def test_locate_always_present_and_general_is_full():
    for label in ALL_INTENTS:
        dom = isc.scoped_domains(label)
        if label == "general":
            assert dom is None                       # 전체(폴백)
        else:
            assert dom is not None and "locate" in dom

def test_domains_are_valid():
    for sc in isc.INTENT_SCOPE.values():
        assert sc.domains <= isc.ALL_DOMAINS

# 정합성: 라우팅 힌트가 지시한 도구의 도메인이 스코프에 반드시 포함(스코핑이 필요 도구를 안 자름).
# 각 케이스는 classify_intent가 실제로 해당 intent를 반환해야 하고(assert로 강제),
# 라우팅 힌트가 지시하는 tool domain이 scoped_domains 안에 있어야 한다.
_REP = [
    # --- 단일 도메인 ---
    ("서울 강남구 역삼동 826-1 필지 정보 알려줘", "locate_show"),
    ("역삼동 826-1 매수 전 위험요소 체크해줘", "risk_check"),
    # --- 다도메인 (hint가 analyze 도구를 지시 — scope가 이를 포함해야 함) ---
    ("역삼동 826-1 분석해줘", "parcel_detail"),
    ("역삼동 826-1 주변 신축 가능한 필지 찾아줘", "new_build_candidates"),
    ("역삼동 826-1 주변 다세대주택 알려줘", "existing_buildings"),
    ("역삼동 826-1 건물 통계 알려줘", "existing_building_stats"),
    ("역삼동 826-1 주변 편의시설 알려줘", "nearby_context"),
]

@pytest.mark.parametrize("q,expected", _REP)
def test_scope_covers_routing_hint(q, expected):
    msgs = [{"role": "user", "content": q}]
    assert classify_intent(msgs) == expected           # 대표 질의가 실제로 그 intent
    hint = build_routing_hint(msgs, current_parcel=None) or ""
    dom = isc.scoped_domains(expected)
    if dom is None:
        return
    for tool in set(re.findall(r"[a-z_]+__[a-z_]+", hint)):
        d = tool.split("__")[0]
        assert d in dom, f"{expected}: {tool}의 도메인 {d}가 스코프 {dom}에 없음"


def test_thinking_scope_table():
    """A/B 튜닝: nearby_context는 thinking ON(복잡), locate_show/parcel_detail는 OFF(단순)."""
    assert isc.scope_for("nearby_context").enable_thinking is True   # A/B 튜닝 FIX
    assert isc.scope_for("locate_show").enable_thinking is False     # 단순 intent, 이미 OFF
    assert isc.scope_for("parcel_detail").enable_thinking is False   # 단순 intent, 이미 OFF
