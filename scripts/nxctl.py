#!/usr/bin/env python3
"""nxctl — the control interface an AI (or a person) drives this port with.

One entry point for the whole loop: what is on the device, start a game, watch it, collect what
happened, and read the crash report. Every command prints what it did and what to do next, and
`next` answers "what now?" on its own, so a caller never has to know the sequence.

    nxctl status                 device, app, games on it, last run
    nxctl next                   what to do now, who does it, and why
    nxctl games                  the library on the device
    nxctl play <title id|name>   launch a game and start watching
    nxctl watch [--seconds N]    follow a running game; stop at exit, crash, or timeout
    nxctl crash [<title id>]     read the crash report a run left behind
    nxctl log [--lines N]        the host log (hilog, dmhost tag)
    nxctl capture <file.png>     screenshot the device
    nxctl diag [--out DIR]       bundle everything a bug report needs into one folder
    nxctl build [--install]      compile the runtime library, optionally pack and install the HAP
    nxctl verify <title id>      one-shot: launch, watch, collect, judge, write a JSON report

Design notes that matter to a caller:

- Exit codes are stable: 0 = the command did what it says, 1 = the thing it checked failed
  (game crashed, no frames), 2 = bad usage, 3 = the device or tool is not reachable.
  A caller can branch on the code without parsing text.
- Nothing here is game-specific: title IDs and names are read from the device, and the UI
  coordinates used to reach a game come from the layout dump rather than being hard-coded.
- It never guesses whether something worked. `verify` judges frames from hilog's own fps lines
  and a crash from the presence of a crash report, and prints the readings it judged on.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
NESTED = REPO / "nx2ohos" / "nxnative"
BUNDLE = "dev.eden_emu.ohos"
ABILITY = "EntryAbility"
DMHOST_TAG = "dmhost"
# The device's sandboxed game folder. Everything the host writes about a run lives under it.
GAMES_DIR = f"/data/app/el2/100/base/{BUNDLE}/haps/entry/files/games"
DEFAULT_DEVICE = "192.168.2.158:42213"
DEFAULT_HDC = r"E:\Program Files\Huawei\DevEco Studio\sdk\default\openharmony\toolchains\hdc.exe"
RUNS_DIR = REPO / ".tmp" / "runs"

EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_UNREACHABLE = 0, 1, 2, 3


# ── device access ────────────────────────────────────────────────────────────────────────────────

class Device:
    """hdc, with the two things that actually go wrong handled once: a stale connection and a
    locked screen. Both used to surface as a bare "aa start failed" that read like an app bug."""

    def __init__(self, target: str | None = None, hdc: str | None = None):
        self.target = target or os.environ.get("NX_DEVICE") or DEFAULT_DEVICE
        self.hdc = hdc or os.environ.get("NX_HDC") or self._find_hdc()

    @staticmethod
    def _find_hdc() -> str:
        for cand in (os.environ.get("HDC"), DEFAULT_HDC):
            if cand and Path(cand).is_file():
                return cand
        found = shutil.which("hdc")
        if found:
            return found
        raise SystemExit("hdc not found: set NX_HDC to the toolchain's hdc, or put it on PATH")

    def run(self, *args: str, timeout: int = 60, check: bool = False) -> subprocess.CompletedProcess:
        cmd = [self.hdc, "-t", self.target, *args]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace")
        if check and p.returncode != 0:
            raise RuntimeError(f"{' '.join(cmd)}: {p.stderr.strip() or p.stdout.strip()}")
        return p

    def shell(self, cmd: str, timeout: int = 60) -> str:
        return self.run("shell", cmd, timeout=timeout).stdout

    def connect(self, tries: int = 3) -> bool:
        """True when the device answers. `tconn` succeeding is not enough: it reports "already connected"
        for a stale link whose daemon stopped answering, which is the state that made every command look
        like an app bug. The probe is a shell round-trip, retried, because the first one after a reconnect
        often times out."""
        try:
            self.run("tconn", self.target, timeout=20)
        except subprocess.TimeoutExpired:
            return False
        for i in range(tries):
            try:
                if self.shell("echo ok", timeout=15).strip() == "ok":
                    return True
            except subprocess.TimeoutExpired:
                pass
            time.sleep(1.5)
        return False

    def pid(self) -> str:
        return self.shell(f"pidof {BUNDLE}").strip()

    def wake(self) -> None:
        """A locked screen makes `aa start` fail with 10106102, which looks like a launch bug."""
        self.shell("power-shell wakeup")
        self.shell("uitest uiInput keyEvent 205")   # KEYCODE_WAKEUP, harmless when already awake


# ── hilog ────────────────────────────────────────────────────────────────────────────────────────

@dataclass
class Frame:
    fps: float
    avg_ms: float
    max_ms: float
    slow: int


@dataclass
class RunLog:
    """What a run's hilog said, parsed into the few facts a verdict needs."""
    frames: list[Frame] = field(default_factory=list)
    red: list[str] = field(default_factory=list)       # unimplemented / wrong, the host's own red lines
    crash_lines: list[str] = field(default_factory=list)
    started: bool = False                              # the guest reached nnMain
    first_frame_s: float | None = None
    raw: str = ""

    @property
    def best_fps(self) -> float:
        return max((f.fps for f in self.frames), default=0.0)

    @property
    def mean_fps(self) -> float:
        return sum(f.fps for f in self.frames) / len(self.frames) if self.frames else 0.0

    @property
    def best_frame_ms(self) -> float:
        return min((f.avg_ms for f in self.frames), default=0.0)


