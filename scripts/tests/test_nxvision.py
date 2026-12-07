"""Unit tests and negative controls for scripts/nxvision.py (100% statement coverage)."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from pathlib import Path

from PIL import Image

import nxvision


def _save_img(path: Path, im: Image.Image) -> Path:
    im.save(path, format="PNG")
    return path


def _make_rich_img(path: Path, size=(120, 80)) -> Path:
    im = Image.new("RGB", size)
    px = im.load()
    for y in range(size[1]):
        for x in range(size[0]):
            px[x, y] = ((x * 7 + y * 3) % 240 + 10, (x * 5 + y * 11) % 240 + 10, (x * 13 + y * 2) % 240 + 10)
    return _save_img(path, im)


def test_classify_red_lines():
    lines = [
        "",
        "[RED] no shader bundle at shaders.dmsv",
        "[RED] no shader bundle at shaders.dmsv",  # duplicate ignored
        "[RED] shader 0123456789abcdef is not in the bundle",
        "[RED] memory pool could not be zero-copy",
        "[RED] audio: cannot listen for the default output device",
        "[RED] nvnDlssParametersSetOverlayFullScreen",
    ]
    res = nxvision.classify_red_lines(lines)
    assert res["counts"] == {"P0": 2, "P1": 1, "P2": 2}
    assert res["total"] == 5


def test_analyze_image_all_states_and_geometry(tmp_path: Path):
    # Unreadable image
    assert nxvision.analyze_image(tmp_path / "missing.png")["state"] == "unknown"

    # Blank black image
    black = _save_img(tmp_path / "black.png", Image.new("RGB", (80, 60), (0, 0, 0)))
    r_blk = nxvision.analyze_image(black)
    assert r_blk["state"] == "blank" and r_blk["fullscreen"]["state"] == "blank"

    # Corrupt neon magenta image (negative control for non-black corruption!)
    neon = _save_img(tmp_path / "neon.png", Image.new("RGB", (80, 60), (255, 0, 255)))
    im_neon = Image.new("RGB", (80, 60))
    px = im_neon.load()
    for y in range(60):
        for x in range(80):
            px[x, y] = (255, x % 15, 255 - (y % 10))
    neon = _save_img(tmp_path / "neon2.png", im_neon)
    assert nxvision.analyze_image(neon)["state"] == "corrupt"

    # Sparse menu image (15 distinct colors)
    im_sp = Image.new("RGB", (80, 60), (40, 40, 40))
    px = im_sp.load()
    for i in range(15):
        px[i, 10] = (50 + i * 10, 50 + i * 5, 60)
    sparse = _save_img(tmp_path / "sparse.png", im_sp)
    assert nxvision.analyze_image(sparse)["state"] == "sparse"

    # Unclear image (300 distinct colors)
    im_unc = Image.new("RGB", (80, 60), (60, 60, 60))
    px = im_unc.load()
    c = 0
    for y in range(20):
        for x in range(15):
            px[x, y] = (30 + (c % 200), 40 + (c // 200) * 40, 50 + ((c * 13) % 180))
            c += 1
    unc = _save_img(tmp_path / "unclear.png", im_unc)
    assert nxvision.analyze_image(unc)["state"] == "unclear"

    # Rich fullscreen image + identical reference vs dissimilar reference
    rich = _make_rich_img(tmp_path / "rich.png")
    r_rich = nxvision.analyze_image(rich, ref_path=rich)
    assert r_rich["state"] == "rich" and r_rich["fullscreen"]["state"] == "fullscreen"
    assert r_rich["reference"]["score"] >= 0.99

    r_diff = nxvision.analyze_image(rich, ref_path=black)
    assert r_diff["reference"]["score"] < 0.35
    assert any("low similarity" in a for a in r_diff["anomalies"])

    # Letterboxed image (top & bottom black bars)
    im_lb = Image.new("RGB", (100, 100), (0, 0, 0))
    for y in range(20, 80):
        for x in range(100):
            im_lb.putpixel((x, y), (80, 90, 100))
    assert nxvision.analyze_image(_save_img(tmp_path / "lb.png", im_lb))["fullscreen"]["state"] == "letterboxed"

    # Pillarboxed image (left & right black bars)
    im_pb = Image.new("RGB", (100, 100), (0, 0, 0))
    for y in range(100):
        for x in range(20, 80):
            im_pb.putpixel((x, y), (80, 90, 100))
    assert nxvision.analyze_image(_save_img(tmp_path / "pb.png", im_pb))["fullscreen"]["state"] == "pillarboxed"

    # Image similarity error & flat-vs-flat branches
    assert "error" in nxvision.image_similarity(tmp_path / "missing.png", rich)
    assert "error" in nxvision.image_similarity(rich, tmp_path / "missing.png")
    white = _save_img(tmp_path / "white.png", Image.new("RGB", (40, 40), (200, 200, 200)))
    assert nxvision.image_similarity(black, black)["struct_similarity"] == 1.0
    assert nxvision.image_similarity(black, white)["struct_similarity"] == 0.0

    # Empty pixels defensive branch
    orig = nxvision._rgb_pixels
    nxvision._rgb_pixels = lambda im: []
    try:
        assert "no pixels" in nxvision.analyze_image(rich)["error"]
    finally:
        nxvision._rgb_pixels = orig


def test_vlm_judge_all_paths(tmp_path: Path, monkeypatch):
    shot = _make_rich_img(tmp_path / "shot.png")
    ref = _make_rich_img(tmp_path / "ref.png")
    monkeypatch.delenv("NX_VLM_URL", raising=False)
    assert nxvision.vlm_judge(shot)["configured"] is False

    class FakeResp:
        def __init__(self, payload: dict):
            self._b = json.dumps(payload).encode("utf-8")

        def read(self):
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=45: FakeResp({"choices": [{"message": {"content": '{"state":"ok","summary":"clean","issues":[]}'}}]}),
    )
    ok = nxvision.vlm_judge(shot, ref_path=ref, url="https://example.invalid/v1", api_key="k")
    assert ok["state"] == "ok" and ok["summary"] == "clean"

    # Non-JSON response
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=45: FakeResp({"choices": [{"message": {"content": "plain text"}}]}),
    )
    assert nxvision.vlm_judge(shot, url="https://example.invalid/v1")["state"] == "error"

    # Broken JSON inside braces
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=45: FakeResp({"choices": [{"message": {"content": "{not json}"}}]}),
    )
    assert nxvision.vlm_judge(shot, url="https://example.invalid/v1")["state"] == "error"

    # Network error
    def fail_open(req, timeout=45):
        raise urllib.error.URLError("down")

    monkeypatch.setattr(urllib.request, "urlopen", fail_open)
    assert nxvision.vlm_judge(shot, url="https://example.invalid/v1")["state"] == "error"


def test_quality_summary_all_branches():
    q_pass = nxvision.quality_summary(
        verdict="played", best_fps=60, mean_fps=35.0,
        timing={"frame_p50_ms": 16.8},
        vision={"state": "rich", "colors": 10000, "mean_luma": 50.0, "anomalies": [], "fullscreen": {"state": "fullscreen", "content_ratio": 1.0}},
        red_tiers={"counts": {"P0": 0, "P1": 1, "P2": 0}},
        telemetry={"battery_temp_c": 36.5, "battery_pct": 80},
    )
    assert q_pass["overall"] == "pass"

    q_warn = nxvision.quality_summary(
        verdict="played", best_fps=25, mean_fps=15.0,
        vision={"state": "sparse", "anomalies": [], "fullscreen": {"state": "letterboxed", "content_ratio": 0.7}},
        red_tiers={"counts": {"P0": 1}},
        telemetry={"battery_temp_c": 47.0, "battery_pct": 50},
    )
    assert q_warn["overall"] == "warn"

    q_fail = nxvision.quality_summary(
        verdict="crashed", best_fps=0, mean_fps=0.0,
        vision={"state": "blank", "anomalies": ["black"], "fullscreen": {"state": "blank"}},
        red_tiers={"counts": {"P0": 2}},
        telemetry={},
    )
    assert q_fail["overall"] == "fail"

    q_unk = nxvision.quality_summary(verdict="played", best_fps=60, mean_fps=30.0)
    assert q_unk["pillars"]["picture"]["status"] == "unknown"
    assert q_unk["pillars"]["fullscreen"]["status"] == "unknown"


def test_cli_image_and_red(tmp_path: Path, monkeypatch, capsys):
    rich = _make_rich_img(tmp_path / "rich.png")
    black = _save_img(tmp_path / "black.png", Image.new("RGB", (60, 40), (0, 0, 0)))
    assert nxvision.main(["image", str(rich)]) == 0
    assert nxvision.main(["image", str(black), "--vlm", "--json"]) == 1
    assert nxvision.main(["image", str(black)]) == 1

    log_p = tmp_path / "run.log"
    log_p.write_text("[RED] no shader bundle at shaders.dmsv\n[RED] audio: cannot listen for the default output device\n", encoding="utf-8")
    assert nxvision.main(["red", str(log_p)]) == 1
    assert nxvision.main(["red", str(log_p), "--json"]) == 1
    assert nxvision.main(["red", str(tmp_path / "missing.log")]) == 2
