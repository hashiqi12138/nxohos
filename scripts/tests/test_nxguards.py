"""Unit tests and negative controls for scripts/nxguards.py (100% statement coverage)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

import nxguards


# ── helpers to build minimal synthetic repos ────────────────────────────────────────────────────

def _make_clean_nested(tmp_path: Path) -> Path:
    nested = tmp_path / "nested"
    (nested / "dm" / "compat").mkdir(parents=True)
    (nested / "dm" / "host").mkdir(parents=True)
    (nested / "dm" / "ohos" / "patches").mkdir(parents=True)
    (nested / "dm" / "ohos" / "hap" / "entry" / "src" / "main" / "ets" / "pages").mkdir(parents=True)
    (nested / "dm" / "games" / "01007EF00011E000").mkdir(parents=True)
    (nested / "dm" / "games" / "040041E0212AE000").mkdir(parents=True)

    (nested / "dm" / "compat" / "darwin_compat.c").write_text(
        "// fault path: raw syscalls only\n"
        "// extra comment\n"
        "static int region_at(uint64_t a) {\n"
        "    /* fopen(\"commented\") */\n"
        "    const char *s = \"malloc(\\\"quoted\\\")\";\n"
        "    int fd = open(\"/proc/self/maps\", 0);\n"
        "    close(fd);\n"
        "    return 0;\n"
        "}\n"
        "// fault path: empty comment trailing\n\n"
        "// fault path: no function body\n"
        "extern int decl_only(int x);\n",
        encoding="utf-8",
    )
    (nested / "dm" / "host" / "crash.c").write_text(
        "#if defined(DM_OHOS)\n"
        "#define CRASH_HOST_MODULES 1\n"
        "#define fprintf(f, ...) cs_write(__VA_ARGS__)\n"
        "#define fputs(s, f) cs_write(\"%s\", (s))\n"
        "#define fputc(c, f) cs_write(\"%c\", (c))\n"
        "#define stderr ((FILE*)0)\n"
        "#endif\n"
        "void report(void) { fprintf(stderr, \"hi\"); fputs(\"x\", stderr); fputc('a', stderr); }\n",
        encoding="utf-8",
    )
    (nested / "dm" / "host" / "dm.h").write_text(
        "#define DM_SWITCH_ALIAS UINT64_C(0x1000000000)\n"
        "#define DM_SWITCH2_ALIAS UINT64_C(0x2000000000)\n"
        "static inline size_t dm_alias_size_for(int ounce) {\n"
        "#if TARGET_OS_IPHONE\n"
        "    size_t alias = DM_GAME_MEM_ALIAS;\n"
        "#elif defined(DM_OHOS)\n"
        "    size_t alias = ounce ? DM_GAME_MEM_ALIAS : (DM_GAME_MEM_ALIAS > DM_SWITCH_ALIAS ? DM_GAME_MEM_ALIAS : DM_SWITCH_ALIAS);\n"
        "#else\n"
        "    size_t alias = DM_SWITCH_ALIAS;\n"
        "#endif\n"
        "    return alias;\n"
        "}\n"
        "struct mod {\n"
        "#if defined(DM_OHOS)\n"
        "    unsigned key_idx[5];\n"
        "#endif\n"
        "};\n",
        encoding="utf-8",
    )
    (nested / "dm" / "games" / "01007EF00011E000" / "game.tsv").write_text(
        "# comment\n\nmalformed\nname\tBOTW\nmem_reserve\t0x100000000\nmem_alias\t0x10000000\nmem_stack\t0x10000000\n",
        encoding="utf-8",
    )
    (nested / "dm" / "games" / "040041E0212AE000" / "game.tsv").write_text(
        "name\tFast Fusion\nmem_reserve\t0x270000000\nmem_alias\t0x10000000\nmem_stack\t0x10000000\n",
        encoding="utf-8",
    )
    (nested / "dm" / "games" / "not_a_tid").mkdir()
    (nested / "dm" / "games" / "not_a_tid" / "game.tsv").write_text("name\tIgnored\n", encoding="utf-8")

    (nested / "dm" / "ohos" / "napi_bridge.c").write_text(
        "static napi_value dmhost_init(napi_env env, napi_value exports) {\n"
        "    struct { const char *name; napi_callback fn; } fns[] = {\n"
        "        {\"log\", js_log}, {\"startGame\", js_start}, {\"unusedFn\", js_unused}\n"
        "    };\n"
        "    return exports;\n"
        "}\n",
        encoding="utf-8",
    )
    ets_dir = nested / "dm" / "ohos" / "hap" / "entry" / "src" / "main" / "ets" / "pages"
    (ets_dir / "Index.ets").write_text(
        "import dmhost from 'libdmhost.so';\n"
        "dmhost.log('ok');\n"
        "dmhost.startGame('a', 'b', 'c');\n"
        "setTimeout(() => {}, 1);\n",
        encoding="utf-8",
    )
    (ets_dir / "Other.ets").write_text("export const x = 1;\n", encoding="utf-8")
    (nested / "dm" / "ohos" / "patches" / "demo.c.patch").write_text(
        "--- a/demo.c\n+++ b/demo.c\n@@ -1 +1 @@\n+#ifdef DM_OHOS\n",
        encoding="utf-8",
    )
    return nested


def _make_clean_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / "scripts" / "routes").mkdir(parents=True)
    (repo / "scripts" / "baselines").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci-ohos.yml").write_text(
        "UPSTREAM_REF: ${{ vars.UPSTREAM_REF || 'fdb99ccd9d8c342067a9daa974c7ec89e3b96beb' }}\n",
        encoding="utf-8",
    )
    (repo / "scripts" / "routes" / "01007EF00011E000.json").write_text(
        json.dumps({"name": "botw", "title": "01007EF00011E000", "steps": [{"wait": 1}, {"assert_screen": {"min_colors": 1000}}]}),
        encoding="utf-8",
    )
    (repo / "scripts" / "baselines" / "01007EF00011E000.json").write_text(
        json.dumps({
            "format": "nxohos.baseline.v1",
            "title": "01007EF00011E000",
            "console": "Switch 1",
            "expectations": {"verdict": "played", "min_mean_fps": 10.0, "min_screen_colors": 1000, "allow_crash": False},
        }),
        encoding="utf-8",
    )
    return repo


# ── C lexer & extractor ─────────────────────────────────────────────────────────────────────────

def test_strip_c_comments_and_strings():
    src = "a // line\n/* multi\nline */ \"str\\n\\\"q\" 'c' b"
    cleaned = nxguards.strip_c_comments_and_strings(src)
    assert cleaned.count("\n") == src.count("\n")
    assert "a" in cleaned and "b" in cleaned
    assert "line" not in cleaned and "str" not in cleaned


def test_strip_unterminated_comment_and_string():
    assert "x" in nxguards.strip_c_comments_and_strings("x /* unclosed\n")
    assert "y" in nxguards.strip_c_comments_and_strings("y \"unclosed\n")


def test_extract_c_function_body_nested_braces():
    lines = ["int foo(int x) {", "  if (x) { return 1; }", "  return 0;", "}"]
    assert nxguards.extract_c_function_body(lines, 0) == ("foo", 1, 4)
    assert nxguards.extract_c_function_body(["int proto(int x);"], 0) is None


# ── Guard 1: signal safety + NEGATIVE CONTROLS ──────────────────────────────────────────────────

def test_signal_safety_clean_and_missing(tmp_path: Path):
    nested = _make_clean_nested(tmp_path)
    res = nxguards.check_signal_safety(nested)
    assert res["ok"] is True

    # Missing darwin_compat.c
    (nested / "dm" / "compat" / "darwin_compat.c").unlink()
    assert nxguards.check_signal_safety(nested)["ok"] is False


def test_signal_safety_negative_controls(tmp_path: Path):
    """Negative controls: injecting fopen() into fault path or dropping #define fputs MUST turn RED."""
    nested = _make_clean_nested(tmp_path)
    compat = nested / "dm" / "compat" / "darwin_compat.c"
    # Duplicate fault path annotation on same function + unsafe fopen() call
    compat.write_text(
        "// fault path: test\n// fault path: dup\n"
        "static int region_at(uint64_t a) {\n"
        "    FILE *f = fopen(\"/proc/self/maps\", \"r\");\n"
        "    return f != 0;\n"
        "}\n",
        encoding="utf-8",
    )
    res = nxguards.check_signal_safety(nested)
    assert res["ok"] is False
    assert any("fopen" in v for v in res["violations"])

    # No fault path annotation at all
    compat.write_text("int plain(void) { return 0; }\n", encoding="utf-8")
    res2 = nxguards.check_signal_safety(nested)
    assert res2["ok"] is False
    assert any("no 'fault path'" in v for v in res2["violations"])

    # Negative control: remove #define fputs & CRASH_HOST_MODULES in crash.c (reproduces Fast Fusion null FILE* / dladdr bugs)
    nested2 = _make_clean_nested(tmp_path / "n2")
    crash = nested2 / "dm" / "host" / "crash.c"
    crash.write_text(
        "#if defined(DM_OHOS)\n#define fprintf(f, ...) cs_write(__VA_ARGS__)\n#define stderr ((FILE*)0)\n#endif\n"
        "void r(void) { fputs(\"x\", stderr); }\n",
        encoding="utf-8",
    )
    res3 = nxguards.check_signal_safety(nested2)
    assert res3["ok"] is False
    assert any("fputs" in v for v in res3["violations"])
    assert any("CRASH_HOST_MODULES" in v for v in res3["violations"])

    # Missing DM_OHOS block completely
    crash.write_text("void r(void) {}\n", encoding="utf-8")
    assert nxguards.check_signal_safety(nested2)["ok"] is False

    # Missing crash.c
    crash.unlink()
    assert nxguards.check_signal_safety(nested2)["ok"] is False