FPS_RE = re.compile(r"fps:\s*(\d+)\s*frames/s,\s*avg\s*([\d.]+)\s*ms,\s*max\s*([\d.]+)\s*ms,\s*(\d+)\s*slow")
LONGFRAME_RE = re.compile(r"\[longframe\].*?whole frame\s*([\d.]+)\s*ms")


def parse_hilog(text: str) -> RunLog:
    log = RunLog(raw=text)
    for line in text.splitlines():
        m = FPS_RE.search(line)
        if m:
            log.frames.append(Frame(float(m.group(1)), float(m.group(2)), float(m.group(3)), int(m.group(4))))
            continue
        if "[RED]" in line:
            log.red.append(line.split("dmhost: ", 1)[-1].strip())
        if "nnMain" in line or "game thread started" in line:
            log.started = True
        if "CRASH" in line or "on_crash" in line:
            log.crash_lines.append(line.strip())
    return log


# ── the report the host leaves behind ────────────────────────────────────────────────────────────

CRASH_KEYS = ("addr", "pc", "lr", "sp")


def read_crash(dev: Device, title_id: str) -> dict:
    """The crash report as a dict, plus the raw text. `[crash-ready]` with nothing after it means the
    handler ran but no fault happened; a `[dirty]` line is the page tracker's account of a fault its
    hook declined, which is the one that matters when a write to a mapped page crashes."""
    path = f"{GAMES_DIR}/{title_id}/crash.txt"
    text = dev.shell(f"cat {path} 2>/dev/null")
    out: dict = {"path": path, "present": bool(text.strip()), "raw": text, "ready": False,
                 "faults": 0, "report": None, "dirty": None}
    if not text.strip():
        return out
    out["ready"] = "[crash-ready]" in text
    beats = [ln for ln in text.splitlines() if ln.startswith("=== on_crash")]
    out["faults"] = len(beats)
    # The report spans lines: "[dm] CRASH sig=11" alone, then " addr=… pc=… lr=…", then " sp=…".
    # Reading only the first line is how a report looks empty when it is not.
    report: dict = {}
    for line in text.splitlines():
        if line.startswith("[dm] CRASH"):
            report.setdefault("sig", line.split("sig=", 1)[-1].strip())
        elif re.search(r"\b(addr|pc|lr|sp)=", line):
            for k, v in re.findall(r"\b(addr|pc|lr|sp)=(\S+)", line):
                report[k] = v
        elif line.startswith("[dirty]"):
            out["dirty"] = line[len("[dirty]"):].strip()
    if report:
        out["report"] = report
    return out


# ── commands ─────────────────────────────────────────────────────────────────────────────────────

