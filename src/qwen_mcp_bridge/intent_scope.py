"""intent → (노출 도구 도메인 집합, thinking 기본값) 단일표.
스코핑이 query_policy.build_routing_hint가 지시한 도구를 잘라내면 안 된다
(tests/test_intent_scope.py::test_scope_covers_routing_hint가 강제)."""
from __future__ import annotations
from dataclasses import dataclass

ALL_DOMAINS: frozenset[str] = frozenset(
    {"locate", "inspect", "reach", "simulate", "estimate", "design", "export", "analyze"}
)

@dataclass(frozen=True)
class IntentScope:
    domains: frozenset[str]      # 노출할 MCP 도메인('locate'·UI 도구는 별도로 항상 포함)
    enable_thinking: bool        # intent_conditional 모드에서의 thinking 기본값

INTENT_SCOPE: dict[str, IntentScope] = {
    "locate_show":             IntentScope(frozenset({"locate"}), False),
    # parcel_detail: _address_detail_hint / _current_parcel_detail_hint 모두
    # analyze__evaluate_buildability를 체인에 포함 → analyze 도메인 노출 필요.
    "parcel_detail":           IntentScope(frozenset({"locate", "inspect", "analyze"}), False),
    "nearby_context":          IntentScope(frozenset({"locate", "reach", "analyze"}), False),
    "existing_buildings":      IntentScope(frozenset({"locate", "analyze"}), True),
    "existing_building_stats": IntentScope(frozenset({"locate", "analyze"}), True),
    "risk_check":              IntentScope(frozenset({"locate", "inspect", "analyze"}), True),
    "new_build_candidates":    IntentScope(frozenset({"locate", "inspect", "analyze", "estimate", "design"}), True),
    "general":                 IntentScope(frozenset(), True),   # domains 빈=전체 노출(폴백)
}

def scope_for(intent: str) -> IntentScope:
    return INTENT_SCOPE.get(intent, INTENT_SCOPE["general"])

def scoped_domains(intent: str) -> frozenset[str] | None:
    """노출할 도메인 집합. None = 전체(스코핑 안 함)."""
    sc = scope_for(intent)
    if not sc.domains:
        return None
    # 방어적 보강: INTENT_SCOPE 모든 비-general 항목에 locate가 포함돼 있지만,
    # 테이블 오기입 시 locate 도구까지 잘리지 않도록 명시적으로 합산.
    return sc.domains | {"locate"}
