"""內容定址的生成資產快取：同樣的 prompt／seed／模型不重複燒 GPU。

為什麼需要：`st_assemble` 開頭會清空 `assets/`，所以同一集只要動了一句講稿重跑，整集的圖與影片都
要重新生成；ComfyUI 一張圖 6–25 步、H3 一段影片數百秒。種子本來就是決定性的
（`characters.scene_seed`：集 seed ＋ 畫面序號 ＋ 角色偏移），所以「同一個 key 就是同一份內容」。

設計（借鏡 OpenMontage 的 asset_cache，自行重寫）：

- key 與輸出路徑無關，只由內容決定：工具身分＋模型檔名＋取樣參數＋尺寸＋prompt＋seed＋版本。
  key 相同就代表輸出相同，因此「改一個畫面的 prompt，只有那個畫面重算」自然成立，不需要依賴圖。
- 只有決定性輸入才快取：沒有釘住 seed 的呼叫（用時間當 seed）一律不快取，避免把隨機結果凍結。
- manifest 是 JSONL，改寫一律 `os.replace` 原子替換，讀者永遠看到完整快照。
- blob 用複製不用硬連結：硬連結會與呼叫端的輸出檔共用 inode，之後就地改寫會污染快取。
- 超過 `settings.cache.max_gb` 依最後使用時間 LRU 淘汰。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
from pathlib import Path

from . import store

VERSION = "1"
_lock = threading.RLock()
_stats = {"hit": 0, "miss": 0, "bytes_saved": 0}


def cfg() -> dict:
    return dict(store.get_settings().get("cache") or {})


def enabled() -> bool:
    return bool(cfg().get("enabled", True))


def cache_dir() -> Path:
    d = str(cfg().get("dir") or "").strip()
    return Path(d).expanduser() if d else store.DATA / "cache"


def max_bytes() -> int:
    try:
        gb = float(cfg().get("max_gb", 20) or 20)
    except (TypeError, ValueError):
        gb = 20.0
    return max(0, int(gb * 1024 ** 3))


def key(namespace: str, *parts: object) -> str:
    """Stable content key: same inputs → same hex. Parts are JSON-encoded so `1` and `"1"` differ."""
    blob = json.dumps([VERSION, namespace, *[str(p) for p in parts]], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _blob(ns: str, k: str) -> Path:
    return cache_dir() / ns / k[:2] / f"{k}.bin"


def _index(ns: str) -> Path:
    return cache_dir() / ns / "index.jsonl"


def _read_index(ns: str) -> list[dict]:
    path = _index(ns)
    if not path.exists():
        return []
    rows: list[dict] = []
    try:
        for line in path.read_text("utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue  # a torn line must not lose the rest of the manifest
            if isinstance(row, dict) and row.get("key"):
                rows.append(row)
    except OSError:
        return []
    return rows


def _write_index(ns: str, rows: list[dict]) -> None:
    path = _index(ns)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), "utf-8")
    os.replace(tmp, path)


def size_bytes(namespace: str | None = None) -> int:
    root = cache_dir()
    if namespace:
        root = root / namespace
    if not root.exists():
        return 0
    return sum(p.stat().st_size for p in root.rglob("*.bin") if p.is_file())


def lookup(namespace: str, k: str, out: Path) -> bool:
    """Copy the cached blob to `out`. False = miss (no entry, or the blob vanished)."""
    if not enabled():
        return False
    with _lock:
        rows = _read_index(namespace)
        row = next((r for r in rows if r["key"] == k), None)
        if not row:
            return False
        blob = _blob(namespace, k)
        if not blob.exists():
            _write_index(namespace, [r for r in rows if r["key"] != k])
            return False
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(blob, out)
        row["at"] = time.time()
        row["hits"] = int(row.get("hits") or 0) + 1
        _write_index(namespace, rows)
        _stats["hit"] += 1
        _stats["bytes_saved"] += int(row.get("size") or 0)
        return True


def save(namespace: str, k: str, src: Path, meta: dict | None = None) -> None:
    """Store a copy of `src`. A cache failure must never fail the run that produced it."""
    if not enabled() or not src or not Path(src).exists():
        return
    try:
        with _lock:
            blob = _blob(namespace, k)
            blob.parent.mkdir(parents=True, exist_ok=True)
            tmp = blob.with_suffix(".tmp")
            shutil.copy2(src, tmp)
            os.replace(tmp, blob)
            rows = [r for r in _read_index(namespace) if r["key"] != k]
            rows.append({"key": k, "size": blob.stat().st_size, "at": time.time(), "hits": 0,
                         "file": src.name, "meta": meta or {}})
            _write_index(namespace, rows)
            _evict(namespace, rows)
    except OSError:
        pass


def _evict(namespace: str, rows: list[dict]) -> None:
    cap = max_bytes()
    if cap <= 0:
        return
    total = sum(int(r.get("size") or 0) for r in rows)
    if total <= cap:
        return
    rows.sort(key=lambda r: float(r.get("at") or 0))  # oldest first
    keep: list[dict] = []
    for row in rows:
        if total > cap:
            try:
                _blob(namespace, row["key"]).unlink(missing_ok=True)
            except OSError:
                pass
            total -= int(row.get("size") or 0)
            continue
        keep.append(row)
    _write_index(namespace, keep)


def run(namespace: str, k: str, out: Path, fn, meta: dict | None = None) -> Path:
    """Hit → copy back and skip `fn`; miss → run `fn`, then store what it wrote."""
    out = Path(out)
    if lookup(namespace, k, out):
        return out
    p = Path(fn())
    if enabled():
        _stats["miss"] += 1
        save(namespace, k, p, meta)
    return p


def stats() -> dict:
    with _lock:
        return {**_stats, "dir": str(cache_dir()), "enabled": enabled(),
                "size_mb": round(size_bytes() / 1024 ** 2, 1)}


def take_stats() -> dict:
    """Per-episode tally for verify.json; resets the counters."""
    with _lock:
        out = {"hit": _stats["hit"], "miss": _stats["miss"],
               "saved_mb": round(_stats["bytes_saved"] / 1024 ** 2, 1)}
        _stats.update({"hit": 0, "miss": 0, "bytes_saved": 0})
        return out


def clear(namespace: str | None = None) -> int:
    """Delete cached blobs (all, or one namespace). Returns how many files went away."""
    root = cache_dir() / namespace if namespace else cache_dir()
    if not root.exists():
        return 0
    n = 0
    with _lock:
        for p in list(root.rglob("*")):
            if p.is_file() and p.suffix in (".bin", ".jsonl", ".tmp"):
                try:
                    p.unlink()
                    n += 1
                except OSError:
                    pass
    return n
