from scripts.bench_chat import summarize_events, quality_ok, RunMetrics


def _content(text):
    return {"choices": [{"delta": {"content": text}}]}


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
        _content("도구를 5번 호출했지만 ..."),  # 친화 실패 메시지도 content로 옴
        {"type": "status", "message": "max_iterations=5 도달"},
    ]
    m = summarize_events(events)
    assert m.hit_max_iter is True
    assert m.completed is False  # content 있어도 max-iter면 미완료
    ok, reasons = quality_ok(m, ["estimate__unit_estimate"])
    assert ok is False
    assert any("폭주" in r for r in reasons)  # 동일 도구 3회
