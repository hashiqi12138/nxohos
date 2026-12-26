#!/usr/bin/env python3
"""Compile and run C-level OHOS host unit tests (dm.h + game_profile_rt.c + dual-arch + Linux fault primitives).

Runs cleanly on both Windows (MSYS2 clang/gcc, even under non-ASCII repo folders) and Linux CI
(gcc/clang, optionally with --asan for AddressSanitizer).

    python ohos-port/host_tests/run_host_c_tests.py [--asan]
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
NESTED = REPO / "nx2ohos" / "nxnative"
GAME_PY = NESTED / "dm" / "games" / "game.py"


def find_cc() -> str | None:
    cc = os.environ.get("CC")
    cands = ([cc] if cc else []) + ["clang", "gcc"]
    for c in cands:
        if c and shutil.which(c):
            return c
    for m in (
        r"E:\build-tool\msys2\mingw64\bin\clang.exe",
        r"E:\build-tool\msys2\mingw64\bin\gcc.exe",
    ):
        if Path(m).is_file():
            return m
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="run_host_c_tests")
    ap.add_argument("--asan", action="store_true", help="enable -fsanitize=address,undefined (Linux/macOS)")
    args = ap.parse_args(argv)

    cc = find_cc()
    if not cc:
        print("host_c_tests: no host C compiler found (set CC or install clang/gcc)", file=sys.stderr)
        return 1

    # Stage into a pure-ASCII temp directory so MinGW/MSYS2 ld works even when the repo path has non-ASCII chars.
    with tempfile.TemporaryDirectory(prefix="nxohos_host_c_") as td:
        work = Path(td)
        inc = work / "inc"
        inc.mkdir()

        # Generate two real game profile.tsv files (S1 BOTW + S2 Fast Fusion).
        env = dict(os.environ, PYTHONUTF8="1")
        botw_tsv = work / "botw_profile.tsv"
        ff_tsv = work / "ff_profile.tsv"
        subprocess.run([sys.executable, str(GAME_PY), "profile", "01007EF00011E000", str(botw_tsv)], check=True, env=env)
        subprocess.run([sys.executable, str(GAME_PY), "profile", "040041E0212AE000", str(ff_tsv)], check=True, env=env)

        # Copy the exact C sources and minimal headers into ASCII staging so -I / source paths stay ASCII.
        shutil.copy2(NESTED / "dm" / "host" / "dm.h", inc / "dm.h")
        shutil.copy2(NESTED / "dm" / "host" / "game_profile.h", inc / "game_profile.h")
        shutil.copy2(NESTED / "dm" / "host" / "arm32.h", inc / "arm32.h")
        shutil.copy2(NESTED / "dm" / "compat" / "include" / "TargetConditionals.h", inc / "TargetConditionals.h")
        (inc / "mach-o").mkdir(exist_ok=True)
        shutil.copy2(NESTED / "dm" / "compat" / "include" / "mach-o" / "dyld.h", inc / "mach-o" / "dyld.h")
        shutil.copy2(NESTED / "dm" / "host" / "game_profile.c", work / "game_profile.c")
        shutil.copy2(NESTED / "dm" / "gfx" / "nvn" / "dmsh_abi.h", inc / "dmsh_abi.h")
        shutil.copy2(HERE / "t_ohos_host_units.c", work / "t_ohos_host_units.c")
        shutil.copy2(HERE / "t_ohos_vk_units.c", work / "t_ohos_vk_units.c")

        # Stage upstream pure-C gfx tests (t_hmap, t_tex_layout, t_yaz0) into ASCII tree.
        gfx_nvn = work / "dm" / "gfx" / "nvn"
        gfx_tests = work / "dm" / "gfx" / "tests"
        gfx_tools = work / "dm" / "gfx" / "tools"
        gfx_nvn.mkdir(parents=True)
        gfx_tests.mkdir(parents=True)
        gfx_tools.mkdir(parents=True)
        for name in ("nvn_hmap.h", "nvn_tex.h", "nvn_tex.c"):
            shutil.copy2(NESTED / "dm" / "gfx" / "nvn" / name, gfx_nvn / name)
        shutil.copy2(NESTED / "dm" / "gfx" / "tools" / "yaz0.c", gfx_tools / "yaz0.c")
        for name in ("t_hmap.c", "t_tex_layout.c", "t_yaz0.c"):
            shutil.copy2(NESTED / "dm" / "gfx" / "tests" / name, gfx_tests / name)
        (inc / "host_test_shim.h").write_text(
            "#pragma once\n"
            "#include <stdint.h>\n"
            "#ifdef _WIN32\n"
            "#include <string.h>\n"
            "#define strtok_r strtok_s\n"
            "static inline int getpagesize(void) { return 4096; }\n"
            "static inline int _NSGetExecutablePath(char *b, uint32_t *s) { (void)b; (void)s; return -1; }\n"
            "#endif\n",
            encoding="utf-8",
        )

        exe_name = "t_ohos_host_units.exe" if os.name == "nt" else "t_ohos_host_units"
        san = ["-fsanitize=address,undefined", "-fno-omit-frame-pointer"] if (args.asan and os.name != "nt") else []
        cmd = [
            cc, "-O1", "-g", "-Wall", "-Wextra", "-Wno-unused-function", "-std=gnu11",
            "-DDM_OHOS=1", "-DDM_LOG_IMPL=1", "-D_GNU_SOURCE",
            "-include", "inc/host_test_shim.h",
            *san,
            "-Iinc",
            "t_ohos_host_units.c",
            "game_profile.c",
            "-o", exe_name,
            "-lpthread",
        ]
        r = subprocess.run(cmd, cwd=str(work), capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode != 0:
            print("host_c_tests: compile failed:\n" + (r.stderr or r.stdout), file=sys.stderr)
            return 1

        run_env = dict(os.environ)
        if os.name == "nt":
            cc_dir = str(Path(cc).resolve().parent)
            run_env["PATH"] = cc_dir + os.pathsep + run_env.get("PATH", "")
        if args.asan and os.name != "nt":
            # game_profile_rt.c allocates process-lifetime strings via strdup(); keep ASan/UBSan memory checks active without LSan false positives across reset_profile_table().
            run_env["ASAN_OPTIONS"] = "detect_leaks=0"
        run = subprocess.run([str(work / exe_name), str(botw_tsv), str(ff_tsv), str(work)],
                             cwd=str(work), env=run_env, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if run.stdout:
            print(run.stdout.strip())
        if run.stderr:
            print(run.stderr.strip(), file=sys.stderr)
        if run.returncode != 0:
            return run.returncode

        vk_exe = "t_ohos_vk_units.exe" if os.name == "nt" else "t_ohos_vk_units"
        vk_cmd = [
            cc, "-O1", "-g", "-Wall", "-Wextra", "-Wno-unused-function", "-std=gnu11",
            "-DDM_OHOS=1", *san, "-Iinc", "t_ohos_vk_units.c", "-o", vk_exe, "-lpthread",
        ]
        vr = subprocess.run(vk_cmd, cwd=str(work), capture_output=True, text=True, encoding="utf-8", errors="replace")
        if vr.returncode != 0:
            print("vk_c_tests: compile failed:\n" + (vr.stderr or vr.stdout), file=sys.stderr)
            return 1
        vrun = subprocess.run([str(work / vk_exe)], cwd=str(work), env=run_env,
                              capture_output=True, text=True, encoding="utf-8", errors="replace")
        if vrun.stdout:
            print(vrun.stdout.strip())
        if vrun.stderr:
            print(vrun.stderr.strip(), file=sys.stderr)
        if vrun.returncode != 0:
            return vrun.returncode

        # Upstream pure-C gfx tests (hmap, block-linear texture layout, Yaz0)
        up_suites = [
            ("t_hmap", ["dm/gfx/tests/t_hmap.c"]),
            ("t_tex_layout", ["dm/gfx/tests/t_tex_layout.c", "dm/gfx/nvn/nvn_tex.c"]),
            ("t_yaz0", ["dm/gfx/tests/t_yaz0.c", "dm/gfx/tools/yaz0.c"]),
        ]
        for label, srcs in up_suites:
            u_exe = f"{label}.exe" if os.name == "nt" else label
            u_cmd = [cc, "-O1", "-g", "-std=gnu11", *san, "-Idm/gfx/nvn", *srcs, "-o", u_exe]
            ur = subprocess.run(u_cmd, cwd=str(work), capture_output=True, text=True, encoding="utf-8", errors="replace")
            if ur.returncode != 0:
                print(f"{label}: compile failed:\n" + (ur.stderr or ur.stdout), file=sys.stderr)
                return 1
            urun = subprocess.run([str(work / u_exe)], cwd=str(work), env=run_env,
                                  capture_output=True, text=True, encoding="utf-8", errors="replace")
            if urun.returncode != 0:
                if urun.stdout:
                    print(urun.stdout.strip())
                if urun.stderr:
                    print(urun.stderr.strip(), file=sys.stderr)
                return urun.returncode
        print(f"upstream_gfx_c_tests: {len(up_suites)} suites passed (t_hmap, t_tex_layout, t_yaz0)")
        return 0


if __name__ == "__main__":
    sys.exit(main())
