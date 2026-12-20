#!/usr/bin/env python3
"""Standalone entry point for frozen `nx2ohos-Studio.exe` (PyInstaller).

Dispatches internal worker invocations in-process so the packaged Windows executable
requires zero external Python installation:
    nx2ohos-Studio.exe                             -> launches Obsidian Glass Studio GUI
    nx2ohos-Studio.exe --internal-porter <args>    -> runs porter.cli.main(args)
    nx2ohos-Studio.exe --internal-pack-server <..> -> runs dm/tools/pack_server.py
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


def _run_pack_server(args: list[str]) -> int:
    from porter.paths import NXNATIVE

    script = NXNATIVE / "dm" / "tools" / "pack_server.py"
    spec = importlib.util.spec_from_file_location("pack_server", script)
    if spec is None or spec.loader is None:
        print(f"[RED] pack_server.py not found at {script}", file=sys.stderr)
        return 1
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    old_argv = sys.argv
    try:
        sys.argv = [str(script), *args]
        mod.main()
        return 0
    finally:
        sys.argv = old_argv


def main(argv: list[str] | None = None) -> int:
    import os
    import traceback

    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

    try:
        args = list(sys.argv[1:] if argv is None else argv)
        if args and args[0] == "--internal-porter":
            from porter import cli

            return int(cli.main(args[1:]))
        if args and args[0] == "--internal-pack-server":
            return _run_pack_server(args[1:])
        from porter import gui

        return int(gui.launch_gui())
    except Exception:
        try:
            log_dir = Path(os.environ.get("APPDATA") or Path.home()) / "nx2ohos"
            log_dir.mkdir(parents=True, exist_ok=True)
            (log_dir / "studio_crash.log").write_text(traceback.format_exc(), encoding="utf-8")
        except OSError:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
