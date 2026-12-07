#!/usr/bin/env python3
"""shader_loop — closed loop for runtime missing shaders (detect -> pull DMSC -> translate -> pack).

The Vulkan host already saves every missing runtime shader it observes to:
    <DM_ROOT>/captured_shaders/<16-hex-key>.bin   ("DMSC" + u32 nctl + u32 ncode + ctl + code)

This tool closes the loop back to the PC toolchain:
  1. inspect   parse hilog / verify report for shader coverage & missing keys
  2. pull      pull captured_shaders/*.bin from the device and verify DMSC magic/length/SHA-256
  3. plan/run  emit (or execute) shader_vk.py --capture + pack_game.py incremental shaders .nxpk

    python scripts/shader_loop.py inspect <hilog-or-report> [--json]
    python scripts/shader_loop.py pull <title id|name> [--out DIR] [--pkg DIR] [--apply] [--json]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import struct
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import nxctl  # noqa: E402

REPO = HERE.parent
NESTED = REPO / "nx2ohos" / "nxnative"
DMSC_MAGIC = b"DMSC"

MISSING_KEY_RE = re.compile(r"shader\s+([0-9a-fA-F]{16})\b[^.\n]*not in the bundle", re.I)
CAPTURED_KEY_RE = re.compile(r"shader\s+([0-9a-fA-F]{16})\b[^.\n]*(?:saved to|captured in)\s+(\S+)", re.I)


def extract_missing_from_log(text: str) -> dict:
    """Extract shader coverage denominator and distinct missing/captured 16-hex keys from hilog."""
    coverage = None
    missing_keys: list[str] = []
    captured_keys: list[str] = []
    seen_m: set[str] = set()
    seen_c: set[str] = set()

    for line in text.splitlines():
        m_cov = nxctl.COVERAGE_RE.search(line)
        if m_cov:
            coverage = {
                "in_bundle": int(m_cov.group(1)),
                "requested": int(m_cov.group(2)),
                "percent": float(m_cov.group(3)),
                "missing": int(m_cov.group(4)),
            }
        m_key = MISSING_KEY_RE.search(line)
        if m_key:
            k = m_key.group(1).lower()
            if k not in seen_m:
                seen_m.add(k)
                missing_keys.append(k)
        m_cap = CAPTURED_KEY_RE.search(line)
        if m_cap:
            k = m_cap.group(1).lower()
            if k not in seen_c:
                seen_c.add(k)
                captured_keys.append(k)

    return {
        "coverage": coverage,
        "missing_keys": missing_keys,
        "captured_keys": captured_keys,
        "missing_count": coverage["missing"] if coverage else len(missing_keys),
    }


def validate_dmsc(path: Path) -> dict:
    """Validate one captured_shaders/<key>.bin DMSC file (magic, lengths, and SHA-256 key match)."""
    name = path.name
    key_stem = path.stem.lower()
    if not re.fullmatch(r"[0-9a-f]{16}", key_stem):
        return {"ok": False, "file": name, "reason": "filename stem is not a 16-hex shader key"}
    try:
        data = path.read_bytes()
    except OSError as e:
        return {"ok": False, "file": name, "reason": f"unreadable: {e}"}
    if len(data) < 12 or data[:4] != DMSC_MAGIC:
        return {"ok": False, "file": name, "reason": "missing DMSC magic header"}
    nctl, ncode = struct.unpack_from("<II", data, 4)
    expected = 12 + nctl + ncode
    if len(data) != expected:
        return {"ok": False, "file": name, "reason": f"size mismatch: {len(data)} bytes != expected {expected}"}
    digest_key = hashlib.sha256(data[12:]).hexdigest()[:16]
    if digest_key != key_stem:
        return {"ok": False, "file": name, "reason": f"SHA-256 key mismatch ({digest_key} != {key_stem})"}
    return {"ok": True, "file": name, "key": key_stem, "nctl": nctl, "ncode": ncode, "bytes": len(data)}


def pull_captured_shaders(dev, tid: str, out_dir: Path) -> dict:
    """Pull <GAMES_DIR>/<tid>/captured_shaders/*.bin from device and validate every DMSC blob."""
    remote_dir = f"{nxctl.GAMES_DIR}/{tid}/captured_shaders"
    listing = dev.shell(f"ls -1 {remote_dir} 2>/dev/null")
    names = sorted(ln.strip() for ln in listing.splitlines() if ln.strip().endswith(".bin"))
    out_dir.mkdir(parents=True, exist_ok=True)
    valid: list[dict] = []
    invalid: list[dict] = []
    for name in names:
        dst = out_dir / name
        dev.run("file", "recv", f"{remote_dir}/{name}", str(dst))
        res = validate_dmsc(dst)
        if res["ok"]:
            valid.append(res)
        else:
            invalid.append(res)
    return {
        "title": tid,
        "remote_dir": remote_dir,
        "local_dir": str(out_dir),
        "found": len(names),
        "valid": valid,
        "invalid": invalid,
    }


def build_incremental_commands(
    tid: str,
    capture_dir: Path,
    *,
    pkg_dir: Path | None = None,
    stage_dir: Path | None = None,
    nested: Path = NESTED,
) -> list[dict]:
    """Return exact PC commands to translate captured shaders and pack a shaders-only .nxpk update."""
    pkg = str(pkg_dir) if pkg_dir else "<shader_package_dir>"
    stage = stage_dir or (capture_dir.parent / f"{tid}-shaders-stage")
    nxpk_out = capture_dir.parent / f"{tid}-shaders.nxpk"
    return [
        {
            "step": "translate_shaders",
            "env": {"DM_GAME": tid.upper(), "PYTHONUTF8": "1"},
            "cmd": [
                sys.executable,
                str(nested / "dm" / "tools" / "shader_vk.py"),
                pkg,
                str(stage / "shaders.dmsv"),
                "--capture",
                str(capture_dir),
            ],
        },
        {
            "step": "pack_incremental_nxpk",
            "env": {"PYTHONUTF8": "1"},
            "cmd": [
                sys.executable,
                str(nested / "dm" / "tools" / "pack_game.py"),
                "--pack",
                str(stage),
                "--title",
                tid.upper(),
                "--out",
                str(nxpk_out),
            ],
        },
    ]


def apply_incremental(commands: list[dict], *, runner=None) -> list[dict]:
    """Execute the incremental shader rebuild commands, stopping on first failure."""
    run_fn = runner or subprocess.run
    out: list[dict] = []
    for item in commands:
        env = dict(os.environ, **item["env"])
        # Ensure output parent exists for translate step.
        if item["step"] == "translate_shaders":
            Path(item["cmd"][3]).parent.mkdir(parents=True, exist_ok=True)
        p = run_fn(item["cmd"], env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
        out.append({"step": item["step"], "returncode": p.returncode, "tail": (p.stdout or p.stderr or "").strip()[-200:]})
        if p.returncode != 0:
            break
    return out


def _inspect_input(path: Path) -> dict:
    raw = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix.lower() == ".json":
        try:
            rep = json.loads(raw)
        except ValueError as e:
            raise ValueError(f"{path}: invalid JSON ({e})") from None
        log_path = ((rep.get("evidence") or {}).get("log") or {}).get("path")
        if log_path and Path(log_path).is_file():
            raw = Path(log_path).read_text(encoding="utf-8", errors="replace")
        else:
            raw = "\n".join(rep.get("red") or [])
            cov = (rep.get("readings") or {}).get("shader_coverage")
            res = extract_missing_from_log(raw)
            if cov and not res["coverage"]:
                res["coverage"] = cov
                res["missing_count"] = cov.get("missing", res["missing_count"])
            return res
    return extract_missing_from_log(raw)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="shader_loop", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("inspect", help="inspect hilog or verify JSON for missing shaders")
    pi.add_argument("source", type=Path)
    pi.add_argument("--json", action="store_true")

    pp = sub.add_parser("pull", help="pull captured_shaders/*.bin from device and plan/run rebuild")
    pp.add_argument("title")
    pp.add_argument("--device", default=None)
    pp.add_argument("--out", type=Path, default=None)
    pp.add_argument("--pkg", type=Path, default=None, help="shader package dir required for --apply")
    pp.add_argument("--apply", action="store_true", help="execute shader_vk.py --capture + pack_game.py")
    pp.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)
    if args.cmd == "inspect":
        try:
            res = _inspect_input(args.source)
        except (OSError, ValueError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            cov = res["coverage"]
            if cov:
                print(f"shader coverage: {cov['in_bundle']}/{cov['requested']} ({cov['percent']:.1f}%), {cov['missing']} missing")
            print(f"missing keys: {len(res['missing_keys'])}, captured on device: {len(res['captured_keys'])}")
            for k in res["missing_keys"][:15]:
                print(f"  {k}")
        return 1 if res["missing_count"] > 0 else 0

    dev = nxctl.Device(args.device)
    if not dev.connect():
        print(f"device {dev.target}: not reachable", file=sys.stderr)
        return nxctl.EXIT_UNREACHABLE
    tid = nxctl.resolve_title(dev, args.title)
    if not tid:
        return nxctl.EXIT_FAIL

    out_dir = args.out or (REPO / ".tmp" / "captured_shaders" / tid)
    pulled = pull_captured_shaders(dev, tid, out_dir)
    cmds = build_incremental_commands(tid, out_dir, pkg_dir=args.pkg)
    pulled["commands"] = cmds

    ok = not pulled["invalid"]
    if args.apply:
        if not args.pkg:
            print("error: --apply requires --pkg <shader_package_dir>", file=sys.stderr)
            return 2
        exec_res = apply_incremental(cmds)
        pulled["applied"] = exec_res
        ok = ok and all(r["returncode"] == 0 for r in exec_res)

    if args.json:
        print(json.dumps(pulled, ensure_ascii=False, indent=2))
    else:
        print(f"{tid}: pulled {pulled['found']} file(s) -> {len(pulled['valid'])} valid, {len(pulled['invalid'])} invalid")
        for c in cmds:
            print(f"  [{c['step']}] {' '.join(c['cmd'])}")
    return 0 if ok else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
