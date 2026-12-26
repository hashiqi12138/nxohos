"""Unit tests and negative controls for scripts/game_matrix.py (100% statement coverage)."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

import game_matrix
import nxctl
import nxguards
import survey_game


def _make_fake_env(tmp_path: Path):
    repo = tmp_path / "repo"
    nested = tmp_path / "nested"
    (repo / "scripts" / "routes").mkdir(parents=True)
    (repo / "scripts" / "baselines").mkdir(parents=True)
    (repo / "docs" / "gallery").mkdir(parents=True)
    (nested / "dm" / "games" / "01007EF00011E000").mkdir(parents=True)
    (nested / "dm" / "games" / "040041E0212AE000").mkdir(parents=True)
    (nested / "dm" / "games" / "040057C02159A000").mkdir(parents=True)
    (nested / "dm" / "games" / "0400999000000000").mkdir(parents=True)

    (nested / "dm" / "games" / "01007EF00011E000" / "game.tsv").write_text(
        "# comment\n\nname\tBreath of the Wild\nmodules\tmain sdk\nbuild\tv1\t1.0\n"
        "mem_reserve\t0x100000000\nmem_alias\t0x10000000\nmem_stack\t0x10000000\n"
        "pso_mtl4\ton\nfps_target\t60\nprogram\t0\nprogram\t1\n",
        encoding="utf-8",
    )
    (nested / "dm" / "games" / "01007EF00011E000" / "README.md").write_text("Uses AV1 video.\n", encoding="utf-8")
    (nested / "dm" / "games" / "01007EF00011E000" / "patches.py").write_text("# patches\n", encoding="utf-8")

    (nested / "dm" / "games" / "040041E0212AE000" / "game.tsv").write_text(
        "name\tFast Fusion\nmodules\tmain sdk\nmem_reserve\t0x270000000\nmem_alias\t0x10000000\n",
        encoding="utf-8",
    )
    (nested / "dm" / "games" / "040057C02159A000" / "game.tsv").write_text(
        "name\tBig S2 Game\nmodules\tmain\nmem_reserve\t0x1028000000\nmem_alias\t0x1000000000\n",
        encoding="utf-8",
    )
    (nested / "dm" / "games" / "0400999000000000" / "game.tsv").write_text(
        "name\tBlocked S2\nmodules\tmain\nmem_reserve\t0x2200000000\nmem_alias\t0x2000000000\n",
        encoding="utf-8",
    )

    (repo / "docs" / "gallery" / "gallery.json").write_text(
        json.dumps({"entries": [{"title_id": "040041E0212AE000", "status": "verified"}]}),
        encoding="utf-8",
    )
    (repo / "scripts" / "routes" / "01007EF00011E000.json").write_text(
        json.dumps({"title": "01007EF00011E000", "steps": [{"wait": 1}, {"assert_screen": {"min_colors": 1000}}]}),
        encoding="utf-8",
    )
    return repo, nested


def _make_sealed_report(tmp_path: Path, tid: str = "01007EF00011E000", verdict: str = "played",
                        mean_fps: float = 30.0, colors: int = 5000, red: int = 1,
                        cov_pct: float | None = 98.0, route_err: str | None = None,
                        faults: int = 0, screen_state: str = "rich") -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    log = tmp_path / f"{tid}.log"
    log.write_text("ok\n", encoding="utf-8")
    rep = {
        "format": "nxohos.verify.v2",
        "when": "2026-12-07T10:00:00",
        "device": "1.2.3.4:5555",
        "device_model": "HBN-AL80",
        "game": {"build": "v1", "display": "1.0", "name": "BOTW"},
        "title": tid,
        "verdict": verdict,
        "why": "ok",
        "readings": {
            "mean_fps": mean_fps,
            "best_fps": mean_fps + 10.0,
            "red_lines": red,
            "crash_faults": faults,
            "crash_pc": "0x100" if faults else None,
            "shader_coverage": {"percent": cov_pct, "in_bundle": 98, "requested": 100, "missing": 2} if cov_pct is not None else None,
            "screen": {"colors": colors, "mean_luma": 40.0},
            "screen_reading": {"state": screen_state, "why": screen_state},
        },
        "route": {"error": route_err} if route_err is not None else None,
        "evidence": {"log": {"path": str(log), "sha256": nxctl.sha256_file(log)}},
        "tool": {"judge_sha256": nxctl.judge_fingerprint()},
    }
    nxctl.seal_report(rep)
    p = tmp_path / f"{tid}-report.json"
    p.write_text(json.dumps(rep), encoding="utf-8")
    return p


def test_list_and_resolve_profile_ids(tmp_path: Path):
    _, nested = _make_fake_env(tmp_path)
    assert game_matrix.list_profile_ids(tmp_path / "missing") == []
    ids = game_matrix.list_profile_ids(nested)
    assert len(ids) == 4
    assert game_matrix.resolve_profile_id("01007ef00011e000", nested) == "01007EF00011E000"
    assert game_matrix.resolve_profile_id("fast fusion", nested) == "040041E0212AE000"
    with pytest.raises(ValueError, match="matches 2 games"):
        game_matrix.resolve_profile_id("S2", nested)
    with pytest.raises(ValueError, match="no profile"):
        game_matrix.resolve_profile_id("NonexistentTitle", nested)


def test_gallery_and_ledger_helpers(tmp_path: Path):
    repo, _ = _make_fake_env(tmp_path)
    assert game_matrix._gallery_verified_ids(tmp_path / "none") == set()
    (repo / "docs" / "gallery" / "gallery.json").write_text("{bad", encoding="utf-8")
    assert game_matrix._gallery_verified_ids(repo) == set()

    assert game_matrix._ledger_states(repo) == {}
    vdir = repo / ".tmp" / "verify"
    vdir.mkdir(parents=True)
    assert game_matrix._ledger_states(repo) == {}
    _make_sealed_report(vdir, tid="01007EF00011E000")
    assert game_matrix._ledger_states(repo) == {"01007EF00011E000": "candidate"}


def test_check_profile_parity_all_branches(tmp_path: Path, monkeypatch):
    _, nested = _make_fake_env(tmp_path)
    assert game_matrix.check_profile_parity("0100000000000000", nested)["ok"] is False

    # Fake game module to test parity pass, block count mismatch, missing row, str diff, int diff
    fake_game = types.SimpleNamespace(
        RT_FIELDS=[("name", "DM_GAME_NAME", "str"), ("mem_reserve", "DM_GAME_MEM_RESERVE", "u64"), ("unused", "DM_GAME_UNUSED", "u64")],
        Game=lambda d: d,
        _progs=lambda g: [(0, "pg0")],
        _src=lambda g: "src",
        _unq=lambda s: s.strip('"'),
        header_one=lambda pg: '#define DM_GAME_NAME "BOTW"\n#define DM_GAME_MEM_RESERVE 0x100ull\n',
        profile=lambda progs, src: "# hdr\n\nprogram\t0\nname\tBOTW\nmem_reserve\t0x100\n",
    )
    monkeypatch.setattr(game_matrix, "_load_game_module", lambda n: fake_game)
    assert game_matrix.check_profile_parity("01007EF00011E000", nested)["ok"] is True

    # Block count mismatch
    fake_game.profile = lambda progs, src: ""
    assert game_matrix.check_profile_parity("01007EF00011E000", nested)["ok"] is False

    # Missing row + str diff + int diff
    fake_game.profile = lambda progs, src: "program\t0\nname\tWRONG\nmem_reserve\t0x200\n"
    res = game_matrix.check_profile_parity("01007EF00011E000", nested)
    assert res["ok"] is False and len(res["diffs"]) == 2

    fake_game.profile = lambda progs, src: "program\t0\n"
    res2 = game_matrix.check_profile_parity("01007EF00011E000", nested)
    assert res2["ok"] is False and any("missing" in d for d in res2["diffs"])


def test_load_game_module_real():
    mod = game_matrix._load_game_module(game_matrix.NESTED)
    assert hasattr(mod, "profile_tsv")


def test_predict_game_all_tiers_and_exefs(tmp_path: Path, monkeypatch):
    repo, nested = _make_fake_env(tmp_path)
    monkeypatch.setattr(game_matrix, "check_profile_parity", lambda tid, n: {"ok": True, "programs": 1, "diffs": []})

    with pytest.raises(FileNotFoundError):
        game_matrix.predict_game("0100000000000000", repo=repo, nested=nested)

    # Testable S1 (has route + AV1 + pso_mtl4 + multi_program)
    g1 = game_matrix.predict_game("01007EF00011E000", repo=repo, nested=nested)
    assert g1["readiness_tier"] == "testable"
    codes = {r["code"] for r in g1["risks"]}
    assert {"av1_video_stubbed", "metal_only_pso_hint", "multi_program"} <= codes
    assert "verify" in g1["next_action"]
    assert "risks" in game_matrix.format_game(g1)

    # Verified S2
    g2 = game_matrix.predict_game("040041E0212AE000", repo=repo, nested=nested)
    assert g2["readiness_tier"] == "verified"

    # Risk-flagged S2 (large VA > 32 GiB)
    g3 = game_matrix.predict_game("040057C02159A000", repo=repo, nested=nested)
    assert g3["readiness_tier"] == "risk_flagged"
    assert g3["memory"]["status"] == "warn"

    # Blocked S2 (>= 128 GiB)
    g4 = game_matrix.predict_game("0400999000000000", repo=repo, nested=nested)
    assert g4["readiness_tier"] == "blocked"
    assert "resolve P0" in g4["next_action"]

    # Ready-to-port S1 (clean, no risks, no route)
    (nested / "dm" / "games" / "01002B30028F6000").mkdir()
    (nested / "dm" / "games" / "01002B30028F6000" / "game.tsv").write_text("name\tCeleste\n", encoding="utf-8")
    g5 = game_matrix.predict_game("01002B30028F6000", repo=repo, nested=nested)
    assert g5["readiness_tier"] == "ready_to_port"
    assert "none predicted" in game_matrix.format_game(g5)

    # Baseline-present next_action
    (repo / "scripts" / "baselines" / "01002B30028F6000.json").write_text("{}", encoding="utf-8")
    g5b = game_matrix.predict_game("01002B30028F6000", repo=repo, nested=nested)
    assert "regress --game" in g5b["next_action"]

    # ExeFS survey integration (P0 NVN, P1 NVN, missing services) + parity mismatch + S1 alias violation
    monkeypatch.setattr(
        survey_game,
        "survey",
        lambda t: {"missing": ["fsp-srv"], "nvn": {"missing": ["nvnCommandBufferDrawArrays", "nvnDlssSetHint"]}},
    )
    monkeypatch.setattr(game_matrix, "check_profile_parity", lambda tid, n: {"ok": False, "programs": 1, "diffs": ["bad"]})
    monkeypatch.setattr(
        nxguards,
        "compute_ohos_memory",
        lambda kv, is_s2: {"mem_reserve": 0x100000000, "mem_alias": 0x10000000, "mem_stack": 0x10000000,
                           "ohos_alias": 0x10000000, "g_reserve": 0x100000000},
    )
    g6 = game_matrix.predict_game("01002B30028F6000", repo=repo, nested=nested, exefs=tmp_path)
    codes6 = {r["code"] for r in g6["risks"]}
    assert {"missing_nvn_p0", "missing_nvn_p1", "missing_services", "profile_parity_mismatch", "s1_alias_floor_violation"} <= codes6


def test_build_matrix_and_formatting(tmp_path: Path):
    repo, nested = _make_fake_env(tmp_path)
    m = game_matrix.build_matrix(repo=repo, nested=nested)
    assert m["total_profiles"] == 4
    assert "profiles 4/4" in game_matrix.format_matrix(m)

    m_s2 = game_matrix.build_matrix(repo=repo, nested=nested, console="s2", tier="verified")
    assert m_s2["shown"] == 1
    m_test = game_matrix.build_matrix(repo=repo, nested=nested, only_testable=True)
    assert m_test["shown"] == 1

    # >20 truncation branch in format_matrix
    big = dict(m, games=m["games"] * 6)
    assert "more;" in game_matrix.format_matrix(big)


def test_compare_baseline_pass_and_negative_controls(tmp_path: Path):
    """Negative controls: every regression dimension (verdict, route, crash, fps, drop%, blank, colors, cov, red) triggers REGRESSION."""
    baseline = {
        "format": "nxohos.baseline.v1",
        "title": "01007EF00011E000",
        "name": "BOTW",
        "console": "Switch 1",
        "expectations": {
            "verdict": "played",
            "min_mean_fps": 20.0,
            "max_fps_drop_pct": 15.0,
            "min_screen_colors": 1000,
            "min_shader_coverage_pct": 95.0,
            "max_red_lines": 2,
            "allow_crash": False,
        },
        "reference": {"mean_fps": 30.0},
    }
    good = json.loads(_make_sealed_report(tmp_path).read_text(encoding="utf-8"))
    assert game_matrix.compare_baseline(good, baseline)["status"] == "pass"

    with pytest.raises(ValueError, match="invalid baseline"):
        game_matrix.compare_baseline(good, {"format": "bad"})

    # Regress everything at once
    bad = json.loads(
        _make_sealed_report(
            tmp_path / "b1", verdict="crashed", mean_fps=10.0, colors=50,
            red=9, cov_pct=80.0, route_err="step 1 failed", faults=1, screen_state="blank",
        ).read_text(encoding="utf-8")
    )
    # Create dir first
    res = game_matrix.compare_baseline(bad, baseline)
    assert res["status"] == "regression"
    assert len(res["regressions"]) >= 7

    # Low colors (non-blank) branch + extended visual/thermal/P0-RED/frame-anomaly regression controls
    low_col = json.loads(_make_sealed_report(tmp_path, colors=300, screen_state="sparse").read_text(encoding="utf-8"))
    res_col = game_matrix.compare_baseline(low_col, baseline)
    assert any("screen colors" in r for r in res_col["regressions"])

    ext_base = {
        **baseline,
        "expectations": {
            **baseline["expectations"],
            "max_p0_red": 0,
            "require_fullscreen": True,
            "min_ref_similarity": 0.7,
            "max_temp_c": 44.0,
            "max_frame_anomalies": 0,
        },
    }
    ext_rep = json.loads(_make_sealed_report(tmp_path / "ext").read_text(encoding="utf-8"))
    ext_rep["readings"]["red_tiers"] = {"counts": {"P0": 2, "P1": 0, "P2": 0}}
    ext_rep["readings"]["vision"] = {
        "state": "corrupt",
        "anomalies": ["neon cast"],
        "fullscreen": {"state": "letterboxed"},
        "reference": {"score": 0.25},
    }
    ext_rep["readings"]["telemetry"] = {"battery_temp_c": 48.5}
    ext_rep["readings"]["frame_history"] = {"black": 1, "flash": 2}
    res_ext = game_matrix.compare_baseline(ext_rep, ext_base)
    assert res_ext["status"] == "regression"
    assert len(res_ext["regressions"]) >= 6


def test_promote_baseline_and_rejections(tmp_path: Path):
    _, nested = _make_fake_env(tmp_path)
    rep_p = _make_sealed_report(tmp_path, tid="01007EF00011E000")
    # Remove game name in report to cover profile fallback lookup
    d = json.loads(rep_p.read_text(encoding="utf-8"))
    d["game"]["name"] = None
    nxctl.seal_report(d)
    rep_p.write_text(json.dumps(d), encoding="utf-8")

    out = game_matrix.promote_baseline(rep_p, out_dir=tmp_path / "baselines", nested=nested)
    assert out.is_file()
    b = json.loads(out.read_text(encoding="utf-8"))
    assert b["name"] == "Breath of the Wild"
    assert nxguards.validate_baseline(b) == []

    # Tampered report rejected
    d["verdict"] = "crashed"
    rep_p.write_text(json.dumps(d), encoding="utf-8")
    with pytest.raises(ValueError, match="untrusted"):
        game_matrix.promote_baseline(rep_p, out_dir=tmp_path / "baselines", nested=nested)

    # Non-played verdict rejected
    crashed_p = _make_sealed_report(tmp_path, tid="01002B30028F6000", verdict="crashed")
    with pytest.raises(ValueError, match="verdict"):
        game_matrix.promote_baseline(crashed_p, out_dir=tmp_path / "baselines", nested=nested)

    # Route error rejected
    rerr_p = _make_sealed_report(tmp_path, tid="01002B30028F6000", route_err="failed")
    with pytest.raises(ValueError, match="route error"):
        game_matrix.promote_baseline(rerr_p, out_dir=tmp_path / "baselines", nested=nested)


def test_cli_commands(tmp_path: Path, monkeypatch, capsys):
    repo, nested = _make_fake_env(tmp_path)
    monkeypatch.setattr(game_matrix, "REPO", repo)
    monkeypatch.setattr(game_matrix, "NESTED", nested)
    monkeypatch.setattr(game_matrix, "resolve_profile_id", lambda w, nested=nested: "01007EF00011E000" if w != "missing" else (_ for _ in ()).throw(ValueError("no match")))
    monkeypatch.setattr(game_matrix, "predict_game", lambda tid, exefs=None: {"title": tid, "name": "BOTW", "console": "Switch 1", "readiness_tier": "testable", "memory": {"status": "ok", "ohos_alias_gib": 64, "ohos_g_reserve_gib": 67.75, "mem_reserve_gib": 4}, "profile_parity": {"ok": True}, "programs": 1, "modules": ["main"], "testability": {"has_route": True, "has_baseline": False, "gallery_verified": False, "ledger_state": "none"}, "risks": [], "next_action": "run"})

    assert game_matrix.main(["game", "BOTW"]) == 0
    assert game_matrix.main(["game", "BOTW", "--json"]) == 0
    assert game_matrix.main(["game", "missing"]) == 2

    monkeypatch.setattr(game_matrix, "build_matrix", lambda **kw: {"total_profiles": 1, "shown": 1, "consoles": {"Switch 1": 1, "Switch 2": 0}, "tiers": {"testable": 1}, "coverage": {"with_route": 1, "with_baseline": 0, "verified": 0}, "risk_counts": {}, "games": []})
    assert game_matrix.main(["matrix"]) == 0
    assert game_matrix.main(["matrix", "--json"]) == 0

    rep_p = _make_sealed_report(tmp_path, tid="01007EF00011E000")
    base_p = tmp_path / "base.json"
    base_p.write_text(json.dumps({
        "format": "nxohos.baseline.v1", "title": "01007EF00011E000", "console": "Switch 1",
        "expectations": {"verdict": "played", "min_mean_fps": 20.0, "min_screen_colors": 1000, "allow_crash": False},
    }), encoding="utf-8")
    assert game_matrix.main(["compare", str(rep_p), str(base_p)]) == 0
    assert game_matrix.main(["compare", str(rep_p), str(base_p), "--json"]) == 0
    assert game_matrix.main(["compare", str(tmp_path / "nope.json"), str(base_p)]) == 2

    # Regression print branch
    bad_rep_p = _make_sealed_report(tmp_path / "bad_cli", tid="01007EF00011E000", verdict="crashed")
    assert game_matrix.main(["compare", str(bad_rep_p), str(base_p)]) == 1
    assert "REGRESSION" in capsys.readouterr().out

    # Promote CLI pass & fail
    assert game_matrix.main(["promote", str(rep_p), "--out", str(tmp_path / "outb")]) == 0
    assert game_matrix.main(["promote", str(bad_rep_p), "--out", str(tmp_path / "outb")]) == 1
