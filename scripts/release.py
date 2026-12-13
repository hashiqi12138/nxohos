#!/usr/bin/env python3
"""Unified release helper for nxohos.

Ensures every GitHub Release includes a signed HarmonyOS HAP (`dmhost-signed.hap`)
in addition to the CI-generated `libdmhost.so`, `nxohos-runtime-<tag>.tar.gz`,
and `SHA256SUMS.txt`.

Usage:
    python scripts/release.py --tag v0.5.0
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NESTED = ROOT / "nx2ohos" / "nxnative"
MKHAP = NESTED / "dm" / "ohos" / "mkhap.py"
BUILD_OHOS = NESTED / "dm" / "ohos" / "build_ohos.py"
RELEASE_SO = NESTED / "dm" / "ohos" / "out" / "runtime-release" / "libdmhost.so"
GEN_CHANGELOG = ROOT / "scripts" / "gen_changelog.py"


def run(cmd: list[str], cwd: Path = ROOT, env: dict[str, str] | None = None) -> None:
    print(f"+ ({cwd.name}) {' '.join(cmd)}", flush=True)
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    merged_env.setdefault("PYTHONUTF8", "1")
    merged_env.setdefault("PYTHONIOENCODING", "utf-8")
    subprocess.run(cmd, cwd=str(cwd), env=merged_env, check=True)


def capture(cmd: list[str], cwd: Path = ROOT) -> str:
    return subprocess.check_output(cmd, cwd=str(cwd), text=True, encoding="utf-8").strip()


def wait_for_release_workflow(tag: str, timeout_s: int = 900) -> None:
    """Wait until GitHub Actions `release.yml` creates the release for `tag`."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        res = subprocess.run(
            ["gh", "release", "view", tag, "-R", "hashiqi12138/nxohos", "--json", "url"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        if res.returncode == 0:
            return
        print(f"waiting for GitHub Release {tag} from release.yml...", flush=True)
        time.sleep(15)
    raise RuntimeError(f"Timed out waiting for GitHub Release {tag} to be created")


def main() -> int:
    ap = argparse.ArgumentParser(description="Build signed HAP and publish a full nxohos release.")
    ap.add_argument("--tag", required=True, help="Release tag, e.g. v0.5.0")
    ap.add_argument("--skip-checks", action="store_true", help="Skip nxeng check --all --build")
    ap.add_argument("--out", default=str(ROOT / ".tmp" / "release_dist"), help="Output folder for release HAP")
    args = ap.parse_args()

    tag = args.tag.strip()
    if not tag.startswith("v"):
        raise SystemExit(f"Tag must start with 'v', got: {tag!r}")

    out_dir = Path(args.out) / tag
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Verify gh CLI authentication upfront before touching tags
    run(["gh", "auth", "status"])

    # 2. Run full offline gates unless skipped
    if not args.skip_checks:
        run([sys.executable, "-u", str(ROOT / "scripts" / "nxeng.py"), "check", "--all", "--build"])

    # 3. Build stripped Release libdmhost.so
    run([sys.executable, str(BUILD_OHOS), "--lib", "--release"])
    if not RELEASE_SO.is_file():
        raise RuntimeError(f"Missing release shared library: {RELEASE_SO}")

    # 4. Generate changelog & embedded hap changelog.json
    run([sys.executable, str(GEN_CHANGELOG), "--next-tag", tag])

    # 5. Build signed HAP (must succeed and produce dmhost-signed.hap)
    run(
        [
            sys.executable,
            str(MKHAP),
            "--mode",
            "release",
            "--lib",
            str(RELEASE_SO),
            "--out",
            str(out_dir),
        ],
        env={"DM_RELEASE_TAG": tag},
    )
    signed_hap = out_dir / "dmhost-signed.hap"
    if not signed_hap.is_file() or signed_hap.stat().st_size == 0:
        raise RuntimeError(f"Expected non-empty signed HAP at {signed_hap}")
    print(f"Verified signed HAP: {signed_hap} ({signed_hap.stat().st_size} bytes)")

    # 6. Commit any changelog updates in nested and outer repos
    if capture(["git", "status", "--porcelain"], cwd=NESTED):
        run(["git", "add", "dm/ohos/hap/entry/src/main/resources/rawfile/changelog.json"], cwd=NESTED)
        if capture(["git", "diff", "--cached", "--name-only"], cwd=NESTED):
            run(["git", "commit", "-m", f"chore(hap): update embedded changelog.json for {tag}"], cwd=NESTED)
        run(["git", "push", "origin", "HEAD:main"], cwd=NESTED)

    if capture(["git", "status", "--porcelain"], cwd=ROOT):
        run(["git", "add", "CHANGELOG.md", "nx2ohos/nxnative"], cwd=ROOT)
        if capture(["git", "diff", "--cached", "--name-only"], cwd=ROOT):
            run(["git", "commit", "-m", f"chore(release): prepare {tag}"], cwd=ROOT)
    run(["git", "push", "origin", "HEAD:main"], cwd=ROOT)

    # 7. Create/push release branch & tag
    run(["git", "branch", "-f", f"release/{tag}", "HEAD"], cwd=ROOT)
    run(["git", "push", "origin", f"release/{tag}"], cwd=ROOT)
    run(["git", "tag", "-a", tag, "-m", f"Release {tag}"], cwd=ROOT)
    run(["git", "push", "origin", tag], cwd=ROOT)

    # 8. Wait for release.yml and attach dmhost-signed.hap
    wait_for_release_workflow(tag)
    run(["gh", "release", "upload", tag, str(signed_hap), "--clobber", "-R", "hashiqi12138/nxohos"])
    run(["gh", "release", "view", tag, "-R", "hashiqi12138/nxohos"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
