#!/usr/bin/env python3
"""nxvision — visual semantic judgment, fullscreen geometry, [RED] severity tiers, and 5-way quality.

Closes the gap between "not black" and "actually rendering cleanly":

  analyze_image(path, ref_path=None)
      Computes distinct colors, brightness, fullscreen letterbox/pillarbox geometry, color-cast /
      corrupt-frame heuristics, and optional structural + histogram similarity against a reference
      screenshot.
  vlm_judge(path, ref_path=None)
      Optional Vision-LLM semantic check via an OpenAI-compatible HTTP endpoint configured by
      NX_VLM_URL / NX_VLM_API_KEY / NX_VLM_MODEL. Never fabricates a result when unconfigured.
  classify_red_lines(lines)
      Splits host [RED] lines into P0 (render/crash blocker), P1 (degraded/unimplemented feature),
      and P2 (benign/peripheral) so regressions distinguish fatal gaps from harmless noise.
  quality_summary(...)
      Produces a 5-pillar verdict (picture / framerate / fullscreen / stability / power_thermal)
      comparable to S2Arm's quality_check.py.

    python scripts/nxvision.py image <shot.jpeg> [--ref baseline.jpeg] [--vlm] [--json]
    python scripts/nxvision.py red <hilog.txt> [--json]
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

SAMPLE_DIM = 320

# [RED] line severity patterns (checked in P0 -> P2 -> P1 fallback order).
RED_P0_PATTERNS = (
    re.compile(r"no shader bundle|not a shader bundle|vkCreateShaderModule", re.I),
    re.compile(r"shader\s+[0-9a-f]{16}.*is not in the bundle", re.I),
    re.compile(r"\b(?:freeze|watchdog|FATAL|AllocateAddressRegion|game profile:)\b", re.I),
    re.compile(r"nvn(?:CommandBuffer(?:Draw|Dispatch|Bind|Set|Copy|Clear)|Queue(?:Submit|Present)|DeviceInitialize|Window)", re.I),
    re.compile(r"crash report file unavailable", re.I),
)
RED_P2_PATTERNS = (
    re.compile(r"audio:\s*cannot listen for the default output device", re.I),
    re.compile(r"album::SaveScreenshot", re.I),
    re.compile(r"nvnDlss", re.I),
)


# ── [RED] severity classification ───────────────────────────────────────────────────────────────

def classify_red_line(line: str) -> str:
    """Return 'P0' (render/crash blocker), 'P1' (degraded), or 'P2' (benign/peripheral)."""
    for rx in RED_P0_PATTERNS:
        if rx.search(line):
            return "P0"
    for rx in RED_P2_PATTERNS:
        if rx.search(line):
            return "P2"
    return "P1"


def classify_red_lines(lines: list[str]) -> dict:
    """Group deduplicated [RED] lines into P0 / P1 / P2 buckets with counts."""
    buckets: dict[str, list[str]] = {"P0": [], "P1": [], "P2": []}
    seen: set[str] = set()
    for ln in lines:
        s = ln.strip()
        if not s or s in seen:
            continue
        seen.add(s)
        buckets[classify_red_line(s)].append(s)
    return {
        "total": sum(len(v) for v in buckets.values()),
        "counts": {k: len(v) for k, v in buckets.items()},
        "P0": buckets["P0"],
        "P1": buckets["P1"],
        "P2": buckets["P2"],
    }


# ── pixel-level visual & fullscreen geometry analysis ───────────────────────────────────────────

def _load_rgb(path: str | Path, sample: int = SAMPLE_DIM):
    try:
        from PIL import Image
    except Exception as e:  # pragma: no cover - Pillow is installed in dev and CI
        return None, None, f"Pillow is not installed ({e})"
    try:
        im = Image.open(path).convert("RGB")
    except Exception as e:
        return None, None, f"{path}: {e}"
    orig_size = im.size
    im.thumbnail((sample, sample))
    return im, orig_size, None


def _rgb_pixels(im) -> list[tuple[int, int, int]]:
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return list(im.getdata())


def _content_bbox(pixels: list[tuple[int, int, int]], w: int, h: int, dark_thresh: int = 12) -> dict:
    """Detect black letterbox/pillarbox margins by scanning non-dark rows and columns."""
    row_lit = [False] * h
    col_lit = [False] * w
    for y in range(h):
        base = y * w
        for x in range(w):
            r, g, b = pixels[base + x]
            if r > dark_thresh or g > dark_thresh or b > dark_thresh:
                row_lit[y] = True
                col_lit[x] = True
    ys = [i for i, v in enumerate(row_lit) if v]
    xs = [i for i, v in enumerate(col_lit) if v]
    if not ys or not xs:
        return {
            "state": "blank",
            "content_ratio": 0.0,
            "margin_top": 1.0,
            "margin_bottom": 1.0,
            "margin_left": 1.0,
            "margin_right": 1.0,
        }
    top, bot = ys[0], ys[-1]
    left, right = xs[0], xs[-1]
    cw = right - left + 1
    ch = bot - top + 1
    ratio = round((cw * ch) / float(w * h), 3)
    mt = round(top / float(h), 3)
    mb = round((h - 1 - bot) / float(h), 3)
    ml = round(left / float(w), 3)
    mr = round((w - 1 - right) / float(w), 3)
    v_bars = mt + mb
    h_bars = ml + mr
    if v_bars >= 0.12 and v_bars >= h_bars:
        state = "letterboxed"
    elif h_bars >= 0.12:
        state = "pillarboxed"
    else:
        state = "fullscreen"
    return {
        "state": state,
        "content_ratio": ratio,
        "margin_top": mt,
        "margin_bottom": mb,
        "margin_left": ml,
        "margin_right": mr,
    }


def _color_hist(pixels: list[tuple[int, int, int]], bins: int = 8) -> list[float]:
    step = 256 // bins
    hist = [0] * (bins * 3)
    for r, g, b in pixels:
        hist[r // step] += 1
        hist[bins + g // step] += 1
        hist[2 * bins + b // step] += 1
    n = float(len(pixels)) or 1.0
    return [c / n for c in hist]


def _grid_luma(pixels: list[tuple[int, int, int]], w: int, h: int, gx: int = 8, gy: int = 6) -> list[float]:
    out: list[float] = []
    for by in range(gy):
        y0 = by * h // gy
        y1 = max(y0 + 1, (by + 1) * h // gy)
        for bx in range(gx):
            x0 = bx * w // gx
            x1 = max(x0 + 1, (bx + 1) * w // gx)
            acc = 0.0
            cnt = 0
            for y in range(y0, y1):
                base = y * w
                for x in range(x0, x1):
                    r, g, b = pixels[base + x]
                    acc += 0.2126 * r + 0.7152 * g + 0.0722 * b
                    cnt += 1
            out.append(acc / cnt if cnt else 0.0)
    return out


def image_similarity(path_a: str | Path, path_b: str | Path) -> dict:
    """Compare two screenshots using RGB histogram intersection + 8x6 grid normalized correlation."""
    im_a, _, err_a = _load_rgb(path_a)
    if err_a:
        return {"error": err_a}
    im_b, _, err_b = _load_rgb(path_b)
    if err_b:
        return {"error": err_b}
    px_a = _rgb_pixels(im_a)
    px_b = _rgb_pixels(im_b)
    ha, hb = _color_hist(px_a), _color_hist(px_b)
    # Sum of min across 3 channels divided by 3 gives [0, 1].
    hist_sim = sum(min(a, b) for a, b in zip(ha, hb)) / 3.0

    ga = _grid_luma(px_a, *im_a.size)
    gb = _grid_luma(px_b, *im_b.size)
    ma = sum(ga) / len(ga)
    mb = sum(gb) / len(gb)
    va = sum((x - ma) ** 2 for x in ga)
    vb = sum((x - mb) ** 2 for x in gb)
    if va < 1e-6 and vb < 1e-6:
        struct_sim = 1.0 if abs(ma - mb) < 4.0 else 0.0
    elif va < 1e-6 or vb < 1e-6:
        struct_sim = 0.0
    else:
        cov = sum((x - ma) * (y - mb) for x, y in zip(ga, gb))
        corr = cov / math.sqrt(va * vb)
        struct_sim = max(0.0, (corr + 1.0) / 2.0)

    combined = round(0.5 * hist_sim + 0.5 * struct_sim, 3)
    return {
        "score": combined,
        "hist_similarity": round(hist_sim, 3),
        "struct_similarity": round(struct_sim, 3),
    }


def analyze_image(path: str | Path, ref_path: str | Path | None = None) -> dict:
    """Comprehensive pixel, geometry, color-cast/corruption, and reference-comparison reading."""
    im, orig_size, err = _load_rgb(path)
    if err:
        return {"error": err, "state": "unknown"}
    w, h = im.size
    pixels = _rgb_pixels(im)
    n = len(pixels)
    if not n:
        return {"error": f"{path}: no pixels", "state": "unknown"}

    colors = len(im.getcolors(maxcolors=1 << 24) or [])
    r_sum = g_sum = b_sum = 0
    luma_sum = 0.0
    dark_cnt = 0
    neon_cnt = 0
    for r, g, b in pixels:
        r_sum += r
        g_sum += g
        b_sum += b
        lu = 0.2126 * r + 0.7152 * g + 0.0722 * b
        luma_sum += lu
        if lu < 16:
            dark_cnt += 1
        # Pure magenta/green/cyan corruption pixels (max>=240 and min<=15 with huge spread).
        mx, mn = max(r, g, b), min(r, g, b)
        if mx >= 240 and mn <= 15 and (mx - mn) >= 225:
            neon_cnt += 1

    mean_r, mean_g, mean_b = r_sum / n, g_sum / n, b_sum / n
    mean_luma = round(luma_sum / n, 1)
    dark_frac = round(dark_cnt / n, 3)
    neon_frac = round(neon_cnt / n, 3)

    # Edge-gradient density (average adjacent luma delta): catches flat solid/single-color fills.
    edge_acc = 0.0
    edge_n = 0
    for y in range(0, h, 2):
        base = y * w
        for x in range(0, w - 1, 2):
            r0, g0, b0 = pixels[base + x]
            r1, g1, b1 = pixels[base + x + 1]
            edge_acc += abs((r0 - r1) * 0.2126 + (g0 - g1) * 0.7152 + (b0 - b1) * 0.0722)
            edge_n += 1
    edge_mean = round(edge_acc / edge_n, 2) if edge_n else 0.0

    # Channel dominance (e.g. solid green/purple texture-decode corruption).
    ch_vals = sorted((mean_r, mean_g, mean_b))
    dominant_ratio = round(ch_vals[2] / max(ch_vals[1], 1.0), 2) if ch_vals[2] > 30 else 1.0
    anomalies: list[str] = []
    if colors <= 8 or (mean_luma < 4 and dark_frac > 0.99):
        state = "blank"
        anomalies.append("near-black or single-color frame")
    elif neon_frac >= 0.35 or (dominant_ratio >= 2.8 and colors < 400):
        state = "corrupt"
        anomalies.append(f"abnormal color cast/saturation (neon={neon_frac}, channel_ratio={dominant_ratio})")
    elif colors < 200:
        state = "sparse"
    elif colors >= 1000:
        state = "rich"
    else:
        state = "unclear"

    geom = _content_bbox(pixels, w, h)
    ref_cmp = image_similarity(path, ref_path) if ref_path else None
    if ref_cmp and "score" in ref_cmp and ref_cmp["score"] < 0.35 and state == "rich":
        anomalies.append(f"low similarity to reference ({ref_cmp['score']})")

    return {
        "width": orig_size[0],
        "height": orig_size[1],
        "colors": colors,
        "mean_luma": mean_luma,
        "dark_fraction": dark_frac,
        "edge_mean": edge_mean,
        "neon_fraction": neon_frac,
        "dominant_channel_ratio": dominant_ratio,
        "state": state,
        "anomalies": anomalies,
        "fullscreen": geom,
        "reference": ref_cmp,
    }


# ── optional Vision-LLM semantic backend ────────────────────────────────────────────────────────

def _b64_image(path: str | Path) -> str:
    return base64.b64encode(Path(path).read_bytes()).decode("ascii")


def vlm_judge(
    path: str | Path,
    *,
    ref_path: str | Path | None = None,
    prompt: str | None = None,
    url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    timeout: int = 45,
) -> dict:
    """Optional OpenAI-compatible VLM check. Reports configured=False cleanly when unset."""
    endpoint = url or os.environ.get("NX_VLM_URL")
    key = api_key or os.environ.get("NX_VLM_API_KEY", "")
    mdl = model or os.environ.get("NX_VLM_MODEL", "gpt-4o-mini")
    if not endpoint:
        return {"configured": False, "state": "unconfigured", "why": "set NX_VLM_URL to enable semantic VLM judging"}

    content: list[dict] = [
        {
            "type": "text",
            "text": prompt or (
                "Inspect this Switch game screenshot from HarmonyOS. Reply ONLY with compact JSON: "
                '{"state":"ok|corrupt|blank|menu","summary":"...","issues":["..."]}. '
                "Flag garbled textures, wrong colors, broken UI, or black frames."
            ),
        },
        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{_b64_image(path)}"}},
    ]
    if ref_path and Path(ref_path).is_file():
        content.append({"type": "text", "text": "Reference expected screenshot:"})
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{_b64_image(ref_path)}"}})

    body = json.dumps({
        "model": mdl,
        "messages": [{"role": "user", "content": content}],
        "temperature": 0,
    }).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (OSError, ValueError, urllib.error.URLError) as e:
        return {"configured": True, "state": "error", "why": f"VLM request failed: {e}"}

    text = ""
    choices = raw.get("choices") or []
    if choices:
        text = ((choices[0].get("message") or {}).get("content") or "").strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return {"configured": True, "state": "error", "why": f"VLM returned non-JSON: {text[:120]}"}
    try:
        parsed = json.loads(m.group(0))
    except ValueError as e:
        return {"configured": True, "state": "error", "why": f"VLM JSON parse error: {e}"}
    return {
        "configured": True,
        "model": mdl,
        "state": parsed.get("state", "unknown"),
        "summary": parsed.get("summary", ""),
        "issues": parsed.get("issues") or [],
    }


# ── S2Arm-style 5-pillar quality verdict ────────────────────────────────────────────────────────

def quality_summary(
    *,
    verdict: str,
    best_fps: float,
    mean_fps: float,
    timing: dict | None = None,
    vision: dict | None = None,
    red_tiers: dict | None = None,
    telemetry: dict | None = None,
    frame_history: dict | None = None,
) -> dict:
    """Synthesize the 5 quality pillars: picture, framerate, fullscreen, stability, power_thermal."""
    # 1. Picture
    v = vision or {}
    v_state = v.get("state", "unknown")
    fh = frame_history or {}
    fh_bad = (fh.get("black") or 0) + (fh.get("flash") or 0)
    if v_state in ("blank", "corrupt"):
        pic = {"status": "fail", "detail": f"vision={v_state}" + (f" ({', '.join(v.get('anomalies') or [])})" if v.get("anomalies") else "")}
    elif v_state == "rich" and not v.get("anomalies") and fh_bad == 0:
        pic = {"status": "pass", "detail": f"{v.get('colors')} colors, luma {v.get('mean_luma')}"}
    elif v_state in ("rich", "sparse", "unclear"):
        pic = {"status": "warn", "detail": f"vision={v_state}, anomalies={len(v.get('anomalies') or [])}, frame_bad={fh_bad}"}
    else:
        pic = {"status": "unknown", "detail": v.get("error") or "no screenshot"}

    # 2. Framerate
    t = timing or {}
    if mean_fps >= 25.0:
        fps_st = "pass"
    elif mean_fps > 0:
        fps_st = "warn"
    else:
        fps_st = "fail"
    fps_detail = f"mean {mean_fps:.1f} fps, best {best_fps:.0f} fps"
    if t.get("frame_p50_ms"):
        fps_detail += f", p50 {t['frame_p50_ms']} ms"
    fps = {"status": fps_st, "detail": fps_detail}

    # 3. Fullscreen geometry
    fs = (v.get("fullscreen") or {})
    fs_state = fs.get("state")
    if fs_state == "fullscreen":
        full = {"status": "pass", "detail": f"fullscreen (content_ratio={fs.get('content_ratio')})"}
    elif fs_state in ("letterboxed", "pillarboxed"):
        full = {"status": "warn", "detail": f"{fs_state} (content_ratio={fs.get('content_ratio')})"}
    elif fs_state == "blank":
        full = {"status": "fail", "detail": "blank screen"}
    else:
        full = {"status": "unknown", "detail": "no geometry reading"}

    # 4. Stability (verdict + P0 [RED])
    p0_red = ((red_tiers or {}).get("counts") or {}).get("P0", 0)
    if verdict == "played" and p0_red == 0:
        stab = {"status": "pass", "detail": "played, 0 P0 [RED]"}
    elif verdict == "played" and p0_red > 0:
        stab = {"status": "warn", "detail": f"played with {p0_red} P0 [RED]"}
    else:
        stab = {"status": "fail", "detail": f"verdict={verdict}, P0 [RED]={p0_red}"}

    # 5. Power & Thermal
    tel = telemetry or {}
    temp = tel.get("battery_temp_c")
    if temp is None:
        pwr = {"status": "unknown", "detail": "no thermal/battery reading"}
    elif temp >= 45.0:
        pwr = {"status": "warn", "detail": f"high temp {temp:.1f} C (battery {tel.get('battery_pct')}%)"}
    else:
        pwr = {"status": "pass", "detail": f"temp {temp:.1f} C, battery {tel.get('battery_pct')}%"}

    pillars = {
        "picture": pic,
        "framerate": fps,
        "fullscreen": full,
        "stability": stab,
        "power_thermal": pwr,
    }
    statuses = [p["status"] for p in pillars.values()]
    overall = "fail" if "fail" in statuses else ("warn" if "warn" in statuses else "pass")
    return {"overall": overall, "pillars": pillars}


# ── CLI ─────────────────────────────────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="nxvision", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("image", help="analyze one screenshot (geometry, corruption, optional ref & VLM)")
    pi.add_argument("path", type=Path)
    pi.add_argument("--ref", type=Path, default=None)
    pi.add_argument("--vlm", action="store_true")
    pi.add_argument("--json", action="store_true")

    pr = sub.add_parser("red", help="classify [RED] lines from a hilog file into P0/P1/P2")
    pr.add_argument("log", type=Path)
    pr.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)
    if args.cmd == "image":
        res = analyze_image(args.path, ref_path=args.ref)
        if args.vlm:
            res["vlm"] = vlm_judge(args.path, ref_path=args.ref)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"{res.get('state')}  colors={res.get('colors')}  luma={res.get('mean_luma')}  "
                  f"fullscreen={(res.get('fullscreen') or {}).get('state')}")
            for a in res.get("anomalies") or []:
                print(f"  anomaly: {a}")
        return 1 if res.get("state") in ("blank", "corrupt", "unknown") else 0

    try:
        lines = [ln for ln in args.log.read_text(encoding="utf-8", errors="replace").splitlines() if "[RED]" in ln]
    except OSError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    res = classify_red_lines(lines)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        c = res["counts"]
        print(f"[RED] total={res['total']} (P0={c['P0']}, P1={c['P1']}, P2={c['P2']})")
        for sev in ("P0", "P1", "P2"):
            for ln in res[sev][:10]:
                print(f"  [{sev}] {ln}")
    return 1 if res["counts"]["P0"] > 0 else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