# ── Guard 2: dual-arch memory + NEGATIVE CONTROLS ───────────────────────────────────────────────

def test_dual_arch_memory_clean_and_warnings(tmp_path: Path):
    nested = _make_clean_nested(tmp_path)
    # Add an S2 title with 40 GiB reserve -> warning, still ok
    (nested / "dm" / "games" / "040012F028BC2000").mkdir()
    (nested / "dm" / "games" / "040012F028BC2000" / "game.tsv").write_text(
        "name\tWitcher3S2\nmem_reserve\t0xA28000000\nmem_alias\t0xA00000000\n",
        encoding="utf-8",
    )
    res = nxguards.check_dual_arch_memory(nested)
    assert res["ok"] is True
    assert len(res["warnings"]) == 1


def test_dual_arch_memory_negative_controls(tmp_path: Path, monkeypatch):
    """Negative controls: broken dm_alias_size_for, DM_SWITCH2_ALIAS in OHOS, missing key_idx[5], S2 >= 128 GiB."""
    nested = _make_clean_nested(tmp_path)
    dm_h = nested / "dm" / "host" / "dm.h"

    # 1. Missing dm.h
    dm_h.unlink()
    assert nxguards.check_dual_arch_memory(nested)["ok"] is False

    # 2. Missing dm_alias_size_for + missing key_idx[5] + missing dm/games
    dm_h.write_text("int x;\n", encoding="utf-8")
    import shutil
    shutil.rmtree(nested / "dm" / "games")
    res = nxguards.check_dual_arch_memory(nested)
    assert res["ok"] is False
    assert len(res["violations"]) == 3

    # 3. Missing DM_OHOS branch in dm_alias_size_for (the historical iPhone-merged bug!)
    nested2 = _make_clean_nested(tmp_path / "n2")
    (nested2 / "dm" / "host" / "dm.h").write_text(
        "static inline size_t dm_alias_size_for(int ounce) {\n#if TARGET_OS_IPHONE\n return 0;\n#else\n return 1;\n#endif\n}\n"
        "#if defined(DM_OHOS)\n unsigned key_idx[5];\n#endif\n",
        encoding="utf-8",
    )
    res2 = nxguards.check_dual_arch_memory(nested2)
    assert res2["ok"] is False
    assert any("missing #elif/#if defined(DM_OHOS)" in v for v in res2["violations"])

    # 4. DM_OHOS branch missing ounce / DM_SWITCH_ALIAS AND wrongly using DM_SWITCH2_ALIAS
    (nested2 / "dm" / "host" / "dm.h").write_text(
        "static inline size_t dm_alias_size_for(int ounce) {\n#if defined(DM_OHOS)\n return DM_SWITCH2_ALIAS;\n#endif\n}\n"
        "#if defined(DM_OHOS)\n unsigned key_idx[5];\n#endif\n",
        encoding="utf-8",
    )
    res3 = nxguards.check_dual_arch_memory(nested2)
    assert res3["ok"] is False
    assert any("DM_SWITCH2_ALIAS" in v for v in res3["violations"])

    # 5. S2 game exceeding 128 GiB phone VA ceiling
    nested3 = _make_clean_nested(tmp_path / "n3")
    (nested3 / "dm" / "games" / "040041E0212AE000" / "game.tsv").write_text(
        "name\tHugeS2\nmem_reserve\t0x2200000000\nmem_alias\t0x2000000000\n",
        encoding="utf-8",
    )
    res4 = nxguards.check_dual_arch_memory(nested3)
    assert res4["ok"] is False
    assert any("128 GiB" in v for v in res4["violations"])

    # 6. Negative control via monkeypatch simulating broken S1 alias calculation
    nested4 = _make_clean_nested(tmp_path / "n4")
    monkeypatch.setattr(
        nxguards,
        "compute_ohos_memory",
        lambda kv, is_s2: {"mem_reserve": 0x100000000, "mem_alias": 0x10000000, "mem_stack": 0x10000000,
                           "ohos_alias": 0x10000000, "g_reserve": 0x50000000},
    )
    res5 = nxguards.check_dual_arch_memory(nested4)
    assert res5["ok"] is False
    assert any("64 GiB floor" in v for v in res5["violations"])
    assert any("g_reserve < profile mem_reserve" in v for v in res5["violations"])


