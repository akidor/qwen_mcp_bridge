# 챗봇 응답 latency 단축 — A/B 하네스 + 3 레버 — 설계

- 날짜: 2026-07-02
- 범위: `qwen_mcp_bridge` 단독. poit·urban_mcp 무변경.
- 상태: 설계 승인됨 (균형=안전 레버 우선 / A/B 하네스 먼저 / 전부 플래그 게이팅·기본 OFF로 출발)

## 1. 배경 / 문제

챗봇 1회 응답이 보통 45초, 복잡 질의는 100초+. 실측(2026-07-01, `measure_bridge.py`):

- **시간의 ~95%가 vLLM 토큰 생성**, 도구(urban_mcp DB/API 조회)는 전부 합쳐 **3.4초**뿐.
- 에이전트 루프가 **단계(iteration)마다 vLLM을 1회씩** 호출(`chat_loop_streaming.py:230` `for iteration in range(max_iterations)`). 단계당 생성 7~12초, thinking ON이면 한 단계가 46초까지.
- **thinking 맹목 off는 품질을 깬다**(실측: 단순화된 추론이 도구를 헛돌며 `estimate__unit_estimate`를 3연타 → `max_iterations=5` 도달, 최종 답변 실패).

측정으로 드러난 구조적 사실:

- **시스템 프롬프트**(`prompts.py:19-116`, `build_system_prompt`)는 ~9.3KB/~4.6K토큰, 사실상 정적(날짜만 변동). `server.py:80-82`가 라우팅 힌트(~0.6KB) 추가.
- **도구 스키마**(`mcp_pool.py:171-179` `list_openai_tools`)는 **매 호출 전체 ~58개**(8도메인 52 + UI 6) 주입, 스코핑 전무. ~10-15K토큰 prefill — 최대 정적 prefill.
- 메시지 구성이 **append-only**(system+tools 프리픽스 동일, iteration마다 assistant/tool만 append) → vLLM prefix-cache가 켜져 있으면 도구 prefill은 iteration-1 1회성, **이후 반복의 지배 비용 = decode**.
- **intent가 첫 vLLM 호출 전에 이미 분류됨**(`chat_loop_streaming.py:219-225` → `intent.py:82-171` 순수 regex, ~0.05s). `query_policy.py:65-142` `build_routing_hint`가 그 intent의 필요 도구(`required_chain`)를 **이미 prose로 지정** 중 — 스코핑 재료가 이미 존재.
- 도구는 `<domain>__<tool>` 접두(`tool_translation.py:19`), 풀이 `_tools_by_domain`로 도메인별 보관(`mcp_pool.py:138,151`) → 도메인 필터가 I/O 없이 가능.
- **브릿지가 sampling 파라미터를 하나도 안 보냄**(`chat_loop_streaming.py:92-99`). `max_tokens` 무제한, `temperature/top_p/chat_template_kwargs`는 클라이언트 `extra_body`로만 전달(`server.py:91-95`, `chat_loop_streaming.py:100-105`). poit `streamChat`은 이 중 아무것도 안 보냄 → thinking **기본 ON**.
- 캐싱·병렬 dispatch 없음. 턴 내 다중 도구는 순차(`chat_loop_streaming.py:277,316`).

## 2. 목표

품질 회귀 없이(균형) 체감 latency를 유의미하게 단축. 병목이 **decode**이므로 그것을 줄이는 레버 우선. 각 레버를 **플래그 게이팅**(기본 OFF)하고 **A/B 하네스로 baseline 대비 검증** 후에만 기본값을 ON으로 전환. 롤백 = 플래그 원복.

성공 기준:
- 단순 intent(locate_show/parcel_detail) 질의 중앙값 latency ↓(목표: thinking-off + 스코핑으로 유의미 단축).
- **복잡 intent 완료율(비어있지 않은 최종 답변)은 baseline 유지**(회귀 0).
- 기대 핵심 도구 시퀀스 유지(도구정확도 회귀 0).

