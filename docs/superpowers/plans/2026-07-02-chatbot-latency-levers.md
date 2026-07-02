# 챗봇 latency 단축(A/B 하네스 + 3 레버) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** vLLM decode 병목을 줄여 챗봇 응답 latency를 단축하되(intent-스코프 도구·max_tokens 상한·intent-조건부 thinking), A/B 하네스로 품질 회귀 0을 확인 후에만 기본값을 켠다.

**Architecture:** 전부 `qwen_mcp_bridge` 단독. 세 레버는 **요청-오버라이드 else 설정-기본값**으로 제어되며 **기본값 OFF로 출발**(배포 즉시 현행 동작 보존). intent는 첫 vLLM 호출 전에 이미 분류되므로 그것으로 도구 도메인을 스코프하고 thinking 기본값을 정한다. A/B 하네스가 요청 오버라이드로 재기동 없이 baseline↔variant를 측정한다.

**Tech Stack:** Python 3.11, FastAPI, httpx(SSE), pydantic-settings, vLLM(Qwen3.6-35B-A3B, reasoning_parser=qwen3). 테스트 = pytest(`uv run pytest`), lint = ruff.

**설계 출처:** `docs/superpowers/specs/2026-07-02-chatbot-latency-levers-design.md`

## Global Constraints

- 전부 `qwen_mcp_bridge` 단독(poit·urban_mcp 무변경). 각 레버 플래그 게이팅, **기본값 OFF**(`tool_scoping="off"`, `default_max_tokens=0`, `thinking_mode="always_on"`) → 배포 즉시 현행 동작.
- **precedence(thinking)**: 요청 raw `chat_template_kwargs.enable_thinking` > 요청 `thinking_mode` > 설정 `thinking_mode`. (max_tokens: 요청 `max_tokens` > 설정 `default_max_tokens`.)
- 도구 이름 `<domain>__<tool>`. UI 도구(`ui_tools.list_ui_openai_tools()`)는 스코프와 무관하게 **항상 포함**. `locate` 도메인은 스코프에 **항상 포함**.
- 게이트: `uv run pytest -q` 그린 + `uv run ruff check .` 클린.
- 브릿지 코드 수정 후 live A/B 전 **재기동 필수**: `./stop.sh && ./run.sh`(pgid-safe, `pkill -f` 금지 — 루트에서).
- 한국어 주석/커밋. Conventional Commits scope `bridge`/`perf`/`chore`. claude co-author 금지. `.env*` 커밋 금지.
- 커밋 author: `송민 <imnimgnos@gmail.com>` — `git -c user.email="imnimgnos@gmail.com" -c user.name="송민" commit ...`.
- intent 라벨 8종(단일 출처 `intent.ALL_INTENTS`): locate_show, existing_buildings, existing_building_stats, new_build_candidates, parcel_detail, risk_check, nearby_context, general.

---

### Task 1: A/B 벤치 하네스 (순수 메트릭 + 스크립트 + 질의셋)

**Files:**
- Create: `scripts/bench_chat.py`
- Create: `scripts/bench_queries.json`
- Test: `tests/test_bench_chat.py`

**Interfaces:**
- Produces: `summarize_events(events: list[dict]) -> RunMetrics` (RunMetrics: `iterations:int`, `tool_seq:list[str]`, `completed:bool`, `hit_max_iter:bool`); `quality_ok(m: RunMetrics, expect_core_tools: list[str]) -> tuple[bool, list[str]]`.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_bench_chat.py
from scripts.bench_chat import summarize_events, quality_ok, RunMetrics

def _content(text): return {"choices": [{"delta": {"content": text}}]}

def test_completed_run():
    events = [
        {"type": "intent", "label": "parcel_detail"},
        {"type": "tool_call_start", "name": "locate__search_address"},
        {"type": "tool_call_end", "name": "locate__search_address"},
        {"type": "tool_call_start", "name": "locate__get_parcel"},
        {"type": "tool_call_end", "name": "locate__get_parcel"},
        _content("역삼동 826-1은 ..."),
    ]
    m = summarize_events(events)
    assert m.iterations == 2
    assert m.tool_seq == ["locate__search_address", "locate__get_parcel"]
    assert m.completed is True and m.hit_max_iter is False
    ok, reasons = quality_ok(m, ["locate__search_address", "locate__get_parcel"])
    assert ok and reasons == []