# ── Guard 3 & 4: NAPI contract & ArkTS watchdog + NEGATIVE CONTROLS ─────────────────────────────

def test_napi_contract_and_negative_control(tmp_path: Path):
    nested = _make_clean_nested(tmp_path)
    res = nxguards.check_napi_contract(nested)
    assert res["ok"] is True
    assert any("unusedFn" in w for w in res["warnings"])

    # Negative control: ArkTS calls unexported method
    idx = nested / "dm" / "ohos" / "hap" / "entry" / "src" / "main" / "ets" / "pages" / "Index.ets"
    idx.write_text("import dmhost from 'libdmhost.so';\ndmhost.doesNotExist();\n", encoding="utf-8")
    res_bad = nxguards.check_napi_contract(nested)
    assert res_bad["ok"] is False
    assert any("doesNotExist" in v for v in res_bad["violations"])

    # Missing dmhost_init and missing napi_bridge.c
    napi = nested / "dm" / "ohos" / "napi_bridge.c"
    napi.write_text("int nothing(void) { return 0; }\n", encoding="utf-8")
    assert nxguards.check_napi_contract(nested)["ok"] is False
    napi.unlink()
    assert nxguards.check_napi_contract(nested)["ok"] is False


def test_arkts_watchdog_and_negative_control(tmp_path: Path):
    nested = _make_clean_nested(tmp_path)
    assert nxguards.check_arkts_watchdog(nested)["ok"] is True

    # Known debt is warning only
    pages = nested / "dm" / "ohos" / "hap" / "entry" / "src" / "main" / "ets" / "pages"
    (pages / "GameLibrary.ets").write_text("setTimeout(step, 0);\n", encoding="utf-8")
    res_debt = nxguards.check_arkts_watchdog(nested)
    assert res_debt["ok"] is True
    assert len(res_debt["warnings"]) == 1

    # Negative control: NEW setTimeout(..., 0) fails guard!
    (pages / "Index.ets").write_text("setTimeout(work, 0);\n", encoding="utf-8")
    res_fail = nxguards.check_arkts_watchdog(nested)
    assert res_fail["ok"] is False
    assert any("Index.ets:1" in v for v in res_fail["violations"])

    # ohosTest registration check + negative control
    test_dir = nested / "dm" / "ohos" / "hap" / "entry" / "src" / "ohosTest" / "ets" / "test"
    test_dir.mkdir(parents=True, exist_ok=True)
    (test_dir / "Sample.test.ets").write_text("export default function s() {}\n", encoding="utf-8")
    (test_dir / "List.test.ets").write_text("export default function testsuite() {}\n", encoding="utf-8")
    res_unreg = nxguards.check_arkts_watchdog(nested)
    assert any("Sample.test.ets" in v for v in res_unreg["violations"])
    (test_dir / "List.test.ets").write_text("import './Sample.test';\n", encoding="utf-8")
    (pages / "Index.ets").write_text("setTimeout(work, 1);\n", encoding="utf-8")
    assert nxguards.check_arkts_watchdog(nested)["ok"] is True


