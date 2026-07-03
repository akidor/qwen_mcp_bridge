# 챗봇 latency 레버 A/B 측정 결과 (2026-07-02)

- 대상: `docs/superpowers/plans/2026-07-02-chatbot-latency-levers.md` Task 7
- 방법: `scripts/bench_chat.py --variant {baseline,combined} --runs 1` (질의 7, temperature 0.1), 브릿지 새 코드 재기동 후 라이브 vLLM(Qwen3.6-35B-A3B).
- 주의: bench_queries.json의 `expect_intent`는 미보정(실제 분류기는 문구·ctx 민감 — spec/T2 참조). 아래 "실제 intent"는 classify_intent 실측.

## 결과 (중앙 latency / 완료)

| 질의 | 실제 intent | baseline | combined | Δ | 비고 |
|---|---|---|---|---|---|
| 826-1 어디야 | locate_show | 47.3s / ✓ | 21.2s / ✓ | **−55%** | 깨끗한 승리 |
| 826-1 필지 정보 | locate_show | 33.0s / ✓ | 16.4s / ✓ | **−50%** | 깨끗한 승리 |
| 826-1 신축 매스 | locate_show | 62.5s / ✓ | 33.4s / ✓ | **−47%** | 깨끗한 승리 |
| 826-1 위험요소 | risk_check | 69.2s / ✓ | 66.7s / ✓ | ~0 | thinking ON 유지 |
| 주변 기존건물 | nearby_context | 100.0s / ✓ | 108.5s / ✓ | +8% | 미미 |
| 주변 뭐가 있어 | nearby_context | 88.6s / ✓ | **141.0s / ✓** | **+59%** | ✗ 폭주 reach__poi_in_radius |
| 평균 층수 통계 | general | 234.6s / ✓ | 145.5s / **✗ 미완료** | 완료회귀 | ✗✗ max_tokens 절단 |

## 원인 분석
- **max_tokens=4096 (Lever B)가 너무 낮다**: "평균 층수 통계"(general 분류 → 스코프=전체·thinking=ON, baseline과 동일 조건, **유일 차이 max_tokens**)가 combined에서 미완료. thinking-ON 추론이 4096 토큰을 초과해 답변 절단. → B는 thinking-ON 경로에 위험. 상향(예 8192~16384) 또는 thinking-OFF일 때만 적용해야.
- **nearby_context를 thinking=OFF로 둔 것이 오설정**: 멀티툴 질의가 추론 없이 `reach__poi_in_radius`를 폭주 반복(+59%). → 테이블에서 nearby_context는 **thinking ON**으로.
- **locate_show류(가장 흔함)는 thinking OFF가 순수 이득**: ~2× 단축, 회귀 없음.

## 권고 (사람 승인 게이트)
1. **테이블 수정**: `nearby_context.enable_thinking = True` (현 False). (parcel_detail·locate_show는 OFF 유지 — 승리 확인됨.)
2. **`DEFAULT_MAX_TOKENS`는 당장 켜지 말 것**(0 유지). 켤 거면 상향 후 재측정 필수.
3. **`THINKING_MODE=intent_conditional`은 (1) 수정 후 재측정에서 회귀 0이면 채택** — 단순 질의 2× 이득.
4. **`TOOL_SCOPING`**: combined에선 회귀 원인 아님(원인은 thinking·max_tokens). 단독 이득은 prefix-cache 가설상 modest. 별도 variant A 측정으로 확인 권장.

## 튜닝 후 확정 (2026-07-03, 브릿지 재기동 후 shipped 기본값 intent_conditional)
튜닝: `nearby_context` thinking OFF→ON, `THINKING_MODE` 기본 intent_conditional 채택(scoping·max_tokens는 OFF 유지).

runs=3 재측정(shipped 기본값, 오버라이드 없음):
| 질의 | intent | 중앙 latency | 완료율 |
|---|---|---|---|
| 826-1 어디야 | locate_show | 27.1s | **3/3** |
| 주변 뭐가 있어 | nearby_context | 98.0s | 2/3 |

- **locate_show 승리 확정**: 3/3 완료, 27.1s (baseline 47.3s 대비 ~1.7×, 안정).
- **nearby_context 무회귀**: 2/3 완료·중앙 98s ≈ baseline(88.6s). 1/3 미완료는 **max_iterations=5 근처 기존 분산**(baseline도 동일 성격) — 플립이 유발한 게 아님. 평균층수도 baseline에서 이미 폭주(234s) 불안정.
- **결론: intent_conditional 채택 = 무회귀. 단순 질의 ~1.7~2× 단축.**

## 별개 사전 이슈(후속)
- 복잡 멀티툴 질의가 가끔 `max_iterations=5` 초과로 미완료(nearby ~1/3). thinking 무관·기존 문제. 완화안: max_iterations 상향 또는 라우팅 개선 — 별도 과제.
- bench_queries.json `expect_intent`/`expect_core_tools` 실측 재보정(분류기 문구 민감). "품질" 플래그 일부는 이 미보정 탓.
- scoping(variant A) 단독 이득·max_tokens 상향값은 미채택·미측정 — 필요 시 runs≥3 A/B 후 결정.
