"""챗봇 latency + 품질 A/B 벤치. 라이브(vLLM 필요) — CI 아님.
사용: uv run python scripts/bench_chat.py --variant baseline --runs 3 --out baseline.md"""
from __future__ import annotations

import argparse
import json
import time
import urllib.request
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
    "combined": {
        "tool_scoping": "intent",
        "max_tokens": 4096,
        "thinking_mode": "intent_conditional",
    },
}


def _run_once(
    base_url: str, query: dict, overrides: dict, temperature: float
) -> tuple[RunMetrics, float]:
    body = {
        "stream": True,
        "temperature": temperature,
        "messages": [{"role": "user", "content": query["q"]}],
        **overrides,
    }
    req = urllib.request.Request(
        base_url + "/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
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
    lines = [
        f"# bench: variant={a.variant} runs={a.runs}\n",
        "| 질의 | intent | 중앙 latency | 완료율 | 품질 | 사유 |",
        "|---|---|---|---|---|---|",
    ]
    for q in queries:
        lat, comp, qok, reasons = [], 0, 0, []
        for _ in range(a.runs):
            m, s = _run_once(a.base_url, q, overrides, a.temperature)
            lat.append(s)
            comp += int(m.completed)
            ok, rs = quality_ok(m, q.get("expect_core_tools", []))
            qok += int(ok)
            reasons += rs
        lat.sort()
        med = lat[len(lat) // 2]
        lines.append(
            f"| {q['q'][:24]} | {q['expect_intent']} | {med:.1f}s | {comp}/{a.runs} | {qok}/{a.runs} | {'; '.join(sorted(set(reasons)))[:60]} |"
        )
    open(a.out, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    print(f"wrote {a.out}")


if __name__ == "__main__":
    main()
