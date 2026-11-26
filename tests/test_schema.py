"""核心 artifact 的結構驗證：錯誤要指出路徑，不是等到組裝才炸。"""
from __future__ import annotations

import pytest

from app import schema_check


def test_all_schemas_are_valid_json():
    names = ["brief", "script", "storyboard", "manifest", "verify"]
    for name in names:
        assert schema_check.load(name) is not None, name


def test_validate_reports_path_and_type():
    schema = {"type": "object", "required": ["scenes"],
              "properties": {"scenes": {"type": "array", "minItems": 1,
                                        "items": {"type": "object", "required": ["narration"],
                                                  "properties": {"narration": {"type": "string"}}}}}}
    assert schema_check.validate({"scenes": [{"narration": "hi"}]}, schema) == []
    errs = schema_check.validate({"scenes": [{}]}, schema)
    assert any("scenes[0]" in e and "narration" in e for e in errs)
    assert any("scenes" in e for e in schema_check.validate({}, schema))
    assert any("array" in e for e in schema_check.validate({"scenes": "x"}, schema))


def test_enum_pattern_and_bounds():
    schema = {"type": "object", "properties": {
        "layout": {"type": "string", "enum": ["default", "stat"]},
        "seed": {"type": "integer", "minimum": 0},
        "name": {"type": "string", "pattern": "^cf-"}}}
    assert schema_check.validate({"layout": "stat", "seed": 3, "name": "cf-1"}, schema) == []
    errs = schema_check.validate({"layout": "pie", "seed": -1, "name": "x"}, schema)
    assert len(errs) == 3


def test_booleans_are_not_numbers():
    assert schema_check.validate(True, {"type": "integer"})
    assert schema_check.validate(1, {"type": "integer"}) == []


def test_additional_properties_map():
    schema = {"type": "object", "additionalProperties": {"type": "object", "required": ["ok"]}}
    assert schema_check.validate({"畫面": {"ok": True}}, schema) == []
    assert schema_check.validate({"畫面": {"value": "x"}}, schema)


def test_script_schema_accepts_pipeline_shape():
    scr = {"working_title": "t", "music": "lo-fi", "scenes": [
        {"narration": "第一段", "headline": "標題", "bullets": ["a", "b"], "style": "clean",
         "layout": "stat", "data": {"value": "42%"}, "visual": "a cat", "stock_query": "cat",
         "emotion": "好奇", "sfx": ""}]}
    assert schema_check.check("script", scr)["ok"] is True


def test_script_schema_rejects_unknown_layout():
    scr = {"scenes": [{"narration": "x", "layout": "pie"}]}
    res = schema_check.check("script", scr)
    assert res["ok"] is False
    assert any("layout" in e for e in res["errors"])


def test_script_schema_rejects_empty_scenes():
    assert schema_check.check("script", {"scenes": []})["ok"] is False
    assert schema_check.check("script", {})["ok"] is False


def test_verify_schema_requires_checks_map():
    assert schema_check.check("verify", {"checks": {"時長": {"ok": True, "value": "60 秒"}}})["ok"] is True
    assert schema_check.check("verify", {"checks": {"時長": {"value": "60 秒"}}})["ok"] is False


def test_unknown_artifact_is_not_an_error():
    res = schema_check.check("no_such_artifact", {})
    assert res["ok"] is True and res["errors"] == []


def test_validate_script_normalises_layout():
    from app import pipeline
    scr = {"scenes": [{"narration": "x", "layout": "PIE", "data": {"a": 1}},
                      {"narration": "y", "layout": "kpi", "data": {"items": []}}]}
    pipeline._validate_script(scr)
    assert scr["scenes"][0]["layout"] == "default"   # 不認識的版型退回 default
    assert scr["scenes"][0]["data"] == {}            # default 不帶半套資料
    assert scr["scenes"][1]["layout"] == "kpi"
    assert scr["scenes"][1]["data"] == {"items": []}


@pytest.mark.parametrize("bad", [None, "x", 3])
def test_validate_script_rejects_non_object(bad):
    from app import llm, pipeline
    with pytest.raises(llm.LLMError):
        pipeline._validate_script(bad)