## 3. 설계 개요

세 레버 모두 **요청-오버라이드 else 설정-기본값** 방식으로 해결:

- **A. intent-스코프 도구**: 분류된 intent → 도메인 집합으로 `list_openai_tools` 필터.
- **B. max_tokens 상한**: 클라이언트 미지정 시 브릿지가 상한 주입.
- **C. intent-조건부 thinking**: 클라이언트 미지정 시 intent별 `enable_thinking` 기본값 주입.

각 레버는 (1) 설정 env 기본값 + (2) 요청 바디 오버라이드를 가진다. poit는 아무것도 안 보내므로 **설정 기본값**을 따르고, 기본값이 초기엔 OFF라 **배포해도 현행 동작과 동일**. A/B 하네스는 요청 오버라이드로 **브릿지 재기동 없이** 단일 세션에서 baseline↔variant를 토글.

**단일 출처 스코프표**(`intent_scope`): intent 하나로 도메인 집합 + thinking 기본값을 함께 결정.

## 4. 상세

### 4.1 intent_scope 단일표 (신규)

신규 `src/qwen_mcp_bridge/intent_scope.py`:
```python
from dataclasses import dataclass

@dataclass(frozen=True)
class IntentScope:
    domains: frozenset[str]      # 노출할 MCP 도메인(‘locate’·UI 도구는 항상 별도 포함)
    enable_thinking: bool        # intent_conditional 모드에서의 thinking 기본값

# locate는 진입점이라 모든 스코프에 암묵 포함(코드에서 union). general=폴백(전체).
INTENT_SCOPE: dict[str, IntentScope] = {
    "locate_show":            IntentScope(frozenset({"locate"}),                                  False),
    "parcel_detail":          IntentScope(frozenset({"locate", "inspect"}),                       False),
    "nearby_context":         IntentScope(frozenset({"locate", "reach", "analyze"}),              False),
    "existing_buildings":     IntentScope(frozenset({"locate", "analyze"}),                       True),
    "existing_building_stats":IntentScope(frozenset({"locate", "analyze"}),                       True),
    "risk_check":             IntentScope(frozenset({"locate", "inspect", "analyze"}),            True),
    "new_build_candidates":   IntentScope(frozenset({"locate", "inspect", "analyze", "estimate", "design"}), True),
    "general":                IntentScope(frozenset(),                                            True),   # domains 빈=전체 노출(폴백)
}

ALL_DOMAINS = frozenset({"locate", "inspect", "reach", "simulate", "estimate", "design", "export", "analyze"})

def scope_for(intent: str) -> IntentScope:
    return INTENT_SCOPE.get(intent, INTENT_SCOPE["general"])

def scoped_domains(intent: str) -> frozenset[str] | None:
    """노출할 도메인 집합. None = 전체(스코핑 안 함)."""
    sc = scope_for(intent)
    if not sc.domains:            # general/미지정 → 전체
        return None
    return sc.domains | {"locate"}
```
정합성 규칙: 이 표는 `query_policy.build_routing_hint`의 `required_chain`이 참조하는 도구들의 도메인을 **포함**해야 한다(스코핑이 라우팅 힌트가 지시한 도구를 잘라내면 안 됨). 표 수정 시 두 곳을 함께 점검(테스트로 강제 — §7).

### 4.2 레버 A — intent-스코프 도구

