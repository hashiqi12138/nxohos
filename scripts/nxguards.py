#!/usr/bin/env python3
"""nxguards — offline invariant guards that turn AGENTS.md rules into machine gates.

Every check here encodes a real production failure or architectural contract of nx2ohos:

  signal_safety       fault-path functions in dm/compat/darwin_compat.c and the OHOS crash shim
                      in dm/host/crash.c must not call async-signal-unsafe APIs (malloc/fopen/dladdr/
                      unshimmed stderr). Prevents silent truncated crash reports.
  dual_arch_memory    dm/host/dm.h must keep Switch 1 vs Switch 2 separation under DM_OHOS and
                      key_idx[5]; every game profile in dm/games/ is simulated under OHOS rules so
                      S1 keeps >= 64 GiB alias and S2 stays below the phone VA ceiling.
  napi_contract       every dmhost.<fn>(...) call in ArkTS must exist in dm/ohos/napi_bridge.c's
                      exported table.
  arkts_watchdog      forbids new setTimeout(..., 0) yields in ArkTS (does not yield against
                      THREAD_BLOCK_3S/6S); existing debt is tracked explicitly and cannot grow.
  routes_and_specs    validates every scripts/routes/*.json and scripts/baselines/*.json schema.
  upstream_and_policy validates ci-ohos.yml UPSTREAM_REF (40-hex), checks git-tracked files for
                      compliance red-line binaries/keys, and guards dm/ohos/patches/ hygiene.

    python scripts/nxguards.py               run all guards (exit 0 pass, 1 fail)
    python scripts/nxguards.py --only NAME   run one or more named guards
    python scripts/nxguards.py --json        machine-readable report with denominators (scope)
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import nxctl  # noqa: E402

REPO = HERE.parent
NESTED = REPO / "nx2ohos" / "nxnative"
DM = NESTED / "dm"

# Async-signal-unsafe calls forbidden inside functions marked "fault path".
UNSAFE_SIGNAL_CALLS = (
    "fopen", "fdopen", "fclose", "fgets", "fread", "fwrite", "fprintf", "printf", "puts", "fputs",
    "malloc", "calloc", "realloc", "free", "strdup",
    "dladdr", "dlopen", "dlsym", "getenv", "pthread_mutex_lock", "syslog",
)
UNSAFE_CALL_RE = re.compile(r"\b(" + "|".join(UNSAFE_SIGNAL_CALLS) + r")\s*\(")

# OHOS memory constants (matched against dm/host/dm.h).
SWITCH_ALIAS = 0x1000000000       # 64 GiB
SWITCH2_ALIAS = 0x2000000000      # 128 GiB
S2_VA_HARD_CEILING = SWITCH2_ALIAS
S2_VA_WARN_THRESHOLD = 32 * (1 << 30)

# Existing ArkTS watchdog debt (ratchet: existing site tracked explicitly; zero new sites allowed).
KNOWN_WATCHDOG_DEBT = {
    ("dm/ohos/hap/entry/src/main/ets/pages/GameLibrary.ets", "setTimeout(step, 0)"),
}

# Compliance red line: game dumps, decrypted modules, keys and .nxpk packs must never be git-tracked.
FORBIDDEN_TRACKED_RE = re.compile(
    r"(?i)(?:^|/)(?:prod\.keys|title\.keys)$|\.(?:nsp|xci|nso|nro|nxpk|nxsave)$"
)

# Patch queue hygiene: allowed portability/OHOS markers in added lines, and patch-count ratchet.
PATCH_MARKER_RE = re.compile(
    r"OHOS|DM_OHOS|__APPLE__|__linux__|DM_ASM_|DM_UC_|dm_tsd_|dm_fd_path|DM_SECTION|DM_TARGET"
)
PATCH_COUNT_CEILING = 27

TITLE_ID_RE = re.compile(r"^[0-9A-Fa-f]{16}$")


# ── C / TS lexical helpers ──────────────────────────────────────────────────────────────────────

def strip_c_comments_and_strings(text: str) -> str:
    """Replace comments and string/char literals with spaces, preserving line numbers."""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if c == "/" and nxt == "/":
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
        elif c == "/" and nxt == "*":
            out.append("  ")
            i += 2
            while i < n and not (text[i] == "*" and i + 1 < n and text[i + 1] == "/"):
                out.append("\n" if text[i] == "\n" else " ")
                i += 1
            if i < n:
                out.append("  ")
                i += 2
        elif c in ('"', "'"):
            q = c
            out.append(" ")
            i += 1
            while i < n and text[i] != q:
                if text[i] == "\\" and i + 1 < n:
                    out.append("  ")
                    i += 2
                else:
                    out.append("\n" if text[i] == "\n" else " ")
                    i += 1
            if i < n:
                out.append(" ")
                i += 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


def extract_c_function_body(lines: list[str], start_idx: int) -> tuple[str, int, int] | None:
    """From a line index near a function header, return (name, start_line_1based, end_line_1based)."""
    text = "\n".join(lines[start_idx:])
    clean = strip_c_comments_and_strings(text)
    m = re.search(r"\b([A-Za-z_]\w*)\s*\([^;{}]*\)\s*\{", clean)
    if not m:
        return None
    name = m.group(1)
    brace_pos = m.end() - 1
    depth = 0
    end_pos = brace_pos
    for pos in range(brace_pos, len(clean)):
        ch = clean[pos]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end_pos = pos
                break
    start_line = start_idx + clean[:brace_pos].count("\n") + 1
    end_line = start_idx + clean[:end_pos].count("\n") + 1
    return name, start_line, end_line


# ── Guard 1: signal safety ──────────────────────────────────────────────────────────────────────

def check_signal_safety(nested: Path = NESTED) -> dict:
    """Enforce the async-signal-safety contract on dm/compat/darwin_compat.c and dm/host/crash.c."""
    compat = nested / "dm" / "compat" / "darwin_compat.c"
    crash = nested / "dm" / "host" / "crash.c"
    violations: list[str] = []
    checked_funcs: list[str] = []

    if not compat.is_file():
        return _result("signal_safety", False, "0 files checked", [f"missing {compat}"])
    compat_lines = compat.read_text(encoding="utf-8", errors="replace").splitlines()
    for idx, line in enumerate(compat_lines):
        if not re.match(r"^\s*//.*\bfault path\b", line, re.I):
            continue
        # Look ahead past contiguous comment lines to the annotated function definition.
        j = idx + 1
        while j < len(compat_lines) and compat_lines[j].lstrip().startswith("//"):
            j += 1
        if j >= len(compat_lines) or not compat_lines[j].strip():
            continue
        body_info = extract_c_function_body(compat_lines, j)
        if not body_info:
            continue
        fname, sline, eline = body_info
        if fname in checked_funcs:
            continue
        checked_funcs.append(fname)
        body_clean = strip_c_comments_and_strings("\n".join(compat_lines[sline - 1:eline]))
        for off, bline in enumerate(body_clean.splitlines(), start=sline):
            for m in UNSAFE_CALL_RE.finditer(bline):
                violations.append(
                    f"dm/compat/darwin_compat.c:{off} ({fname}): async-signal-unsafe call '{m.group(1)}()' in fault path"
                )
    if not checked_funcs:
        violations.append("dm/compat/darwin_compat.c: no 'fault path' annotated functions found")

    shimmed_ok = 0
    if not crash.is_file():
        violations.append(f"missing {crash}")
    else:
        crash_text = crash.read_text(encoding="utf-8", errors="replace")
        # Under DM_OHOS, crash.c sets `#define stderr ((FILE*)0)`. Every stdio call in crash.c
        # passing `stderr` MUST have a `#define <fn>(...)` shim in the DM_OHOS block.
        ohos_block_m = re.search(
            r"#if\s+defined\(DM_OHOS\)(.*?)#define\s+stderr\s+\(\(FILE\s*\*\)\s*0\)",
            crash_text,
            re.S,
        )
        if not ohos_block_m:
            violations.append("dm/host/crash.c: missing DM_OHOS stderr shim block before '#define stderr ((FILE*)0)'")
        else:
            shim_defs = set(re.findall(r"#define\s+(\w+)\s*\(", ohos_block_m.group(1)))
            clean_crash = strip_c_comments_and_strings(crash_text)
            stderr_funcs = set(re.findall(r"\b(fprintf|vfprintf|fputs|fputc|fwrite|fflush)\s*\([^;\n]*\bstderr\b", clean_crash))
            for fn in sorted(stderr_funcs):
                shimmed_ok += 1
                if fn not in shim_defs:
                    violations.append(
                        f"dm/host/crash.c: '{fn}(..., stderr)' is used while stderr is ((FILE*)0), "
                        f"but no '#define {fn}(...)' shim exists in the DM_OHOS block"
                    )
        if not re.search(r"#define\s+CRASH_HOST_MODULES\b", crash_text):
            violations.append(
                "dm/host/crash.c: missing CRASH_HOST_MODULES table (OHOS crash_off must not fall back to dladdr)"
            )

    scope = f"{len(checked_funcs)} fault-path fn(s) in darwin_compat.c + {shimmed_ok} stderr shim(s) in crash.c"
    return _result(
        "signal_safety",
        not violations,
        scope,
        violations,
        fix="Replace unsafe calls in fault path with raw syscalls (open/read/close/write/process_vm_readv) and shim every stderr function in crash.c.",
    )


# ── Guard 2: dual-arch memory & dm.h invariants across all game profiles ────────────────────────

def _parse_tsv_kv(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0].strip() not in out:
            out[parts[0].strip()] = parts[1].strip()
    return out


def compute_ohos_memory(kv: dict[str, str], is_s2: bool) -> dict:
    """Mirror dm/host/dm.h's DM_OHOS alias/reserve calculation for one game profile."""
    mem_reserve = int(kv.get("mem_reserve", "0x100000000"), 0)
    mem_alias = int(kv.get("mem_alias", "0x10000000"), 0)
    mem_stack = int(kv.get("mem_stack", "0x10000000"), 0)
    ohos_alias = mem_alias if is_s2 else max(mem_alias, SWITCH_ALIAS)
    g_reserve = mem_reserve - mem_alias + ohos_alias
    return {
        "mem_reserve": mem_reserve,
        "mem_alias": mem_alias,
        "mem_stack": mem_stack,
        "ohos_alias": ohos_alias,
        "g_reserve": g_reserve,
    }


