"""核心 artifact 的結構驗證（JSON Schema 子集，不引入額外依賴）。

為什麼要驗：`script.json`、`storyboard.json`、`manifest.json` 是跨階段的契約——上游模型少給一個欄位，
下游就會用 `KeyError` 或靜默的空畫面收場。這裡在寫入／讀取時對照 `app/schemas/*.json` 檢查，
問題以「具體路徑」講清楚（`scenes[2].narration: 缺少必填欄位`），而不是等到組裝才炸。

只實作本專案用得到的關鍵字：type、required、properties、additionalProperties、items、enum、
minItems、maxItems、minimum、maximum、pattern、nullable。這不是通用驗證器，是契約檢查。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

SCHEMA_DIR = Path(__file__).with_name("schemas")
_cache: dict[str, dict] = {}

_TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
}


def load(name: str) -> dict | None:
    """Read `app/schemas/<name>.schema.json` once. None = no schema for this artifact (nothing to check)."""
    if name in _cache:
        return _cache[name]
    path = SCHEMA_DIR / f"{name}.schema.json"
    if not path.exists():
        _cache[name] = None  # type: ignore[assignment]
        return None
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        _cache[name] = None  # type: ignore[assignment]
        return None
    _cache[name] = data if isinstance(data, dict) else None
    return _cache[name]


def _typename(val: Any) -> str:
    for name, ok in _TYPES.items():
        if ok(val):
            return name
    return type(val).__name__


def validate(obj: Any, schema: dict, path: str = "$") -> list[str]:
    """Every problem found, as `路徑: 說明`. An empty list means the object satisfies the schema."""
    errs: list[str] = []
    want = schema.get("type")
    if want:
        names = want if isinstance(want, list) else [want]
        if not any(_TYPES.get(n, lambda v: True)(obj) for n in names):
            errs.append(f"{path}: 型別應為 {'/'.join(names)}，實際是 {_typename(obj)}")
            return errs  # further keywords are meaningless on the wrong type

    if obj is None:
        return errs
    if "enum" in schema and obj not in schema["enum"]:
        errs.append(f"{path}: 只能是 {schema['enum']} 之一，實際是 {obj!r}")
    if isinstance(obj, str) and schema.get("pattern") and not re.search(schema["pattern"], obj):
        errs.append(f"{path}: 不符合格式 {schema['pattern']}")
    if isinstance(obj, (int, float)) and not isinstance(obj, bool):
        if "minimum" in schema and obj < schema["minimum"]:
            errs.append(f"{path}: 不得小於 {schema['minimum']}（實際 {obj}）")
        if "maximum" in schema and obj > schema["maximum"]:
            errs.append(f"{path}: 不得大於 {schema['maximum']}（實際 {obj}）")

    if isinstance(obj, dict):
        for key in schema.get("required") or []:
            if key not in obj or obj[key] is None:
                errs.append(f"{path}: 缺少必填欄位 {key}")
        props = schema.get("properties") or {}
        for key, sub in props.items():
            if key in obj and isinstance(sub, dict):
                errs += validate(obj[key], sub, f"{path}.{key}")
        if schema.get("additionalProperties") is False:
            extra = [k for k in obj if k not in props]
            if extra:
                errs.append(f"{path}: 多出未定義欄位 {', '.join(sorted(extra)[:6])}")
        elif isinstance(schema.get("additionalProperties"), dict):
            # a map with a fixed value shape (verify.json 的 checks 就是這種)
            for key, val in obj.items():
                if key not in props:
                    errs += validate(val, schema["additionalProperties"], f"{path}.{key}")

    if isinstance(obj, list):
        if "minItems" in schema and len(obj) < schema["minItems"]:
            errs.append(f"{path}: 至少要有 {schema['minItems']} 項（實際 {len(obj)}）")
        if "maxItems" in schema and len(obj) > schema["maxItems"]:
            errs.append(f"{path}: 最多 {schema['maxItems']} 項（實際 {len(obj)}）")
        item = schema.get("items")
        if isinstance(item, dict):
            for i, row in enumerate(obj):
                errs += validate(row, item, f"{path}[{i}]")
    return errs


def check(name: str, obj: Any) -> dict:
    """`{"ok": bool, "schema": name, "errors": [...]}` — ready to drop into verify.json checks."""
    schema = load(name)
    if not schema:
        return {"ok": True, "schema": name, "errors": [], "note": "沒有這個 artifact 的 schema"}
    errors = validate(obj, schema)
    return {"ok": not errors, "schema": name, "errors": errors[:20], "count": len(errors)}