def test_max_iter_failure_not_completed():
    events = [
        {"type": "tool_call_start", "name": "estimate__unit_estimate"},
        {"type": "tool_call_end", "name": "estimate__unit_estimate"},
        {"type": "tool_call_start", "name": "estimate__unit_estimate"},
        {"type": "tool_call_start", "name": "estimate__unit_estimate"},
        _content("도구를 5번 호출했지만 ..."),      # 친화 실패 메시지도 content로 옴
        {"type": "status", "message": "max_iterations=5 도달"},
    ]
    m = summarize_events(events)
    assert m.hit_max_iter is True
    assert m.completed is False                      # content 있어도 max-iter면 미완료
    ok, reasons = quality_ok(m, ["estimate__unit_estimate"])
    assert ok is False
    assert any("폭주" in r for r in reasons)          # 동일 도구 3회
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /home/nimgnos/poit-ai/qwen_mcp_bridge && uv run pytest tests/test_bench_chat.py -q`
Expected: FAIL — `scripts.bench_chat` 모듈 없음.

- [ ] **Step 3: Write the harness (pure core + live runner + query set)**

```python
# scripts/bench_chat.py
"""챗봇 latency + 품질 A/B 벤치. 라이브(vLLM 필요) — CI 아님.
사용: uv run python scripts/bench_chat.py --variant baseline --runs 3 --out baseline.md"""
from __future__ import annotations
import argparse, json, time, urllib.request
from collections import Counter
from dataclasses import dataclass, field

@dataclass
class RunMetrics:
    iterations: int = 0
    tool_seq: list[str] = field(default_factory=list)
    completed: bool = False
    hit_max_iter: bool = False

def summarize_events(events: list[dict]) -> RunMetrics:
    """SSE 이벤트 dict 목록을 메트릭으로 요약(순수)."""
    m = RunMetrics()
    has_content = False
    for ev in events:
        t = ev.get("type")
        if t == "tool_call_start":
            m.iterations += 1
            m.tool_seq.append(ev.get("name", ""))
        elif t == "status" and "max_iterations" in str(ev.get("message", "")):
            m.hit_max_iter = True
        elif t is None:  # OpenAI delta chunk
            delta = (ev.get("choices") or [{}])[0].get("delta") or {}
            if delta.get("content"):
                has_content = True
    m.completed = has_content and not m.hit_max_iter
    return m

def quality_ok(m: RunMetrics, expect_core_tools: list[str]) -> tuple[bool, list[str]]:
    """완료 + 기대 핵심 도구 포함 + 폭주(동일 도구 3회+) 없음(순수)."""
    reasons: list[str] = []
    if not m.completed:
        reasons.append("미완료")
    missing = [t for t in expect_core_tools if t not in m.tool_seq]
    if missing:
        reasons.append(f"기대도구 누락: {missing}")
    runaway = [t for t, c in Counter(m.tool_seq).items() if t and c >= 3]
    if runaway:
        reasons.append(f"폭주반복: {runaway}")
    return (not reasons, reasons)

# --- variant 프리셋: 요청 바디에 섞을 레버 오버라이드 ---
VARIANTS = {
    "baseline": {},
    "A": {"tool_scoping": "intent"},
    "B": {"max_tokens": 4096},
    "C": {"thinking_mode": "intent_conditional"},
    "combined": {"tool_scoping": "intent", "max_tokens": 4096, "thinking_mode": "intent_conditional"},
}

def _run_once(base_url: str, query: dict, overrides: dict, temperature: float) -> tuple[RunMetrics, float]:
    body = {"stream": True, "temperature": temperature,
            "messages": [{"role": "user", "content": query["q"]}], **overrides}
    req = urllib.request.Request(base_url + "/v1/chat/completions",
                                 data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    events: list[dict] = []
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=200) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                events.append(json.loads(data))
            except Exception:
                pass
    return summarize_events(events), time.monotonic() - t0