- `McpPool.list_openai_tools(domains: frozenset[str] | None = None)` (`mcp_pool.py:171`): `domains` 주어지면 `_tools_by_domain`를 그 도메인으로 필터해 flatten, UI 도구(`ui_tools`)는 **항상 포함**. `None`이면 현행(전체).
- `chat_loop_streaming.py`: intent 분류(`build_routing_debug`, 현 `:219-225`)를 **`list_openai_tools` 호출(현 `:217`)보다 앞으로** 이동. `tool_scoping` 유효값이 `"intent"`면 `domains = scoped_domains(intent)`를 넘겨 스코프, `"off"`면 `None`.
- **폴백(오분류/도구부족 대비)**: 스코프 상태로 `finish_reason != "tool_calls"` 없이 `max_iterations` 소진(미완료)하면, **전체 도구로 1회 재실행**(`domains=None`)한 결과를 사용. (루프 종료 후 감지 → 재호출. 재시도는 1회로 제한.)
- 라우팅 힌트(prose)는 **그대로 유지** — 스코핑은 그 위에 구조적 강제만 추가.

### 4.3 레버 B — max_tokens 상한

- 설정 `default_max_tokens: int = 0`(`config.py`). 요청 오버라이드 우선.
- `chat_loop_streaming` payload 구성 시, 유효 `max_tokens`(요청 else 설정)가 >0이면 vLLM payload에 주입. 클라이언트가 이미 `max_tokens`를 보냈으면 그대로 존중.
- 값 지침: 최종 답변을 자르지 않는 선(초기 후보 **4096**), 폭주만 방지. A/B에서 완료율/절단 관찰해 확정.

### 4.4 레버 C — intent-조건부 thinking

- 설정 `thinking_mode: str = "always_on"`(`config.py`; `always_on|intent_conditional|off`). 유효 모드는 §4.5 precedence(요청 raw enable_thinking > 요청 thinking_mode > 설정)로 결정.
- 유효 모드 해석(요청 미지정 시): `always_on`→ 주입 안 함(모델 기본, 현행). `off`→ `enable_thinking=False`. `intent_conditional`→ `scope_for(intent).enable_thinking` 사용.
- 결정된 기본값을 `extra_body.chat_template_kwargs.enable_thinking`에 **병합(클라이언트 미지정 시에만)** 후 vLLM 전달. 브릿지는 vLLM `reasoning_parser=qwen3`이므로 off면 추론 phase가 생략됨.

### 4.5 레버 게이팅 & 요청 오버라이드

- `config.py` 신규: `tool_scoping: str = "off"`, `default_max_tokens: int = 0`, `thinking_mode: str = "always_on"` (env `TOOL_SCOPING`/`DEFAULT_MAX_TOKENS`/`THINKING_MODE`). **초기 기본 = 현행 동작 보존**.
- 요청 바디 오버라이드(하네스/실험용) — `server.py`가 아래 reserved 필드를 인식해 `extra_body`에 섞지 않고 별도 전달, 나머지는 기존대로 extra_body passthrough:
  - `tool_scoping`(off/intent) — 브릿지가 분류된 intent로 해석(레버 A).
  - `thinking_mode`(always_on/intent_conditional/off) — 브릿지가 intent로 해석(레버 C).
  - `max_tokens` — 기존 passthrough(레버 B; 클라이언트 값 최우선).
  - `chat_template_kwargs.enable_thinking`(raw bool) — 기존 passthrough, thinking 결정의 **최우선**(있으면 mode 무시).
- **precedence(thinking)**: 요청 raw `enable_thinking` > 요청 `thinking_mode` > 설정 `thinking_mode`. (max_tokens: 요청 값 > 설정 `default_max_tokens`.)
- 하네스는 variant별로 `{tool_scoping, thinking_mode, max_tokens}` 프리셋만 보내면 브릿지가 intent 해석을 전담 → 재기동 없이 단일 세션 A/B.
- poit는 어느 것도 안 보냄 → 전부 설정 기본값 → 초기 무변화.

### 4.6 구성요소 1 — A/B 벤치 하네스