# ── Guard 5: routes & baselines schema ──────────────────────────────────────────────────────────

def test_routes_and_specs_clean_and_errors(tmp_path: Path):
    repo = _make_clean_repo(tmp_path)
    assert nxguards.check_routes_and_specs(repo)["ok"] is True

    # Validate_baseline edge cases
    assert nxguards.validate_baseline("bad") == ["baseline must be a JSON object"]
    issues = nxguards.validate_baseline({
        "format": "wrong", "title": "bad", "console": "Wii", "expectations": "nope"
    })
    assert len(issues) == 4
    issues2 = nxguards.validate_baseline({
        "format": "nxohos.baseline.v1",
        "title": "01007EF00011E000",
        "console": "Switch 1",
        "expectations": {"min_mean_fps": -1, "min_screen_colors": -5, "allow_crash": "no"},
    })
    assert len(issues2) == 4

    # Route errors: invalid JSON, invalid schema, mismatched title, missing assert_screen
    rdir = repo / "scripts" / "routes"
    (rdir / "bad.json").write_text("{broken", encoding="utf-8")
    (rdir / "empty.json").write_text("{}", encoding="utf-8")
    (rdir / "01002B30028F6000.json").write_text(
        json.dumps({"title": "01007EF00011E000", "steps": [{"wait": 1}]}),
        encoding="utf-8",
    )
    # Baseline errors: invalid JSON, invalid schema, mismatched title
    bdir = repo / "scripts" / "baselines"
    (bdir / "bad.json").write_text("{broken", encoding="utf-8")
    (bdir / "badschema.json").write_text(json.dumps({"format": "wrong"}), encoding="utf-8")
    (bdir / "01002B30028F6000.json").write_text(
        json.dumps({
            "format": "nxohos.baseline.v1", "title": "01007EF00011E000", "console": "Switch 1",
            "expectations": {"verdict": "played", "min_mean_fps": 10, "min_screen_colors": 100, "allow_crash": False},
        }),
        encoding="utf-8",
    )
    res = nxguards.check_routes_and_specs(repo)
    assert res["ok"] is False
    assert len(res["violations"]) >= 6


