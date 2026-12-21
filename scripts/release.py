#!/usr/bin/env python3
"""Unified release helper & verifier for nxohos.

Ensures every GitHub Release includes:
- A valid, signed HarmonyOS HAP (`dmhost-signed.hap`) containing `libs/arm64-v8a/libdmhost.so`
- CI-generated `libdmhost.so`, `nxohos-runtime-<tag>.tar.gz`, `SHA256SUMS.txt`
- Windows standalone packager `nx2ohos-Studio-windows-x64.zip`
- Accurate `Full Changelog` compare range against the immediately preceding `v*` tag

Usage:
    python scripts/release.py --tag v0.8.0                 # Full release flow + verify
    python scripts/release.py --tag v0.8.0 --upload-only   # Build/upload signed HAP + verify
    python scripts/release.py --tag v0.8.0 --verify-only   # Verify published GitHub Release assets
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NESTED = ROOT / "nx2ohos" / "nxnative"
MKHAP = NESTED / "dm" / "ohos" / "mkhap.py"
BUILD_OHOS = NESTED / "dm" / "ohos" / "build_ohos.py"
RELEASE_SO = NESTED / "dm" / "ohos" / "out" / "runtime-release" / "libdmhost.so"
GEN_CHANGELOG = ROOT / "scripts" / "gen_changelog.py"
DEFAULT_REPO = "hashiqi12138/nxohos"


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


def validate_hap_file(hap_path: Path, min_bytes: int = 1_000_000) -> dict[str, object]:
    """Validate that `hap_path` is a non-empty ZIP archive containing `libs/arm64-v8a/libdmhost.so`."""
    if not hap_path.is_file():
        raise RuntimeError(f"HAP file not found: {hap_path}")
    size = hap_path.stat().st_size
    if size < min_bytes:
        raise RuntimeError(f"HAP file too small ({size} bytes < {min_bytes}): {hap_path}")
    try:
        with zipfile.ZipFile(hap_path, "r") as zf:
            names = set(zf.namelist())
    except zipfile.BadZipFile as exc:
        raise RuntimeError(f"HAP file is not a valid ZIP archive: {hap_path}") from exc
    so_entry = "libs/arm64-v8a/libdmhost.so"
    if so_entry not in names:
        raise RuntimeError(f"HAP archive missing native library {so_entry}: {hap_path}")
    return {"path": str(hap_path), "size": size, "entries": len(names), "has_libdmhost": True}


def find_previous_tag(tag: str, cwd: Path = ROOT) -> str | None:
    """Return the version tag immediately preceding `tag` sorted by semver descending."""
    raw = capture(["git", "tag", "--list", "v*", "--sort=-v:refname"], cwd=cwd)
    tags = [line.strip() for line in raw.splitlines() if line.strip()]
    if tag in tags:
        idx = tags.index(tag)
        return tags[idx + 1] if idx + 1 < len(tags) else None
    return tags[0] if tags else None


def check_previous_tag_ancestor(prev_tag: str | None, cwd: Path = ROOT) -> None:
    """Fail if `prev_tag` is not an ancestor of HEAD (prevents skipped Full Changelog ranges)."""
    if not prev_tag:
        return
    res = subprocess.run(
        ["git", "merge-base", "--is-ancestor", prev_tag, "HEAD"],
        cwd=str(cwd),
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"Previous release tag {prev_tag} is NOT an ancestor of HEAD. "
            f"Run `git fetch origin && git merge origin/main` before tagging so Full Changelog is contiguous."
        )


def verify_release_assets(
    tag: str,
    repo: str = DEFAULT_REPO,
    *,
    require_studio: bool = True,
    expected_prev_tag: str | None = None,
) -> list[str]:
    """Verify a published GitHub Release has all required assets (including dmhost-signed.hap) and changelog range."""
    res = subprocess.run(
        ["gh", "release", "view", tag, "-R", repo, "--json", "tagName,body,assets"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if res.returncode != 0:
        return [f"GitHub Release {tag} not found or inaccessible: {res.stderr.strip()}"]
    data = json.loads(res.stdout)
    assets = {a["name"]: int(a.get("size", 0)) for a in data.get("assets", [])}
    errors: list[str] = []

    required: list[tuple[str, int]] = [
        ("dmhost-signed.hap", 1_000_000),
        ("libdmhost.so", 1_000_000),
        (f"nxohos-runtime-{tag}.tar.gz", 1_000_000),
        ("SHA256SUMS.txt", 32),
    ]
    if require_studio:
        required.append(("nx2ohos-Studio-windows-x64.zip", 10_000_000))

    for name, min_size in required:
        if name not in assets:
            errors.append(f"Missing required release asset: {name}")
        elif assets[name] < min_size:
            errors.append(f"Release asset {name} too small: {assets[name]} bytes < {min_size}")

    body = data.get("body") or ""
    if expected_prev_tag:
        m = re.search(r"/compare/([^/\s]+)\.\.\.([^\s)\]]+)", body)
        if m:
            got_prev, got_curr = m.group(1), m.group(2)
            if got_prev != expected_prev_tag or got_curr != tag:
                errors.append(
                    f"Full Changelog compare mismatch: got {got_prev}...{got_curr}, "
                    f"expected {expected_prev_tag}...{tag}"
                )
    return errors


def wait_for_release_workflow(tag: str, repo: str = DEFAULT_REPO, timeout_s: int = 900) -> None:
    """Wait until GitHub Actions `release.yml` creates the release for `tag`."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        res = subprocess.run(
            ["gh", "release", "view", tag, "-R", repo, "--json", "url"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        if res.returncode == 0:
            return
        print(f"waiting for GitHub Release {tag} from release.yml...", flush=True)
        time.sleep(15)
    raise RuntimeError(f"Timed out waiting for GitHub Release {tag} to be created")


def build_and_validate_hap(tag: str, out_dir: Path) -> Path:
    """Build stripped release libdmhost.so and signed dmhost-signed.hap, then verify ZIP contents."""
    run([sys.executable, str(BUILD_OHOS), "--lib", "--release"])
    if not RELEASE_SO.is_file():
        raise RuntimeError(f"Missing release shared library: {RELEASE_SO}")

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
    info = validate_hap_file(signed_hap)
    print(f"Verified signed HAP: {signed_hap} ({info['size']} bytes, {info['entries']} entries)")
    return signed_hap


def main() -> int:
    ap = argparse.ArgumentParser(description="Build signed HAP, publish, and verify a full nxohos release.")
    ap.add_argument("--tag", required=True, help="Release tag, e.g. v0.8.0")
    ap.add_argument("--repo", default=DEFAULT_REPO, help="GitHub repo (owner/name)")
    ap.add_argument("--skip-checks", action="store_true", help="Skip nxeng check --all --build")
    ap.add_argument("--upload-only", action="store_true", help="Only build/upload dmhost-signed.hap to an existing release and verify")
    ap.add_argument("--verify-only", action="store_true", help="Only verify assets & changelog of an existing GitHub Release")
    ap.add_argument("--no-studio-check", action="store_true", help="Do not require nx2ohos-Studio-windows-x64.zip during verify")
    ap.add_argument("--out", default=str(ROOT / ".tmp" / "release_dist"), help="Output folder for release HAP")
    args = ap.parse_args()

    tag = args.tag.strip()
    if not tag.startswith("v"):
        raise SystemExit(f"Tag must start with 'v', got: {tag!r}")

    prev_tag = find_previous_tag(tag)

    if args.verify_only:
        errors = verify_release_assets(
            tag,
            args.repo,
            require_studio=not args.no_studio_check,
            expected_prev_tag=prev_tag,
        )
        if errors:
            for err in errors:
                print(f"[FAIL] {err}", file=sys.stderr)
            return 1
        print(f"[PASS] Release {tag} verified (dmhost-signed.hap + runtime + studio + checksums + changelog)")
        return 0

    out_dir = Path(args.out) / tag
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Verify gh CLI authentication upfront before touching tags
    run(["gh", "auth", "status"])

    if args.upload_only:
        signed_hap = build_and_validate_hap(tag, out_dir)
        run(["gh", "release", "upload", tag, str(signed_hap), "--clobber", "-R", args.repo])
        errors = verify_release_assets(
            tag,
            args.repo,
            require_studio=not args.no_studio_check,
            expected_prev_tag=prev_tag,
        )
        if errors:
            for err in errors:
                print(f"[FAIL] {err}", file=sys.stderr)
            return 1
        print(f"[PASS] Uploaded dmhost-signed.hap and verified release {tag}")
        return 0

    # 2. Ensure previous tag is an ancestor of HEAD (prevents skipped changelog ranges)
    check_previous_tag_ancestor(prev_tag)

    # 3. Run full offline gates unless skipped
    if not args.skip_checks:
        run([sys.executable, "-u", str(ROOT / "scripts" / "nxeng.py"), "check", "--all", "--build"])

    # 4. Generate changelog & embedded hap changelog.json
    run([sys.executable, str(GEN_CHANGELOG), "--next-tag", tag])

    # 5. Build stripped Release libdmhost.so & signed HAP
    signed_hap = build_and_validate_hap(tag, out_dir)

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
    wait_for_release_workflow(tag, repo=args.repo)
    run(["gh", "release", "upload", tag, str(signed_hap), "--clobber", "-R", args.repo])

    # 9. Final completeness verification (retry briefly while studio-windows job finishes attaching)
    errors: list[str] = []
    for _ in range(12):
        errors = verify_release_assets(
            tag,
            args.repo,
            require_studio=not args.no_studio_check,
            expected_prev_tag=prev_tag,
        )
        if not errors:
            break
        if all("nx2ohos-Studio-windows-x64.zip" in e for e in errors):
            print("waiting for studio-windows job to attach nx2ohos-Studio-windows-x64.zip...", flush=True)
            time.sleep(20)
            continue
        break

    if errors:
        for err in errors:
            print(f"[FAIL] {err}", file=sys.stderr)
        return 1
    run(["gh", "release", "view", tag, "-R", args.repo])
    print(f"[PASS] Release {tag} fully verified!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
