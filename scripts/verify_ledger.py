#!/usr/bin/env python3
"""verify_ledger — what a folder of nxohos verification reports actually proves.

The S2Arm comparison pointed at the gap: the port had reports but no rule for turning them into
"verified". This tool applies such a rule and shows its work:

- A report is read only if its own fingerprint (`report_sha256`) and every evidence hash still
  match. A reading edited after the run is rejected, not counted.
- A report produced by a different nxctl.py than the one on disk is not counted: its judge may not
  be this judge, and a verdict from an older rule should not stand as if it came from the current
  one ("工具版本落后于判据改动 → 不收").
- Reports are grouped by title + game build + device model. One report is a candidate; two
  independent runs that agree make the group verified; two that disagree make it a conflict. A
  conflict is printed for a person to resolve, never resolved silently.

    python scripts/verify_ledger.py                  read .tmp/verify
    python scripts/verify_ledger.py --dir DIR        read another folder
    python scripts/verify_ledger.py --json           machine-readable

Exit codes: 0 = nothing rejected and no conflict, 1 = a rejected report or a conflict, 2 = bad use.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import nxctl  # noqa: E402 - the ledger recomputes the seal with the same code that wrote it

REPO = HERE.parent
DEFAULT_DIR = REPO / ".tmp" / "verify"
VERDICTS = ("played", "crashed", "stalled", "exited", "running", "unknown")


def current_tool_sha() -> str:
    """The judge's hash: a report is compared on how it judged, not on the script's help text."""
    return nxctl.judge_fingerprint()


def integrity(report: dict) -> list[str]:
    """Everything that must hold for a report to be read, as a list of reasons it does not."""
    issues: list[str] = []
    if report.get("format") != "nxohos.verify.v2":
        issues.append(f"format {report.get('format')!r} has no seal")
        return issues
    sealed = report.get("report_sha256")
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    calc = nxctl.sha256_text(json.dumps(body, ensure_ascii=False, sort_keys=True))
    if not sealed:
        issues.append("no report_sha256")
    elif sealed != calc:
        issues.append("report fingerprint does not match its readings (edited after the run)")
    evidence = report.get("evidence") or {}
    if not evidence:
        issues.append("no evidence")
    for name, entry in evidence.items():
        if not entry:
            continue
        path = Path(entry.get("path", ""))
        if not path.is_file():
            issues.append(f"{name}: evidence file is missing ({path})")
            continue
        if nxctl.sha256_file(path) != entry.get("sha256"):
            issues.append(f"{name}: evidence hash does not match the file")
    return issues


def describe(report: dict, path: Path) -> dict:
    game = report.get("game") or {}
    return {
        "path": str(path),
        "title": report.get("title"),
        "build": game.get("build") or "?",
        "display": game.get("display") or "",
        "model": report.get("device_model") or "?",
        "app": (report.get("app") or {}).get("version_code"),
        "verdict": report.get("verdict"),
        "why": report.get("why"),
        "when": report.get("when"),
        "tool": (report.get("tool") or {}).get("judge_sha256"),
        "state": "candidate",
    }


def classify(paths: list[Path], tool_sha: str | None = None) -> dict:
    """Read every report, reject what cannot be trusted, then group the rest by build and device."""
    tool_sha = tool_sha or current_tool_sha()
    records: list[dict] = []
    for path in sorted(paths):
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            records.append({"path": str(path), "state": "rejected", "why": f"unreadable: {e}"})
            continue
        issues = integrity(report)
        if issues:
            records.append({"path": str(path), **describe(report, path),
                            "state": "rejected", "why": "; ".join(issues)})
            continue
        if report.get("tool", {}).get("judge_sha256") != tool_sha:
            records.append({"path": str(path), **describe(report, path),
                            "state": "outdated",
                            "why": "written by an older judge than the one on disk"})
            continue
        records.append({"path": str(path), **describe(report, path)})

    groups: dict[tuple, list[dict]] = {}
    for rec in records:
        if rec["state"] == "candidate":
            groups.setdefault((rec["title"], rec["build"], rec["model"]), []).append(rec)
    summaries = []
    for (title, build, model), members in sorted(groups.items()):
        verdicts = {m["verdict"] for m in members}
        runs = {m["when"] for m in members}
        if len(verdicts) > 1:
            state = "conflict"
        elif len(runs) >= 2:
            state = "verified"
        else:
            state = "candidate"
        for m in members:
            m["state"] = state
        summaries.append({"title": title, "build": build, "model": model,
                          "verdicts": sorted(v for v in verdicts if v),
                          "runs": len(runs), "reports": len(members), "state": state})
    counts = {s: sum(1 for r in records if r["state"] == s)
              for s in ("verified", "conflict", "candidate", "rejected", "outdated")}
    return {"reports": len(records), "counts": counts, "groups": summaries, "records": records}


def format_table(result: dict, root: Path) -> str:
    lines = [f"root: {root}"]
    c = result["counts"]
    lines.append(f"reports {result['reports']}: " + ", ".join(f"{k} {v}" for k, v in c.items() if v))
    for g in result["groups"]:
        verdicts = "/".join(g["verdicts"])
        lines.append(f"  {g['state']:<10} {g['title']}  {g['build']:<9} {g['model']:<12} "
                     f"{verdicts:<8} ({g['runs']} run(s))")
    for r in result["records"]:
        if r["state"] in ("rejected", "outdated"):
            lines.append(f"  {r['state']:<10} {r['path']}: {r['why']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="verify_ledger", description=__doc__.split("\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("--dir", default=str(DEFAULT_DIR), help=f"report folder (default: {DEFAULT_DIR})")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args(argv)

    root = Path(args.dir)
    if not root.is_dir():
        print(f"no report folder at {root}")
        print("  run a verification first: python scripts/nxctl.py verify <title id> --navigate")
        return 2
    paths = sorted(root.glob("*.json"))
    if not paths:
        print(f"no reports in {root}")
        print("  run a verification first: python scripts/nxctl.py verify <title id> --navigate")
        return 2
    result = classify(paths)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(format_table(result, root))
    bad = result["counts"]["rejected"] + result["counts"]["conflict"]
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