def cmd_status(dev: Device, _args) -> int:
    if not dev.connect():
        print(f"device {dev.target}: not reachable")
        print("  fix: check the cable/WiFi, or set NX_DEVICE=<ip:port>")
        return EXIT_UNREACHABLE
    pid = dev.pid()
    games = list_games(dev)
    print(f"device   {dev.target}: connected")
    print(f"app      {BUNDLE}: {'running, pid ' + pid if pid else 'not running'}")
    print(f"games    {len(games)} on the device")
    last = last_run()
    if last:
        print(f"last run {last['title']} at {last['when']}: {last['verdict']}")
    else:
        print("last run none recorded (nxctl play / verify record one)")
    return EXIT_OK


def list_games(dev: Device, sizes: bool = False) -> list[dict]:
    """The library as the device has it: one folder per game under games/, named by title ID. The
    display name comes from nx2a-data.json when that file carries one; when it does not, the title ID
    stands in rather than a guessed name - a wrong name is worse than a number for picking a game.

    `sizes` is off by default and that is not laziness: `du -sh` on a 15 GB game takes 11 seconds on
    this device, so asking for it in `status` (which only wants to say what is installed) made the
    command take a minute for four games. Only `games` asks."""
    out = dev.shell(f"ls -1 {GAMES_DIR} 2>/dev/null")
    games = []
    for tid in (ln.strip() for ln in out.splitlines()):
        if not re.fullmatch(r"[0-9A-Fa-f]{16}", tid):
            continue
        meta = dev.shell(f"cat {GAMES_DIR}/{tid}/nx2a-data.json 2>/dev/null | head -c 400").strip()
        title = tid.upper()
        m = re.search(r'"(?:name|title)"\s*:\s*"([^"]+)"', meta)
        if m:
            title = m.group(1)
        g = {"id": tid.upper(), "name": title}
        if sizes:
            g["size"] = dev.shell(f"du -sh {GAMES_DIR}/{tid} 2>/dev/null | cut -f1", timeout=120).strip() or "?"
        games.append(g)
    return games


def cmd_games(dev: Device, _args) -> int:
    if not dev.connect():
        print(f"device {dev.target}: not reachable")
        return EXIT_UNREACHABLE
    games = list_games(dev, sizes=True)
    if not games:
        print("no games on the device")
        print("  next: import a .nxpk through the app's library page, or send one with pack_server.py")
        return EXIT_FAIL
    for g in games:
        print(f"  {g['id']}  {g['name']:<32} {g['size']}")
    print(f"\n{len(games)} game(s). Start one with: nxctl play <id|name>")
    return EXIT_OK


def resolve_title(dev: Device, want: str) -> str | None:
    """A title ID, or any unambiguous part of a game's name, as the device lists it."""
    games = list_games(dev)
    w = want.strip().lower()
    for g in games:
        if g["id"].lower() == w:
            return g["id"]
    hits = [g for g in games if w in g["name"].lower()]
    if len(hits) == 1:
        return hits[0]["id"]
    if len(hits) > 1:
        print(f"'{want}' matches {len(hits)} games: " + ", ".join(f"{g['name']} ({g['id']})" for g in hits))
        print("  next: pass the title id instead")
        return None
    print(f"no game on the device matches '{want}'")
    print("  next: nxctl games")
    return None


def cmd_play(dev: Device, args) -> int:
    if not dev.connect():
        print(f"device {dev.target}: not reachable")
        return EXIT_UNREACHABLE
    tid = resolve_title(dev, args.title)
    if not tid:
        return EXIT_FAIL
    dev.wake()
    dev.shell(f"aa force-stop {BUNDLE}")
    time.sleep(1)
    # Clear the old report first: a stale one makes "did this run crash?" unanswerable.
    dev.shell(f"rm -f {GAMES_DIR}/{tid}/crash.txt")
    dev.shell("hilog -r")
    started = dev.shell(f"aa start -b {BUNDLE} -a {ABILITY}")
    if "successfully" not in started:
        print(f"launch failed: {started.strip()}")
        print("  fix: unlock the device (a locked screen refuses aa start), then retry")
        return EXIT_FAIL
    print(f"launched {BUNDLE} for {tid}")
    print("  the library opens; pick the game there, or let `nxctl watch` report when it starts")
    print(f"  next: nxctl watch --title {tid}")
    return EXIT_OK