# ── Guard 6: upstream pin, compliance red line & patch hygiene ──────────────────────────────────

def test_upstream_and_policy_clean_and_negative_controls(tmp_path: Path, monkeypatch):
    repo = _make_clean_repo(tmp_path)
    nested = _make_clean_nested(tmp_path)
    monkeypatch.setattr(nxguards, "_git_ls_files", lambda r: ["README.md", "scripts/nxguards.py"])
    assert nxguards.check_upstream_and_policy(repo, nested)["ok"] is True

    # Negative control: forbidden prod.keys tracked + bad UPSTREAM_REF + malformed patch + unmarked patch + too many patches
    monkeypatch.setattr(nxguards, "_git_ls_files", lambda r: ["keys/prod.keys"])
    (repo / ".github" / "workflows" / "ci-ohos.yml").write_text("UPSTREAM_REF: ${{ vars.UPSTREAM_REF || 'short' }}\n", encoding="utf-8")
    pdir = nested / "dm" / "ohos" / "patches"
    (pdir / "broken.patch").write_text("not a diff\n", encoding="utf-8")
    (pdir / "nomarker.patch").write_text("--- a/x\n+++ b/x\n@@ -1 +1 @@\n+plain line\n", encoding="utf-8")
    monkeypatch.setattr(nxguards, "PATCH_COUNT_CEILING", 1)
    res = nxguards.check_upstream_and_policy(repo, nested)
    assert res["ok"] is False
    assert any("prod.keys" in v for v in res["violations"])
    assert any("UPSTREAM_REF" in v for v in res["violations"])
    assert any("malformed" in v for v in res["violations"])
    assert any("ratchet ceiling" in v for v in res["violations"])
    assert any("nomarker.patch" in w for w in res["warnings"])

    # Missing ci-ohos.yml
    (repo / ".github" / "workflows" / "ci-ohos.yml").unlink()
    assert nxguards.check_upstream_and_policy(repo, nested)["ok"] is False