def check_dual_arch_memory(nested: Path = NESTED) -> dict:
    """Verify dm/host/dm.h dual-arch OHOS rules and simulate all game profiles in dm/games/."""
    dm_h = nested / "dm" / "host" / "dm.h"
    games_dir = nested / "dm" / "games"
    violations: list[str] = []
    warnings: list[str] = []

    if not dm_h.is_file():
        return _result("dual_arch_memory", False, "0 games checked", [f"missing {dm_h}"])

    dm_text = strip_c_comments_and_strings(dm_h.read_text(encoding="utf-8", errors="replace"))
    # 1. Check dm_alias_size_for has a DM_OHOS branch separating ounce (S2) from S1 (DM_SWITCH_ALIAS).
    fn_m = re.search(r"dm_alias_size_for\s*\([^)]*\)\s*\{(.*?)\n\}", dm_text, re.S)
    if not fn_m:
        violations.append("dm/host/dm.h: dm_alias_size_for() not found")
    else:
        body = fn_m.group(1)
        ohos_m = re.search(r"#(?:el)?if\s+defined\(DM_OHOS\)(.*?)(?:#else|#endif)", body, re.S)
        if not ohos_m:
            violations.append("dm/host/dm.h: dm_alias_size_for() missing #elif/#if defined(DM_OHOS) branch")
        else:
            branch = ohos_m.group(1)
            if "ounce" not in branch or "DM_SWITCH_ALIAS" not in branch:
                violations.append(
                    "dm/host/dm.h: DM_OHOS branch of dm_alias_size_for() must branch on 'ounce' and apply DM_SWITCH_ALIAS floor for Switch 1"
                )
            if "DM_SWITCH2_ALIAS" in branch:
                violations.append(
                    "dm/host/dm.h: DM_OHOS branch of dm_alias_size_for() must NOT use DM_SWITCH2_ALIAS (128 GiB causes errno 12 on OHOS phones)"
                )

    # 2. Check key_idx[5] under DM_OHOS (TPOFF fifth thread slot).
    if not re.search(r"#if\s+defined\(DM_OHOS\)[^#]*\bkey_idx\s*\[\s*5\s*\]", dm_text, re.S):
        violations.append("dm/host/dm.h: missing 'key_idx[5]' under #if defined(DM_OHOS) for musl TPOFF slot")

    # 3. Simulate OHOS memory reservation across every profile in dm/games/.
    s1_count = s2_count = 0
    if not games_dir.is_dir():
        violations.append(f"missing {games_dir}")
    else:
        for tsv in sorted(games_dir.glob("*/game.tsv")):
            tid = tsv.parent.name
            if not TITLE_ID_RE.fullmatch(tid):
                continue
            kv = _parse_tsv_kv(tsv)
            is_s2 = tid.upper().startswith("0400")
            mem = compute_ohos_memory(kv, is_s2)
            name = kv.get("name", tid)
            if is_s2:
                s2_count += 1
                if mem["g_reserve"] >= S2_VA_HARD_CEILING:
                    violations.append(
                        f"{tid} ({name}, S2): OHOS g_reserve {mem['g_reserve'] / (1 << 30):.2f} GiB >= 128 GiB phone VA ceiling"
                    )
                elif mem["g_reserve"] > S2_VA_WARN_THRESHOLD:
                    warnings.append(
                        f"{tid} ({name}, S2): large OHOS g_reserve {mem['g_reserve'] / (1 << 30):.2f} GiB (>32 GiB)"
                    )
            else:
                s1_count += 1
                if mem["ohos_alias"] < SWITCH_ALIAS:
                    violations.append(
                        f"{tid} ({name}, S1): OHOS alias {mem['ohos_alias'] / (1 << 30):.2f} GiB < 64 GiB floor"
                    )
                if mem["g_reserve"] < mem["mem_reserve"]:
                    violations.append(
                        f"{tid} ({name}, S1): OHOS g_reserve < profile mem_reserve"
                    )

    total = s1_count + s2_count
    scope = f"dm.h + {total} game profile(s) ({s1_count} S1, {s2_count} S2)"
    return _result(
        "dual_arch_memory",
        not violations,
        scope,
        violations,
        warnings=warnings,
        fix="Keep DM_OHOS alias split (S1 >= 64 GiB, S2 = profile mem_alias < 128 GiB) and key_idx[5] in dm/host/dm.h.",
    )


