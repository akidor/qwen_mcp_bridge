"""intent·설정으로 vLLM 생성 파라미터 기본값을 extra_body에 주입(레버 B·C).

우선순위: 클라이언트 명시값 > 요청 mode > 설정. 클라이언트가 보낸 값은 절대 덮지 않음.
- 레버 B: max_tokens 상한 — default_max_tokens > 0이고 클라이언트 미지정일 때만 주입.
- 레버 C: thinking — always_on 시 주입 없음(모델 기본 ON 유지), off 시 False 주입,
          intent_conditional 시 intent_scope 테이블로 결정.
입력 dict는 절대 변경하지 않음(새 dict 반환).
"""
from __future__ import annotations
from qwen_mcp_bridge.intent_scope import scope_for


def resolve_gen_extra_body(
    extra_body: dict | None, intent: str, *, thinking_mode: str, default_max_tokens: int
) -> dict:
    """intent·설정 기반으로 vLLM extra_body 기본값을 주입해 새 dict를 반환.

    Args:
        extra_body: 클라이언트가 전달한 원본 dict (None 가능). 변경하지 않음.
        intent: routing이 확정한 intent 레이블.
        thinking_mode: "always_on" | "off" | "intent_conditional"
        default_max_tokens: 0이면 미주입, 양수이면 클라이언트 미지정 시 주입.

    Returns:
        새로운 extra_body dict.
    """
    eb = dict(extra_body or {})

    # 레버 B: max_tokens 상한 — 클라이언트 미지정 & 설정>0일 때만 주입
    if "max_tokens" not in eb and default_max_tokens > 0:
        eb["max_tokens"] = default_max_tokens

    # 레버 C: thinking — 클라이언트 raw enable_thinking이 최우선
    ctk = dict(eb.get("chat_template_kwargs") or {})
    if "enable_thinking" not in ctk:
        if thinking_mode == "off":
            think: bool | None = False
        elif thinking_mode == "intent_conditional":
            think = scope_for(intent).enable_thinking
        else:  # always_on → 주입 안 함(모델 기본 ON 유지)
            think = None
        if think is not None:
            ctk["enable_thinking"] = think
            eb["chat_template_kwargs"] = ctk

    return eb