def cmd_watch(dev: Device, args) -> int:
    """Follow a running game until it exits, crashes, or the timeout. Prints the readings as they
    arrive so a caller watching the output learns the same thing a person would."""
    if not dev.connect():
        print(f"device {dev.target}: not reachable")
        return EXIT_UNREACHABLE
    tid = args.title
    if tid:
        tid = resolve_title(dev, tid) or tid
    deadline = time.time() + args.seconds
    seen_pid, gone_at, frames, red = None, None, 0, []
    print(f"watching {args.seconds}s (ctrl-c stops)")
    while time.time() < deadline:
        pid = dev.pid()
        if pid and pid != seen_pid:
            seen_pid = pid
            print(f"  [{time.strftime('%H:%M:%S')}] pid {pid}")
        if not pid and seen_pid:
            gone_at = time.time()
            print(f"  [{time.strftime('%H:%M:%S')}] process gone")
            break
        log = dev.shell(f"hilog -x -T {DMHOST_TAG} 2>/dev/null")
        run = parse_hilog(log)
        if len(run.frames) > frames:
            f = run.frames[-1]
            frames = len(run.frames)
            print(f"  [{time.strftime('%H:%M:%S')}] {f.fps:.0f} fps  avg {f.avg_ms:.1f} ms")
        for r in run.red:
            if r not in red:
                red.append(r)
                print(f"  [RED] {r}")
        time.sleep(args.interval)
    # Verdict
    log = dev.shell(f"hilog -x -T {DMHOST_TAG} 2>/dev/null")
    run = parse_hilog(log)
    crash = read_crash(dev, tid) if tid else {"present": False}
    verdict = judge(run, crash, process_gone=bool(gone_at), was_running=bool(seen_pid))
    print()
    print(f"verdict  {verdict['state']}: {verdict['why']}")
    if verdict["state"] == "crashed" and crash.get("report"):
        r = crash["report"]
        print(f"  crashed at pc={r.get('pc')} lr={r.get('lr')} addr={r.get('addr')}")
    if tid:
        record_run(tid, verdict, run, crash)
        print(f"  next: nxctl crash {tid}")
    return EXIT_OK if verdict["state"] in ("running", "played") else EXIT_FAIL


def judge(run: RunLog, crash: dict, process_gone: bool, was_running: bool) -> dict:
    """The verdict, and the readings behind it. Deliberately conservative: anything it cannot tell
    from a reading is reported as unknown rather than as a pass."""
    if crash.get("present") and crash.get("faults"):
        detail = f"{crash['faults']} fault(s) recorded"
        if crash.get("report"):
            detail += f", pc={crash['report'].get('pc')}"
        return {"state": "crashed", "why": detail, "fps": run.best_fps}
    if run.frames:
        return {"state": "played", "why": f"{len(run.frames)} fps samples, best {run.best_fps:.0f} fps, "
                                           f"best frame {run.best_frame_ms:.1f} ms", "fps": run.best_fps}
    if process_gone:
        return {"state": "exited", "why": "process gone with no fps samples and no crash report",
                "fps": 0.0}
    if was_running or run.started:
        return {"state": "running", "why": "no fps samples yet", "fps": 0.0}
    return {"state": "unknown", "why": "no process, no frames, no crash report", "fps": 0.0}


def cmd_crash(dev: Device, args) -> int:
    if not dev.connect():
        print(f"device {dev.target}: not reachable")
        return EXIT_UNREACHABLE
    tid = resolve_title(dev, args.title) if args.title else None
    if args.title and not tid:
        return EXIT_FAIL
    if not tid:
        games = list_games(dev)
        tid = games[0]["id"] if games else None
    if not tid:
        print("no games on the device")
        return EXIT_FAIL
    c = read_crash(dev, tid)
    if not c["present"]:
        print(f"{tid}: no crash report at {c['path']}")
        print("  that means no fault was recorded, not that the run was healthy: check `nxctl log`")
        return EXIT_OK
    print(f"{tid}: {c['faults']} fault(s)")
    if not c["ready"]:
        print("  WARNING no [crash-ready] line: this report predates the self-check, or the file is stale")
    if c["report"]:
        r = c["report"]
        print(f"  pc={r.get('pc')} lr={r.get('lr')} addr={r.get('addr')} sp={r.get('sp')}")
    else:
        print("  no [dm] CRASH line: the handler was entered but did not reach the report")
    if c["dirty"]:
        print(f"  dirty tracker: {c['dirty']}")
    if args.raw:
        print("\n" + c["raw"])
    return EXIT_OK