# ── Guard 3: NAPI <-> ArkTS bridge contract ─────────────────────────────────────────────────────

def check_napi_contract(nested: Path = NESTED) -> dict:
    """Every dmhost.<method>() called by ArkTS must be exported in dm/ohos/napi_bridge.c."""
    napi = nested / "dm" / "ohos" / "napi_bridge.c"
    ets_root = nested / "dm" / "ohos" / "hap" / "entry" / "src" / "main" / "ets"
    violations: list[str] = []
    warnings: list[str] = []

    if not napi.is_file():
        return _result("napi_contract", False, "0 files checked", [f"missing {napi}"])

    napi_text = napi.read_text(encoding="utf-8", errors="replace")
    init_m = re.search(r"dmhost_init\s*\([^)]*\)\s*\{(.*?)return\s+exports;", napi_text, re.S)
    if not init_m:
        return _result("napi_contract", False, "napi_bridge.c", ["dm/ohos/napi_bridge.c: dmhost_init export table not found"])
    exported = set(re.findall(r'\{\s*"(\w+)"\s*,\s*js_\w+\s*\}', init_m.group(1)))

    ets_files = sorted(ets_root.rglob("*.ets")) if ets_root.is_dir() else []
    used: set[str] = set()
    call_sites = 0
    for ets in ets_files:
        raw = ets.read_text(encoding="utf-8", errors="replace")
        imp_m = re.search(r"import\s+(\w+)\s+from\s+['\"]libdmhost\.so['\"]", raw)
        if not imp_m:
            continue
        alias = imp_m.group(1)
        clean = strip_c_comments_and_strings(raw)
        call_re = re.compile(rf"\b{re.escape(alias)}\.(\w+)\s*\(")
        rel = ets.relative_to(nested).as_posix()
        for lineno, line in enumerate(clean.splitlines(), start=1):
            for m in call_re.finditer(line):
                fn = m.group(1)
                used.add(fn)
                call_sites += 1
                if fn not in exported:
                    violations.append(f"{rel}:{lineno}: ArkTS calls {alias}.{fn}() which is not exported by napi_bridge.c")

    unused = sorted(exported - used)
    if unused:
        warnings.append(f"exported by napi_bridge.c but unreferenced in ArkTS: {', '.join(unused)}")

    scope = f"{len(exported)} NAPI export(s), {call_sites} ArkTS call site(s) across {len(ets_files)} .ets file(s)"
    return _result(
        "napi_contract",
        not violations,
        scope,
        violations,
        warnings=warnings,
        fix="Export the missing method in dm/ohos/napi_bridge.c dmhost_init() or fix the call name in ArkTS.",
    )


