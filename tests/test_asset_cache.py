"""內容定址資產快取：同樣的 prompt／seed／模型只燒一次 GPU。"""
from __future__ import annotations

from pathlib import Path

import pytest

from app import asset_cache, comfy, h3video, store


def test_key_is_content_addressed():
    a = asset_cache.key("comfy", "m.safetensors", 8, 1.0, "euler", 1024, 1024, "a cat", 42)
    b = asset_cache.key("comfy", "m.safetensors", 8, 1.0, "euler", 1024, 1024, "a cat", 42)
    c = asset_cache.key("comfy", "m.safetensors", 8, 1.0, "euler", 1024, 1024, "a cat", 43)
    d = asset_cache.key("h3video", "m.safetensors", 8, 1.0, "euler", 1024, 1024, "a cat", 42)
    assert a == b
    assert a != c          # 換 seed 就是另一份內容
    assert a != d          # 不同工具不會撞
    assert len(a) == 64


def test_save_and_lookup_roundtrip(tmp_path):
    src = tmp_path / "orig.jpg"
    src.write_bytes(b"jpeg-bytes")
    k = asset_cache.key("test", "roundtrip")
    asset_cache.save("test", k, src, {"model": "x"})
    out = tmp_path / "copy.jpg"
    assert asset_cache.lookup("test", k, out) is True
    assert out.read_bytes() == b"jpeg-bytes"
    # 第二次命中會累加 hits，不會刪掉 blob
    assert asset_cache.lookup("test", k, out) is True


def test_missing_blob_is_a_miss(tmp_path):
    k = asset_cache.key("test", "gone")
    asset_cache.save("test", k, tmp_path / "nope.jpg")  # 來源不存在 = 什麼都沒存
    assert asset_cache.lookup("test", k, tmp_path / "out.jpg") is False


def test_disabled_never_stores(tmp_path, monkeypatch):
    src = tmp_path / "a.jpg"
    src.write_bytes(b"x")
    k = asset_cache.key("test", "off")
    asset_cache.save("test", k, src)
    monkeypatch.setattr(asset_cache, "cfg", lambda: {"enabled": False})
    assert asset_cache.lookup("test", k, tmp_path / "out.jpg") is False
    assert asset_cache.save("test", asset_cache.key("test", "off2"), src) is None


def test_lru_eviction(tmp_path, monkeypatch):
    monkeypatch.setattr(asset_cache, "cfg",
                        lambda: {"enabled": True, "dir": str(tmp_path / "lru"), "max_gb": 15 / 1024 ** 3})
    src = tmp_path / "f.bin"
    src.write_bytes(b"0123456789")  # 每份 10 bytes，上限 15 → 只能留一份
    for i in range(3):
        asset_cache.save("lru", asset_cache.key("lru", i), src)
    rows = asset_cache._read_index("lru")
    assert len(rows) == 1                     # 最舊的被淘汰
    assert asset_cache.size_bytes("lru") == 10


def test_pinned_comfy_seed_is_cached(tmp_path, monkeypatch):
    calls = {"n": 0}

    def fake_run(graph, out, tmo, what="出圖"):
        calls["n"] += 1
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_bytes(b"img")
        return Path(out)

    monkeypatch.setattr(comfy, "run_graph", fake_run)
    a = comfy.generate("a cat", (512, 512), tmp_path / "a.jpg", seed=7)
    b = comfy.generate("a cat", (512, 512), tmp_path / "b.jpg", seed=7)
    assert calls["n"] == 1  # 第二次是快取命中
    assert a.read_bytes() == b.read_bytes() == b"img"
    comfy.generate("a cat", (512, 512), tmp_path / "c.jpg", seed=8)
    assert calls["n"] == 2  # 換 seed 就要重新生成


def test_unpinned_seed_is_never_cached(tmp_path, monkeypatch):
    calls = {"n": 0}

    def fake_run(graph, out, tmo, what="出圖"):
        calls["n"] += 1
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_bytes(str(calls["n"]).encode())
        return Path(out)

    monkeypatch.setattr(comfy, "run_graph", fake_run)
    comfy.generate("a dog", (512, 512), tmp_path / "a.jpg")
    comfy.generate("a dog", (512, 512), tmp_path / "b.jpg")
    assert calls["n"] == 2  # 沒有釘住 seed 的呼叫是隨機的，不能凍結


def test_h3_pinned_seed_cached(tmp_path, monkeypatch):
    calls = {"n": 0}

    def fake_run(graph, out, tmo, what="出影片"):
        calls["n"] += 1
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_bytes(b"mp4")
        return Path(out)

    monkeypatch.setattr(comfy, "run_graph", fake_run)
    h3video.generate("a room", (1080, 1920), 5.0, tmp_path / "v0.mp4", i=0, seed=11)
    h3video.generate("a room", (1080, 1920), 5.0, tmp_path / "v0b.mp4", i=0, seed=11)
    assert calls["n"] == 1


def test_settings_defaults_and_clear(tmp_path):
    assert store.get_settings()["cache"]["max_gb"] == 20
    asset_cache.save("test", asset_cache.key("test", "clear-me"), tmp_path / "x.bin")
    (tmp_path / "x.bin").write_bytes(b"z")
    asset_cache.save("test", asset_cache.key("test", "clear-me"), tmp_path / "x.bin")
    assert asset_cache.clear("test") >= 1
    assert asset_cache.size_bytes("test") == 0


@pytest.fixture(autouse=True)
def _no_cross_test_cache(monkeypatch, tmp_path):
    """每個測試用自己的快取目錄，避免互相命中。"""
    d = tmp_path / "cache"
    monkeypatch.setattr(asset_cache, "cfg", lambda: {"enabled": True, "dir": str(d), "max_gb": 20})
    yield
