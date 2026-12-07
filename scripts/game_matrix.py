#!/usr/bin/env python3
"""game_matrix — per-game predictability, OHOS readiness, and baseline regression comparison.

Makes every one of the ~490 game profiles in dm/games/ predictable before touching a device, and
every tested game comparable against a sealed regression baseline afterwards.

    python scripts/game_matrix.py game 01007EF00011E000 [--exefs DIR] [--json]
    python scripts/game_matrix.py matrix [--console s1|s2] [--tier ...] [--testable] [--json]
    python scripts/game_matrix.py compare <report.json> <baseline.json> [--json]
    python scripts/game_matrix.py promote <report.json> [--out DIR]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import nxctl  # noqa: E402
import nxguards  # noqa: E402
import survey_game  # noqa: E402
import verify_ledger  # noqa: E402

REPO = HERE.parent
NESTED = REPO / "nx2ohos" / "nxnative"
ROUTES_DIR = HERE / "routes"
BASELINES_DIR = HERE / "baselines"

# NVN calls whose absence is likely to break drawing or presentation directly (P0).
NVN_P0_RE = re.compile(
    r"^nvn(?:CommandBuffer(?:Draw|Dispatch|Bind|Set|Copy|Clear|Push)|Queue(?:Submit|Present)|DeviceInitialize|Window)"
)


def list_profile_ids(nested: Path = NESTED) -> list[str]:
    games_dir = nested / "dm" / "games"
    if not games_dir.is_dir():
        return []
    return sorted(
        p.parent.name.upper()
        for p in games_dir.glob("*/game.tsv")
        if nxguards.TITLE_ID_RE.fullmatch(p.parent.name)
    )


def _read_rows(tsv: Path) -> list[tuple[str, list[str]]]:
    rows: list[tuple[str, list[str]]] = []
    for line in tsv.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = line.split("\t")
        rows.append((parts[0].strip(), [v.strip() for v in parts[1:]]))
    return rows


def _kv(rows: list[tuple[str, list[str]]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, vals in rows:
        if k not in out and vals:
            out[k] = vals[0]
    return out


def resolve_profile_id(want: str, nested: Path = NESTED) -> str:
    """Resolve a 16-hex Title ID or unambiguous substring of a game's profile name."""
    ids = list_profile_ids(nested)
    w = want.strip()
    if w.upper() in ids:
        return w.upper()
    wl = w.lower()
    hits: list[tuple[str, str]] = []
    games_dir = nested / "dm" / "games"
    for tid in ids:
        kv = _kv(_read_rows(games_dir / tid / "game.tsv"))
        name = kv.get("name", tid)
        if wl in name.lower():
            hits.append((tid, name))
    if len(hits) == 1:
        return hits[0][0]
    if len(hits) > 1:
        sample = ", ".join(f"{n} ({t})" for t, n in hits[:5])
        raise ValueError(f"{want!r} matches {len(hits)} games ({sample}); pass the 16-hex Title ID")
    raise ValueError(f"no profile in dm/games/ matches {want!r}")