# ── Guard 4: ArkTS watchdog anti-pattern ratchet ────────────────────────────────────────────────

def check_arkts_watchdog(nested: Path = NESTED) -> dict:
    """Forbid new setTimeout(..., 0) yields in ArkTS (must be >= 1 ms to satisfy watchdog)."""
    ets_root = nested / "dm" / "ohos" / "hap" / "entry" / "src" / "main" / "ets"
    ets_files = sorted(ets_root.rglob("*.ets")) if ets_root.is_dir() else []
    violations: list[str] = []
    warnings: list[str] = []
    zero_re = re.compile(r"setTimeout\s*\([^;\n]*,\s*0\s*\)")

    for ets in ets_files:
        raw_lines = ets.read_text(encoding="utf-8", errors="replace").splitlines()
        clean_lines = strip_c_comments_and_strings("\n".join(raw_lines)).splitlines()
        rel = ets.relative_to(nested).as_posix()
        for lineno, (raw, clean) in enumerate(zip(raw_lines, clean_lines), start=1):
            m = zero_re.search(clean)
            if not m:
                continue
            snippet = raw.strip().rstrip(";")
            if (rel, snippet) in KNOWN_WATCHDOG_DEBT:
                warnings.append(f"{rel}:{lineno}: known watchdog debt ({snippet}) — replace 0 with 1 ms")
            else:
                violations.append(
                    f"{rel}:{lineno}: setTimeout(..., 0) does not yield to OHOS watchdog (use >= 1 ms)"
                )

    ohos_test_dir = nested / "dm" / "ohos" / "hap" / "entry" / "src" / "ohosTest" / "ets" / "test"
    ohos_tests = sorted(p for p in ohos_test_dir.glob("*.test.ets") if p.name != "List.test.ets") if ohos_test_dir.is_dir() else []
    if ohos_tests:
        list_file = ohos_test_dir / "List.test.ets"
        list_text = list_file.read_text(encoding="utf-8", errors="replace") if list_file.is_file() else ""
        for tf in ohos_tests:
            stem = tf.name[:-4]  # e.g. DiagReport.test
            if stem not in list_text:
                violations.append(f"ohosTest: {tf.name} is not registered in List.test.ets")

    scope = f"{len(ets_files)} .ets file(s) scanned, {len(ohos_tests)} ohosTest(s) ({len(warnings)} known debt)"
    return _result(
        "arkts_watchdog",
        not violations,
        scope,
        violations,
        warnings=warnings,
        fix="Use setTimeout(..., 1) instead of setTimeout(..., 0) in ArkTS loops.",
    )


