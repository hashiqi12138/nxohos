#!/usr/bin/env python3
"""Build a standalone, zero-dependency Windows executable (`nx2ohos-Studio.exe`) via PyInstaller.

Usage:
    python scripts/build_studio_exe.py [--onefile] [--out DIR] [--dry-run]

Bundles:
- Python runtime + PyQt5 + capstone + lz4 + zstd + pillow
- nx2ohos/porter package + studio_entry.py
- nx2ohos/nxnative/dm/tools (pack_server.py, pack_game.py, patch_nso.py, ...)
- nx2ohos/nxnative/dm/games (game profiles)
- Multi-resolution hexagonal NX prism `.ico` icon
"""

from __future__ import annotations

import argparse
import ast
import math
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
NX2OHOS = REPO / "nx2ohos"
NXNATIVE = NX2OHOS / "nxnative"
ENTRY_SCRIPT = NX2OHOS / "porter" / "studio_entry.py"
DEFAULT_OUT = REPO / ".tmp" / "studio_dist"
APP_NAME = "nx2ohos-Studio"


def generate_studio_ico(dest: Path) -> Path:
    """Render our hexagonal NX prism emblem to a multi-size Windows `.ico` file using Pillow."""
    from PIL import Image, ImageDraw

    dest.parent.mkdir(parents=True, exist_ok=True)
    base_size = 256
    img = Image.new("RGBA", (base_size, base_size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    cx = cy = base_size / 2.0
    r = base_size * 0.44
    pts = [
        (cx + r * math.cos(math.radians(a)), cy + r * math.sin(math.radians(a)))
        for a in (-90, -30, 30, 90, 150, 210)
    ]
    draw.polygon(pts, fill=(11, 19, 38, 255))
    # Hexagonal glowing rim
    for i in range(6):
        p1, p2 = pts[i], pts[(i + 1) % 6]
        col = (56, 189, 248, 255) if i < 2 else ((129, 140, 248, 255) if i < 4 else (251, 113, 133, 255))
        draw.line([p1, p2], fill=col, width=14)

    # Inner cyan (<) and coral (>) chevrons + center white core
    m = base_size * 0.29
    draw.line([(cx - m * 0.72, cy - m * 0.55), (cx - m * 0.12, cy)], fill=(56, 189, 248, 255), width=18)
    draw.line([(cx - m * 0.12, cy), (cx - m * 0.72, cy + m * 0.55)], fill=(56, 189, 248, 255), width=18)
    draw.line([(cx + m * 0.72, cy - m * 0.55), (cx + m * 0.12, cy)], fill=(251, 113, 133, 255), width=18)
    draw.line([(cx + m * 0.12, cy), (cx + m * 0.72, cy + m * 0.55)], fill=(251, 113, 133, 255), width=18)
    dot = 12
    draw.ellipse([(cx - dot, cy - dot), (cx + dot, cy + dot)], fill=(248, 250, 252, 255))

    img.save(dest, format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    return dest


_POSIX_ONLY = {"fcntl", "termios", "pwd", "grp", "resource", "readline", "tty", "pty", "posix", "tkinter", "curses", "syslog"}


def discover_dynamic_stdlib_imports() -> list[str]:
    """Scan bundled nxnative Python scripts via AST so PyInstaller includes every stdlib module they import."""
    dirs = (
        NXNATIVE / "dm" / "tools",
        NXNATIVE / "dm" / "games",
        NXNATIVE / "dm" / "gfx" / "tools",
        NXNATIVE / "scripts",
    )
    found: set[str] = set()
    for d in dirs:
        if not d.is_dir():
            continue
        for py in d.glob("*.py"):
            try:
                tree = ast.parse(py.read_text(encoding="utf-8", errors="ignore"))
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        found.add(alias.name.split(".")[0])
                elif isinstance(node, ast.ImportFrom) and node.module:
                    found.add(node.module.split(".")[0])
    return sorted(m for m in found if m in sys.stdlib_module_names and m not in _POSIX_ONLY)


def build_pyinstaller_cmd(
    out_dir: Path,
    ico_path: Path | None = None,
    onefile: bool = False,
) -> list[str]:
    sep = ";" if os.name == "nt" else ":"
    work_dir = out_dir / "build"
    spec_dir = out_dir / "spec"
    dist_dir = out_dir / "dist"

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--windowed",
        "--onefile" if onefile else "--onedir",
        "--name",
        APP_NAME,
        "--paths",
        str(NX2OHOS),
        "--distpath",
        str(dist_dir),
        "--workpath",
        str(work_dir),
        "--specpath",
        str(spec_dir),
        "--add-data",
        f"{NXNATIVE / 'dm' / 'tools'}{sep}nxnative/dm/tools",
        "--add-data",
        f"{NXNATIVE / 'dm' / 'games'}{sep}nxnative/dm/games",
        "--add-data",
        f"{NXNATIVE / 'dm' / 'gfx' / 'tools'}{sep}nxnative/dm/gfx/tools",
        "--add-data",
        f"{NXNATIVE / 'scripts'}{sep}nxnative/scripts",
        "--collect-submodules",
        "porter",
        "--collect-all",
        "qfluentwidgets",
        "--hidden-import",
        "PyQt5.sip",
        "--hidden-import",
        "capstone",
        "--hidden-import",
        "lz4.block",
        "--hidden-import",
        "backports.zstd",
        "--collect-submodules",
        "fontTools",
        *[arg for mod in discover_dynamic_stdlib_imports() for arg in ("--hidden-import", mod)],
        "--hidden-import",
        "xml.etree.ElementTree",
        "--hidden-import",
        "http.server",
        "--hidden-import",
        "urllib.request",
        "--hidden-import",
        "urllib.parse",
        "--hidden-import",
        "concurrent.futures",
        "--exclude-module",
        "tkinter",
        "--exclude-module",
        "pytest",
        "--exclude-module",
        "numpy",
        "--exclude-module",
        "scipy",
        "--exclude-module",
        "matplotlib",
    ]
    if ico_path and ico_path.is_file():
        cmd += ["--icon", str(ico_path)]
    cmd.append(str(ENTRY_SCRIPT))
    return cmd


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build standalone nx2ohos-Studio.exe via PyInstaller")
    ap.add_argument("--onefile", action="store_true", help="Bundle into a single portable .exe (slower startup)")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="Output root directory")
    ap.add_argument("--zip", action="store_true", help="Also create a distributable .zip archive")
    ap.add_argument("--dry-run", action="store_true", help="Print the PyInstaller command without running it")
    args = ap.parse_args(argv)

    out_dir = Path(args.out).resolve()
    ico_path = out_dir / f"{APP_NAME}.ico"
    if not args.dry_run:
        try:
            generate_studio_ico(ico_path)
            print(f"icon: {ico_path}")
        except Exception as exc:
            print(f"warn: could not generate .ico ({exc}), continuing without custom exe icon")
            ico_path = None

    cmd = build_pyinstaller_cmd(out_dir=out_dir, ico_path=ico_path, onefile=args.onefile)
    if args.dry_run:
        print(" ".join(cmd))
        return 0

    proc = subprocess.run(cmd, cwd=str(REPO))
    if proc.returncode != 0:
        print("hint: install PyInstaller first with: pip install pyinstaller", file=sys.stderr)
        return proc.returncode

    dist_dir = out_dir / "dist"
    target = dist_dir / (f"{APP_NAME}.exe" if args.onefile else APP_NAME)
    print(f"built: {target}")

    if args.zip and target.exists():
        archive = shutil.make_archive(str(out_dir / f"{APP_NAME}-windows-x64"), "zip", root_dir=str(dist_dir), base_dir=target.name)
        print(f"zip:   {archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