def test_git_ls_files_real_and_error(tmp_path: Path, monkeypatch):
    # Non-git dir returns None
    assert nxguards._git_ls_files(tmp_path) is None

    def boom(*a, **kw):
        raise OSError("no git")

    monkeypatch.setattr(subprocess, "run", boom)
    assert nxguards._git_ls_files(tmp_path) is None

    class FakeProc:
        returncode = 0
        stdout = "a.py\n\nb.py\n"

    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: FakeProc())
    assert nxguards._git_ls_files(tmp_path) == ["a.py", "b.py"]


# ── runner & CLI ────────────────────────────────────────────────────────────────────────────────

def test_run_all_and_cli(tmp_path: Path, monkeypatch, capsys):
    repo = _make_clean_repo(tmp_path)
    nested = _make_clean_nested(tmp_path)
    monkeypatch.setattr(nxguards, "_git_ls_files", lambda r: ["README.md"])

    s = nxguards.run_all(only=["signal_safety", "napi_contract"], repo=repo, nested=nested)
    assert s["ok"] is True and s["checked"] == 2
    txt = nxguards.format_report(s)
    assert "[PASS]" in txt and "warn:" in txt

    # Failure formatting branch (with fix)
    (nested / "dm" / "compat" / "darwin_compat.c").write_text(
        "// fault path: bad\nint f(void) { return fopen(\"a\", \"r\") != 0; }\n",
        encoding="utf-8",
    )
    s_fail = nxguards.run_all(only=["signal_safety"], repo=repo, nested=nested)
    assert s_fail["ok"] is False
    txt_fail = nxguards.format_report(s_fail)
    assert "FAIL:" in txt_fail and "fix:" in txt_fail

    monkeypatch.setattr(nxguards, "run_all", lambda only=None: s)
    assert nxguards.main(["--only", "signal_safety", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    monkeypatch.setattr(nxguards, "run_all", lambda only=None: s_fail)
    assert nxguards.main(["--only", "signal_safety"]) == 1
    assert "FAIL" in capsys.readouterr().out
