"""解析器放过多余内容和字符串里的控制字符，截断的 JSON 仍然失败。"""

import json
from datetime import UTC, datetime

import pytest

from backend.llm.parse import parse_model_json, take_json_tolerance
from backend.services.activity import _model_activity

_REQUIRED = {"error_analysis", "fix_description", "fixed_code"}
_BODY = {
    "error_analysis": "pd 未定义",
    "fix_description": "改掉 pd",
    "fixed_code": "def analyze(datasets):\n    return []",
}


def _aside() -> str:
    first = json.dumps(_BODY, ensure_ascii=False)
    second = json.dumps({**_BODY, "error_analysis": "second"}, ensure_ascii=False)
    return (
        first
        + "\n\nWait, the schema requires fixed_code as string. I provided. "
        + "But I need to output JSON only. Let me finalize."
        + second
    )


def _repeat_fence() -> str:
    first = json.dumps(_BODY, ensure_ascii=False)
    second = json.dumps({**_BODY, "error_analysis": "dup"}, ensure_ascii=False, indent=4)
    return f"{first}\n\n```json\n{second}\n```"


def _control() -> str:
    return '{"content": "第一段。\n第二段。", "key_points": ["要点"]}'


def test_aside_and_repeat_fence_keep_the_first_complete_object():
    aside = parse_model_json(_aside(), _REQUIRED)
    assert take_json_tolerance() is True
    assert aside["fixed_code"].startswith("def analyze")
    assert aside["error_analysis"] == "pd 未定义"

    fenced = parse_model_json(_repeat_fence(), _REQUIRED)
    assert take_json_tolerance() is True
    assert fenced["error_analysis"] == "pd 未定义"
    assert "dup" not in fenced["error_analysis"]


def test_raw_newline_inside_a_string_is_kept():
    parsed = parse_model_json(_control(), {"content", "key_points"})
    assert take_json_tolerance() is True
    assert parsed["content"] == "第一段。\n第二段。"
    assert parsed["key_points"] == ["要点"]


def test_clean_object_is_not_counted_as_tolerated():
    parsed = parse_model_json(json.dumps(_BODY, ensure_ascii=False), _REQUIRED)
    assert parsed["error_analysis"] == "pd 未定义"
    assert take_json_tolerance() is False


def test_truncated_json_still_fails():
    with pytest.raises(json.JSONDecodeError):
        parse_model_json('{"error_analysis": "pd 未定义", "fix_description": "改', _REQUIRED)
    assert take_json_tolerance() is False


def test_retrying_parse_failure_is_not_shown_as_a_step_failure():
    now = datetime.now(UTC)
    hidden = _model_activity(
        "model.failed",
        {"call_id": "c1", "purpose": "code.fix", "will_retry": True, "error_kind": "invalid_json"},
        now=now, run_id="run-1", parent_span_id=None,
    )
    shown = _model_activity(
        "model.failed",
        {"call_id": "c2", "purpose": "code.fix", "error_kind": "invalid_json"},
        now=now, run_id="run-1", parent_span_id=None,
    )
    assert hidden is None
    assert shown is not None and shown["status"] == "failed"
