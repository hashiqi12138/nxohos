"""Unit tests and negative controls for scripts/nxeng.py (100% statement coverage)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

import game_matrix
import nxctl
import nxeng
import nxguards


def _make_mini_repo(tmp_path: Path):
    repo = tmp_path / "repo"
    nested = repo / "nx2ohos" / "nxnative"
    (repo / "scripts" / "routes").mkdir(parents=True)
    (repo / "scripts" / "baselines").mkdir(parents=True)
    (repo / "nx2ohos" / "porter").mkdir(parents=True)
    (repo / "ohos-port" / "tools" / "verify").mkdir(parents=True)
    (nested / "dm" / "ohos").mkdir(parents=True)
    (nested / "dm" / "tools").mkdir(parents=True)
    (nested / "dm" / "games" / "01007EF00011E000").mkdir(parents=True)
    (nested / "dm" / "games" / "040041E0212AE000").mkdir(parents=True)

    (repo / "scripts" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "scripts" / "routes" / "01007EF00011E000.json").write_text(
        json.dumps({"title": "01007EF00011E000", "steps": [{"wait": 1}, {"assert_screen": {"min_colors": 1000}}]}),
        encoding="utf-8",
    )
    (repo / "scripts" / "baselines" / "01007EF00011E000.json").write_text(
        json.dumps({
            "format": "nxohos.baseline.v1", "title": "01007EF00011E000", "name": "BOTW", "console": "Switch 1",
            "expectations": {"verdict": "played", "min_mean_fps": 10.0, "min_screen_colors": 1000, "allow_crash": False},
        }),
        encoding="utf-8",
    )
    (repo / "scripts" / "baselines" / "040041E0212AE000.json").write_text(
        json.dumps({
            "format": "nxohos.baseline.v1", "title": "040041E0212AE000", "name": "Fast Fusion", "console": "Switch 2",
            "expectations": {"verdict": "played", "min_mean_fps": 20.0, "min_screen_colors": 1000, "allow_crash": False},
        }),
        encoding="utf-8",
    )
    (repo / "scripts" / "baselines" / "broken.json").write_text("{bad", encoding="utf-8")
    (nested / "dm" / "games" / "01007EF00011E000" / "game.tsv").write_text("name\tBOTW\n", encoding="utf-8")
    (nested / "dm" / "games" / "040041E0212AE000" / "game.tsv").write_text("name\tFast Fusion\n", encoding="utf-8")
    return repo, nested


def test_git_changed_and_collect(tmp_path: Path, monkeypatch):
    class P:
        def __init__(self, rc, out):
            self.returncode = rc
            self.stdout = out

    def fake_run(cmd, **kw):
        if str(tmp_path / "n") in cmd:
            return P(0, " M dm/host/crash.c\nR  a.c -> dm/ohos/b.c\n\n")
        return P(0, " M scripts/nxeng.py\n M nx2ohos/nxnative\n")

    monkeypatch.setattr(subprocess, "run", fake_run)
    got = nxeng.collect_changed_files(tmp_path, tmp_path / "n")
    assert got == ["nx2ohos/nxnative/dm/host/crash.c", "nx2ohos/nxnative/dm/ohos/b.c", "scripts/nxeng.py"]

    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: P(1, ""))
    assert nxeng._git_changed(tmp_path) == []

    def boom(*a, **kw):
        raise OSError("no git")

    monkeypatch.setattr(subprocess, "run", boom)
    assert nxeng._git_changed(tmp_path) == []


def test_predict_impact_all_domains(tmp_path: Path):
    repo, _ = _make_mini_repo(tmp_path)
    assert nxeng._available_baselines(tmp_path / "empty") == []

    # CRITICAL: compat fault path + host + gfx
    imp_crit = nxeng.predict_impact([
        "nx2ohos/nxnative/dm/compat/darwin_compat.c",
        "nx2ohos/nxnative/dm/host/dm.h",
        "nx2ohos/nxnative/dm/gfx/vk/gfx_vk_core.c",
        "nx2ohos/nxnative/dm/ohos/napi_bridge.c",
        "nx2ohos/nxnative/dm/ohos/build_ohos.py",
        "nx2ohos/nxnative/dm/ohos/patches/x.patch",
        "nx2ohos/nxnative/dm/games/01007EF00011E000/game.tsv",
        "nx2ohos/nxnative/dm/games/game.py",
        "scripts/nxeng.py",
        "ohos-port/probe/x.c",
        "nx2ohos/porter/platform_ohos.py",
        ".github/workflows/unit-tests.yml",
    ], repo=repo)
    assert imp_crit["risk_level"] == "CRITICAL"
    assert imp_crit["need_dual_arch_device"] is True
    assert "01007EF00011E000" in imp_crit["recommended_device_games"]
    assert "040041E0212AE000" in imp_crit["recommended_device_games"]
    assert "dual-arch S1+S2" in nxeng.format_impact(imp_crit)

    # HIGH: ohos native only
    imp_hi = nxeng.predict_impact(["nx2ohos/nxnative/dm/ohos/front_ohos.c"], repo=repo)
    assert imp_hi["risk_level"] == "HIGH"

    # MEDIUM: single game profile
    imp_med = nxeng.predict_impact(["dm/games/01007EF00011E000/game.tsv"], repo=repo)
    assert imp_med["risk_level"] == "MEDIUM"
    assert "recommended: 01007EF00011E000" in nxeng.format_impact(imp_med)

    # LOW: README only
    imp_low = nxeng.predict_impact(["README.md"], repo=repo)
    assert imp_low["risk_level"] == "LOW"
    assert "offline only" in nxeng.format_impact(imp_low)


def test_py_syntax_pass_and_fail(tmp_path: Path):
    repo, nested = _make_mini_repo(tmp_path)
    assert nxeng._run_py_syntax(repo, nested)["status"] == "pass"
    (repo / "scripts" / "broken.py").write_text("def (\n", encoding="utf-8")
    res = nxeng._run_py_syntax(repo, nested)
    assert res["status"] == "fail" and res["fix"]


def test_run_checks_all_modes_and_gates(tmp_path: Path, monkeypatch):
    repo, nested = _make_mini_repo(tmp_path)
    monkeypatch.setattr(nxguards, "run_all", lambda repo, nested: {"ok": True, "checked": 6, "passed": 6, "failed": 0, "guards": []})
    monkeypatch.setattr(nxctl, "build_fingerprint", lambda: {"outer": None, "nested": None, "libdmhost_sha256": None, "hap_sha256": None})

    class P:
        def __init__(self, rc=0, out="guard: 27 checked\n304 passed\nTOTAL 100 0 100%\ncompiled 204 sources\n"):
            self.returncode = rc
            self.stdout = out
            self.stderr = ""

    # Mode all, fast=False, build=True, upstream/main present
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: P(0))
    rep = nxeng.run_checks(mode="all", fast=False, build=True, files=[], repo=repo, nested=nested)
    assert rep["ok"] is True
    assert rep["counts"]["passed"] == 10
    txt = nxeng.format_check(rep)
    assert "nxeng check" in txt

    # Mode all, fast=True, upstream/main missing
    def fake_no_up(cmd, **kw):
        if "rev-parse" in cmd:
            return P(1, "")
        return P(0)

    monkeypatch.setattr(subprocess, "run", fake_no_up)
    rep_fast = nxeng.run_checks(mode="all", fast=True, build=False, files=["dm/host/dm.h"], repo=repo, nested=nested)
    assert rep_fast["counts"]["skipped"] == 5
    assert "dual-arch" in nxeng.format_check(rep_fast)

    # Mode changed with empty changed files
    rep_empty = nxeng.run_checks(mode="changed", fast=True, files=[], repo=repo, nested=nested)
    assert [g["name"] for g in rep_empty["gates"]] == ["guards", "py_syntax", "profile_parity"]

    # Negative control: scripts_tests pytest fails (skips coverage report) + guards fails
    monkeypatch.setattr(
        nxguards,
        "run_all",
        lambda repo, nested: {"ok": False, "checked": 1, "passed": 0, "failed": 1, "guards": [{"name": "signal_safety", "violations": ["bad fopen"]}]},
    )
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: P(1, "1 failed\n"))
    rep_fail = nxeng.run_checks(mode="changed", fast=False, files=["scripts/nxeng.py"], repo=repo, nested=nested)
    assert rep_fail["ok"] is False
    assert "fix:" in nxeng.format_check(rep_fail)


def test_plan_and_run_regression(tmp_path: Path, monkeypatch):
    repo, nested = _make_mini_repo(tmp_path)

    # dual-arch suite
    p_dual = nxeng.plan_regression(suite="dual-arch", repo=repo, nested=nested)
    assert p_dual["count"] == 2 and p_dual["warnings"] == []

    # all suite
    p_all = nxeng.plan_regression(suite="all", repo=repo, nested=nested)
    assert p_all["count"] == 2

    # changed suite
    monkeypatch.setattr(nxeng, "collect_changed_files", lambda r, n: ["dm/games/01007EF00011E000/game.tsv"])
    p_chg = nxeng.plan_regression(suite="changed", repo=repo, nested=nested)
    assert [g["title"] for g in p_chg["games"]] == ["01007EF00011E000"]

    # explicit games + dual-arch warning when missing S2
    (repo / "scripts" / "baselines" / "040041E0212AE000.json").unlink()
    p_warn = nxeng.plan_regression(suite="dual-arch", repo=repo, nested=nested)
    assert len(p_warn["warnings"]) == 1

    p_exp = nxeng.plan_regression(games=["BOTW", "Fast Fusion"], repo=repo, nested=nested)
    assert p_exp["count"] == 2

    # Dry run
    assert nxeng.run_regression(p_exp, dry_run=True, repo=repo)["status"] == "dry_run"

    # Real run (with fake runner): pass with baseline + pass without baseline
    class P:
        returncode = 0

    def fake_ok_runner(cmd, **kw):
        out_path = Path(cmd[cmd.index("--out") + 1])
        tid = cmd[3]
        out_path.write_text(json.dumps({
            "title": tid, "verdict": "played",
            "readings": {"mean_fps": 30.0, "crash_faults": 0, "red_lines": 0,
                         "screen": {"colors": 5000}, "screen_reading": {"state": "rich"}},
        }), encoding="utf-8")
        return P()

    res_ok = nxeng.run_regression(p_exp, dry_run=False, repo=repo, runner=fake_ok_runner)
    assert res_ok["status"] == "pass"

    # Negative control: regression with baseline + without baseline + missing report
    def fake_fail_runner(cmd, **kw):
        out_path = Path(cmd[cmd.index("--out") + 1])
        tid = cmd[3]
        if tid == "01007EF00011E000":
            out_path.write_text(json.dumps({
                "title": tid, "verdict": "crashed",
                "readings": {"mean_fps": 0.0, "crash_faults": 1, "screen": {"colors": 0}, "screen_reading": {"state": "blank"}},
            }), encoding="utf-8")
        elif tid == "040041E0212AE000":
            out_path.write_text(json.dumps({"title": tid, "verdict": "stalled", "readings": {}}), encoding="utf-8")
        return P()

    res_reg = nxeng.run_regression(p_exp, dry_run=False, repo=repo, runner=fake_fail_runner)
    assert res_reg["status"] == "regression"

    res_err = nxeng.run_regression(p_exp, dry_run=False, repo=repo, runner=lambda *a, **kw: P())
    assert res_err["status"] == "regression"
    assert all(r["status"] == "error" for r in res_err["results"])


def test_install_hooks(tmp_path: Path):
    ok, msg = nxeng.install_hooks(repo=tmp_path)
    assert ok is False and "no git hooks" in msg

    (tmp_path / ".git" / "hooks").mkdir(parents=True)
    ok, msg = nxeng.install_hooks(repo=tmp_path)
    assert ok is True and (tmp_path / ".git" / "hooks" / "pre-push").is_file()
    ok, msg = nxeng.install_hooks(repo=tmp_path, uninstall=True)
    assert ok is True and not (tmp_path / ".git" / "hooks" / "pre-push").exists()
    ok, msg = nxeng.install_hooks(repo=tmp_path, uninstall=True)
    assert ok is True and "no nxeng-managed" in msg


def test_cli_all_subcommands(tmp_path: Path, monkeypatch, capsys):
    # predict --files (text & json)
    assert nxeng.main(["predict", "--files", "README.md"]) == 0
    assert nxeng.main(["predict", "--files", "README.md", "--json"]) == 0

    # predict --game & game subcommand (ok, blocked, error)
    sample_game = {
        "title": "01007EF00011E000", "name": "BOTW", "console": "Switch 1", "readiness_tier": "testable",
        "memory": {"status": "ok", "ohos_alias_gib": 64, "ohos_g_reserve_gib": 67.75, "mem_reserve_gib": 4},
        "profile_parity": {"ok": True}, "programs": 1, "modules": ["main"],
        "testability": {"has_route": True, "has_baseline": False, "gallery_verified": False, "ledger_state": "none"},
        "risks": [], "next_action": "run",
    }
    monkeypatch.setattr(game_matrix, "resolve_profile_id", lambda w: "01007EF00011E000" if w != "bad" else (_ for _ in ()).throw(ValueError("bad")))
    monkeypatch.setattr(game_matrix, "predict_game", lambda tid, exefs=None: sample_game)
    assert nxeng.main(["predict", "--game", "BOTW"]) == 0
    assert nxeng.main(["predict", "--game", "BOTW", "--json"]) == 0
    assert nxeng.main(["predict", "--game", "bad"]) == 2
    assert nxeng.main(["game", "BOTW"]) == 0
    assert nxeng.main(["game", "BOTW", "--json"]) == 0
    assert nxeng.main(["game", "bad"]) == 2

    # matrix
    monkeypatch.setattr(game_matrix, "build_matrix", lambda **kw: {
        "total_profiles": 1, "shown": 1, "consoles": {"Switch 1": 1, "Switch 2": 0},
        "tiers": {"testable": 1}, "coverage": {"with_route": 1, "with_baseline": 0, "verified": 0},
        "risk_counts": {}, "games": [],
    })
    assert nxeng.main(["matrix"]) == 0
    assert nxeng.main(["matrix", "--json"]) == 0

    # check (with --out, text, json, fail)
    fake_rep = {
        "format": "nxohos.gate.v1", "mode": "changed", "fast": True, "ok": True,
        "counts": {"passed": 1, "failed": 0, "skipped": 0},
        "impact": {"need_dual_arch_device": False},
        "gates": [{"name": "guards", "status": "pass", "duration_s": 0.1, "scope": "6/6", "detail": [], "fix": ""}],
        "report_sha256": "0" * 64,
    }
    monkeypatch.setattr(nxeng, "run_checks", lambda **kw: fake_rep)
    out_file = tmp_path / "gate.json"
    assert nxeng.main(["check", "--fast", "--out", str(out_file)]) == 0
    assert out_file.is_file()
    assert nxeng.main(["check", "--all", "--json"]) == 0

    # regress (dry-run, json, real pass, real fail, empty, bad game)
    plan_ok = {
        "suite": "dual-arch", "count": 1, "consoles": ["Switch 1"], "warnings": ["only s1"],
        "games": [{"title": "01007EF00011E000", "name": "BOTW", "console": "Switch 1",
                   "has_route": True, "has_baseline": True, "baseline_path": None, "cmd": ["echo"]}],
    }
    monkeypatch.setattr(nxeng, "plan_regression", lambda **kw: plan_ok)
    assert nxeng.main(["regress", "--dry-run"]) == 0
    assert nxeng.main(["regress", "--dry-run", "--json"]) == 0

    monkeypatch.setattr(nxeng, "run_regression", lambda plan, dry_run=False: {
        "status": "regression", "suite": "dual-arch", "tested": 1,
        "results": [{"title": "01007EF00011E000", "name": "BOTW", "status": "regression", "regressions": ["fps drop"]}],
    })
    assert nxeng.main(["regress"]) == 1

    monkeypatch.setattr(nxeng, "plan_regression", lambda **kw: {"suite": "all", "count": 0, "consoles": [], "warnings": [], "games": []})
    assert nxeng.main(["regress"]) == 2
    monkeypatch.setattr(nxeng, "plan_regression", lambda **kw: (_ for _ in ()).throw(ValueError("bad")))
    assert nxeng.main(["regress"]) == 2

    # baseline subcommand
    monkeypatch.setattr(game_matrix, "promote_baseline", lambda p, out_dir: tmp_path / "b.json")
    assert nxeng.main(["baseline", str(tmp_path / "r.json")]) == 0
    monkeypatch.setattr(game_matrix, "promote_baseline", lambda p, out_dir: (_ for _ in ()).throw(ValueError("bad")))
    assert nxeng.main(["baseline", str(tmp_path / "r.json")]) == 1

    # install-hooks & delegated subcommands (autoplay / shaders / vision)
    monkeypatch.setattr(nxeng.nxautoplay, "main", lambda argv: 0)
    monkeypatch.setattr(nxeng.shader_loop, "main", lambda argv: 0)
    monkeypatch.setattr(nxeng.nxvision, "main", lambda argv: 0)
    assert nxeng.main(["autoplay", "BOTW"]) == 0
    assert nxeng.main(["shaders", "inspect", "x.log"]) == 0
    assert nxeng.main(["vision", "image", "x.jpeg"]) == 0

    monkeypatch.setattr(nxeng, "install_hooks", lambda uninstall=False: (True, "ok"))
    assert nxeng.main(["install-hooks"]) == 0
    monkeypatch.setattr(nxeng, "install_hooks", lambda uninstall=False: (False, "no git"))
    assert nxeng.main(["install-hooks"]) == 1