- `scripts/bench_chat.py`: `measure_bridge.py`를 정식화.
  - 입력: `scripts/bench_queries.json` — 질의셋. 각 항목 `{ "q": "...", "expect_intent": "...", "expect_core_tools": ["locate__search_address", ...] }`.
  - 인자: `--variant {baseline,A,B,C,combined}`(레버 오버라이드 프리셋), `--runs N`(기본 3), `--out <md>`, `--base-url`(기본 localhost:8090), `--temperature 0.1`(분산 완화).
  - 질의×run마다 브릿지 SSE POST(요청 오버라이드로 variant 설정) → 파싱: `total_s`, `iterations`(tool_call_start 수), `tool_seq`(호출 도구 순서), `per_tool_ms`, `first_content_s`, `completed`(비어있지 않은 최종 content && "max_iterations 도달" status 아님).
  - 메트릭 집계(질의당 runs 중앙값 latency + 완료율) + **품질 판정**: `completed` && `expect_core_tools ⊆ tool_seq` && 폭주반복 없음(동일 도구 3회+ 아님).
  - 출력: baseline vs variant 비교표(md) + **회귀 플래그**(완료 ✅→❌ 또는 기대 도구 누락 또는 폭주). baseline 스냅샷은 `--out baseline.json`으로 저장/재사용.
- SSE 파싱/메트릭 산출은 순수 함수로 분리(`bench_chat` 내 or `sse_smoke` 재사용)해 픽스처 SSE로 단위 테스트.
- **라이브 전용**(vLLM 필요) — CI 아님. 단위 테스트만 `uv run pytest`에 편입.

### 4.7 질의셋(초안, ~7)

| q(요지) | expect_intent | 성격 |
|---|---|---|
| "역삼동 826-1 어디" | locate_show | 단순 |
| "역삼동 826-1 필지 정보" | parcel_detail | 단순 |
| "이 근처 뭐 있어(좌표/필지)" | nearby_context | 단순~중 |
| "이 필지 기존 건물" | existing_buildings | 중 |
| "이 동네 건물 통계/평균층수" | existing_building_stats | 복잡(차트) |
| "여기 위험요소(경사·규제)" | risk_check | 복잡 |
| "이 필지로 신축 매스 후보" | new_build_candidates | 복잡(다단계) |

각 질의의 `expect_core_tools`는 `build_routing_hint`의 `required_chain`에서 확정.

## 5. 데이터 흐름 (레버 적용 후)

```
요청(messages, [tool_scoping?, max_tokens?, chat_template_kwargs?]) 
 → server: reserved 분리(tool_scoping) + extra_body(나머지)
 → chat_loop_streaming:
     intent = classify(messages)                          # 루프 전, ~0.05s
     domains = scoped_domains(intent) if scoping=="intent" else None
     tools = pool.list_openai_tools(domains)               # A: 스코프
     extra_body += {max_tokens 기본}(요청 미지정 시)          # B
     extra_body += {chat_template_kwargs.enable_thinking 기본}(요청 미지정·intent별)  # C
     for iteration in 5:
         vLLM(messages, tools, extra_body)  ← decode 단축(B·C) / prefill 단축(A)
         ... 도구 dispatch ...
     완료 실패 & scoping이었으면 → tools=전체로 1회 재실행(폴백)
```

## 6. 엣지케이스 & 결정
- **intent 오분류로 필요 도구 누락**: (i) `locate` 항상 포함, (ii) `general`/미지정→전체, (iii) 미완료 시 전체 도구 1회 폴백. 3중 안전망.
- **thinking off인데 복잡 질의로 오분류**: intent_conditional은 복잡 intent에 thinking ON이므로, off는 단순 intent 한정. 단순으로 오분류돼 off돼도 폴백(전체+재시도) 존재. A/B로 완료율 감시.
- **클라이언트가 명시적으로 보낸 값**: 항상 우선(브릿지 기본은 미지정 시에만 주입). poit 현행 무영향.
- **max_tokens가 답변 절단**: A/B에서 절단 관찰 시 상향. 초기 4096.
- **prefix-cache 미보장**: 스코핑은 캐시 무관하게 iteration-1 prefill을 줄이고 선택지를 좁혀 헛호출↓ — 캐시 없어도 이득.
- **재시도 폴백 무한루프**: 폴백 재시도는 **1회만**. 그래도 미완료면 기존 "max_iterations" 안내 그대로.