def _gallery_verified_ids(repo: Path) -> set[str]:
    gal = repo / "docs" / "gallery" / "gallery.json"
    if not gal.is_file():
        return set()
    try:
        data = json.loads(gal.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {
        str(e.get("title_id", "")).upper()
        for e in (data.get("entries") or [])
        if e.get("status") == "verified" and e.get("title_id")
    }


def _ledger_states(repo: Path) -> dict[str, str]:
    vdir = repo / ".tmp" / "verify"
    if not vdir.is_dir():
        return {}
    paths = sorted(vdir.glob("*.json"))
    if not paths:
        return {}
    res = verify_ledger.classify(paths)
    rank = {"verified": 3, "conflict": 2, "candidate": 1}
    best: dict[str, str] = {}
    for g in res.get("groups") or []:
        tid = str(g.get("title") or "").upper()
        st = str(g.get("state") or "")
        if tid and rank.get(st, 0) > rank.get(best.get(tid, ""), 0):
            best[tid] = st
    return best


def _load_game_module(nested: Path):
    games_dir = str(nested / "dm" / "games")
    if games_dir not in sys.path:
        sys.path.insert(0, games_dir)
    import game  # type: ignore
    return game


def check_profile_parity(tid: str, nested: Path = NESTED) -> dict:
    """Verify runtime profile rows agree with builtin macros for one title (P4.1 guard)."""
    prof_dir = nested / "dm" / "games" / tid
    if not (prof_dir / "game.tsv").is_file():
        return {"ok": False, "programs": 0, "diffs": [f"missing {prof_dir / 'game.tsv'}"]}
    game = _load_game_module(nested)
    g = game.Game(prof_dir)
    progs = game._progs(g)
    text = game.profile(progs, game._src(g))
    blocks: list[dict[str, list[str]]] = []
    cur: dict[str, list[str]] | None = None
    for ln in text.splitlines():
        if not ln or ln.startswith("#"):
            continue
        parts = ln.split("\t")
        if parts[0] == "program":
            cur = {"program": [parts[1]]}
            blocks.append(cur)
        elif cur is not None:
            cur[parts[0]] = parts[1:]
    if len(blocks) != len(progs):
        return {"ok": False, "programs": len(progs), "diffs": [f"{len(progs)} program(s) vs {len(blocks)} block(s)"]}
    diffs: list[str] = []
    for (num, pg), rows in zip(progs, blocks):
        macros = {
            m[1]: m[2]
            for m in (re.match(r"#define (DM_GAME_\w+) (.*)$", ln) for ln in game.header_one(pg).splitlines())
            if m
        }
        for field, macro, typ in game.RT_FIELDS:
            if macro not in macros:
                continue
            got = rows.get(field)
            if got is None:
                diffs.append(f"program {num}: {field} missing in runtime profile")
                continue
            if typ == "str":
                want = game._unq(macros[macro]) if macros[macro].startswith('"') else macros[macro]
                have = got[0] if got else ""
                if want != have:
                    diffs.append(f"program {num}: {field} builtin {want!r} != profile {have!r}")
            else:
                want_i = int(macros[macro].replace("ull", ""), 0)
                have_i = int(got[0], 0)
                if want_i != have_i:
                    diffs.append(f"program {num}: {field} builtin {want_i} != profile {have_i}")
    return {"ok": not diffs, "programs": len(progs), "diffs": diffs}


def predict_game(
    tid: str,
    repo: Path = REPO,
    nested: Path = NESTED,
    exefs: Path | None = None,
    *,
    check_parity: bool = True,
    gallery_ids: set[str] | None = None,
    ledger_map: dict[str, str] | None = None,
) -> dict:
    """Build a deterministic OHOS predictability & testability profile for one game."""
    tid = tid.upper()
    prof_dir = nested / "dm" / "games" / tid
    tsv = prof_dir / "game.tsv"
    if not tsv.is_file():
        raise FileNotFoundError(f"no profile at {tsv}")

    rows = _read_rows(tsv)
    kv = _kv(rows)
    name = kv.get("name", tid)
    is_s2 = tid.startswith("0400")
    console = "Switch 2" if is_s2 else "Switch 1"
    builds = [v[0] for k, v in rows if k == "build" and v]
    modules = kv.get("modules", "main").split()
    programs_count = max(1, sum(1 for k, _ in rows if k == "program"))

    mem = nxguards.compute_ohos_memory(kv, is_s2)
    risks: list[dict] = []
    mem_status = "ok"
    if is_s2:
        if mem["g_reserve"] >= nxguards.S2_VA_HARD_CEILING:
            mem_status = "fail"
            risks.append({
                "code": "memory_va_exceeds_ceiling",
                "severity": "P0",
                "detail": f"OHOS g_reserve {mem['g_reserve'] / (1 << 30):.2f} GiB >= 128 GiB phone VA ceiling",
            })
        elif mem["g_reserve"] > nxguards.S2_VA_WARN_THRESHOLD:
            mem_status = "warn"
            risks.append({
                "code": "s2_large_va",
                "severity": "P1",
                "detail": f"S2 OHOS g_reserve {mem['g_reserve'] / (1 << 30):.2f} GiB (>32 GiB); verify mmap reserve or set DM_ALIAS_SIZE",
            })
        risks.append({
            "code": "nvn2_ounce",
            "severity": "P1",
            "detail": "Switch 2 (Ounce/NVN2) title; verify against S2 dual-arch rules",
        })
    elif mem["ohos_alias"] < nxguards.SWITCH_ALIAS or mem["g_reserve"] < mem["mem_reserve"]:
        mem_status = "fail"
        risks.append({
            "code": "s1_alias_floor_violation",
            "severity": "P0",
            "detail": f"S1 OHOS alias {mem['ohos_alias'] / (1 << 30):.2f} GiB below 64 GiB floor",
        })

    parity = check_profile_parity(tid, nested) if check_parity else {"ok": True, "programs": programs_count, "diffs": []}
    if not parity["ok"]:
        risks.append({
            "code": "profile_parity_mismatch",
            "severity": "P0",
            "detail": "; ".join(parity["diffs"][:3]),
        })

    readme = prof_dir / "README.md"
    readme_text = readme.read_text(encoding="utf-8", errors="replace") if readme.is_file() else ""
    if re.search(r"\bAV1\b", readme_text):
        risks.append({
            "code": "av1_video_stubbed",
            "severity": "P1",
            "detail": "README mentions AV1 video; OHOS currently links movie_av1_stub_ohos.c",
        })
    if kv.get("pso_mtl4") == "on":
        risks.append({
            "code": "metal_only_pso_hint",
            "severity": "P2",
            "detail": "profile sets pso_mtl4=on (Apple-only); OHOS uses Vulkan pipeline cache",
        })
    if programs_count > 1:
        risks.append({
            "code": "multi_program",
            "severity": "P1",
            "detail": f"multi-program title ({programs_count} programs); verify program selection on OHOS",
        })

    exefs_survey = None
    if exefs is not None:
        exefs_survey = survey_game.survey(str(exefs))
        miss_nvn = (exefs_survey.get("nvn") or {}).get("missing") or []
        p0_nvn = [fn for fn in miss_nvn if NVN_P0_RE.search(fn)]
        p1_nvn = [fn for fn in miss_nvn if fn not in p0_nvn]
        if p0_nvn:
            risks.append({
                "code": "missing_nvn_p0",
                "severity": "P0",
                "detail": f"{len(p0_nvn)} render-critical NVN function(s) unimplemented: {', '.join(p0_nvn[:5])}",
            })
        if p1_nvn:
            risks.append({
                "code": "missing_nvn_p1",
                "severity": "P1",
                "detail": f"{len(p1_nvn)} non-core NVN function(s) unimplemented: {', '.join(p1_nvn[:5])}",
            })
        miss_srv = exefs_survey.get("missing") or []
        if miss_srv:
            risks.append({
                "code": "missing_services",
                "severity": "P1",
                "detail": f"{len(miss_srv)} Horizon service(s) unimplemented: {', '.join(miss_srv[:5])}",
            })

    route_path = repo / "scripts" / "routes" / f"{tid}.json"
    baseline_path = repo / "scripts" / "baselines" / f"{tid}.json"
    gal_ids = gallery_ids if gallery_ids is not None else _gallery_verified_ids(repo)
    led_map = ledger_map if ledger_map is not None else _ledger_states(repo)
    has_route = route_path.is_file()
    has_baseline = baseline_path.is_file()
    gallery_verified = tid in gal_ids
    ledger_state = led_map.get(tid, "none")

    sevs = {r["severity"] for r in risks}
    if "P0" in sevs:
        tier = "blocked"
    elif gallery_verified or ledger_state == "verified":
        tier = "verified"
    elif has_route or has_baseline:
        tier = "testable"
    elif "P1" in sevs:
        tier = "risk_flagged"
    else:
        tier = "ready_to_port"

    if tier == "blocked":
        next_action = f"resolve P0 risk(s) before running on device ({', '.join(r['code'] for r in risks if r['severity'] == 'P0')})"
    elif has_baseline:
        next_action = f"python scripts/nxeng.py regress --game {tid}"
    elif has_route:
        next_action = f"python scripts/nxctl.py verify {tid} --route auto"
    else:
        next_action = f"python scripts/nxctl.py verify {tid} --navigate   # then promote baseline & add scripts/routes/{tid}.json"

    return {
        "title": tid,
        "name": name,
        "console": console,
        "builds": builds,
        "modules": modules,
        "programs": parity["programs"],
        "has_patches_py": (prof_dir / "patches.py").is_file(),
        "fps_target": int(kv["fps_target"]) if kv.get("fps_target", "").isdigit() else None,
        "depth_mode": kv.get("depth_mode"),
        "memory": {
            "status": mem_status,
            "mem_reserve_gib": round(mem["mem_reserve"] / (1 << 30), 3),
            "mem_alias_gib": round(mem["mem_alias"] / (1 << 30), 3),
            "ohos_alias_gib": round(mem["ohos_alias"] / (1 << 30), 3),
            "ohos_g_reserve_gib": round(mem["g_reserve"] / (1 << 30), 3),
        },
        "profile_parity": parity,
        "risks": risks,
        "exefs_survey": exefs_survey,
        "testability": {
            "has_route": has_route,
            "route": str(route_path) if has_route else None,
            "has_baseline": has_baseline,
            "baseline": str(baseline_path) if has_baseline else None,
            "gallery_verified": gallery_verified,
            "ledger_state": ledger_state,
        },
        "readiness_tier": tier,
        "next_action": next_action,
    }


def build_matrix(
    repo: Path = REPO,
    nested: Path = NESTED,
    *,
    console: str | None = None,
    tier: str | None = None,
    only_testable: bool = False,
    check_parity: bool = False,
) -> dict:
    """Predict readiness and testability across all game profiles in dm/games/."""
    gal_ids = _gallery_verified_ids(repo)
    led_map = _ledger_states(repo)
    all_games: list[dict] = []
    for tid in list_profile_ids(nested):
        g = predict_game(
            tid, repo=repo, nested=nested, check_parity=check_parity,
            gallery_ids=gal_ids, ledger_map=led_map,
        )
        all_games.append(g)

    filtered = all_games
    if console:
        want_c = "Switch 2" if console.lower() in ("s2", "switch2", "switch 2") else "Switch 1"
        filtered = [g for g in filtered if g["console"] == want_c]
    if tier:
        filtered = [g for g in filtered if g["readiness_tier"] == tier]
    if only_testable:
        filtered = [g for g in filtered if g["testability"]["has_route"] or g["testability"]["has_baseline"]]

    tiers = ("verified", "testable", "ready_to_port", "risk_flagged", "blocked")
    risk_counts: dict[str, int] = {}
    for g in filtered:
        for r in g["risks"]:
            risk_counts[r["code"]] = risk_counts.get(r["code"], 0) + 1

    return {
        "total_profiles": len(all_games),
        "shown": len(filtered),
        "consoles": {
            "Switch 1": sum(1 for g in filtered if g["console"] == "Switch 1"),
            "Switch 2": sum(1 for g in filtered if g["console"] == "Switch 2"),
        },
        "tiers": {t: sum(1 for g in filtered if g["readiness_tier"] == t) for t in tiers},
        "coverage": {
            "with_route": sum(1 for g in filtered if g["testability"]["has_route"]),
            "with_baseline": sum(1 for g in filtered if g["testability"]["has_baseline"]),
            "verified": sum(1 for g in filtered if g["readiness_tier"] == "verified"),
        },
        "risk_counts": dict(sorted(risk_counts.items(), key=lambda kv: (-kv[1], kv[0]))),
        "games": filtered,
    }


# ── Regression baseline comparison & promotion ──────────────────────────────────────────────────

def compare_baseline(report: dict, baseline: dict) -> dict:
    """Compare one nxctl verify report against a per-game baseline and flag any regression."""
    issues = nxguards.validate_baseline(baseline)
    if issues:
        raise ValueError("invalid baseline: " + "; ".join(issues))

    exp = baseline["expectations"]
    readings = report.get("readings") or {}
    ref = baseline.get("reference") or {}
    regressions: list[str] = []

    got_verdict = report.get("verdict")
    if got_verdict != exp["verdict"]:
        regressions.append(f"verdict: got {got_verdict!r}, expected {exp['verdict']!r}")

    route = report.get("route") or {}
    if route.get("error"):
        regressions.append(f"route error: {route['error']}")

    faults = int(readings.get("crash_faults") or 0)
    if not exp["allow_crash"] and faults > 0:
        regressions.append(f"crash: {faults} fault(s) recorded (pc={readings.get('crash_pc')})")

    mean_fps = float(readings.get("mean_fps") or 0.0)
    if mean_fps < float(exp["min_mean_fps"]):
        regressions.append(f"mean_fps: {mean_fps:.1f} < floor {exp['min_mean_fps']}")

    max_drop = exp.get("max_fps_drop_pct")
    ref_fps = ref.get("mean_fps")
    fps_delta_pct = None
    if isinstance(ref_fps, (int, float)) and ref_fps > 0:
        fps_delta_pct = round((mean_fps - ref_fps) / ref_fps * 100.0, 1)
        if max_drop is not None and (ref_fps - mean_fps) / ref_fps * 100.0 > float(max_drop):
            regressions.append(
                f"mean_fps drop: {mean_fps:.1f} vs baseline {ref_fps:.1f} ({fps_delta_pct:+.1f}%, limit -{max_drop}%)"
            )

    screen = readings.get("screen") or {}
    screen_state = (readings.get("screen_reading") or {}).get("state")
    colors = int(screen.get("colors") or 0) if "error" not in screen else 0
    if screen_state == "blank":
        regressions.append("screen: blank/near-black frame")
    elif colors < int(exp["min_screen_colors"]):
        regressions.append(f"screen colors: {colors} < min {exp['min_screen_colors']}")

    min_cov = exp.get("min_shader_coverage_pct")
    cov = readings.get("shader_coverage")
    if min_cov is not None and isinstance(cov, dict) and cov.get("percent") is not None:
        if float(cov["percent"]) < float(min_cov):
            regressions.append(f"shader coverage: {cov['percent']:.1f}% < min {min_cov}%")

    max_red = exp.get("max_red_lines")
    red_lines = int(readings.get("red_lines") or 0)
    if max_red is not None and red_lines > int(max_red):
        regressions.append(f"[RED] lines: {red_lines} > budget {max_red}")

    max_p0_red = exp.get("max_p0_red")
    red_tiers = readings.get("red_tiers") or {}
    p0_red = int((red_tiers.get("counts") or {}).get("P0") or 0)
    if max_p0_red is not None and p0_red > int(max_p0_red):
        regressions.append(f"P0 [RED]: {p0_red} > budget {max_p0_red}")

    vision = readings.get("vision") or {}
    if vision.get("state") == "corrupt":
        regressions.append(f"vision: corrupt frame ({', '.join(vision.get('anomalies') or [])})")
    if exp.get("require_fullscreen") and (vision.get("fullscreen") or {}).get("state") not in (None, "fullscreen"):
        regressions.append(f"fullscreen: got {(vision.get('fullscreen') or {}).get('state')!r}, expected 'fullscreen'")
    min_sim = exp.get("min_ref_similarity")
    ref_cmp = vision.get("reference") or {}
    if min_sim is not None and ref_cmp.get("score") is not None and float(ref_cmp["score"]) < float(min_sim):
        regressions.append(f"reference similarity: {ref_cmp['score']} < min {min_sim}")

    max_temp = exp.get("max_temp_c")
    tel = readings.get("telemetry") or {}
    if max_temp is not None and tel.get("battery_temp_c") is not None and float(tel["battery_temp_c"]) > float(max_temp):
        regressions.append(f"thermal: {tel['battery_temp_c']} C > max {max_temp} C")

    max_anom = exp.get("max_frame_anomalies")
    fh = readings.get("frame_history") or {}
    if max_anom is not None and fh:
        bad_frames = int(fh.get("black") or 0) + int(fh.get("flash") or 0)
        if bad_frames > int(max_anom):
            regressions.append(f"frame anomalies (black+flash): {bad_frames} > budget {max_anom}")

    return {
        "status": "regression" if regressions else "pass",
        "title": baseline["title"],
        "name": baseline.get("name", baseline["title"]),
        "verdict": got_verdict,
        "regressions": regressions,
        "deltas": {
            "mean_fps": round(mean_fps, 1),
            "ref_mean_fps": ref_fps,
            "fps_delta_pct": fps_delta_pct,
            "screen_colors": colors,
            "red_lines": red_lines,
        },
    }


def promote_baseline(report_path: Path, out_dir: Path = BASELINES_DIR, nested: Path = NESTED) -> Path:
    """Promote a sealed, passing nxctl verify report into scripts/baselines/<tid>.json."""
    report = json.loads(report_path.read_text(encoding="utf-8"))
    issues = verify_ledger.integrity(report)
    if issues:
        raise ValueError("cannot promote untrusted report: " + "; ".join(issues))
    if report.get("verdict") != "played":
        raise ValueError(f"cannot promote report with verdict {report.get('verdict')!r} (need 'played')")
    route = report.get("route") or {}
    if route.get("error"):
        raise ValueError(f"cannot promote report with route error: {route['error']}")

    tid = str(report["title"]).upper()
    readings = report.get("readings") or {}
    mean_fps = float(readings.get("mean_fps") or 0.0)
    best_fps = float(readings.get("best_fps") or 0.0)
    screen = readings.get("screen") or {}
    colors = int(screen.get("colors") or 0)
    red_lines = int(readings.get("red_lines") or 0)
    cov = readings.get("shader_coverage")
    game_info = report.get("game") or {}
    name = game_info.get("name") or tid
    prof_tsv = nested / "dm" / "games" / tid / "game.tsv"
    if name == tid and prof_tsv.is_file():
        name = _kv(_read_rows(prof_tsv)).get("name", tid)

    baseline = {
        "format": "nxohos.baseline.v1",
        "title": tid,
        "name": name,
        "console": "Switch 2" if tid.startswith("0400") else "Switch 1",
        "route": "auto" if (ROUTES_DIR / f"{tid}.json").is_file() else None,
        "expectations": {
            "verdict": "played",
            "min_mean_fps": round(max(1.0, mean_fps * 0.75), 1),
            "max_fps_drop_pct": 20.0,
            "min_screen_colors": min(1000, max(200, colors // 2)) if colors else 200,
            "min_shader_coverage_pct": (round(float(cov["percent"]) - 2.0, 1) if isinstance(cov, dict) and cov.get("percent") is not None else None),
            "max_red_lines": red_lines,
            "allow_crash": False,
        },
        "reference": {
            "source_report": report_path.name,
            "report_sha256": report.get("report_sha256"),
            "when": report.get("when"),
            "device_model": report.get("device_model"),
            "mean_fps": round(mean_fps, 1),
            "best_fps": round(best_fps, 1),
            "screen_colors": colors,
            "red_lines": red_lines,
        },
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{tid}.json"
    out_path.write_text(json.dumps(baseline, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out_path


# ── formatting & CLI ────────────────────────────────────────────────────────────────────────────

def format_game(g: dict) -> str:
    mem = g["memory"]
    t = g["testability"]
    lines = [
        f"{g['title']}  {g['name']}  [{g['console']}]  tier={g['readiness_tier']}",
        f"  memory   {mem['status']}: ohos_alias={mem['ohos_alias_gib']} GiB, g_reserve={mem['ohos_g_reserve_gib']} GiB (profile reserve={mem['mem_reserve_gib']} GiB)",
        f"  parity   {'ok' if g['profile_parity']['ok'] else 'FAIL'} ({g['programs']} program(s), modules: {', '.join(g['modules'])})",
        f"  test     route={'yes' if t['has_route'] else 'no'}  baseline={'yes' if t['has_baseline'] else 'no'}  "
        f"gallery={'verified' if t['gallery_verified'] else 'no'}  ledger={t['ledger_state']}",
    ]
    if g["risks"]:
        lines.append(f"  risks    {len(g['risks'])}:")
        for r in g["risks"]:
            lines.append(f"    [{r['severity']}] {r['code']}: {r['detail']}")
    else:
        lines.append("  risks    none predicted")
    lines.append(f"  next     {g['next_action']}")
    return "\n".join(lines)


def format_matrix(m: dict) -> str:
    c = m["consoles"]
    t = m["tiers"]
    cov = m["coverage"]
    lines = [
        f"profiles {m['shown']}/{m['total_profiles']} (Switch 1: {c['Switch 1']}, Switch 2: {c['Switch 2']})",
        "tiers    " + ", ".join(f"{k}={v}" for k, v in t.items() if v),
        f"testing  routes={cov['with_route']}, baselines={cov['with_baseline']}, verified={cov['verified']}",
    ]
    if m["risk_counts"]:
        top = ", ".join(f"{k}={v}" for k, v in list(m["risk_counts"].items())[:6])
        lines.append(f"risks    {top}")
    for g in m["games"][:20]:
        lines.append(
            f"  {g['readiness_tier']:<13} {g['title']}  [{g['console']:<8}]  "
            f"res={g['memory']['ohos_g_reserve_gib']:>5.1f}G  {g['name']}"
        )
    if len(m["games"]) > 20:
        lines.append(f"  ... ({len(m['games']) - 20} more; pass --json or filter by --console/--tier/--testable)")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="game_matrix", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    pg = sub.add_parser("game", help="predict readiness and risks for one game")
    pg.add_argument("target", help="16-hex Title ID or unambiguous name substring")
    pg.add_argument("--exefs", type=Path, default=None, help="optional ExeFS folder for deep NSO/NVN survey")
    pg.add_argument("--json", action="store_true")

    pm = sub.add_parser("matrix", help="summarize predictability across all profiles")
    pm.add_argument("--console", choices=("s1", "s2"), default=None)
    pm.add_argument("--tier", choices=("verified", "testable", "ready_to_port", "risk_flagged", "blocked"), default=None)
    pm.add_argument("--testable", action="store_true", help="only games with a route or baseline")
    pm.add_argument("--json", action="store_true")

    pc = sub.add_parser("compare", help="compare a verify report against a baseline")
    pc.add_argument("report", type=Path)
    pc.add_argument("baseline", type=Path)
    pc.add_argument("--json", action="store_true")

    pp = sub.add_parser("promote", help="promote a sealed passing verify report into a baseline")
    pp.add_argument("report", type=Path)
    pp.add_argument("--out", type=Path, default=BASELINES_DIR)

    args = ap.parse_args(argv)
    if args.cmd == "game":
        try:
            tid = resolve_profile_id(args.target)
            res = predict_game(tid, exefs=args.exefs)
        except (ValueError, FileNotFoundError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else format_game(res))
        return 1 if res["readiness_tier"] == "blocked" else 0
    if args.cmd == "matrix":
        m = build_matrix(console=args.console, tier=args.tier, only_testable=args.testable)
        print(json.dumps(m, ensure_ascii=False, indent=2) if args.json else format_matrix(m))
        return 0
    if args.cmd == "compare":
        try:
            rep = json.loads(args.report.read_text(encoding="utf-8"))
            base = json.loads(args.baseline.read_text(encoding="utf-8"))
            res = compare_baseline(rep, base)
        except (OSError, ValueError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"{res['status'].upper()}  {res['title']} ({res['name']})  mean_fps={res['deltas']['mean_fps']}  colors={res['deltas']['screen_colors']}")
            for r in res["regressions"]:
                print(f"  REGRESSION: {r}")
        return 0 if res["status"] == "pass" else 1
    try:
        out = promote_baseline(args.report, out_dir=args.out)
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"promoted baseline -> {out}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
