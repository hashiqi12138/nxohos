#!/usr/bin/env python3
"""survey_game — what a game will ask this host for, before anyone runs it.

The point is to answer one question early: a title's code names the services and the imports it
uses, and the host answers a fixed set of them. Diffing the two says which calls will come back
unimplemented — before a run, rather than from the [RED] lines afterwards.

    survey_game.py <title id>              survey a profile's modules under dm/games/<id>/
    survey_game.py <path/to/exefs>         survey a folder of NSO/NRO files
    survey_game.py <title id> --json       machine-readable

What it reads, and how it decides:

- The strings in each module: Horizon services are named as literals ("fsp-srv", "hid", "nvdrv:gc")
  in the code that opens them, so a module's strings name the services it can ask for.
- The host's own source: the same kind of literal in dm/host/*.c is what it answers. Extracting
  them from the source rather than keeping a hand-written list means the answer tracks the code.
- NVN entry points: a game's modules name the functions they resolve through nvnBootstrapLoader.
  The names are checked against dm/gfx/nvn/names.txt (the API's own universe) and against the
  set the host defines (NVN(...) / NVN_NOPROTO(...) / g_nops in dm/gfx/nvn/), so the survey also
  says which graphics calls this title will find unimplemented before anyone runs it.

What it cannot tell you, stated so nobody over-reads the output:

- A string in a module does not prove the code reaches it; a service missing here may never be
  opened by this build. Treat the output as "will probably ask for", not "will ask for".
- Command-level gaps are invisible: the host may answer a service and not the one command the game
  uses. Those still show up as [RED] lines at run time. This survey is the coarse pass.
- The host answers many calls by HLE'ing a libnx/sdk function rather than a named service; those
  do not appear on either side.

The output is a starting point for a run, not a verdict on one.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
NESTED = REPO / "nx2ohos" / "nxnative"
HOST = NESTED / "dm" / "host"
GAMES = NESTED / "dm" / "games"
NVN_DIR = NESTED / "dm" / "gfx" / "nvn"
NVN_NAMES = NVN_DIR / "names.txt"

# Horizon service names: lowercase words, optionally hyphenated, optionally with a port/suffix after
# ':' (nvdrv:gc, acc:u0). Kept tight on purpose - a loose pattern would call every string in the
# binary a service.
SERVICE_RE = re.compile(rb"(?<![A-Za-z0-9_])([a-z][a-z0-9]*(?:-[a-z0-9]+)*(?::[a-z0-9]{1,4})?)(?![A-Za-z0-9_])")
# Which of those shapes are actually services. A bare short word is far more often a field name or a
# log word ("result", "buffer", "handle") than a service, so a name qualifies on a shape services
# have and ordinary words do not: a "-srv" tail, a ":" port, or being one of the few bare names this
# port answers (hid, am, vi, ...). Without this the missing list fills with noise.
KNOWN_BARE = {
    "acc", "aoc", "apm", "avm", "bsd", "erpt", "es", "eupld", "fan", "fatal", "fgm", "friend",
    "glue", "hid", "htc", "htcs", "i2c", "idle", "ldn", "ldr", "lm", "mig", "mii", "mm", "nfc",
    "nfp", "nifm", "nim", "npns", "ns", "ntc", "nvdrv", "nvgn", "nvjp", "nvm", "omm", "ovln",
    "pctl", "pcv", "pm", "prepo", "psc", "ptm", "pvr", "ro", "sbl", "scs", "set", "sfdnsres",
    "sm", "smm", "spl", "sprof", "ssl", "tc", "time", "trm", "ts", "vi", "wlan",
}
SERVICE_HINT = re.compile(r"(?:-srv$|:[a-z0-9]{1,4}$)")


def host_services() -> set[str]:
    """Every service name the host's source mentions. This is what it answers, by construction:
    the strings are the ones the dispatch compares against. Filtered by the same rule the module side
    uses, so the two sides of the diff mean the same thing - an unfiltered host list would make every
    module name look answered."""
    found: set[str] = set()
    for src in HOST.glob("*.c"):
        text = src.read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(r'"([a-z][a-z0-9]*(?:-[a-z0-9]+)*(?::[a-z0-9]{1,4})?)"', text):
            s = m.group(1)
            if SERVICE_HINT.search(s) or s.split(":")[0] in KNOWN_BARE:
                found.add(s)
    return found


def module_strings(path: Path) -> set[str]:
    """Strings from one module, as the service-name shapes above."""
    try:
        data = path.read_bytes()
    except OSError:
        return set()
    out: set[str] = set()
    for m in SERVICE_RE.finditer(data):
        s = m.group(1).decode("ascii", "ignore")
        if SERVICE_HINT.search(s) or s.split(":")[0] in KNOWN_BARE:
            out.add(s)
    return out


def modules_for(target: str) -> tuple[list[Path], str]:
    """The module files to read, and what they belong to."""
    p = Path(target)
    if p.is_dir():
        files = [f for f in p.rglob("*") if f.suffix.lower() in (".nso", ".nro", ".bin") and f.is_file()]
        return files, str(p)
    prof = GAMES / target.upper()
    if not prof.is_dir():
        raise SystemExit(f"no profile at {prof} and not a directory: pass a title id or an exefs folder")
    files = [f for f in prof.rglob("*") if f.suffix.lower() in (".nso", ".nro", ".bin") and f.is_file()]
    return files, target.upper()


# ── NVN entry points ────────────────────────────────────────────────────────────────────────────

NVN_NAME_RE = re.compile(rb"\bnvn[A-Z][A-Za-z0-9_]*")


def nvn_universe(nvn_dir: Path | None = None) -> set[str]:
    """Every NVN entry point the API has, from the name table the switch builds against."""
    path = Path(nvn_dir or NVN_DIR) / "names.txt"
    try:
        return {ln.strip() for ln in path.read_text(encoding="utf-8", errors="replace").splitlines()
                if ln.strip()}
    except OSError:
        return set()


def host_nvn_implemented(nvn_dir: Path | None = None) -> set[str]:
    """The NVN entry points this host answers, extracted from the definitions themselves: the
    NVN(...) / NVN_NOPROTO(...) macros register a real function, and g_nops names the ones answered
    with an empty body. Reading the source means the set cannot drift from the code."""
    d = Path(nvn_dir or NVN_DIR)
    have: set[str] = set()
    for src in sorted(d.glob("*.c")) + sorted(d.glob("*.inc")):
        text = src.read_text(encoding="utf-8", errors="replace")
        have |= set(re.findall(r"\bNVN(?:_NOPROTO)?\(\s*(nvn\w+)", text))
        m = re.search(r"g_nops\[\]\s*=\s*\{(.*?)\};", text, re.S)
        if m:
            have |= set(re.findall(r'"(nvn\w+)"', m.group(1)))
    return have


def module_nvn_names(path: Path, universe: set[str] | None = None) -> set[str]:
    """The NVN names one module mentions, kept only when they are real entry points. The names
    reach nvnBootstrapLoader as literals, which is why the strings are the import list here."""
    universe = universe if universe is not None else nvn_universe()
    try:
        data = path.read_bytes()
    except OSError:
        return set()
    names = {m.group(0).decode("ascii", "ignore") for m in NVN_NAME_RE.finditer(data)}
    return names & universe


NVN_P0_RE = re.compile(
    r"^nvn(?:CommandBuffer(?:Draw|Dispatch|Bind|Set|Copy|Clear|Push)|Queue(?:Submit|Present)|DeviceInitialize|Window)"
)
NVN_P2_RE = re.compile(r"^nvn(?:Dlss|Debug|DeviceSetDebugLabel|.*SetDebugLabel)")


def classify_nvn_missing(missing: list[str]) -> dict:
    """Split missing NVN calls into P0 (render-critical), P1 (feature), and P2 (optional/debug)."""
    tiers: dict[str, list[str]] = {"P0": [], "P1": [], "P2": []}
    for fn in missing:
        if NVN_P0_RE.search(fn):
            tiers["P0"].append(fn)
        elif NVN_P2_RE.search(fn):
            tiers["P2"].append(fn)
        else:
            tiers["P1"].append(fn)
    return tiers


def host_service_commands(host_dir: Path | None = None) -> dict[str, list[int]]:
    """Extract numeric IPC/service command IDs handled in dm/host/hle_*.c (case N: / cmd == N)."""
    d = Path(host_dir or HOST)
    out: dict[str, list[int]] = {}
    for src in sorted(d.glob("hle_*.c")):
        text = src.read_text(encoding="utf-8", errors="replace")
        cmds: set[int] = set()
        for m in re.finditer(r"\bcase\s+(\d+)\s*:", text):
            v = int(m.group(1))
            if v < 100000:
                cmds.add(v)
        for m in re.finditer(r"\bcmd\s*==\s*(\d+)\b", text):
            cmds.add(int(m.group(1)))
        if cmds:
            out[src.stem] = sorted(cmds)
    return out


SDK_SYM_RE = re.compile(rb"\b(_ZNK?2nn[A-Za-z0-9_]{6,})")


def host_hle_symbols(host_dir: Path | None = None) -> set[str]:
    """Extract all HLE-hooked SDK/libc symbol names from dm/host/*.c."""
    d = Path(host_dir or HOST)
    found: set[str] = set()
    for src in sorted(d.glob("*.c")):
        text = src.read_text(encoding="utf-8", errors="replace")
        found |= set(re.findall(r'\bHLE(?:_FORCE|_WARN|_HOOK)?\(\s*"([^"]+)"', text))
    return found


def module_sdk_symbols(path: Path) -> set[str]:
    """Extract Nintendo SDK mangled C++ symbols (_ZN2nn... / _ZNK2nn...) from a module."""
    try:
        data = path.read_bytes()
    except OSError:
        return set()
    return {m.group(1).decode("ascii", "ignore") for m in SDK_SYM_RE.finditer(data)}


def sdk_survey(files: list[Path], host_dir: Path | None = None) -> dict:
    """Compare Nintendo SDK symbols in modules against host HLE exports."""
    implemented = host_hle_symbols(host_dir)
    wanted: set[str] = set()
    for f in files:
        wanted |= module_sdk_symbols(f)
    missing = sorted(wanted - implemented)
    return {
        "implemented": len(implemented),
        "wanted": len(wanted),
        "missing": missing,
    }


def nvn_survey(files: list[Path]) -> dict:
    universe = nvn_universe()
    implemented = host_nvn_implemented()
    wanted: set[str] = set()
    for f in files:
        wanted |= module_nvn_names(f, universe)
    missing = sorted(wanted - implemented)
    return {
        "universe": len(universe),
        "implemented": len(implemented),
        "wanted": len(wanted),
        "missing": missing,
        "tiered": classify_nvn_missing(missing),
    }


def survey(target: str) -> dict:
    files, label = modules_for(target)
    have = host_services()
    per_module: dict[str, list[str]] = {}
    wanted: set[str] = set()
    for f in files:
        names = module_strings(f)
        if not names:
            continue
        per_module[f.name] = sorted(names)
        wanted |= names
    # A name counts as answered when the host mentions it exactly. Prefix answers are common for the
    # :u0 style ports, so a name whose stem the host has also counts, and is marked as such.
    missing, answered = [], []
    for s in sorted(wanted):
        if s in have:
            answered.append(s)
        elif s.split(":")[0] in have:
            answered.append(s + " (stem answered)")
        else:
            missing.append(s)
    cmds = host_service_commands()
    return {
        "target": label,
        "modules": len(files),
        "services_wanted": len(wanted),
        "answered": answered,
        "missing": missing,
        "nvn": nvn_survey(files),
        "sdk": sdk_survey(files),
        "host_commands": {"modules": len(cmds), "total": sum(len(v) for v in cmds.values())},
        "per_module": per_module,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="survey_game", description=__doc__.split("\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("target", help="a title id under dm/games/, or a folder of NSO/NRO files")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--all", action="store_true", help="list every name, not just the first 40")
    args = ap.parse_args(argv)

    r = survey(args.target)
    if args.json:
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0

    print(f"{r['target']}: {r['modules']} module(s), {r['services_wanted']} service-shaped name(s)")
    print(f"  answered by the host: {len(r['answered'])}")
    print(f"  not found in the host: {len(r['missing'])}")
    if r["missing"]:
        print("\nnot found (these may show up as [RED] at run time):")
        for s in (r["missing"] if args.all else r["missing"][:40]):
            print(f"  {s}")
        if not args.all and len(r["missing"]) > 40:
            print(f"  … {len(r['missing']) - 40} more (--all)")
    nvn = r["nvn"]
    print(f"\nNVN: {nvn['wanted']} entry point(s) named by these modules, "
          f"{nvn['wanted'] - len(nvn['missing'])} implemented, {len(nvn['missing'])} missing "
          f"({nvn['implemented']} of {nvn['universe']} implemented overall)")
    if nvn["missing"]:
        for s in (nvn["missing"] if args.all else nvn["missing"][:40]):
            print(f"  {s}")
        if not args.all and len(nvn["missing"]) > 40:
            print(f"  … {len(nvn['missing']) - 40} more (--all)")
    sdk = r["sdk"]
    print(f"\nSDK (nn::*): {sdk['wanted']} symbol(s) named, {sdk['wanted'] - len(sdk['missing'])} HLE'd, "
          f"{len(sdk['missing'])} not directly HLE'd ({sdk['implemented']} host HLE exports)")
    if sdk["missing"]:
        for s in (sdk["missing"] if args.all else sdk["missing"][:40]):
            print(f"  {s}")
        if not args.all and len(sdk["missing"]) > 40:
            print(f"  … {len(sdk['missing']) - 40} more (--all)")
    print("\nNote: a name here is a service or an entry point the code can ask for, not proof it does.")
    print("Command-level gaps do not appear at all - those still show up as [RED] lines during a run.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