# ── Guard 5: routes & baselines schema ──────────────────────────────────────────────────────────

BASELINE_REQ_EXP = ("verdict", "min_mean_fps", "min_screen_colors", "allow_crash")


def validate_baseline(data: dict) -> list[str]:
    """Validate one scripts/baselines/<tid>.json document."""
    issues: list[str] = []
    if not isinstance(data, dict):
        return ["baseline must be a JSON object"]
    if data.get("format") != "nxohos.baseline.v1":
        issues.append(f"format must be 'nxohos.baseline.v1', got {data.get('format')!r}")
    title = data.get("title")
    if not isinstance(title, str) or not TITLE_ID_RE.fullmatch(title):
        issues.append(f"title must be a 16-hex Title ID, got {title!r}")
    if data.get("console") not in ("Switch 1", "Switch 2"):
        issues.append(f"console must be 'Switch 1' or 'Switch 2', got {data.get('console')!r}")
    exp = data.get("expectations")
    if not isinstance(exp, dict):
        issues.append("expectations must be an object")
    else:
        for k in BASELINE_REQ_EXP:
            if k not in exp:
                issues.append(f"expectations.{k} is required")
        if "min_mean_fps" in exp and (not isinstance(exp["min_mean_fps"], (int, float)) or exp["min_mean_fps"] < 0):
            issues.append("expectations.min_mean_fps must be >= 0")
        if "min_screen_colors" in exp and (not isinstance(exp["min_screen_colors"], int) or exp["min_screen_colors"] < 0):
            issues.append("expectations.min_screen_colors must be int >= 0")
        if "allow_crash" in exp and not isinstance(exp["allow_crash"], bool):
            issues.append("expectations.allow_crash must be boolean")
    return issues