def cmd_log(dev: Device, args) -> int:
    if not dev.connect():
        print(f"device {dev.target}: not reachable")
        return EXIT_UNREACHABLE
    text = dev.shell(f"hilog -x -T {DMHOST_TAG} 2>/dev/null")
    lines = text.splitlines()
    for ln in lines[-args.lines:]:
        print(ln.split("dmhost: ", 1)[-1])
    run = parse_hilog(text)
    if run.frames:
        f = run.frames[-1]
        print(f"\nlast fps {f.fps:.0f}, best {run.best_fps:.0f}, samples {len(run.frames)}")
    if run.red:
        print(f"{len(run.red)} [RED] line(s): the first is {run.red[0]}")
    return EXIT_OK


def cmd_capture(dev: Device, args) -> int:
    if not dev.connect():
        print(f"device {dev.target}: not reachable")
        return EXIT_UNREACHABLE
    out = Path(args.file).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    remote = "/data/local/tmp/nxctl-shot.jpeg"
    dev.shell(f"snapshot_display -f {remote}")
    p = dev.run("file", "recv", remote, str(out))
    if not out.is_file():
        print(f"capture failed: {p.stderr.strip() or p.stdout.strip()}")
        return EXIT_FAIL
    print(f"{out} ({out.stat().st_size} bytes)")
    return EXIT_OK


