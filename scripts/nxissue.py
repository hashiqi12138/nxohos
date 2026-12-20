#!/usr/bin/env python3
"""nxissue — GitHub issue monitor, draft-reply, user-confirmed branch & device verify workflow.

Subcommands:
    python scripts/nxissue.py poll     [--repo OWNER/REPO] [--state open] [--limit 20] [--json]
    python scripts/nxissue.py triage   <number> [--repo OWNER/REPO] [--json]
    python scripts/nxissue.py reply    <number> [--repo OWNER/REPO] [--body TEXT | --file PATH] [--post] [--label LABEL]
    python scripts/nxissue.py branch   <number> [--kind fix|feat] [--slug SLUG] [--base main] [--dry-run]
    python scripts/nxissue.py verify   <number> [--title ID] [--route auto] [--build-hap] [--skip-gates] [--dry-run]

Safety rules:
- `poll` and `triage` are read-only and never post to GitHub.
- `reply` prints the draft reply and only posts when `--post` is explicitly passed.
- `branch` creates a branch only after user confirmation (or explicit invocation of `branch`).
- `verify` runs `nxeng.py check --changed --fast` and optionally `mkhap.py --install` + `nxctl.py verify`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
STATE_DIR = REPO / ".tmp" / "issues"
STATE_FILE = STATE_DIR / "seen.json"
DEFAULT_REPO = "hashiqi12138/nxohos"

FEATURE_KEYWORDS: dict[str, tuple[str, dict[str, Any]]] = {
    "fps": (
        "FPS 显示设置",
        {
            "status": "supported",
            "detail": (
                "已支持。可在「设置 → 游戏内显示 FPS」或游戏内顶部胶囊菜单切换显示，"
                "点击角落 FPS 胶囊可在精简模式（fps + ms）与扩展模式（fps + 10s 均帧 + ms + F#）间切换。"
            ),
            "code_refs": [
                "nx2ohos/nxnative/dm/ohos/hap/entry/src/main/ets/pages/SettingsPage.ets",
                "nx2ohos/nxnative/dm/ohos/hap/entry/src/main/ets/components/InGameHud.ets",
            ],
        },
    ),
    "金手指": (
        "金手指（Cheats / 内存修改）",
        {
            "status": "planned",
            "detail": (
                "当前尚未支持。需要将 Atmosphere/IPS/PCHTXT 或实时内存读写桥接到 "
                "dm/host/loader.c 与 NAPI/ArkTS 游戏设置页。"
            ),
            "code_refs": [
                "nx2ohos/nxnative/dm/host/loader.c",
                "nx2ohos/nxnative/dm/ohos/napi_bridge.c",
            ],
        },
    ),
    "cheat": (
        "金手指（Cheats）",
        {
            "status": "planned",
            "detail": "当前尚未支持。需要在宿主加载/运行时增加金手指解析与内存写入接口。",
            "code_refs": ["nx2ohos/nxnative/dm/host/loader.c"],
        },
    ),
    "插帧": (
        "插帧（Frame Generation / 帧插值）",
        {
            "status": "planned",
            "detail": (
                "当前尚未支持。Vulkan 重放后端（dm/gfx/vk/）当前按原始提交节奏上屏，"
                "需评估鸿蒙真机算力与帧同步管线后再决定是否引入。"
            ),
            "code_refs": [
                "nx2ohos/nxnative/dm/gfx/vk/",
                "nx2ohos/nxnative/dm/ohos/gfx_vk_present_ohos.c",
            ],
        },
    ),
    "画面比例": (
        "画面比例设置（Aspect Ratio / 缩放模式）",
        {
            "status": "planned",
            "detail": (
                "当前尚未开放用户可调的画面比例选项（16:9 / 拉伸全屏 / 原始比例）。"
                "可在 Index.ets XComponent 布局与 gfx_vk_present_ohos.c swapchain viewport 中扩展。"
            ),
            "code_refs": [
                "nx2ohos/nxnative/dm/ohos/hap/entry/src/main/ets/pages/Index.ets",
                "nx2ohos/nxnative/dm/ohos/gfx_vk_present_ohos.c",
            ],
        },
    ),
    "aspect": (
        "画面比例设置（Aspect Ratio）",
        {
            "status": "planned",
            "detail": "当前尚未开放画面比例切换，可在 Index.ets 与 Vulkan swapchain viewport 中实现。",
            "code_refs": ["nx2ohos/nxnative/dm/ohos/gfx_vk_present_ohos.c"],
        },
    ),
}

BUG_KEYWORDS = ("崩溃", "闪退", "黑屏", "花屏", "卡死", "报错", "crash", "hang", "black screen", "bug", "error", "fail")


def _run(cmd: list[str], cwd: Path = REPO, timeout: int = 30, retries: int = 0) -> subprocess.CompletedProcess[str]:
    last: subprocess.CompletedProcess[str] | None = None
    for attempt in range(retries + 1):
        last = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )
        if last.returncode == 0 or attempt >= retries:
            return last
    assert last is not None
    return last


def _issue_digest(issue: dict[str, Any]) -> str:
    payload = json.dumps(
        {
            "title": issue.get("title", ""),
            "body": issue.get("body", ""),
            "state": issue.get("state", ""),
            "comments": [
                {"id": c.get("id"), "updatedAt": c.get("updatedAt"), "body": c.get("body", "")}
                for c in (issue.get("comments") or [])
            ],
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def load_seen_state(path: Path = STATE_FILE) -> dict[str, Any]:
    if not path.is_file():
        return {"issues": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("issues"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"issues": {}}


def save_seen_state(state: dict[str, Any], path: Path = STATE_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def fetch_issues(repo: str = DEFAULT_REPO, state: str = "open", limit: int = 20) -> list[dict[str, Any]]:
    fields = "number,title,body,state,author,labels,createdAt,updatedAt,url,comments"
    p = _run(
        ["gh", "issue", "list", "--repo", repo, "--state", state, "--limit", str(limit), "--json", fields],
        timeout=45,
        retries=2,
    )
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip() or f"gh issue list failed ({p.returncode})")
    data = json.loads(p.stdout or "[]")
    if not isinstance(data, list):
        raise RuntimeError("unexpected gh issue list payload")
    return data


def fetch_issue(number: int, repo: str = DEFAULT_REPO) -> dict[str, Any]:
    fields = "number,title,body,state,author,labels,createdAt,updatedAt,url,comments"
    p = _run(["gh", "issue", "view", str(number), "--repo", repo, "--json", fields], timeout=45, retries=2)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip() or f"gh issue view #{number} failed ({p.returncode})")
    data = json.loads(p.stdout)
    if not isinstance(data, dict):
        raise RuntimeError("unexpected gh issue view payload")
    return data


def poll_issues(
    repo: str = DEFAULT_REPO,
    state_filter: str = "open",
    limit: int = 20,
    state_path: Path = STATE_FILE,
    update_state: bool = True,
) -> dict[str, Any]:
    issues = fetch_issues(repo=repo, state=state_filter, limit=limit)
    seen = load_seen_state(state_path)
    known = seen.setdefault("issues", {})

    new_items: list[dict[str, Any]] = []
    updated_items: list[dict[str, Any]] = []
    unchanged_items: list[dict[str, Any]] = []

    for issue in issues:
        num = str(issue["number"])
        digest = _issue_digest(issue)
        prev = known.get(num)
        entry = {
            "number": issue["number"],
            "title": issue.get("title", ""),
            "author": (issue.get("author") or {}).get("login", ""),
            "comments_count": len(issue.get("comments") or []),
            "url": issue.get("url", ""),
            "digest": digest,
        }
        if prev is None:
            new_items.append(entry)
        elif prev.get("digest") != digest:
            updated_items.append(entry)
        else:
            unchanged_items.append(entry)

        if update_state:
            known[num] = {
                "digest": digest,
                "title": issue.get("title", ""),
                "last_seen_at": datetime.now(timezone.utc).isoformat(),
            }

    if update_state:
        seen["repo"] = repo
        seen["last_poll_at"] = datetime.now(timezone.utc).isoformat()
        save_seen_state(seen, state_path)

    return {
        "repo": repo,
        "total": len(issues),
        "new": new_items,
        "updated": updated_items,
        "unchanged": unchanged_items,
    }


def classify_issue(issue: dict[str, Any]) -> dict[str, Any]:
    title = issue.get("title", "") or ""
    body = issue.get("body", "") or ""
    text = f"{title}\n{body}".lower()
    labels = [str(l.get("name", "")).lower() for l in (issue.get("labels") or [])]

    matched_features: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for kw, (label, meta) in FEATURE_KEYWORDS.items():
        if kw in text and label not in seen_names:
            seen_names.add(label)
            matched_features.append({"feature": label, **meta})

    is_bug = any(b in text for b in BUG_KEYWORDS) or "bug" in labels
    owner_login = DEFAULT_REPO.split("/")[0].lower()
    approved_scope: str | None = None
    for c in issue.get("comments") or []:
        c_author = str((c.get("author") or {}).get("login", "")).lower()
        c_body = str(c.get("body", "") or "").strip()
        if c_author == owner_login:
            m = re.match(r"^/(approve|fix|implement)\b(.*)$", c_body, flags=re.IGNORECASE | re.DOTALL)
            if m:
                approved_scope = m.group(2).strip() or "all"
    if "approved" in labels and approved_scope is None:
        approved_scope = "all"
    if is_bug and not matched_features:
        kind = "bug"
    elif matched_features and not is_bug:
        kind = "feature"
    elif is_bug and matched_features:
        kind = "mixed"
    else:
        kind = "question"

    return {
        "number": issue.get("number"),
        "title": title,
        "author": (issue.get("author") or {}).get("login", ""),
        "kind": kind,
        "is_bug": is_bug,
        "features": matched_features,
        "needs_confirmation": approved_scope is None and kind in ("bug", "feature", "mixed"),
        "approved": approved_scope is not None,
        "approved_scope": approved_scope,
        "suggested_branch": build_branch_name(
            issue.get("number", 0),
            kind="fix" if kind == "bug" else "feat",
            slug=_slugify(title),
        ),
    }


def draft_reply(issue: dict[str, Any], analysis: dict[str, Any] | None = None) -> str:
    if analysis is None:
        analysis = classify_issue(issue)
    author = analysis.get("author") or "朋友"
    lines = [f"@{author} 感谢反馈！关于本 Issue 的当前支持状态如下：", ""]

    features = analysis.get("features") or []
    if features:
        supported = [f for f in features if f.get("status") == "supported"]
        planned = [f for f in features if f.get("status") != "supported"]
        if supported:
            lines.append("**已支持的功能：**")
            for f in supported:
                lines.append(f"- **{f['feature']}**：{f['detail']}")
            lines.append("")
        if planned:
            lines.append("**待评估 / 计划实现的功能：**")
            for f in planned:
                lines.append(f"- **{f['feature']}**：{f['detail']}")
            lines.append("")
    elif analysis.get("is_bug"):
        lines.extend(
            [
                "我们已收到该问题反馈。为了更快定位现场，请尽量补充：",
                "- 游戏 Title ID / 游戏名与当前 HAP 构建版本",
                "- 若在游戏内可触发，可通过顶部「菜单 → 上报问题（存档+日志）」导出 `.nxreport` 或提供 `hilog -x -T dmhost` 片段",
                "",
            ]
        )
    else:
        lines.extend(
            [
                "我们已收到你的建议，正在评估可行性与优先级，确认实现方案后会同步进展。",
                "",
            ]
        )

    lines.append("如有补充场景或优先顺序建议，欢迎直接在本 Issue 下回复。")
    return "\n".join(lines)


def post_reply(
    number: int,
    body: str,
    repo: str = DEFAULT_REPO,
    label: str | None = None,
) -> dict[str, Any]:
    p = _run(["gh", "issue", "comment", str(number), "--repo", repo, "--body", body], timeout=45)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip() or f"gh issue comment #{number} failed ({p.returncode})")
    if label:
        _run(["gh", "issue", "edit", str(number), "--repo", repo, "--add-label", label], timeout=30)
    return {"number": number, "repo": repo, "posted": True, "url": p.stdout.strip()}


def _slugify(text: str, max_len: int = 28) -> str:
    ascii_only = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if not ascii_only:
        return "work"
    return ascii_only[:max_len].strip("-") or "work"


def build_branch_name(number: int, kind: str = "fix", slug: str = "work") -> str:
    clean_kind = "fix" if kind == "fix" else "feat"
    clean_slug = _slugify(slug)
    return f"{clean_kind}/issue-{number}-{clean_slug}"


def create_branch(
    number: int,
    kind: str = "fix",
    slug: str | None = None,
    base: str = "main",
    dry_run: bool = False,
) -> dict[str, Any]:
    branch = build_branch_name(number, kind=kind, slug=slug or "work")
    if dry_run:
        return {"branch": branch, "base": base, "created": False, "dry_run": True}

    check = _run(["git", "rev-parse", "--verify", branch])
    if check.returncode == 0:
        sw = _run(["git", "checkout", branch])
        if sw.returncode != 0:
            raise RuntimeError(sw.stderr.strip() or f"git checkout {branch} failed")
        return {"branch": branch, "base": base, "created": False, "checked_out": True}

    p = _run(["git", "checkout", "-b", branch, base])
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip() or f"git checkout -b {branch} {base} failed")
    return {"branch": branch, "base": base, "created": True, "checked_out": True}


def run_verify(
    number: int,
    title_id: str | None = None,
    route: str = "auto",
    build_hap: bool = False,
    skip_gates: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    steps: list[dict[str, Any]] = []
    if not skip_gates:
        cmd = [sys.executable, str(HERE / "nxeng.py"), "check", "--changed", "--fast"]
        steps.append({"name": "offline_gates", "cmd": cmd})
    if build_hap:
        cmd = [sys.executable, str(REPO / "nx2ohos" / "nxnative" / "dm" / "ohos" / "mkhap.py"), "--install"]
        steps.append({"name": "build_install_hap", "cmd": cmd})
    if title_id:
        cmd = [sys.executable, str(HERE / "nxctl.py"), "verify", title_id, "--route", route]
        steps.append({"name": "device_verify", "cmd": cmd})

    if dry_run:
        return {"issue": number, "dry_run": True, "steps": steps, "ok": True}

    results: list[dict[str, Any]] = []
    for step in steps:
        p = _run(step["cmd"], timeout=600)
        results.append(
            {
                "name": step["name"],
                "returncode": p.returncode,
                "ok": p.returncode == 0,
                "stdout_tail": "\n".join(p.stdout.splitlines()[-20:]),
                "stderr_tail": "\n".join(p.stderr.splitlines()[-10:]),
            }
        )
        if p.returncode != 0:
            return {"issue": number, "ok": False, "results": results}
    return {"issue": number, "ok": True, "results": results}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="nxissue", description="GitHub issue monitor & fix-verify workflow")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_poll = sub.add_parser("poll", help="Poll GitHub issues and diff against local seen state")
    p_poll.add_argument("--repo", default=DEFAULT_REPO)
    p_poll.add_argument("--state", default="open", choices=("open", "closed", "all"))
    p_poll.add_argument("--limit", type=int, default=20)
    p_poll.add_argument("--no-save", action="store_true", help="Do not update .tmp/issues/seen.json")
    p_poll.add_argument("--json", action="store_true")

    p_tri = sub.add_parser("triage", help="Classify an issue and generate a draft reply")
    p_tri.add_argument("number", type=int)
    p_tri.add_argument("--repo", default=DEFAULT_REPO)
    p_tri.add_argument("--json", action="store_true")

    p_rep = sub.add_parser("reply", help="Preview or post a reply comment to a GitHub issue")
    p_rep.add_argument("number", type=int)
    p_rep.add_argument("--repo", default=DEFAULT_REPO)
    p_rep.add_argument("--body", default=None)
    p_rep.add_argument("--file", default=None)
    p_rep.add_argument("--label", default=None)
    p_rep.add_argument("--post", action="store_true", help="Actually post to GitHub (default: preview only)")
    p_rep.add_argument("--json", action="store_true")

    p_br = sub.add_parser("branch", help="Create/checkout fix or feat branch for a confirmed issue")
    p_br.add_argument("number", type=int)
    p_br.add_argument("--kind", default="fix", choices=("fix", "feat"))
    p_br.add_argument("--slug", default=None)
    p_br.add_argument("--base", default="main")
    p_br.add_argument("--dry-run", action="store_true")
    p_br.add_argument("--json", action="store_true")

    p_ver = sub.add_parser("verify", help="Run offline gates, optional HAP install, and device verification")
    p_ver.add_argument("number", type=int)
    p_ver.add_argument("--title", default=None, help="Game Title ID or name for nxctl.py verify")
    p_ver.add_argument("--route", default="auto")
    p_ver.add_argument("--build-hap", action="store_true")
    p_ver.add_argument("--skip-gates", action="store_true")
    p_ver.add_argument("--dry-run", action="store_true")
    p_ver.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)

    if args.cmd == "poll":
        res = poll_issues(repo=args.repo, state_filter=args.state, limit=args.limit, update_state=not args.no_save)
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            print(f"[{res['repo']}] total={res['total']} new={len(res['new'])} updated={len(res['updated'])}")
            for item in res["new"]:
                print(f"  NEW     #{item['number']}: {item['title']} (@{item['author']})")
            for item in res["updated"]:
                print(f"  UPDATED #{item['number']}: {item['title']} (comments={item['comments_count']})")
        return 0

    if args.cmd == "triage":
        issue = fetch_issue(args.number, repo=args.repo)
        analysis = classify_issue(issue)
        reply_text = draft_reply(issue, analysis)
        out = {"issue": issue, "analysis": analysis, "draft_reply": reply_text}
        if args.json:
            print(json.dumps(out, indent=2, ensure_ascii=False))
        else:
            print(f"Issue #{analysis['number']}: {analysis['title']} (kind={analysis['kind']})")
            print(f"Suggested branch: {analysis['suggested_branch']}")
            print("--- Draft Reply ---")
            print(reply_text)
        return 0

    if args.cmd == "reply":
        if args.file:
            body = Path(args.file).read_text(encoding="utf-8")
        elif args.body is not None:
            body = args.body
        else:
            issue = fetch_issue(args.number, repo=args.repo)
            body = draft_reply(issue)
        if not args.post:
            res = {"number": args.number, "repo": args.repo, "posted": False, "draft": body}
            print(json.dumps(res, indent=2, ensure_ascii=False) if args.json else body)
            return 0
        res = post_reply(args.number, body, repo=args.repo, label=args.label)
        print(json.dumps(res, indent=2, ensure_ascii=False) if args.json else f"Posted reply to #{args.number}: {res['url']}")
        return 0

    if args.cmd == "branch":
        res = create_branch(args.number, kind=args.kind, slug=args.slug, base=args.base, dry_run=args.dry_run)
        print(json.dumps(res, indent=2, ensure_ascii=False) if args.json else f"Branch ready: {res['branch']}")
        return 0

    if args.cmd == "verify":
        res = run_verify(
            args.number,
            title_id=args.title,
            route=args.route,
            build_hap=args.build_hap,
            skip_gates=args.skip_gates,
            dry_run=args.dry_run,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False) if args.json else f"Verify #{args.number}: ok={res['ok']}")
        return 0 if res["ok"] else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