def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--variant", choices=list(VARIANTS), default="baseline")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--out", default="bench-report.md")
    ap.add_argument("--base-url", default="http://localhost:8090")
    ap.add_argument("--temperature", type=float, default=0.1)
    ap.add_argument("--queries", default="scripts/bench_queries.json")
    a = ap.parse_args()
    queries = json.load(open(a.queries, encoding="utf-8"))
    overrides = VARIANTS[a.variant]
    lines = [f"# bench: variant={a.variant} runs={a.runs}\n", "| 질의 | intent | 중앙 latency | 완료율 | 품질 | 사유 |", "|---|---|---|---|---|---|"]
    for q in queries:
        lat, comp, qok, reasons = [], 0, 0, []
        for _ in range(a.runs):
            m, s = _run_once(a.base_url, q, overrides, a.temperature)
            lat.append(s); comp += int(m.completed)
            ok, rs = quality_ok(m, q.get("expect_core_tools", []))
            qok += int(ok); reasons += rs
        lat.sort(); med = lat[len(lat) // 2]
        lines.append(f"| {q['q'][:24]} | {q['expect_intent']} | {med:.1f}s | {comp}/{a.runs} | {qok}/{a.runs} | {'; '.join(sorted(set(reasons)))[:60]} |")
    open(a.out, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    print(f"wrote {a.out}")

if __name__ == "__main__":
    main()
```

```json
// scripts/bench_queries.json  — expect_core_tools는 Task 7 baseline 실측으로 확정/보정
[
  {"q": "서울 강남구 역삼동 826-1 어디야", "expect_intent": "locate_show", "expect_core_tools": ["locate__search_address"]},
  {"q": "서울 강남구 역삼동 826-1 필지 정보 알려줘", "expect_intent": "parcel_detail", "expect_core_tools": ["locate__search_address", "locate__get_parcel"]},
  {"q": "역삼동 826-1 주변에 뭐가 있어", "expect_intent": "nearby_context", "expect_core_tools": ["locate__search_address"]},
  {"q": "역삼동 826-1 주변 기존 건물 보여줘", "expect_intent": "existing_buildings", "expect_core_tools": ["locate__search_address"]},
  {"q": "역삼동 일대 건물 평균 층수 통계 알려줘", "expect_intent": "existing_building_stats", "expect_core_tools": ["locate__search_address"]},
  {"q": "역삼동 826-1 매수 전 위험요소 체크해줘", "expect_intent": "risk_check", "expect_core_tools": ["locate__search_address", "locate__get_parcel"]},
  {"q": "역삼동 826-1로 신축 매스 후보 만들어줘", "expect_intent": "new_build_candidates", "expect_core_tools": ["locate__search_address", "locate__get_parcel"]}
]
```

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_bench_chat.py -q`
Expected: PASS (2 tests). (라이브 러너는 Task 7에서 실행 — 여기선 순수 함수만 검증.)

- [ ] **Step 5: Commit**

```bash
git add scripts/bench_chat.py scripts/bench_queries.json tests/test_bench_chat.py
git -c user.email="imnimgnos@gmail.com" -c user.name="송민" commit -m "feat(bridge): 챗봇 latency A/B 벤치 하네스(순수 메트릭+질의셋)"
```

---

### Task 2: intent_scope 단일표 모듈

**Files:**
- Create: `src/qwen_mcp_bridge/intent_scope.py`
- Test: `tests/test_intent_scope.py`

**Interfaces:**
- Consumes: `intent.ALL_INTENTS`, `intent.classify_intent(messages, *, has_current_parcel_context=False)`, `query_policy.build_routing_hint(messages, current_parcel=None)`.
- Produces: `IntentScope`(dataclass: `domains: frozenset[str]`, `enable_thinking: bool`); `INTENT_SCOPE: dict[str, IntentScope]`; `ALL_DOMAINS: frozenset[str]`; `scope_for(intent: str) -> IntentScope`; `scoped_domains(intent: str) -> frozenset[str] | None` (None=전체).

- [ ] **Step 1: Write the failing test**

```python
# tests/test_intent_scope.py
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

# 정합성: 라우팅 힌트가 지시한 도구의 도메인이 스코프에 반드시 포함(스코핑이 필요 도구를 안 자름)
_REP = [
    ("서울 강남구 역삼동 826-1 필지 정보 알려줘", "parcel_detail"),
    ("역삼동 826-1로 신축 매스 후보 만들어줘", "new_build_candidates"),
    ("역삼동 826-1 매수 전 위험요소 체크해줘", "risk_check"),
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
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_intent_scope.py -q`
Expected: FAIL — `intent_scope` 모듈 없음.

- [ ] **Step 3: Write the module**

```python
# src/qwen_mcp_bridge/intent_scope.py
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
    domains: frozenset[str]      # 노출할 MCP 도메인(‘locate’·UI 도구는 별도로 항상 포함)
    enable_thinking: bool        # intent_conditional 모드에서의 thinking 기본값

INTENT_SCOPE: dict[str, IntentScope] = {
    "locate_show":             IntentScope(frozenset({"locate"}), False),
    "parcel_detail":           IntentScope(frozenset({"locate", "inspect"}), False),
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
    return sc.domains | {"locate"}
```

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_intent_scope.py -q`
Expected: PASS. (`test_scope_covers_routing_hint`가 실패하면 표의 도메인 배분이 라우팅 힌트와 어긋난 것 — 표를 넓혀 맞춘다.)

- [ ] **Step 5: Commit**

```bash
git add src/qwen_mcp_bridge/intent_scope.py tests/test_intent_scope.py
git -c user.email="imnimgnos@gmail.com" -c user.name="송민" commit -m "feat(bridge): intent→도메인/thinking 스코프 단일표 + 라우팅힌트 정합성 테스트"
```

---

### Task 3: 설정 + 요청 오버라이드 배선 (config·server·run_chat_streaming 시그니처)

**Files:**
- Modify: `src/qwen_mcp_bridge/config.py` (Settings에 3 필드 추가, 현 `8-21`)
- Modify: `src/qwen_mcp_bridge/server.py` (extra_body 구성부 `91-95`, run_chat_streaming 호출 `99-110`)
- Modify: `src/qwen_mcp_bridge/chat_loop_streaming.py` (`run_chat_streaming` 시그니처 `202-214`)
- Modify: `.env.example` (신규 키 문서화)
- Test: `tests/test_lever_overrides.py`

**Interfaces:**
- Produces: `server.split_lever_overrides(body: dict, settings) -> tuple[dict, str, str, int]` → `(extra_body, tool_scoping, thinking_mode, default_max_tokens)`. `run_chat_streaming(...)`에 kw `tool_scoping: str="off"`, `thinking_mode: str="always_on"`, `default_max_tokens: int=0` 추가(이 task에선 전달만, 소비는 Task 4·5).

- [ ] **Step 1: Write the failing test**

```python
# tests/test_lever_overrides.py
from qwen_mcp_bridge.server import split_lever_overrides, _RESERVED_BODY_KEYS
from qwen_mcp_bridge.config import Settings

def _settings(**kw):
    return Settings(_env_file=None, **kw)  # env 무시하고 기본/명시값만

def test_defaults_when_request_omits():
    s = _settings()
    eb, ts, tm, dmt = split_lever_overrides({"messages": [], "temperature": 0.2}, s)
    assert ts == s.tool_scoping == "off"
    assert tm == s.thinking_mode == "always_on"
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
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_lever_overrides.py -q`
Expected: FAIL — `split_lever_overrides`/`_RESERVED_BODY_KEYS` 없음, Settings에 신규 필드 없음.

- [ ] **Step 3: config.py — 3 설정 추가**

`config.py`의 Settings에 (현 `21` `mcp_tool_result_max_bytes` 아래) 추가:
```python
    # latency 레버 (기본 OFF = 현행 동작 보존)
    tool_scoping: str = "off"          # "off" | "intent"
    default_max_tokens: int = 0        # 0 = 무제한(주입 안 함)
    thinking_mode: str = "always_on"   # "always_on" | "intent_conditional" | "off"
```

- [ ] **Step 4: server.py — 예약키 분리 헬퍼 + 배선**

`server.py`의 extra_body dict-comp(현 `92-95`)를 모듈 함수로 승격. 파일 상단(핸들러 밖)에 추가:
```python
_RESERVED_BODY_KEYS = {
    "messages", "model", "stream", "tools", "tool_choice", "metadata",
    "current_parcel", "tool_scoping", "thinking_mode",
}

def split_lever_overrides(body: dict, settings) -> tuple[dict, str, str, int]:
    """요청 바디에서 레버 예약키를 분리. (extra_body, tool_scoping, thinking_mode, default_max_tokens)."""
    extra_body = {k: v for k, v in body.items() if k not in _RESERVED_BODY_KEYS}
    tool_scoping = str(body.get("tool_scoping") or settings.tool_scoping)
    thinking_mode = str(body.get("thinking_mode") or settings.thinking_mode)
    return extra_body, tool_scoping, thinking_mode, settings.default_max_tokens
```
핸들러 내(현 `91-95`) `extra_body = {...}` 를 다음으로 교체:
```python
    extra_body, tool_scoping, thinking_mode, default_max_tokens = split_lever_overrides(body, settings)
```
그리고 `run_chat_streaming(...)` 호출(현 `99-110`)에 kw 추가:
```python
            extra_body=extra_body,
            max_tool_result_bytes=settings.mcp_tool_result_max_bytes,
            current_parcel_context=current_parcel_context,
            tool_scoping=tool_scoping,
            thinking_mode=thinking_mode,
            default_max_tokens=default_max_tokens,
```

- [ ] **Step 5: chat_loop_streaming.py — 시그니처에 파라미터 추가(전달만)**

`run_chat_streaming`(현 `202-214`) 시그니처에 추가(소비는 Task 4·5):
```python
    tool_scoping: str = "off",
    thinking_mode: str = "always_on",
    default_max_tokens: int = 0,
```

- [ ] **Step 6: .env.example 문서화**

`.env.example`에 추가:
```
# latency 레버 (기본 OFF = 현행). A/B로 회귀 0 확인 후 켠다.
# TOOL_SCOPING=off            # off | intent — intent별 도구 도메인 스코프
# DEFAULT_MAX_TOKENS=0        # 0=무제한, 예: 4096
# THINKING_MODE=always_on     # always_on | intent_conditional | off
```

- [ ] **Step 7: Run test to verify it passes**

Run: `uv run pytest tests/test_lever_overrides.py -q`
Expected: PASS (3 tests). 이 task 후 동작 불변(파라미터는 아직 미사용).

- [ ] **Step 8: Commit**

```bash
git add src/qwen_mcp_bridge/config.py src/qwen_mcp_bridge/server.py src/qwen_mcp_bridge/chat_loop_streaming.py .env.example tests/test_lever_overrides.py
git -c user.email="imnimgnos@gmail.com" -c user.name="송민" commit -m "feat(bridge): 레버 설정 3종 + 요청 오버라이드 분리 배선(기본 OFF)"
```

---

### Task 4: 레버 A — intent-스코프 도구

**Files:**
- Modify: `src/qwen_mcp_bridge/mcp_pool.py` (`list_openai_tools` 현 `171-179`)
- Modify: `src/qwen_mcp_bridge/chat_loop_streaming.py` (`run_chat_streaming` intent 선분류·도구 스코프, 현 `216-227`)
- Test: `tests/test_tool_scoping.py`

**Interfaces:**
- Consumes: `intent_scope.scoped_domains`(Task 2), `run_chat_streaming`의 `tool_scoping`(Task 3).
- Produces: `McpPool.list_openai_tools(self, domains: frozenset[str] | None = None) -> list[dict]` (domains=None → 현행 전체).

- [ ] **Step 1: Write the failing test**

```python
# tests/test_tool_scoping.py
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
```
(UI 도구 접두가 `ui__`가 아니면 `ui_tools.list_ui_openai_tools()`의 실제 접두로 단언 수정.)

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_tool_scoping.py -q`
Expected: FAIL — `list_openai_tools()`가 `domains` 인자 미지원(TypeError).

- [ ] **Step 3: mcp_pool.list_openai_tools에 domains 필터 추가**

`mcp_pool.py`의 `list_openai_tools`(현 `171-179`)를 교체:
```python
    def list_openai_tools(self, domains: frozenset[str] | None = None) -> list[dict]:
        """stdio MCP 도구 + in-process ui 도구를 OpenAI 형식으로 반환.
        domains 주어지면 그 도메인만(스코핑). UI 도구는 항상 포함."""
        from qwen_mcp_bridge.ui_tools import list_ui_openai_tools
        result: list[dict] = []
        for domain, tools in self._tools_by_domain.items():
            if domains is not None and domain not in domains:
                continue
            for t in tools:
                result.append(mcp_tool_to_openai(t, domain))
        result.extend(list_ui_openai_tools())
        return result
```

- [ ] **Step 4: run_chat_streaming — intent 선분류 후 스코프**

`run_chat_streaming`(현 `216-227`)을 재배치: routing_debug를 `tools = ...`보다 **앞**에 두고 intent로 스코프. 상단 import에 `from qwen_mcp_bridge.intent_scope import scoped_domains` 추가. `work = list(messages)` 다음을:
```python
    # intent를 먼저 확정(도구 스코프·thinking 기본값에 사용). 실패 시 general(=전체) 폴백.
    intent_label = "general"
    try:
        from qwen_mcp_bridge.routing_debug import build_routing_debug
        routing_debug = build_routing_debug(messages, current_parcel=current_parcel_context)
        intent_label = routing_debug["intent"]
        yield _sse({"type": "intent", "label": intent_label})
        yield _sse({"type": "routing_debug", **routing_debug})
    except Exception as e:  # pragma: no cover — classify는 순수 함수
        logger.warning("routing debug 생성 실패: %s", e)

    domains = scoped_domains(intent_label) if tool_scoping == "intent" else None
    tools = pool.list_openai_tools(domains)
```
(기존 `tools = pool.list_openai_tools()`(`217`)와 routing_debug 블록(`219-227`)을 위 코드로 대체 — 순서가 뒤집힘에 유의.)

- [ ] **Step 5: 스코프 배선 통합 테스트(vLLM 없이)**

`tests/test_tool_scoping.py`에 추가 — `_stream_vllm_iter`를 몽키패치해 전달된 `tools`를 포착, 스코핑이 도구를 줄이는지 검증:
```python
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
```

- [ ] **Step 6: Run tests to verify pass**

Run: `uv run pytest tests/test_tool_scoping.py -q`
Expected: PASS (3 tests).

- [ ] **Step 7: Commit**

```bash
git add src/qwen_mcp_bridge/mcp_pool.py src/qwen_mcp_bridge/chat_loop_streaming.py tests/test_tool_scoping.py
git -c user.email="imnimgnos@gmail.com" -c user.name="송민" commit -m "feat(bridge): 레버 A — intent별 도구 도메인 스코프(list_openai_tools domains)"
```

---

### Task 5: 레버 B+C — 생성 파라미터 기본 주입 (max_tokens·thinking)

**Files:**
- Create: `src/qwen_mcp_bridge/gen_params.py`
- Modify: `src/qwen_mcp_bridge/chat_loop_streaming.py` (intent 확정 후 extra_body 재해석, `_stream_vllm_iter` 호출부 현 `232-235`)
- Test: `tests/test_gen_params.py`

**Interfaces:**
- Consumes: `intent_scope.scope_for`(Task 2), `run_chat_streaming`의 `thinking_mode`/`default_max_tokens`(Task 3), `intent_label`(Task 4).
- Produces: `gen_params.resolve_gen_extra_body(extra_body: dict | None, intent: str, *, thinking_mode: str, default_max_tokens: int) -> dict`.

- [ ] **Step 1: Write the failing test**

```python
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

def test_client_raw_enable_thinking_wins():
    eb = resolve_gen_extra_body({"chat_template_kwargs": {"enable_thinking": True}},
                                "parcel_detail", thinking_mode="off", default_max_tokens=0)
    assert eb["chat_template_kwargs"]["enable_thinking"] is True         # raw가 mode를 이김
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_gen_params.py -q`
Expected: FAIL — `gen_params` 모듈 없음.

- [ ] **Step 3: Write the module**

```python
# src/qwen_mcp_bridge/gen_params.py
"""intent·설정으로 vLLM 생성 파라미터 기본값을 extra_body에 주입(레버 B·C).
precedence: 클라이언트 명시값 > 요청 mode > 설정. 클라이언트가 보낸 값은 절대 덮지 않음."""
from __future__ import annotations
from qwen_mcp_bridge.intent_scope import scope_for

def resolve_gen_extra_body(
    extra_body: dict | None, intent: str, *, thinking_mode: str, default_max_tokens: int
) -> dict:
    eb = dict(extra_body or {})
    # B: max_tokens 상한 — 클라이언트 미지정 & 설정>0일 때만 주입
    if "max_tokens" not in eb and default_max_tokens > 0:
        eb["max_tokens"] = default_max_tokens
    # C: thinking — 클라이언트 raw enable_thinking이 최우선
    ctk = dict(eb.get("chat_template_kwargs") or {})
    if "enable_thinking" not in ctk:
        if thinking_mode == "off":
            think: bool | None = False
        elif thinking_mode == "intent_conditional":
            think = scope_for(intent).enable_thinking
        else:  # always_on → 주입 안 함(모델 기본)
            think = None
        if think is not None:
            ctk["enable_thinking"] = think
            eb["chat_template_kwargs"] = ctk
    return eb
```

- [ ] **Step 4: run_chat_streaming에서 intent 확정 후 재해석**

`chat_loop_streaming.py` 상단 import에 `from qwen_mcp_bridge.gen_params import resolve_gen_extra_body` 추가. Task 4에서 `intent_label`/`domains`/`tools`를 정한 직후(루프 진입 전)에:
```python
    extra_body = resolve_gen_extra_body(
        extra_body, intent_label, thinking_mode=thinking_mode, default_max_tokens=default_max_tokens
    )
```
이후 루프의 `_stream_vllm_iter(..., extra_body=extra_body)`(현 `232-235`)는 재해석된 extra_body를 그대로 사용(추가 수정 불필요 — 같은 지역변수).

- [ ] **Step 5: Run tests to verify pass**

Run: `uv run pytest tests/test_gen_params.py -q`
Expected: PASS (7 tests).

- [ ] **Step 6: Commit**

```bash
git add src/qwen_mcp_bridge/gen_params.py src/qwen_mcp_bridge/chat_loop_streaming.py tests/test_gen_params.py
git -c user.email="imnimgnos@gmail.com" -c user.name="송민" commit -m "feat(bridge): 레버 B+C — max_tokens 상한·intent별 thinking 기본 주입(클라이언트 우선)"
```

---

### Task 6: 레버 A 폴백 — 스코프 실패 시 전체 도구 재시도 (루프 헬퍼 분리)

**Files:**
- Modify: `src/qwen_mcp_bridge/chat_loop_streaming.py` (`run_chat_streaming` 루프 `229-403` 리팩터)
- Test: `tests/test_scoping_fallback.py`

**Interfaces:**
- Produces: 내부 `_tool_loop(...)` async generator — 도구 루프 1회 실행(SSE yield), `state["completed"]`에 최종답변 생성 여부 기록. 종료 SSE(`[DONE]`/친화 실패)는 emit하지 않음(호출부가 담당).

**배경:** intent 오분류로 스코프에 필요한 도구가 없어 미완료(max-iter)면, 전체 도구로 1회 더 시도해 완료율을 baseline 수준으로 보장. (Task 2 정합성 테스트가 *올바른* 분류는 이미 커버하므로, 이 폴백은 *오분류* 보험.)

- [ ] **Step 1: Write the failing test**

```python
# tests/test_scoping_fallback.py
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
            yield {"choices": [{"delta": {"content": "최종 답변"}}]}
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
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_scoping_fallback.py -q`
Expected: FAIL — 현재는 단일 패스라 재시도 없음(`calls["n"] == 1`).

- [ ] **Step 3: 루프를 `_tool_loop` 헬퍼로 분리 + 폴백 배선**

`run_chat_streaming`의 `async with httpx.AsyncClient(...)` 블록(현 `229-403`)을 리팩터:
1. `for iteration in range(max_iterations): ...` **본문 전체(도구 dispatch·pagination·visual filter 포함, 현 `230-382`)를** 신규 내부 async generator `_tool_loop(client, work, tools, *, max_iterations, extra_body, max_tool_result_bytes, model, vllm_base_url, vllm_api_key, state)` 로 이동. **본문 로직은 그대로**, 단 종료 처리만 변경:
   - 정상 종료(현 `272-273` `yield _sse("[DONE]"); return`) → `state["completed"] = True; return` (DONE emit 제거).
   - 빈 스트림(현 `246-248` `yield status; yield [DONE]; return`) → `yield status; return` (DONE 제거).
   - max-iter 소진(현 `384-403`의 친화 chunk+status+DONE) → **전부 삭제**(호출부로 이동). 그냥 `return`.
2. `run_chat_streaming`의 `async with` 안을 다음으로:
```python
    async with httpx.AsyncClient(timeout=request_timeout) as client:
        st = {"completed": False}
        work = list(messages)
        async for chunk in _tool_loop(client, work, tools, max_iterations=max_iterations,
                                      extra_body=extra_body, max_tool_result_bytes=max_tool_result_bytes,
                                      model=model, vllm_base_url=vllm_base_url, vllm_api_key=vllm_api_key,
                                      state=st):
            yield chunk
        if not st["completed"] and domains is not None:      # 스코프였고 미완료 → 전체 도구 폴백 1회
            yield _sse({"type": "status", "message": "도구 범위를 넓혀 다시 시도합니다..."})
            st = {"completed": False}
            work = list(messages)
            async for chunk in _tool_loop(client, work, pool.list_openai_tools(None),
                                          max_iterations=max_iterations, extra_body=extra_body,
                                          max_tool_result_bytes=max_tool_result_bytes, model=model,
                                          vllm_base_url=vllm_base_url, vllm_api_key=vllm_api_key, state=st):
                yield chunk
        if not st["completed"]:                               # 최종 실패 → 친화 메시지(기존 문구)
            friendly = (f"도구를 {max_iterations}번 호출했지만 최종 답변을 만들지 못했습니다. "
                        f"질문을 더 구체적으로 다시 시도해 주세요 (예: 좁은 범위·필지·필터 명시).")
            yield _sse({"id": "bridge-maxiter", "object": "chat.completion.chunk", "model": model,
                        "choices": [{"index": 0, "delta": {"role": "assistant", "content": friendly},
                                     "finish_reason": "stop"}]})
            yield _sse({"type": "status", "message": f"max_iterations={max_iterations} 도달"})
        yield _sse("[DONE]")
```
(주의: `_tool_loop`는 `work`를 append하며 진행하므로 폴백 재시도는 `work = list(messages)`로 원 대화부터 재시작. `domains`는 Task 4에서 정의된 지역변수.)

- [ ] **Step 4: Run tests to verify pass**

Run: `uv run pytest tests/test_scoping_fallback.py tests/test_tool_scoping.py -q`
Expected: PASS. (기존 스코프 테스트도 리팩터 후 유지되는지 함께 확인.)

- [ ] **Step 5: Commit**

```bash
git add src/qwen_mcp_bridge/chat_loop_streaming.py tests/test_scoping_fallback.py
git -c user.email="imnimgnos@gmail.com" -c user.name="송민" commit -m "feat(bridge): 레버 A 폴백 — 스코프 미완료 시 전체 도구 1회 재시도(루프 헬퍼 분리)"
```

---

### Task 7: 라이브 A/B 측정 + 기본값 결정

**Files:**
- (측정 산출물) `docs/superpowers/memos/2026-07-02-latency-ab-results.md`
- (조건부) Modify: `.env`(로컬) 또는 문서화된 기본값 권고 — 회귀 0인 레버만.

**Interfaces:** 없음(측정·의사결정 task).

- [ ] **Step 1: 브릿지 재기동 (레버 코드 반영)**

Run(루트): `cd /home/nimgnos/poit-ai && ./stop.sh && ./run.sh` → `./run.sh --status`로 bridge UP 확인. (vLLM이 떠 있어야 함.)

- [ ] **Step 2: baseline 측정 + expect_core_tools 보정**

Run: `cd qwen_mcp_bridge && uv run python scripts/bench_chat.py --variant baseline --runs 3 --out /home/nimgnos/.claude/jobs/43cd3e04/tmp/ab-baseline.md`
baseline 리포트의 실제 tool_seq를 보고 `scripts/bench_queries.json`의 `expect_core_tools`가 과하거나 부족하면 보정(각 질의가 baseline에서 실제로 부르는 핵심 도구로).

- [ ] **Step 3: variant 측정 (A / B / C / combined)**

```bash
for V in A B C combined; do
  uv run python scripts/bench_chat.py --variant $V --runs 3 --out /home/nimgnos/.claude/jobs/43cd3e04/tmp/ab-$V.md
done
```

- [ ] **Step 4: 결과 기록 + 회귀 판정**

`docs/superpowers/memos/2026-07-02-latency-ab-results.md`에 baseline vs 각 variant 표(중앙 latency·완료율·품질) 기록. **회귀 판정**: 어떤 variant든 baseline 대비 **완료율↓ 또는 품질(기대도구/폭주)↓**면 그 레버는 기본값 ON 후보에서 제외(또는 조정 후 재측정).

- [ ] **Step 5: 회귀 0인 레버만 기본값 권고**

회귀 0으로 확인된 레버에 대해서만 `.env`/`config.py` 기본값 전환을 권고(예: `TOOL_SCOPING=intent`, `THINKING_MODE=intent_conditional`, `DEFAULT_MAX_TOKENS=4096` 중 통과분). **이 전환은 사람 승인 후** 적용(플래그만 바꾸면 되고 롤백도 플래그 원복). 회귀가 있으면 해당 레버 기본 OFF 유지 + 스코프표/값 조정 후속.

- [ ] **Step 6: Commit (측정 메모)**

```bash
git add docs/superpowers/memos/2026-07-02-latency-ab-results.md
git -c user.email="imnimgnos@gmail.com" -c user.name="송민" commit -m "docs(memo): 챗봇 latency 레버 A/B 측정 결과 + 기본값 권고"
```

---

## 최종 게이트

- [ ] **전체 검증**: `cd qwen_mcp_bridge && uv run pytest -q` (전체 그린) + `uv run ruff check .` (클린).
- [ ] **(선택) 부모 엄브렐러 포인터 갱신** — 자식(bridge) push 후:
```bash
git -C qwen_mcp_bridge push
cd /home/nimgnos/poit-ai && git add qwen_mcp_bridge && git -c user.email="imnimgnos@gmail.com" -c user.name="송민" commit -m "chore: 챗봇 latency 레버(A/B 하네스+3레버) 서브모듈 포인터 갱신"
```

## 영향 파일 요약

| 파일 | Task | 변경 |
|---|---|---|
| `scripts/bench_chat.py` + `scripts/bench_queries.json` | 1 | 신규 — A/B 하네스 |
| `src/qwen_mcp_bridge/intent_scope.py` | 2 | 신규 — intent→도메인/thinking 표 |
| `src/qwen_mcp_bridge/config.py` | 3 | 레버 3 설정 |
| `src/qwen_mcp_bridge/server.py` | 3 | `split_lever_overrides` + 배선 |
| `src/qwen_mcp_bridge/mcp_pool.py` | 4 | `list_openai_tools(domains)` |
| `src/qwen_mcp_bridge/chat_loop_streaming.py` | 3,4,5,6 | 시그니처·intent 선분류·스코프·gen 기본 주입·폴백 헬퍼 |
| `src/qwen_mcp_bridge/gen_params.py` | 5 | 신규 — max_tokens·thinking 해석 |
| `.env.example` | 3 | 신규 키 문서 |
| `docs/superpowers/memos/2026-07-02-latency-ab-results.md` | 7 | 측정 결과 |

## 비범위 (spec §9)
- 비스트리밍 `chat_loop.py` 대칭 반영 — poit는 항상 stream:true라 미적용(헬퍼 `intent_scope`/`gen_params` 재사용으로 후속 저비용). 필요 확인 시 추가.
- 심층 답변품질 LLM-judge, 턴 내 병렬 dispatch, vLLM prefix-cache 설정, 시스템 프롬프트 축소, 하드웨어.