## 7. 테스트/검증 계획
- **단위(uv run pytest)**:
  - `intent_scope`: 각 intent → 기대 도메인/thinking; `scoped_domains(general)=None`; locate 항상 포함.
  - **정합성 테스트**: 모든 intent에 대해 `build_routing_hint` required_chain 도구들의 도메인 ⊆ `scoped_domains(intent)`(∪locate) — 스코핑이 힌트 도구를 안 자름을 강제.
  - `list_openai_tools(domains)`: 필터 정확 + UI 도구 항상 포함 + `None`=전체(가짜 풀).
  - extra_body 해석: 요청 오버라이드 > 설정 기본; `always_on`은 미주입; `intent_conditional`은 intent별; max_tokens 0=미주입.
  - `server`가 `tool_scoping`을 extra_body에 안 섞고 분리.
  - 하네스 SSE 파싱/completed 판정: 픽스처 SSE(완료/미완료·max_iter) → 메트릭 정확.
- **라이브 A/B(bench_chat.py)**: baseline 스냅샷 → A → B → C → combined. 각 단계 **회귀 0**(완료율·도구정확) 확인 후 그 플래그 기본값 ON 제안.
- 게이트: `uv run pytest -q` 그린 + `ruff` 정리. 브릿지 수정 후 **재기동 필수**(`./stop.sh && ./run.sh`, pgid-safe, `pkill -f` 금지).

## 8. 영향 파일
- 신규 `src/qwen_mcp_bridge/intent_scope.py` (+ 테스트)
- `src/qwen_mcp_bridge/mcp_pool.py` — `list_openai_tools(domains=None)` 필터
- `src/qwen_mcp_bridge/chat_loop_streaming.py` — intent 선분류·도구 스코프·extra_body 기본 주입(B/C)·폴백 재시도
- `src/qwen_mcp_bridge/server.py` — `tool_scoping` reserved 분리
- `src/qwen_mcp_bridge/config.py` — `tool_scoping`/`default_max_tokens`/`thinking_mode` 설정
- (선택) `chat_loop.py`(비스트리밍)도 동일 스코프/기본 적용 — v1은 스트리밍 우선, 비스트리밍은 대칭 반영
- 신규 `scripts/bench_chat.py` + `scripts/bench_queries.json` (+ 파싱 단위 테스트)
- `.env.example`에 신규 키 문서화

## 9. 비범위 (v1 제외)
- 심층 답변품질 LLM-judge 자동화(객관식 완료+도구정확으로 대체; 필요 시 후속).
- 턴 내 병렬 도구 dispatch(도구 3.4s라 이득 작음 — 후속 선택).
- vLLM 서버측 prefix-cache 설정/`cache_salt` 주입(서버 소관; 브릿지 메시지는 이미 캐시 친화적).
- 하드웨어/서빙 처리량(코드 밖).
- 시스템 프롬프트 축소(정적 ~5K토큰; prefix-cache로 iteration-1 한정, 우선순위 낮음).
- poit 클라이언트 변경(브릿지 기본값으로 충분).

## 10. 리스크
- 낮음~중: 전부 브릿지 단독·플래그 게이팅·기본 OFF 출발이라 배포 즉시 무변화. 각 레버는 A/B 회귀 0 확인 후에만 기본 ON.
- 비자명 지점: (a) intent-스코프의 오분류 안전망(폴백 재시도) 정확성 — 단위+라이브 검증. (b) thinking intent 분배가 복잡 질의 완료율 유지하는지 — A/B가 게이트. (c) max_tokens 절단 — A/B 관찰.
- 롤백: 플래그 원복(코드 잔존·무효). 부분 채택 가능(예: A만 기본 ON, C는 always_on 유지).
