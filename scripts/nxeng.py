#!/usr/bin/env python3
"""nxeng — unified AI engineering harness: predict impact, run all gates, verify games, block regressions.

One entry point that turns nx2ohos's engineering rules into executable, machine-readable commands:

    python scripts/nxeng.py predict [--files F... | --game ID] [--json]
    python scripts/nxeng.py check   [--changed | --all] [--fast] [--build] [--json] [--out FILE]
    python scripts/nxeng.py game    <id|name> [--exefs DIR] [--json]
    python scripts/nxeng.py matrix  [--console s1|s2] [--tier ...] [--testable] [--json]
    python scripts/nxeng.py regress [--suite dual-arch|all|changed] [--game ID...] [--dry-run] [--json]
    python scripts/nxeng.py baseline <verify-report.json> [--out DIR]
    python scripts/nxeng.py install-hooks [--uninstall]

Exit codes: 0 = pass / ok, 1 = gate failed / regression / blocked, 2 = bad usage.
"""

from __future__ import annotations

import argparse
import json
import os
import py_compile
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import game_matrix  # noqa: E402
import nxautoplay  # noqa: E402
import nxctl  # noqa: E402
import nxguards  # noqa: E402
import nxvision  # noqa: E402
import shader_loop  # noqa: E402

REPO = HERE.parent
NESTED = REPO / "nx2ohos" / "nxnative"
BASELINES_DIR = HERE / "baselines"
ROUTES_DIR = HERE / "routes"
GATES_OUT_DIR = REPO / ".tmp" / "gates"

# Coverage-gated scripts in .github/workflows/unit-tests.yml.
SCRIPTS_COVERED = (
    "nxctl.py",
    "nxreport.py",
    "survey_game.py",
    "verify_ledger.py",
    "nxguards.py",
    "game_matrix.py",
    "nxeng.py",
    "nxvision.py",
    "nxautoplay.py",
    "shader_loop.py",
)

HOOK_MARKER = "# managed-by: scripts/nxeng.py"


# ── git diff / change discovery ─────────────────────────────────────────────────────────────────

def _git_changed(repo: Path) -> list[str]:
    """Return uncommitted + untracked relative paths inside one git repo."""
    try:
        p = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain"],
            capture_output=True, text=True, timeout=20, encoding="utf-8", errors="replace",
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if p.returncode != 0:
        return []
    out: list[str] = []
    for raw in p.stdout.splitlines():
        if len(raw) < 4:
            continue
        path = raw[3:].strip()
        if " -> " in path:
            path = path.split(" -> ", 1)[1].strip()
        path = path.strip('"')
        if path:
            out.append(path.replace("\\", "/"))
    return out


def collect_changed_files(repo: Path = REPO, nested: Path = NESTED) -> list[str]:
    """Changed paths across both outer monorepo and nested nxnative submodule."""
    paths: list[str] = []
    for p in _git_changed(repo):
        if p == "nx2ohos/nxnative":
            continue
        paths.append(p)
    for p in _git_changed(nested):
        paths.append(f"nx2ohos/nxnative/{p}")
    return sorted(set(paths))


# ── change impact prediction ────────────────────────────────────────────────────────────────────

