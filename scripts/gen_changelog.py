#!/usr/bin/env python3
"""Auto-collect git history into CHANGELOG.md and in-app rawfile/changelog.json.

Groups commits across release tags (`v*`) and optional `--next-tag` for unreleased
commits on HEAD, collecting entries from both the outer repo and the nested
`nx2ohos/nxnative` submodule.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NESTED = ROOT / "nx2ohos" / "nxnative"
DEFAULT_MD = ROOT / "CHANGELOG.md"
DEFAULT_JSON = (
    NESTED
    / "dm"
    / "ohos"
    / "hap"
    / "entry"
    / "src"
    / "main"
    / "resources"
    / "rawfile"
    / "changelog.json"
)

_CAT_ORDER = [
    ("feat", "新特性"),
    ("fix", "问题修复"),
    ("perf", "性能优化"),
    ("docs", "文档与验证"),
    ("other", "工程与维护"),
]
_CONV_RE = re.compile(r"^(feat|fix|perf|docs|chore|ci|refactor|build|test)(?:\(([^)]+)\))?!?:\s*(.+)$")


def _git(repo: Path, args: list[str]) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return res.stdout if res.returncode == 0 else ""


def list_tags(repo: Path) -> list[tuple[str, str]]:
    """Return [(tag_name, YYYY-MM-DD)] sorted oldest -> newest by tagger/committer date."""
    out = _git(repo, ["tag", "-l", "v*", "--sort=creatordate", "--format=%(refname:short)|%(creatordate:short)"])
    tags: list[tuple[str, str]] = []
    for line in out.splitlines():
        if "|" not in line:
            continue
        name, date = line.split("|", 1)
        name = name.strip()
        if name:
            tags.append((name, date.strip()))
    return tags


def parse_commit_line(subject: str) -> tuple[str, str]:
    """Classify a git commit subject into (category_key, cleaned_text)."""
    s = subject.strip()
    m = _CONV_RE.match(s)
    if not m:
        return "other", s
    kind, scope, msg = m.group(1), m.group(2), m.group(3).strip()
    cat = kind if kind in ("feat", "fix", "perf", "docs") else "other"
    text = f"[{scope}] {msg}" if scope else msg
    return cat, text


def _collect_range_commits(repo: Path, rev_range: str) -> list[str]:
    out = _git(repo, ["log", "--no-merges", "--format=%s", rev_range])
    return [line.strip() for line in out.splitlines() if line.strip()]


def _submodule_sha(outer: Path, ref: str) -> str:
    out = _git(outer, ["ls-tree", ref, "nx2ohos/nxnative"])
    parts = out.strip().split()
    return parts[2] if len(parts) >= 3 else ""


def collect_releases(
    outer: Path = ROOT,
    nested: Path = NESTED,
    next_tag: str = "",
    next_date: str = "",
) -> list[dict]:
    """Build structured release list newest-first."""
    tags = list_tags(outer)
    windows: list[tuple[str, str, str, str]] = []
    prev_ref = ""
    for name, date in tags:
        rev_range = f"{prev_ref}..{name}" if prev_ref else name
        windows.append((name, date, prev_ref, name))
        prev_ref = name

    head_sha = _git(outer, ["rev-parse", "HEAD"]).strip()
    prev_sha = _git(outer, ["rev-parse", f"{prev_ref}^{{commit}}"]).strip() if prev_ref else ""
    if head_sha and head_sha != prev_sha and (not next_tag or next_tag not in {t[0] for t in tags}):
        label = next_tag or "Unreleased"
        date = next_date or _git(outer, ["show", "-s", "--format=%cs", "HEAD"]).strip()
        windows.append((label, date, prev_ref, "HEAD"))

    releases: list[dict] = []
    for version, date, start_ref, end_ref in reversed(windows):
        rev_range = f"{start_ref}..{end_ref}" if start_ref else end_ref
        subjects = _collect_range_commits(outer, rev_range)
        if nested.exists():
            sub_end = _git(nested, ["rev-parse", "HEAD"]).strip() if end_ref == "HEAD" else _submodule_sha(outer, end_ref)
            sub_start = _submodule_sha(outer, start_ref) if start_ref else ""
            if sub_end and sub_end != sub_start:
                sub_range = f"{sub_start}..{sub_end}" if sub_start else sub_end
                subjects.extend(_collect_range_commits(nested, sub_range))

        buckets: dict[str, list[str]] = {k: [] for k, _ in _CAT_ORDER}
        seen: set[str] = set()
        for subj in subjects:
            if subj.startswith("chore(list): regenerate") or subj.startswith("chore(changelog):"):
                continue
            cat, text = parse_commit_line(subj)
            if text not in seen:
                seen.add(text)
                buckets[cat].append(text)

        sections = [
            {"key": k, "title": title, "items": buckets[k]}
            for k, title in _CAT_ORDER
            if buckets[k]
        ]
        releases.append({"version": version, "date": date, "sections": sections})
    return releases


def render_markdown(releases: list[dict], only_version: str = "") -> str:
    """Render releases to Markdown (full CHANGELOG.md or single-tag release notes)."""
    selected = [r for r in releases if not only_version or r["version"] == only_version]
    lines: list[str] = []
    if not only_version:
        lines.extend(["# 更新日志 (Changelog)", ""])
    for rel in selected:
        header = f"## {rel['version']}" + (f" ({rel['date']})" if rel["date"] else "")
        lines.append(header)
        lines.append("")
        for sec in rel["sections"]:
            lines.append(f"### {sec['title']}")
            for item in sec["items"]:
                lines.append(f"- {item}")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Generate CHANGELOG.md and in-app changelog.json")
    ap.add_argument("--next-tag", default="", help="Tag name to label commits after the latest tag")
    ap.add_argument("--next-date", default="", help="Override date (YYYY-MM-DD) for --next-tag")
    ap.add_argument("--notes", default="", help="Print Markdown release notes for a single version tag and exit")
    ap.add_argument("--md-out", default=str(DEFAULT_MD), help="Markdown output path")
    ap.add_argument("--json-out", default=str(DEFAULT_JSON), help="JSON output path for HAP rawfile")
    args = ap.parse_args(argv)

    releases = collect_releases(next_tag=args.next_tag, next_date=args.next_date)
    if args.notes:
        sys.stdout.write(render_markdown(releases, only_version=args.notes))
        return 0

    md_path = Path(args.md_out)
    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text(render_markdown(releases), encoding="utf-8")

    json_path = Path(args.json_out)
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(
        json.dumps({"releases": releases}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"changelog: wrote {len(releases)} release(s) to {md_path} and {json_path}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