def check_routes_and_specs(repo: Path = REPO) -> dict:
    """Validate every scripts/routes/*.json and scripts/baselines/*.json file."""
    routes_dir = repo / "scripts" / "routes"
    baselines_dir = repo / "scripts" / "baselines"
    violations: list[str] = []

    routes = sorted(routes_dir.glob("*.json")) if routes_dir.is_dir() else []
    for p in routes:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            violations.append(f"scripts/routes/{p.name}: invalid JSON ({e})")
            continue
        try:
            nxctl.validate_route(data)
        except nxctl.RouteError as e:
            violations.append(f"scripts/routes/{p.name}: {e}")
            continue
        if TITLE_ID_RE.fullmatch(p.stem) and data.get("title") and data["title"].upper() != p.stem.upper():
            violations.append(f"scripts/routes/{p.name}: title {data['title']} does not match filename {p.stem}")
        if not any("assert_screen" in s for s in data.get("steps", [])):
            violations.append(f"scripts/routes/{p.name}: missing assert_screen step (cannot detect black screen)")

    baselines = sorted(baselines_dir.glob("*.json")) if baselines_dir.is_dir() else []
    for p in baselines:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            violations.append(f"scripts/baselines/{p.name}: invalid JSON ({e})")
            continue
        for issue in validate_baseline(data):
            violations.append(f"scripts/baselines/{p.name}: {issue}")
        if TITLE_ID_RE.fullmatch(p.stem) and isinstance(data, dict) and data.get("title"):
            if str(data["title"]).upper() != p.stem.upper():
                violations.append(f"scripts/baselines/{p.name}: title {data['title']} does not match filename {p.stem}")

    scope = f"{len(routes)} route(s) + {len(baselines)} baseline(s) validated"
    return _result(
        "routes_and_specs",
        not violations,
        scope,
        violations,
        fix="Fix route/baseline JSON schema errors and ensure every route ends with an assert_screen check.",
    )


# ── Guard 6: upstream pin, compliance red line & patch hygiene ──────────────────────────────────