def _available_baselines(repo: Path) -> list[dict]:
    bdir = repo / "scripts" / "baselines"
    out: list[dict] = []
    if not bdir.is_dir():
        return out
    for p in sorted(bdir.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("title"):
            out.append(data)
    return out


def _pick_dual_arch_games(repo: Path) -> list[str]:
    """Select representative Switch 1 + Switch 2 games from committed baselines."""
    baselines = _available_baselines(repo)
    s1 = [b["title"] for b in baselines if b.get("console") == "Switch 1"]
    s2 = [b["title"] for b in baselines if b.get("console") == "Switch 2"]
    picked: list[str] = []
    if s1:
        picked.append(s1[0])
    if s2:
        picked.append(s2[0])
    return picked


def predict_impact(files: list[str], repo: Path = REPO) -> dict:
    """Predict risk domains, required gates, constraints, and device regression games from file paths."""
    norm_files = [re.sub(r"^(?:\./)+", "", f.replace("\\", "/")) for f in files]
    domains: set[str] = set()
    affected_games: set[str] = set()

    for f in norm_files:
        # Strip submodule prefix so rules work regardless of whether caller passed dm/... or nx2ohos/nxnative/dm/...
        sub = f[len("nx2ohos/nxnative/"):] if f.startswith("nx2ohos/nxnative/") else f
        if sub.startswith("dm/compat/") or sub == "dm/host/crash.c":
            domains.add("compat_fault_path")
        if sub.startswith("dm/host/"):
            domains.add("host_shared")
        if sub.startswith("dm/gfx/") or sub == "dm/ohos/gfx_vk_present_ohos.c":
            domains.add("gfx_vulkan")
        if sub == "dm/ohos/napi_bridge.c" or sub.startswith("dm/ohos/hap/"):
            domains.add("napi_arkts")
        if sub.startswith("dm/ohos/") and sub.endswith(".c"):
            domains.add("ohos_native")
        if (sub.startswith("dm/ohos/") or sub.startswith("dm/tools/")) and sub.endswith(".py"):
            domains.add("ohos_tools")
        if sub.startswith("dm/ohos/patches/"):
            domains.add("patch_queue")
        m_game = re.match(r"^dm/games/([0-9A-Fa-f]{16})/", sub)
        if m_game:
            domains.add("game_profile")
            affected_games.add(m_game.group(1).upper())
        elif sub == "dm/games/game.py":
            domains.add("game_profile")
        if f.startswith("scripts/"):
            domains.add("scripts_harness")
        if f.startswith("ohos-port/"):
            domains.add("ohos_probe")
        if f.startswith("nx2ohos/porter/"):
            domains.add("porter")
        if f.startswith(".github/workflows/"):
            domains.add("ci_config")

    gates: list[str] = ["guards", "py_syntax"]
    constraints: list[str] = []
    need_host_build = False
    need_dual_arch = False

    if domains & {"compat_fault_path"}:
        gates.append("host_c_tests")
        constraints.append(
            "Signal-safety contract (AGENTS.md 6.2): fault-path code in darwin_compat.c / crash.c must use async-signal-safe syscalls only (no malloc/fopen/dladdr/unshimmed stderr)."
        )
        need_host_build = True
    if domains & {"host_shared", "gfx_vulkan"}:
        gates.extend(["patch_guard", "profile_parity", "host_c_tests"])
        need_host_build = True
        need_dual_arch = True
        constraints.append(
            "Dual-arch rule (AGENTS.md 6.2): shared host/gfx edits serve both Switch 1 and Switch 2 — verify S1 & S2 memory math and run at least 1 S1 + 1 S2 game on device."
        )
        constraints.append(
            "Patch queue discipline: if an upstream-shared file changed, run export_ohos_patches.py and verify test_ohos_patches.py."
        )
    if domains & {"ohos_native", "napi_arkts"}:
        need_host_build = True
        constraints.append(
            "NAPI/ArkTS contract: rebuild libdmhost.so before packing HAP, keep napi_bridge.c exports in sync with ArkTS calls, and never introduce setTimeout(..., 0)."
        )
    if domains & {"patch_queue"}:
        gates.append("patch_guard")
    if domains & {"game_profile"}:
        gates.extend(["profile_parity", "host_c_tests"])
        constraints.append(
            "Runtime profile parity (P4.1): confirm test_game_profile.py passes and OHOS memory reservation stays valid."
        )
    if domains & {"ohos_tools", "ci_config"}:
        gates.extend(["patch_guard", "ohos_tests"])
        constraints.append(
            "OHOS tools coverage gate (>=90%): update dm/ohos/tests/ whenever editing owned scripts."
        )
    if domains & {"scripts_harness", "ci_config"}:
        gates.append("scripts_tests")
        constraints.append(
            "Scripts coverage gate (100%): every new branch in scripts/*.py must have unit tests and a negative control."
        )
    if domains & {"ohos_probe"}:
        gates.extend(["t0_tests", "host_c_tests"])
    if domains & {"porter", "ci_config"}:
        gates.append("porter_tests")
        constraints.append("Porter pipeline must ship runtime libdmhost.so + external .nxpk (never --data split HAP).")

    # Deduplicate while preserving order.
    dedup_gates = list(dict.fromkeys(gates))
    device_games = sorted(affected_games)
    if need_dual_arch:
        for tid in _pick_dual_arch_games(repo):
            if tid not in device_games:
                device_games.append(tid)

    if "compat_fault_path" in domains or ("host_shared" in domains and "gfx_vulkan" in domains):
        risk = "CRITICAL"
    elif domains & {"host_shared", "gfx_vulkan", "napi_arkts", "ohos_native"}:
        risk = "HIGH"
    elif domains & {"game_profile", "ohos_tools", "scripts_harness", "patch_queue", "porter", "ci_config"}:
        risk = "MEDIUM"
    else:
        risk = "LOW"

    return {
        "files_analyzed": len(norm_files),
        "files": norm_files,
        "domains": sorted(domains),
        "risk_level": risk,
        "required_gates": dedup_gates,
        "need_host_build": need_host_build,
        "need_dual_arch_device": need_dual_arch,
        "affected_games": sorted(affected_games),
        "recommended_device_games": device_games,
        "constraints": constraints,
        "next_command": (
            "python scripts/nxeng.py check --changed"
            + (" --build" if need_host_build else "")
        ),
    }


# ── unified offline gate runner ─────────────────────────────────────────────────────────────────

def _run_py_syntax(repo: Path, nested: Path) -> dict:
    t0 = time.monotonic()
    targets: list[Path] = []
    for base in (repo / "scripts", repo / "nx2ohos" / "porter", nested / "dm" / "ohos", nested / "dm" / "tools"):
        if base.is_dir():
            targets.extend(sorted(base.glob("*.py")))
    errors: list[str] = []
    for f in targets:
        try:
            py_compile.compile(str(f), doraise=True)
        except py_compile.PyCompileError as e:
            errors.append(f"{f}: {e.msg}")
    return {
        "name": "py_syntax",
        "status": "pass" if not errors else "fail",
        "duration_s": round(time.monotonic() - t0, 2),
        "scope": f"{len(targets)} Python file(s) compiled",
        "detail": errors[:5],
        "fix": "Fix syntax error(s) listed above." if errors else "",
    }


def _run_subprocess_gate(name: str, cmd: list[str], cwd: Path, fix: str, scope_re: str | None = None) -> dict:
    t0 = time.monotonic()
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    p = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    dt = round(time.monotonic() - t0, 2)
    combined = ((p.stdout or "") + "\n" + (p.stderr or "")).strip()
    lines = [ln for ln in combined.splitlines() if ln.strip()]
    scope = lines[-1] if lines else f"exit {p.returncode}"
    if scope_re:
        m = re.search(scope_re, combined)
        if m:
            scope = m.group(0).strip()
    return {
        "name": name,
        "status": "pass" if p.returncode == 0 else "fail",
        "duration_s": dt,
        "scope": scope,
        "detail": [] if p.returncode == 0 else lines[-10:],
        "fix": "" if p.returncode == 0 else fix,
    }


def run_checks(
    *,
    mode: str = "changed",
    fast: bool = False,
    build: bool = False,
    files: list[str] | None = None,
    repo: Path = REPO,
    nested: Path = NESTED,
) -> dict:
    """Run offline engineering gates and return a sealed summary with denominators."""
    changed = files if files is not None else collect_changed_files(repo, nested)
    impact = predict_impact(changed, repo=repo)
    if mode == "all":
        want = [
            "guards", "py_syntax", "patch_guard", "profile_parity",
            "host_c_tests", "porter_tests", "scripts_tests", "ohos_tests", "t0_tests",
        ]
    else:
        want = list(impact["required_gates"])
        if not changed:
            want = ["guards", "py_syntax", "profile_parity"]
    if build and "host_build" not in want:
        want.append("host_build")

    results: list[dict] = []
    for gate in want:
        if gate == "guards":
            t0 = time.monotonic()
            g = nxguards.run_all(repo=repo, nested=nested)
            fails = [
                f"{item['name']}: {v}"
                for item in g["guards"]
                for v in item["violations"]
            ]
            results.append({
                "name": "guards",
                "status": "pass" if g["ok"] else "fail",
                "duration_s": round(time.monotonic() - t0, 2),
                "scope": f"{g['passed']}/{g['checked']} invariant guards passed",
                "detail": fails,
                "fix": "" if g["ok"] else "Run `python scripts/nxguards.py` for full violation list.",
            })
        elif gate == "py_syntax":
            results.append(_run_py_syntax(repo, nested))
        elif gate == "patch_guard":
            # Verify upstream/main exists in nested repo before invoking test_ohos_patches.py.
            has_ref = subprocess.run(
                ["git", "-C", str(nested), "rev-parse", "--verify", "--quiet", "upstream/main"],
                capture_output=True,
            ).returncode == 0
            if not has_ref:
                results.append({
                    "name": "patch_guard",
                    "status": "skipped",
                    "duration_s": 0.0,
                    "scope": "upstream/main ref not present locally (CI passes --upstream-dir)",
                    "detail": [],
                    "fix": "",
                })
            else:
                results.append(_run_subprocess_gate(
                    "patch_guard",
                    [sys.executable, str(nested / "dm" / "tools" / "test_ohos_patches.py")],
                    cwd=nested,
                    fix="Run `python dm/tools/export_ohos_patches.py` in nx2ohos/nxnative and re-run patch guard.",
                    scope_re=r"guard:.*",
                ))
        elif gate == "profile_parity":
            results.append(_run_subprocess_gate(
                "profile_parity",
                [sys.executable, str(nested / "dm" / "tools" / "test_game_profile.py")],
                cwd=nested,
                fix="Fix runtime profile mismatch reported by dm/tools/test_game_profile.py.",
                scope_re=r"guard:.*",
            ))
        elif gate == "scripts_tests":
            if fast:
                results.append({"name": "scripts_tests", "status": "skipped", "duration_s": 0.0,
                                "scope": "skipped (--fast)", "detail": [], "fix": ""})
            else:
                include = ",".join(SCRIPTS_COVERED)
                cov_run = _run_subprocess_gate(
                    "scripts_tests",
                    [sys.executable, "-m", "coverage", "run", f"--include={include}",
                     "-m", "pytest", "tests", "-q"],
                    cwd=repo / "scripts",
                    fix="Fix failing tests in scripts/tests/.",
                    scope_re=r"\d+\s+passed.*",
                )
                if cov_run["status"] == "pass":
                    cov_rep = _run_subprocess_gate(
                        "scripts_tests",
                        [sys.executable, "-m", "coverage", "report", "--fail-under=100", "-m"],
                        cwd=repo / "scripts",
                        fix="Reach 100% statement coverage across scripts/*.py.",
                        scope_re=r"TOTAL\s+\d+\s+\d+\s+\d+%",
                    )
                    cov_rep["duration_s"] = round(cov_run["duration_s"] + cov_rep["duration_s"], 2)
                    cov_rep["scope"] = f"{cov_run['scope']} | {cov_rep['scope']} ({len(SCRIPTS_COVERED)} scripts)"
                    results.append(cov_rep)
                else:
                    results.append(cov_run)
        elif gate == "ohos_tests":
            if fast:
                results.append({"name": "ohos_tests", "status": "skipped", "duration_s": 0.0,
                                "scope": "skipped (--fast)", "detail": [], "fix": ""})
            else:
                results.append(_run_subprocess_gate(
                    "ohos_tests",
                    [sys.executable, str(nested / "dm" / "ohos" / "tests" / "run_tests.py")],
                    cwd=nested,
                    fix="Fix failing tests or coverage drop (<90%) in dm/ohos/tests/.",
                    scope_re=r"TOTAL\s+\d+\s+\d+\s+[\d.]+%",
                ))
        elif gate == "t0_tests":
            if fast:
                results.append({"name": "t0_tests", "status": "skipped", "duration_s": 0.0,
                                "scope": "skipped (--fast)", "detail": [], "fix": ""})
            else:
                results.append(_run_subprocess_gate(
                    "t0_tests",
                    [sys.executable, str(repo / "ohos-port" / "tools" / "verify" / "run_unit_tests.py")],
                    cwd=repo / "ohos-port",
                    fix="Fix failing ohos-port T0 unit tests.",
                ))
        elif gate == "host_c_tests":
            results.append(_run_subprocess_gate(
                "host_c_tests",
                [sys.executable, str(repo / "ohos-port" / "host_tests" / "run_host_c_tests.py")],
                cwd=repo,
                fix="Fix failing C host/compat unit tests in ohos-port/host_tests/.",
                scope_re=r"host_c_tests:.*",
            ))
        elif gate == "porter_tests":
            if fast:
                results.append({"name": "porter_tests", "status": "skipped", "duration_s": 0.0,
                                "scope": "skipped (--fast)", "detail": [], "fix": ""})
            else:
                results.append(_run_subprocess_gate(
                    "porter_tests",
                    [sys.executable, "-m", "pytest", "porter/tests", "-q"],
                    cwd=repo / "nx2ohos",
                    fix="Fix failing porter unit tests in nx2ohos/porter/tests/.",
                    scope_re=r"\d+\s+passed.*",
                ))
        elif gate == "host_build":
            results.append(_run_subprocess_gate(
                "host_build",
                [sys.executable, str(nested / "dm" / "ohos" / "build_ohos.py"), "--lib"],
                cwd=nested,
                fix="Fix C compile/link errors in dm/ohos/build_ohos.py --lib.",
                scope_re=r"compiled\s+\d+.*",
            ))

    failed = [r for r in results if r["status"] == "fail"]
    passed = [r for r in results if r["status"] == "pass"]
    skipped = [r for r in results if r["status"] == "skipped"]
    report = {
        "format": "nxohos.gate.v1",
        "when": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "mode": mode,
        "fast": fast,
        "ok": not failed,
        "counts": {"passed": len(passed), "failed": len(failed), "skipped": len(skipped)},
        "impact": impact,
        "gates": results,
        "build": nxctl.build_fingerprint(),
    }
    nxctl.seal_report(report)
    return report


# ── regression suite runner ─────────────────────────────────────────────────────────────────────

def plan_regression(
    *,
    suite: str = "dual-arch",
    games: list[str] | None = None,
    seconds: int = 90,
    repo: Path = REPO,
    nested: Path = NESTED,
) -> dict:
    """Resolve the ordered list of games, routes, and baselines for a device regression run."""
    baselines_by_id = {b["title"].upper(): b for b in _available_baselines(repo)}
    chosen: list[str] = []

    if games:
        for g in games:
            chosen.append(game_matrix.resolve_profile_id(g, nested=nested))
    elif suite == "dual-arch":
        chosen = _pick_dual_arch_games(repo)
    elif suite == "all":
        chosen = sorted(baselines_by_id.keys())
    elif suite == "changed":
        impact = predict_impact(collect_changed_files(repo, nested), repo=repo)
        chosen = list(impact["recommended_device_games"])

    items: list[dict] = []
    for tid in dict.fromkeys(chosen):
        base = baselines_by_id.get(tid)
        route = repo / "scripts" / "routes" / f"{tid}.json"
        cmd = [sys.executable, "scripts/nxctl.py", "verify", tid, "--seconds", str(seconds)]
        if route.is_file():
            cmd.extend(["--route", "auto"])
        else:
            cmd.append("--navigate")
        items.append({
            "title": tid,
            "name": (base or {}).get("name") or tid,
            "console": "Switch 2" if tid.startswith("0400") else "Switch 1",
            "has_route": route.is_file(),
            "has_baseline": base is not None,
            "baseline_path": str(repo / "scripts" / "baselines" / f"{tid}.json") if base else None,
            "cmd": cmd,
        })

    consoles = {it["console"] for it in items}
    warnings: list[str] = []
    if suite == "dual-arch" and consoles != {"Switch 1", "Switch 2"}:
        warnings.append(f"dual-arch suite needs both Switch 1 and Switch 2 baselines; currently covers: {sorted(consoles)}")

    return {
        "suite": suite,
        "count": len(items),
        "consoles": sorted(consoles),
        "warnings": warnings,
        "games": items,
    }


def run_regression(
    plan: dict,
    *,
    dry_run: bool = False,
    repo: Path = REPO,
    runner=None,
) -> dict:
    """Execute a planned regression suite against device reports and compare against baselines."""
    if dry_run:
        return {"status": "dry_run", "plan": plan, "results": []}

    run_fn = runner or subprocess.run
    out_dir = repo / ".tmp" / "verify"
    out_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []
    any_fail = False

    for idx, item in enumerate(plan["games"], start=1):
        tid = item["title"]
        rep_path = out_dir / f"{tid}-regress-{time.strftime('%Y%m%d-%H%M%S')}-{idx}.json"
        if rep_path.exists():
            rep_path.unlink()
        cmd = [*item["cmd"], "--out", str(rep_path)]
        p = run_fn(cmd, cwd=str(repo), capture_output=True, text=True, encoding="utf-8", errors="replace")
        if not rep_path.is_file():
            any_fail = True
            results.append({
                "title": tid,
                "name": item["name"],
                "status": "error",
                "exit_code": p.returncode,
                "regressions": [f"nxctl verify produced no report (exit {p.returncode})"],
            })
            continue
        report = json.loads(rep_path.read_text(encoding="utf-8"))
        if item["has_baseline"] and item["baseline_path"]:
            baseline = json.loads(Path(item["baseline_path"]).read_text(encoding="utf-8"))
            cmp = game_matrix.compare_baseline(report, baseline)
            cmp["report"] = str(rep_path)
            if cmp["status"] != "pass":
                any_fail = True
            results.append(cmp)
        else:
            ok = report.get("verdict") == "played" and not (report.get("route") or {}).get("error")
            if not ok:
                any_fail = True
            results.append({
                "title": tid,
                "name": item["name"],
                "status": "pass" if ok else "regression",
                "verdict": report.get("verdict"),
                "regressions": [] if ok else [f"verdict={report.get('verdict')} (no baseline file)"],
                "report": str(rep_path),
            })

    return {
        "status": "regression" if any_fail else "pass",
        "suite": plan["suite"],
        "tested": len(results),
        "results": results,
    }


# ── git hook installer ──────────────────────────────────────────────────────────────────────────

def install_hooks(repo: Path = REPO, uninstall: bool = False) -> tuple[bool, str]:
    """Install or remove a pre-push hook running `nxeng check --changed --fast`."""
    hooks_dir = repo / ".git" / "hooks"
    if not hooks_dir.is_dir():
        return False, f"no git hooks directory at {hooks_dir}"
    hook = hooks_dir / "pre-push"
    if uninstall:
        if hook.is_file() and HOOK_MARKER in hook.read_text(encoding="utf-8", errors="replace"):
            hook.unlink()
            return True, f"removed {hook}"
        return True, f"no nxeng-managed hook at {hook}"
    script = (
        "#!/bin/sh\n"
        f"{HOOK_MARKER}\n"
        "PYTHONUTF8=1 python scripts/nxeng.py check --changed --fast\n"
    )
    hook.write_text(script, encoding="utf-8", newline="\n")
    try:
        hook.chmod(0o755)
    except OSError:  # pragma: no cover - Windows permissions
        pass
    return True, f"installed pre-push hook at {hook}"


# ── human formatting & CLI ──────────────────────────────────────────────────────────────────────

def format_impact(imp: dict) -> str:
    lines = [
        f"risk     {imp['risk_level']} ({imp['files_analyzed']} file(s) analyzed)",
        f"domains  {', '.join(imp['domains']) if imp['domains'] else 'none'}",
        f"gates    {', '.join(imp['required_gates'])}",
        f"build    {'required (build_ohos.py --lib)' if imp['need_host_build'] else 'not required'}",
        f"device   {'dual-arch S1+S2 required: ' + ', '.join(imp['recommended_device_games']) if imp['need_dual_arch_device'] else ('recommended: ' + ', '.join(imp['recommended_device_games']) if imp['recommended_device_games'] else 'offline only')}",
    ]
    for c in imp["constraints"]:
        lines.append(f"  rule: {c}")
    lines.append(f"next     {imp['next_command']}")
    return "\n".join(lines)


def format_check(rep: dict) -> str:
    lines = [f"nxeng check (mode={rep['mode']}, fast={rep['fast']})"]
    for g in rep["gates"]:
        tag = g["status"].upper()
        lines.append(f"  [{tag:<7}] {g['name']:<16} {g['duration_s']:>5.2f}s  {g['scope']}")
        for d in g["detail"]:
            lines.append(f"            {d}")
        if g["fix"]:
            lines.append(f"            fix: {g['fix']}")
    c = rep["counts"]
    lines.append(
        f"\nsummary: {c['passed']} passed, {c['failed']} failed, {c['skipped']} skipped  "
        f"(seal {rep['report_sha256'][:16]}...)"
    )
    if rep["impact"]["need_dual_arch_device"]:
        lines.append(
            "device:  shared host/gfx changed -> run dual-arch regression: "
            "python scripts/nxeng.py regress --suite dual-arch"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="nxeng", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    pp = sub.add_parser("predict", help="predict impact of changed files or readiness of one game")
    pp.add_argument("--files", nargs="*", default=None, help="explicit file list (default: git working tree)")
    pp.add_argument("--game", default=None, help="predict a specific game by Title ID or name")
    pp.add_argument("--exefs", type=Path, default=None, help="optional ExeFS folder (with --game)")
    pp.add_argument("--json", action="store_true")

    pc = sub.add_parser("check", help="run offline gates and write a sealed evidence report")
    grp = pc.add_mutually_exclusive_group()
    grp.add_argument("--changed", action="store_true", help="only gates required by current diff (default)")
    grp.add_argument("--all", action="store_true", help="run every offline gate")
    pc.add_argument("--fast", action="store_true", help="skip slow test suites (guards + parity + syntax + patch)")
    pc.add_argument("--build", action="store_true", help="also cross-compile runtime libdmhost.so")
    pc.add_argument("--out", type=Path, default=None, help="write sealed JSON report to this path")
    pc.add_argument("--json", action="store_true")

    pg = sub.add_parser("game", help="inspect predictability and testability for one game")
    pg.add_argument("target")
    pg.add_argument("--exefs", type=Path, default=None)
    pg.add_argument("--json", action="store_true")

    pm = sub.add_parser("matrix", help="inspect predictability across all ~490 profiles")
    pm.add_argument("--console", choices=("s1", "s2"), default=None)
    pm.add_argument("--tier", choices=("verified", "testable", "ready_to_port", "risk_flagged", "blocked"), default=None)
    pm.add_argument("--testable", action="store_true")
    pm.add_argument("--json", action="store_true")

    pr = sub.add_parser("regress", help="run device regression suite against committed baselines")
    pr.add_argument("--suite", choices=("dual-arch", "all", "changed"), default="dual-arch")
    pr.add_argument("--game", action="append", default=None, help="explicit game(s) to regress")
    pr.add_argument("--seconds", type=int, default=90)
    pr.add_argument("--dry-run", action="store_true")
    pr.add_argument("--json", action="store_true")

    pb = sub.add_parser("baseline", help="promote a sealed passing verify report into scripts/baselines/")
    pb.add_argument("report", type=Path)
    pb.add_argument("--out", type=Path, default=BASELINES_DIR)

    ph = sub.add_parser("install-hooks", help="install or remove pre-push engineering gate hook")
    ph.add_argument("--uninstall", action="store_true")

    pa = sub.add_parser("autoplay", help="game-agnostic AutoPlay explorer -> scripts/routes/<tid>.json")
    pa.add_argument("rest", nargs=argparse.REMAINDER)

    ps = sub.add_parser("shaders", help="missing shader closed loop (inspect / pull / rebuild)")
    ps.add_argument("rest", nargs=argparse.REMAINDER)

    pv = sub.add_parser("vision", help="visual semantic check & [RED] severity classifier")
    pv.add_argument("rest", nargs=argparse.REMAINDER)

    args = ap.parse_args(argv)

    if args.cmd == "predict":
        if args.game:
            try:
                tid = game_matrix.resolve_profile_id(args.game)
                res = game_matrix.predict_game(tid, exefs=args.exefs)
            except (ValueError, FileNotFoundError) as e:
                print(f"error: {e}", file=sys.stderr)
                return 2
            print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else game_matrix.format_game(res))
            return 1 if res["readiness_tier"] == "blocked" else 0
        files = args.files if args.files is not None else collect_changed_files()
        imp = predict_impact(files)
        print(json.dumps(imp, ensure_ascii=False, indent=2) if args.json else format_impact(imp))
        return 0

    if args.cmd == "check":
        mode = "all" if args.all else "changed"
        rep = run_checks(mode=mode, fast=args.fast, build=args.build)
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(rep, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(rep, ensure_ascii=False, indent=2) if args.json else format_check(rep))
        return 0 if rep["ok"] else 1

    if args.cmd == "game":
        try:
            tid = game_matrix.resolve_profile_id(args.target)
            res = game_matrix.predict_game(tid, exefs=args.exefs)
        except (ValueError, FileNotFoundError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else game_matrix.format_game(res))
        return 1 if res["readiness_tier"] == "blocked" else 0

    if args.cmd == "matrix":
        m = game_matrix.build_matrix(console=args.console, tier=args.tier, only_testable=args.testable)
        print(json.dumps(m, ensure_ascii=False, indent=2) if args.json else game_matrix.format_matrix(m))
        return 0

    if args.cmd == "regress":
        try:
            plan = plan_regression(suite=args.suite, games=args.game, seconds=args.seconds)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        if not plan["games"]:
            print("no games selected for regression (add scripts/baselines/<tid>.json or pass --game)", file=sys.stderr)
            return 2
        res = run_regression(plan, dry_run=args.dry_run)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif args.dry_run:
            print(f"regression plan ({plan['suite']}, {plan['count']} game(s), consoles={', '.join(plan['consoles'])})")
            for w in plan["warnings"]:
                print(f"  warn: {w}")
            for it in plan["games"]:
                print(f"  [{it['console']:<8}] {it['title']} ({it['name']})  route={'yes' if it['has_route'] else 'no'}  baseline={'yes' if it['has_baseline'] else 'no'}")
                print(f"             cmd: {' '.join(it['cmd'])}")
        else:
            print(f"regression {res['status'].upper()} ({res['tested']} game(s))")
            for r in res["results"]:
                print(f"  [{r['status'].upper():<10}] {r['title']} ({r['name']})")
                for reg in r.get("regressions") or []:
                    print(f"               REGRESSION: {reg}")
        return 0 if res["status"] in ("pass", "dry_run") else 1

    if args.cmd == "baseline":
        try:
            out = game_matrix.promote_baseline(args.report, out_dir=args.out)
        except (OSError, ValueError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        print(f"promoted baseline -> {out}")
        return 0

    if args.cmd == "autoplay":
        return nxautoplay.main(args.rest)
    if args.cmd == "shaders":
        return shader_loop.main(args.rest)
    if args.cmd == "vision":
        return nxvision.main(args.rest)

    ok, msg = install_hooks(uninstall=args.uninstall)
    print(msg)
    return 0 if ok else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