def cmd_diag(dev: Device, args) -> int:
    """One folder with everything a bug report needs, so nobody has to be asked for a log later."""
    if not dev.connect():
        print(f"device {dev.target}: not reachable")
        return EXIT_UNREACHABLE
    out = Path(args.out or (REPO / ".tmp" / "diag" / time.strftime("%Y%m%d-%H%M%S"))).resolve()
    out.mkdir(parents=True, exist_ok=True)
    games = list_games(dev)
    (out / "games.json").write_text(json.dumps(games, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "hilog-dmhost.txt").write_text(dev.shell(f"hilog -x -T {DMHOST_TAG} 2>/dev/null"), encoding="utf-8")
    for g in games:
        c = read_crash(dev, g["id"])
        if c["present"]:
            (out / f"crash-{g['id']}.txt").write_text(c["raw"], encoding="utf-8")
    try:
        cmd_capture(dev, argparse.Namespace(file=str(out / "screen.jpeg")))
    except Exception as e:                                    # a screenshot is nice, not required
        (out / "screen-error.txt").write_text(str(e), encoding="utf-8")
    (out / "meta.json").write_text(json.dumps({
        "device": dev.target, "when": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "pid": dev.pid(), "games": len(games),
    }, indent=2), encoding="utf-8")
    print(f"{out}")
    for f in sorted(out.iterdir()):
        print(f"  {f.name} ({f.stat().st_size} bytes)")
    return EXIT_OK


def cmd_build(dev: Device, args) -> int:
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    steps = [("compile runtime library", [sys.executable, "dm/ohos/build_ohos.py", "--lib"])]
    if args.install:
        code = str(int(time.time()))[-8:]
        env["DM_VERSION_CODE"] = f"2099{code}"
        # Absolute paths: mkhap.py runs from NESTED, and a relative --lib there resolves against it.
        lib = NESTED / "dm" / "ohos" / "out" / "runtime" / "libdmhost.so"
        steps.append(("pack HAP", [sys.executable, "dm/ohos/mkhap.py", "--lib", str(lib),
                                   "--out", str(REPO / ".tmp" / "hap_build")]))
    for name, cmd in steps:
        print(f"[{name}] {' '.join(cmd)}")
        p = subprocess.run(cmd, cwd=NESTED, env=env)
        if p.returncode != 0:
            print(f"  failed (exit {p.returncode})")
            return EXIT_FAIL
    if args.install:
        hap = REPO / ".tmp" / "hap_build" / "dmhost-signed.hap"
        if not hap.is_file():
            print(f"no HAP at {hap}")
            return EXIT_FAIL
        dev.shell(f"aa force-stop {BUNDLE}")
        dev.run("file", "send", str(hap), "/data/local/tmp/nxctl.hap", timeout=300)
        out = dev.shell(f"bm install -p /data/local/tmp/nxctl.hap -r -w 300")
        print(f"[install] {out.strip().splitlines()[-1] if out.strip() else 'no output'}")
        if "successfully" not in out:
            return EXIT_FAIL
    print("build ok")
    return EXIT_OK


def cmd_verify(dev: Device, args) -> int:
    """Launch, watch, collect, judge, write the JSON report. This is the one command that produces
    evidence someone else can re-check: it records the readings and the verdict together."""
    if not dev.connect():
        print(f"device {dev.target}: not reachable")
        return EXIT_UNREACHABLE
    tid = resolve_title(dev, args.title)
    if not tid:
        return EXIT_FAIL
    dev.wake()
    dev.shell(f"aa force-stop {BUNDLE}")
    time.sleep(1)
    dev.shell(f"rm -f {GAMES_DIR}/{tid}/crash.txt")
    dev.shell("hilog -r")
    r = dev.shell(f"aa start -b {BUNDLE} -a {ABILITY}")
    if "successfully" not in r:
        print(f"launch failed: {r.strip()}")
        return EXIT_FAIL
    print(f"launched for {tid}; watching {args.seconds}s")
    print("  (the library page is up: this only measures once the game itself is running)")
    deadline = time.time() + args.seconds
    last = 0
    while time.time() < deadline:
        time.sleep(args.interval)
        if not dev.pid():
            print("  process gone")
            break
        run = parse_hilog(dev.shell(f"hilog -x -T {DMHOST_TAG} 2>/dev/null"))
        if len(run.frames) > last:
            last = len(run.frames)
            print(f"  {run.frames[-1].fps:.0f} fps")
    log = dev.shell(f"hilog -x -T {DMHOST_TAG} 2>/dev/null")
    run = parse_hilog(log)
    crash = read_crash(dev, tid)
    verdict = judge(run, crash, process_gone=not dev.pid(), was_running=bool(last))
    report = {
        "format": "nxohos.verify.v1",
        "when": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "device": dev.target, "title": tid,
        "verdict": verdict["state"], "why": verdict["why"],
        "readings": {
            "fps_samples": len(run.frames), "best_fps": run.best_fps, "mean_fps": run.mean_fps,
            "best_frame_ms": run.best_frame_ms, "red_lines": len(run.red),
            "crash_faults": crash.get("faults", 0),
            "crash_pc": (crash.get("report") or {}).get("pc"),
        },
        "red": run.red[:20],
    }
    out = Path(args.out or (REPO / ".tmp" / "verify" / f"{tid}-{time.strftime('%Y%m%d-%H%M%S')}.json"))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (out.with_suffix(".log")).write_text(log, encoding="utf-8")
    print()
    print(f"verdict  {verdict['state']}: {verdict['why']}")
    print(f"report   {out}")
    record_run(tid, verdict, run, crash)
    return EXIT_OK if verdict["state"] == "played" else EXIT_FAIL


def cmd_next(dev: Device, _args) -> int:
    """What to do now, and why. The point of this command is that a caller does not need to know
    the sequence: it looks at the device and says the one next thing."""
    if not dev.connect():
        print("1. connect the device")
        print(f"   the hdc target {dev.target} is not reachable")
        print(f"   fix: nxctl status   (or set NX_DEVICE=<ip:port>)")
        return EXIT_UNREACHABLE
    pid = dev.pid()
    games = list_games(dev)
    if not games:
        print("1. put a game on the device")
        print("   the app is installed but its library is empty")
        print("   fix: import a .nxpk through the app's 导入游戏 page")
        return EXIT_OK
    if pid:
        crash = read_crash(dev, games[0]["id"])
        if crash.get("faults"):
            print(f"1. read the crash the last run left: nxctl crash {games[0]['id']}")
            print(f"   {crash['faults']} fault(s), pc={(crash.get('report') or {}).get('pc')}")
            return EXIT_OK
        print("1. a run is in progress")
        print("   next: nxctl watch   (or nxctl crash to check it)")
        return EXIT_OK
    last = last_run()
    if last and last["verdict"] == "crashed":
        print(f"1. the last run crashed: {last['why']}")
        print(f"   next: nxctl crash {last['title']}")
        return EXIT_OK
    print(f"1. start a game: nxctl verify {games[0]['id']}")
    print(f"   ({games[0]['name']}, and it writes a JSON report you can compare later)")
    print("   or nxctl play <id|name> to drive it by hand")
    return EXIT_OK


# ── run records ──────────────────────────────────────────────────────────────────────────────────

def record_run(tid: str, verdict: dict, run: RunLog, crash: dict) -> None:
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    (RUNS_DIR / "index.jsonl").open("a", encoding="utf-8").write(json.dumps({
        "title": tid, "when": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "verdict": verdict["state"], "why": verdict["why"],
        "best_fps": run.best_fps, "samples": len(run.frames),
        "crash_faults": crash.get("faults", 0),
    }, ensure_ascii=False) + "\n")


def last_run() -> dict | None:
    f = RUNS_DIR / "index.jsonl"
    if not f.is_file():
        return None
    lines = [ln for ln in f.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return json.loads(lines[-1]) if lines else None


# ── entry point ──────────────────────────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="nxctl", description=__doc__.split("\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("--device", help=f"hdc target (default: NX_DEVICE or {DEFAULT_DEVICE})")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="device, app, games, last run").set_defaults(fn=cmd_status)
    sub.add_parser("next", help="what to do now").set_defaults(fn=cmd_next)
    sub.add_parser("games", help="the library on the device").set_defaults(fn=cmd_games)

    p = sub.add_parser("play", help="launch a game and clear the old crash report")
    p.add_argument("title")
    p.set_defaults(fn=cmd_play)

    p = sub.add_parser("watch", help="follow a run until it ends")
    p.add_argument("--title", default=None)
    p.add_argument("--seconds", type=int, default=180)
    p.add_argument("--interval", type=float, default=3.0)
    p.set_defaults(fn=cmd_watch)

    p = sub.add_parser("crash", help="read the crash report a run left")
    p.add_argument("title", nargs="?", default=None)
    p.add_argument("--raw", action="store_true", help="print the whole file")
    p.set_defaults(fn=cmd_crash)

    p = sub.add_parser("log", help="the host log")
    p.add_argument("--lines", type=int, default=40)
    p.set_defaults(fn=cmd_log)

    p = sub.add_parser("capture", help="screenshot the device")
    p.add_argument("file")
    p.set_defaults(fn=cmd_capture)

    p = sub.add_parser("diag", help="bundle everything a report needs")
    p.add_argument("--out", default=None)
    p.set_defaults(fn=cmd_diag)

    p = sub.add_parser("build", help="compile the runtime library")
    p.add_argument("--install", action="store_true", help="also pack the HAP and install it")
    p.set_defaults(fn=cmd_build)

    p = sub.add_parser("verify", help="launch, watch, judge, write a JSON report")
    p.add_argument("title")
    p.add_argument("--seconds", type=int, default=120)
    p.add_argument("--interval", type=float, default=4.0)
    p.add_argument("--out", default=None)
    p.set_defaults(fn=cmd_verify)

    args = ap.parse_args(argv)
    dev = Device(args.device)
    try:
        return args.fn(dev, args)
    except KeyboardInterrupt:
        print("\nstopped")
        return EXIT_OK
    except subprocess.TimeoutExpired:
        print(f"hdc timed out talking to {dev.target}")
        return EXIT_UNREACHABLE


if __name__ == "__main__":
    sys.exit(main())