def _git_ls_files(repo: Path) -> list[str] | None:
    try:
        p = subprocess.run(
            ["git", "-C", str(repo), "ls-files"],
            capture_output=True, text=True, timeout=20, encoding="utf-8", errors="replace",
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode != 0:
        return None
    return [ln for ln in p.stdout.splitlines() if ln.strip()]


def check_upstream_and_policy(repo: Path = REPO, nested: Path = NESTED) -> dict:
    """Verify ci-ohos UPSTREAM_REF, git compliance red line, and dm/ohos/patches/ hygiene."""
    violations: list[str] = []
    warnings: list[str] = []

    # 1. UPSTREAM_REF in ci-ohos.yml must be a full 40-char lowercase hex SHA.
    ci_file = repo / ".github" / "workflows" / "ci-ohos.yml"
    if not ci_file.is_file():
        violations.append(f"missing {ci_file}")
    else:
        ci_text = ci_file.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"UPSTREAM_REF:\s*\$\{\{\s*vars\.UPSTREAM_REF\s*\|\|\s*'([^']+)'\s*\}\}", ci_text)
        if not m or not re.fullmatch(r"[0-9a-f]{40}", m.group(1)):
            violations.append(".github/workflows/ci-ohos.yml: UPSTREAM_REF default must be a full 40-char lowercase hex SHA")

    # 2. Compliance red line: no ROMs, NSO/NRO, prod.keys, or .nxpk tracked in git.
    tracked = _git_ls_files(repo)
    tracked_count = 0
    if tracked is not None:
        tracked_count = len(tracked)
        for path in tracked:
            if FORBIDDEN_TRACKED_RE.search(path):
                violations.append(f"compliance red line: forbidden game/key artifact tracked in git: {path}")

    # 3. Patch queue hygiene & count ratchet.
    patches_dir = nested / "dm" / "ohos" / "patches"
    patches = sorted(patches_dir.rglob("*.patch")) if patches_dir.is_dir() else []
    if len(patches) > PATCH_COUNT_CEILING:
        violations.append(
            f"dm/ohos/patches: {len(patches)} patches exceeds ratchet ceiling {PATCH_COUNT_CEILING} "
            f"(justify and update PATCH_COUNT_CEILING or move logic into dm/ohos/)"
        )
    for pf in patches:
        text = pf.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        rel = pf.relative_to(patches_dir).as_posix()
        has_hdr = any(ln.startswith("--- ") for ln in lines) and any(ln.startswith("+++ ") for ln in lines)
        has_hunk = any(ln.startswith("@@ ") for ln in lines)
        if not (has_hdr and has_hunk):
            violations.append(f"dm/ohos/patches/{rel}: malformed unified diff (missing headers or @@ hunk)")
            continue
        added = "\n".join(ln[1:] for ln in lines if ln.startswith("+") and not ln.startswith("+++"))
        if added and not PATCH_MARKER_RE.search(added):
            warnings.append(f"dm/ohos/patches/{rel}: added lines carry no OHOS/portability marker")

    scope = f"ci-ohos UPSTREAM_REF + {tracked_count} git-tracked file(s) + {len(patches)}/{PATCH_COUNT_CEILING} patch(es)"
    return _result(
        "upstream_and_policy",
        not violations,
        scope,
        violations,
        warnings=warnings,
        fix="Keep UPSTREAM_REF at 40-hex, never commit ROM/keys/.nxpk, and keep patch queue minimal and valid.",
    )


# ── runner ──────────────────────────────────────────────────────────────────────────────────────

def _result(name: str, ok: bool, scope: str, violations: list[str],
            warnings: list[str] | None = None, fix: str = "") -> dict:
    return {
        "name": name,
        "ok": ok,
        "scope": scope,
        "violations": violations,
        "warnings": warnings or [],
        "fix": fix if not ok else "",
    }


ALL_GUARDS = (
    ("signal_safety", lambda repo, nested: check_signal_safety(nested)),
    ("dual_arch_memory", lambda repo, nested: check_dual_arch_memory(nested)),
    ("napi_contract", lambda repo, nested: check_napi_contract(nested)),
    ("arkts_watchdog", lambda repo, nested: check_arkts_watchdog(nested)),
    ("routes_and_specs", lambda repo, nested: check_routes_and_specs(repo)),
    ("upstream_and_policy", lambda repo, nested: check_upstream_and_policy(repo, nested)),
)


def run_all(only: list[str] | None = None, repo: Path = REPO, nested: Path = NESTED) -> dict:
    selected = set(only) if only else None
    results: list[dict] = []
    for name, fn in ALL_GUARDS:
        if selected is not None and name not in selected:
            continue
        results.append(fn(repo, nested))
    failed = [r for r in results if not r["ok"]]
    return {
        "ok": not failed,
        "checked": len(results),
        "passed": len(results) - len(failed),
        "failed": len(failed),
        "guards": results,
    }


def format_report(summary: dict) -> str:
    lines = []
    for g in summary["guards"]:
        tag = "PASS" if g["ok"] else "FAIL"
        lines.append(f"[{tag}] {g['name']:<20} ({g['scope']})")
        for v in g["violations"]:
            lines.append(f"       FAIL: {v}")
        for w in g["warnings"]:
            lines.append(f"       warn: {w}")
        if g["fix"]:
            lines.append(f"       fix:  {g['fix']}")
    lines.append(f"\nguards: {summary['passed']}/{summary['checked']} passed, {summary['failed']} failed")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    names = [n for n, _ in ALL_GUARDS]
    ap = argparse.ArgumentParser(prog="nxguards", description=__doc__.splitlines()[0])
    ap.add_argument("--only", action="append", choices=names, help="run only named guard(s)")
    ap.add_argument("--json", action="store_true", help="machine-readable JSON output")
    args = ap.parse_args(argv)
    summary = run_all(only=args.only)
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(format_report(summary))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
