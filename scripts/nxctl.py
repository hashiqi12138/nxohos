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
                                 (--navigate also taps through the library, from the layout dump)

Design notes that matter to a caller:

- Exit codes are stable: 0 = the command did what it says, 1 = the thing it checked failed
  (game crashed, no frames), 2 = bad usage, 3 = the device or tool is not reachable.
  A caller can branch on the code without parsing text.
- Nothing here is game-specific: title IDs and names are read from the device, and the UI
  coordinates used to reach a game come from the layout dump rather than being hard-coded.
- It never guesses whether something worked. `verify` judges frames from hilog's own fps lines
  and a crash from the presence of a crash report, and prints the readings it judged on.
- A `verify` report is meant to be re-checked by someone else: every reading it judged on is in
  the JSON, the evidence files carry their sha256, and the report carries a fingerprint over its
  own canonical body (`report_sha256`). Editing a reading after the run breaks the fingerprint.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:  # pragma: no cover
    sys.path.insert(0, str(HERE))
import nxvision  # noqa: E402

REPO = HERE.parent
ROUTES_DIR = HERE / "routes"
NESTED = REPO / "nx2ohos" / "nxnative"
BUNDLE = "dev.eden_emu.ohos"
ABILITY = "EntryAbility"
DMHOST_TAG = "dmhost"
# The device's sandboxed game folder. Everything the host writes about a run lives under it.
GAMES_DIR = f"/data/app/el2/100/base/{BUNDLE}/haps/entry/files/games"
DEFAULT_DEVICE = "192.168.2.158:42213"
DEFAULT_HDC = r"E:\Program Files\Huawei\DevEco Studio\sdk\default\openharmony\toolchains\hdc.exe"
RUNS_DIR = REPO / ".tmp" / "runs"

# A run is capped at 300 s. The cap is not a timeout to tune: it bounds what one verification
# costs the device and the person watching, and keeps reports comparable (S2Arm's rule, and the
# reason `verify` takes the smallest of this and --seconds).
MAX_RUN_SECONDS = 300
DEFAULT_STALL_SECONDS = 90      # no fps line for this long, with the process alive = stalled
SCREEN_SAMPLE = 640             # the longest side a screenshot is scaled to before counting colours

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

    def tap(self, x: int, y: int) -> None:
        self.shell(f"uitest uiInput click {int(x)} {int(y)}")

    def swipe(self, x1: int, y1: int, x2: int, y2: int, ms: int = 300) -> None:
        self.shell(f"uitest uiInput swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {int(ms)}")

    def key(self, code: int) -> None:
        self.shell(f"uitest uiInput keyEvent {int(code)}")

    def layout(self) -> dict | None:
        """The current screen's node tree, as `uitest dumpLayout` writes it. None when the dump is
        not JSON (the device refused, or no window is focused). The old file is removed first: a
        failed dump otherwise leaves the previous screen's tree to be read as the current one."""
        self.shell("rm -f /data/local/tmp/nxctl-layout.json")
        self.shell("uitest dumpLayout -p /data/local/tmp/nxctl-layout.json")
        text = self.shell("cat /data/local/tmp/nxctl-layout.json 2>/dev/null")
        try:
            return json.loads(text)
        except (TypeError, ValueError):
            return None

    def alive(self, retry: float = 1.5) -> bool:
        """Whether the app process is up, confirmed once more on a miss. `pidof` over WiFi hdc
        returns empty now and then, and a single empty read used to end a verification as
        "process gone" while the game was still running."""
        if self.pid():
            return True
        time.sleep(retry)
        return bool(self.pid())

    def foreground_bundle(self) -> str | None:
        """The bundle owning the focused window. Every tap-checks this first: the device is shared,
        and a tap meant for the library lands in whatever app is in front (a game that exited by
        itself puts the desktop there)."""
        tree = self.layout()
        return screen_bundle(tree) if tree else None

    def device_model(self) -> str | None:
        """The model the device reports, for grouping reports (the evidence rule counts "this game
        build on this device", and an IP address is not a device)."""
        return self.shell("param get const.product.model 2>/dev/null").strip() or None

    def app_version(self) -> dict:
        """The installed host's version, so a report names which host produced its readings.
        `bm dump` prints module entries with versionCode 0 before the application's own block;
        the largest code is the one the install/downgrade check uses."""
        out = self.shell(f"bm dump -n {BUNDLE} 2>/dev/null")
        pairs = re.findall(r'"versionCode"\s*:\s*"?(\d+)"?\s*,\s*"versionName"\s*:\s*"([^"]*)"', out)
        if not pairs:
            code = re.search(r'"versionCode"\s*:\s*"?(\d+)"?', out)
            name = re.search(r'"versionName"\s*:\s*"([^"]+)"', out)
            return {"version_code": code.group(1) if code else None,
                    "version_name": name.group(1) if name else None}
        code, name = max(((int(c), n) for c, n in pairs), key=lambda p: p[0])
        return {"version_code": str(code), "version_name": name}


def game_meta(dev: Device, tid: str) -> dict:
    """The game build a report belongs to (the evidence rule groups by build × device). The file
    carries the porter's version ("v589824") and display version; a missing file is not an error."""
    text = dev.shell(f"cat {GAMES_DIR}/{tid}/nx2a-data.json 2>/dev/null")
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return {"build": data.get("version"), "display": data.get("display"), "name": data.get("name"),
            "name_zh": data.get("name_zh")}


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
    coverage: dict | None = None                       # the shader bundle's coverage line, when the run wrote one
    timing: dict | None = None                         # frame time p50/p95/max + GPU/replay p50
    raw: str = ""

    @property
    def best_fps(self) -> float:
        return max((f.fps for f in self.frames), default=0.0)

    @property
    def mean_fps(self) -> float:
        return sum(f.fps for f in self.frames) / len(self.frames) if self.frames else 0.0

    @property
    def best_frame_ms(self) -> float:
        # A sample with no time in it (the first or last line of a run, or a paused frame) is not a
        # frame time; taking it as the best reported 0.0 ms for a real run.
        samples = [f.avg_ms for f in self.frames if f.avg_ms > 0]
        return min(samples, default=0.0)


FPS_RE = re.compile(r"fps:\s*(\d+)\s*frames/s,\s*avg\s*([\d.]+)\s*ms,\s*max\s*([\d.]+)\s*ms,\s*(\d+)\s*slow")
LONGFRAME_RE = re.compile(r"\[longframe\].*?whole frame\s*([\d.]+)\s*ms")
# The host's shader bundle reports its completeness on the way out (gfx_vk_shader.c). Reading it
# here is what turns "one [RED] shader" into "1 of 3000", the denominator the port had no number for.
COVERAGE_RE = re.compile(
    r"shader coverage:\s*(\d+)\s+of\s+(\d+)\s+requested programs in the bundle "
    r"\(([\d.]+)%\),\s*(\d+)\s+missing")
TIMING_RE = re.compile(
    r"timing up to frame (\d+):\s*frame time p50 ([\d.]+)\s*/\s*p95 ([\d.]+)\s*/\s*max ([\d.]+)\s*ms")
GPU_P50_RE = re.compile(r"GPU p50 ([\d.]+)")
REPLAY_P50_RE = re.compile(r"replay p50 ([\d.]+)")


def parse_telemetry(battery_text: str, thermal_text: str = "") -> dict:
    """Parse HarmonyOS hidumper battery / sysfs thermal output into numeric telemetry."""
    out: dict = {"battery_pct": None, "battery_temp_c": None, "current_ma": None, "soc_temp_c": None}
    m_cap = re.search(r"(?:capacity|level)\s*[:=]\s*(\d+)", battery_text, re.I)
    if m_cap:
        out["battery_pct"] = int(m_cap.group(1))
    m_temp = re.search(r"temperature\s*[:=]\s*(-?\d+(?:\.\d+)?)", battery_text, re.I)
    if m_temp:
        val = float(m_temp.group(1))
        out["battery_temp_c"] = round(val / 10.0 if abs(val) > 100 else val, 1)
    m_cur = re.search(r"(?:currentNow|current_now|current)\s*[:=]\s*(-?\d+)", battery_text, re.I)
    if m_cur:
        raw_c = int(m_cur.group(1))
        out["current_ma"] = round(raw_c / 1000.0, 1) if abs(raw_c) > 20000 else float(raw_c)
    m_soc = re.search(r"(-?\d+)", thermal_text.strip())
    if m_soc:
        sval = float(m_soc.group(1))
        out["soc_temp_c"] = round(sval / 1000.0 if abs(sval) > 1000 else (sval / 10.0 if abs(sval) > 150 else sval), 1)
    return out


def read_device_telemetry(dev: Device) -> dict:
    """Best-effort battery & thermal sample over hdc; missing values stay None (never guessed)."""
    bat = dev.shell("hidumper -s 3302 -a -i 2>/dev/null || cat /sys/class/power_supply/battery/uevent 2>/dev/null")
    therm = dev.shell("cat /sys/class/thermal/thermal_zone0/temp 2>/dev/null")
    return parse_telemetry(bat, therm)


def parse_hilog(text: str) -> RunLog:
    log = RunLog(raw=text)
    for line in text.splitlines():
        m = FPS_RE.search(line)
        if m:
            log.frames.append(Frame(float(m.group(1)), float(m.group(2)), float(m.group(3)), int(m.group(4))))
            continue
        m = COVERAGE_RE.search(line)
        if m:
            log.coverage = {"in_bundle": int(m.group(1)), "requested": int(m.group(2)),
                            "percent": float(m.group(3)), "missing": int(m.group(4))}
            continue
        m = TIMING_RE.search(line)
        if m:
            t: dict = {
                "frames": int(m.group(1)),
                "frame_p50_ms": float(m.group(2)),
                "frame_p95_ms": float(m.group(3)),
                "frame_max_ms": float(m.group(4)),
            }
            mg = GPU_P50_RE.search(line)
            if mg:
                t["gpu_p50_ms"] = float(mg.group(1))
            mr = REPLAY_P50_RE.search(line)
            if mr:
                t["replay_p50_ms"] = float(mr.group(1))
            log.timing = t
            continue
        if "[RED]" in line:
            log.red.append(line.split("dmhost: ", 1)[-1].strip())
        if "nnMain" in line or "game thread started" in line:
            log.started = True
        if "CRASH" in line or "on_crash" in line:
            log.crash_lines.append(line.strip())
    return log


# ── layout dump: the taps that reach a game, read from the screen ───────────────────────────────

BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
START_WORDS = ("启动游戏", "开始游戏", "开始", "play", "start", "launch")


class NavigationError(RuntimeError):
    """The screen is not the one a tap was planned for. Raised instead of tapping: a tap sent to
    the wrong app (the desktop, after a game exited on its own) does something and reports nothing."""


def parse_bounds(text: str | None) -> tuple[int, int, int, int] | None:
    m = BOUNDS_RE.search(text or "")
    if not m:
        return None
    l, t, r, b = (int(x) for x in m.groups())
    return (l, t, r, b) if r > l and b > t else None


def iter_nodes(node: dict):
    yield node
    for child in node.get("children") or ():
        yield from iter_nodes(child)


def node_texts(node: dict) -> list[str]:
    a = node.get("attributes") or {}
    return [v.strip() for v in (a.get("text"), a.get("originalText"), a.get("description"))
            if v and v.strip()]


def screen_bundle(layout: dict | None) -> str | None:
    for node in iter_nodes(layout or {}):
        b = (node.get("attributes") or {}).get("bundleName")
        if b:
            return b
    return None


def _visible(node: dict) -> bool:
    return (node.get("attributes") or {}).get("visible", "true") != "false"


def find_text_target(layout: dict, words, *, prefer_last: bool = False) -> dict | None:
    """The smallest visible node whose text matches one of `words`, as a tap point. Smallest wins
    because a card's title sits inside containers that repeat it, and tapping the outermost node
    taps the whole list. When `prefer_last` is True (e.g. a modal sheet rendered over a background
    hero strip that has the same button text), pick the last matching leaf in tree order."""
    wanted = [w.casefold() for w in words if w]
    hits = []
    for node in iter_nodes(layout or {}):
        if not _visible(node):
            continue
        texts = [t.casefold() for t in node_texts(node)]
        if not texts:
            continue
        if not any(any(w == t or w in t for t in texts) for w in wanted):
            continue
        bounds = parse_bounds((node.get("attributes") or {}).get("bounds"))
        if bounds:
            area = (bounds[2] - bounds[0]) * (bounds[3] - bounds[1])
            hits.append((area, bounds))
    if not hits:
        return None
    if prefer_last:
        _, (l, t, r, b) = hits[-1]
    else:
        _, (l, t, r, b) = min(hits, key=lambda h: h[0])
    return {"x": (l + r) // 2, "y": (t + b) // 2, "bounds": [l, t, r, b]}


def plan_library_launch(layout: dict, want) -> list[dict]:
    """The tap that opens a game's page, from the library the device is showing. Refuses when the
    focused window is not this app: on a shared device, a tap meant for the library lands in
    whatever is in front. `want` may be several names (an English title and its Chinese one)."""
    bundle = screen_bundle(layout)
    if bundle and bundle != BUNDLE:
        raise NavigationError(f"the focused window belongs to {bundle}, not {BUNDLE}: not tapping")
    wants = [want] if isinstance(want, str) else list(want)
    expanded = [w for w in wants if w]
    for w in list(expanded):
        if re.fullmatch(r"[0-9A-Fa-f]{16}", w):
            expanded.append(w[:8])
    target = next((t for t in (find_text_target(layout, [w]) for w in expanded) if t), None)
    if not target:
        seen = []
        for node in iter_nodes(layout):
            for text in node_texts(node):
                if text not in seen:
                    seen.append(text)
        raise NavigationError(f"no card for {wants[0]!r}; texts on screen: {seen[:12]}")
    return [{"action": "tap", **target, "why": f"game card {wants[0]!r}"}]


def plan_start_button(layout: dict) -> list[dict]:
    """The tap that starts the game from its page. Empty when this screen has no such button
    (some cards launch straight into the game)."""
    bundle = screen_bundle(layout)
    if bundle and bundle != BUNDLE:
        raise NavigationError(f"the focused window belongs to {bundle}, not {BUNDLE}: not tapping")
    in_detail = find_text_target(layout, ["游戏详情"]) is not None
    target = find_text_target(layout, START_WORDS, prefer_last=in_detail)
    return [{"action": "tap", **target, "why": "start button"}] if target else []


def execute_taps(dev: Device, steps: list[dict]) -> None:
    if not steps:
        return
    front = dev.foreground_bundle()
    if front and front != BUNDLE:
        raise NavigationError(f"the focused window belongs to {front}, not {BUNDLE}: not tapping")
    for step in steps:
        print(f"  tap ({step['x']},{step['y']}): {step['why']}")
        dev.tap(step["x"], step["y"])


def navigate_to_game(dev: Device, want, settle: float = 3.0, timeout: float = 90.0) -> bool:
    """Tap through the library to a game: the card from the layout, then the start button if the
    page has one. A grid only renders the rows in view, so a card below the fold is not in the dump
    at all: on a miss the list is scrolled (up twice, then back down) and read again. False when the
    screen never got there; the reason is printed, never guessed."""
    deadline = time.time() + timeout
    last = "no layout"
    scrolls = 0
    while time.time() < deadline:
        tree = dev.layout()
        if not tree:
            time.sleep(settle)
            continue
        if has_fps_text(tree):
            print("  already in the game: nothing to navigate")
            return True
        try:
            execute_taps(dev, plan_library_launch(tree, want))
        except NavigationError as e:
            last = str(e)
            on_library = screen_bundle(tree) == BUNDLE and not is_game_page(tree)
            if on_library and scrolls < 6:
                if scrolls < 3:
                    dev.swipe(1400, 1100, 1400, 400, 600)      # down the list
                else:
                    dev.swipe(1400, 400, 1400, 1100, 600)      # back up, in case it went past
                scrolls += 1
                time.sleep(1.5)
            else:
                time.sleep(settle)
            continue
        wait_start_button(dev)
        return True
    print(f"  did not reach {want!r}: {last}")
    return False


def wait_start_button(dev: Device, timeout: float = 15.0, settle: float = 2.0) -> bool:
    """Tap the start button once the game's page has it. The page takes a moment to open; a single
    dump right after the card tap often still shows the library, and the game then never starts."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        tree = dev.layout()
        if tree and is_game_page(tree):
            return True
        try:
            steps = plan_start_button(tree or {})
        except NavigationError as e:
            print(f"  {e}")
            return False
        if steps:
            execute_taps(dev, steps)
            return True
        time.sleep(settle)
    return False


def has_fps_text(layout: dict) -> bool:
    """The game overlay's "31 fps · 34.1 ms" line. The only screen reading that says a game is
    actually running: the full-screen page's path alone is also shown while the app is still
    opening, and acting on that skipped navigation for a game that had not started. The frame-time
    half is required because the library's cards carry a "60 fps" badge that is not an overlay."""
    return any(re.search(r"\d+\s*fps\b.{0,16}?\d+(?:\.\d+)?\s*ms", text)
               for node in iter_nodes(layout or {}) for text in node_texts(node))


def is_game_page(layout: dict) -> bool:
    """True once the app is showing the game's full-screen page. Used after the start tap, where
    the page is the expected result; the initial navigation uses has_fps_text instead."""
    for node in iter_nodes(layout or {}):
        a = node.get("attributes") or {}
        if (a.get("pagePath") or "").endswith("pages/Index"):
            return True
    return has_fps_text(layout)


def stop_app(dev: Device, timeout: float = 8.0) -> bool:
    """Force-stop and wait until the process is gone. Starting again while the old process is still
    alive resumes its task (a game in progress), which looks like "the library never opened" to a
    navigation that then finds no card."""
    dev.shell(f"aa force-stop {BUNDLE}")
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not dev.pid():
            return True
        time.sleep(0.5)
    return False


def wait_for_library(dev: Device, timeout: float = 30.0, settle: float = 2.0) -> bool:
    """Wait for the library page before a route's before_launch steps run. A swipe sent while the
    app is still opening does nothing, and the card the route expects is then simply not there."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        tree = dev.layout()
        if tree and screen_bundle(tree) == BUNDLE and not is_game_page(tree):
            texts = {t for node in iter_nodes(tree) for t in node_texts(node)}
            if "游戏库" in texts or "导入游戏" in texts or any("GB · 可运行" in t for t in texts):
                return True
        time.sleep(settle)
    return False


def game_name(dev: Device, tid: str) -> str:
    for g in list_games(dev):
        if g["id"] == tid:
            return g["name"]
    return tid


# ── routes: the taps that reach a playable scene, one file per game ─────────────────────────────
#
# The library-to-game part is read from the screen (plan_library_launch). Everything after that is
# game-specific — a title screen's "A", a save list, a loading wait — and cannot be inferred from a
# dump, so it lives in scripts/routes/<title id>.json: a list of waits, taps, swipes, keys and, at
# the end, an assert_screen that proves the scene is drawn rather than a black frame.

KEYCODES = {"DPAD_UP": 2012, "DPAD_DOWN": 2013, "DPAD_LEFT": 2014, "DPAD_RIGHT": 2015,
            "ENTER": 2054, "SPACE": 2050, "TAB": 2049, "DEL": 2055, "ESCAPE": 2070, "BACK": 2}
STEP_KINDS = ("wait", "tap", "swipe", "key", "pad", "mark", "assert_screen")


class RouteError(RuntimeError):
    """A route could not be run or did not reach what it claims. Raised, never concluded silently."""


def validate_route(route: dict) -> dict:
    """Check a route's shape before a device is touched: a typo in a step name is a route that
    silently skips the step, and the run then "fails at the title screen" for no visible reason."""
    if not isinstance(route, dict):
        raise RouteError("a route must be a JSON object")
    for section in ("before_launch", "steps"):
        steps = route.get(section) or []
        if not isinstance(steps, list):
            raise RouteError(f"{section} must be a list")
        for i, step in enumerate(steps, 1):
            where = f"{section}[{i}]"
            if not isinstance(step, dict):
                raise RouteError(f"{where} is not an object")
            kinds = [k for k in STEP_KINDS if k in step]
            if len(kinds) != 1:
                raise RouteError(f"{where} must have exactly one of {', '.join(STEP_KINDS)}")
            kind = kinds[0]
            if kind == "tap":
                xy = step["tap"]
                if not (isinstance(xy, list) and len(xy) == 2 and all(isinstance(v, (int, float)) for v in xy)):
                    raise RouteError(f"{where}.tap must be [x, y]")
            elif kind == "swipe":
                xy = step["swipe"]
                if not (isinstance(xy, list) and len(xy) == 4 and all(isinstance(v, (int, float)) for v in xy)):
                    raise RouteError(f"{where}.swipe must be [x1, y1, x2, y2]")
            elif kind == "key":
                key = step["key"]
                if not (isinstance(key, int) or (isinstance(key, str) and key in KEYCODES)):
                    raise RouteError(f"{where}.key must be a key code or one of {', '.join(KEYCODES)}")
            elif kind == "pad":
                if not isinstance(step["pad"], str) or not step["pad"].strip():
                    raise RouteError(f"{where}.pad must be a non-empty button combo (e.g. 'L+R')")
                if "hold" in step and (not isinstance(step["hold"], (int, float)) or step["hold"] <= 0):
                    raise RouteError(f"{where}.hold must be seconds > 0")
            elif kind == "wait":
                if not isinstance(step["wait"], (int, float)) or step["wait"] < 0:
                    raise RouteError(f"{where}.wait must be seconds >= 0")
            elif kind == "mark":
                if not isinstance(step["mark"], str) or not step["mark"]:
                    raise RouteError(f"{where}.mark must be a name")
            elif kind == "assert_screen":
                if not isinstance(step["assert_screen"], dict):
                    raise RouteError(f"{where}.assert_screen must be an object")
    if not route.get("steps"):
        raise RouteError("a route needs a non-empty steps list")
    if "skip_navigation" in route and not isinstance(route["skip_navigation"], bool):
        raise RouteError("skip_navigation must be true or false")
    return route


def load_route(spec: str, title: str) -> tuple[dict, Path]:
    """A route by path, by name under scripts/routes/, or "auto" for the title's own file."""
    candidates = []
    p = Path(spec)
    if p.is_file():
        candidates.append(p)
    else:
        name = title if spec in ("auto", "default") else spec
        candidates.append(ROUTES_DIR / f"{name}.json")
        candidates.append(ROUTES_DIR / f"{name.lower()}.json")
    for path in candidates:
        if path.is_file():
            try:
                route = json.loads(path.read_text(encoding="utf-8"))
            except ValueError as e:
                raise RouteError(f"{path}: not JSON ({e})") from None
            return validate_route(route), path
    raise RouteError(f"no route named {spec!r}; looked for {', '.join(str(c) for c in candidates)}")


def resolve_key(key) -> int:
    return KEYCODES[key] if isinstance(key, str) else int(key)


def send_pad_ctl(dev: Device, title: str, combo: str, hold: float = 0.25) -> None:
    """Append a DM_KEYS combo (e.g. 'L+R~0.25') to the game's ctl.txt via hdc file send."""
    remote = f"{GAMES_DIR}/{title}/ctl.txt"
    existing = dev.shell(f"cat {remote} 2>/dev/null").replace("\r\n", "\n")
    if existing and not existing.endswith("\n"):
        existing += "\n"
    line = f"{combo}~{hold:.2f}\n" if hold != 0.15 else f"{combo}\n"
    with tempfile.NamedTemporaryFile("wb", suffix=".txt", delete=False) as tf:
        tf.write((existing + line).encode("utf-8"))
        local = tf.name
    try:
        dev.run("file", "send", local, remote, timeout=30)
    finally:
        Path(local).unlink(missing_ok=True)


def run_steps(dev: Device, steps: list[dict], *, sleep=time.sleep, log=print,
              capture_fn=None, stats_fn=None, pad_fn=None) -> list[dict]:
    """Run a validated route's steps and return what happened, with a timestamp per step. A tap
    keeps the foreground guard from execute_taps; assert_screen fails the route when the picture
    is not there, which is the difference between "the route ran" and "we reached a playable scene"."""
    done: list[dict] = []
    for i, step in enumerate(steps, 1):
        at = time.strftime("%H:%M:%S")
        if "wait" in step:
            sleep(float(step["wait"]))
        elif "tap" in step:
            x, y = (int(v) for v in step["tap"])
            times = int(step.get("times", 1))
            gap = float(step.get("interval", 0.5))
            for k in range(times):
                execute_taps(dev, [{"x": x, "y": y, "why": f"route step {i}"}])
                if k + 1 < times:
                    sleep(gap)
        elif "swipe" in step:
            x1, y1, x2, y2 = (int(v) for v in step["swipe"][:4])
            front = dev.foreground_bundle()
            if front and front != BUNDLE:
                raise RouteError(f"the focused window belongs to {front}, not {BUNDLE}: not swiping")
            dev.swipe(x1, y1, x2, y2, int(step.get("ms", 300)))
        elif "key" in step:
            code = resolve_key(step["key"])
            times = int(step.get("times", 1))
            gap = float(step.get("interval", 0.3))
            for k in range(times):
                dev.key(code)
                if k + 1 < times:
                    sleep(gap)
        elif "pad" in step:
            combo = step["pad"].strip()
            hold = float(step.get("hold", 0.25))
            if not pad_fn:
                raise RouteError(f"route step {i}: pad input {combo!r} requires a game title")
            pad_fn(combo, hold)
        elif "mark" in step:
            log(f"  route mark: {step['mark']} at {at}")
        elif "assert_screen" in step:
            spec = step["assert_screen"]
            shot = capture_fn() if capture_fn else None
            stats = stats_fn(shot) if (stats_fn and shot) else {"error": "no screenshot"}
            reading = judge_screen(stats)
            min_colors = int(spec.get("min_colors", 1000))
            min_luma = float(spec.get("min_luma", 0))
            if "error" in stats:
                raise RouteError(f"route step {i}: screen not readable ({stats['error']})")
            if stats["colors"] < min_colors or stats["mean_luma"] < min_luma:
                raise RouteError(
                    f"route step {i}: screen is {reading['state']} ({stats['colors']} colours, "
                    f"luma {stats['mean_luma']}), below min_colors={min_colors}/min_luma={min_luma}")
        done.append({"step": i, "at": at, "kind": next(k for k in STEP_KINDS if k in step)})
    return done



# ── the picture on the screen: a reading, not a verdict ─────────────────────────────────────────

def screen_stats(path: str | Path, sample: int = SCREEN_SAMPLE) -> dict:
    """Distinct colours and mean brightness of a screenshot, scaled down first. Pillow is the only
    optional dependency here: without it the report says so instead of claiming a picture."""
    try:
        from PIL import Image
    except Exception as e:                      # noqa: BLE001 - the reason goes into the report
        return {"error": f"Pillow is not installed ({e})"}
    try:
        im = Image.open(path).convert("RGB")
    except Exception as e:                      # noqa: BLE001
        return {"error": f"{path}: {e}"}
    width, height = im.size
    im.thumbnail((sample, sample))
    import warnings
    with warnings.catch_warnings():          # Pillow 12 deprecates getdata; the call is kept for
        warnings.simplefilter("ignore")      # every version this port's PC may have
        pixels = list(im.getdata())
    if not pixels:
        return {"error": f"{path}: no pixels"}
    colors = len(im.getcolors(maxcolors=1 << 24) or [])
    luma = sum(0.2126 * r + 0.7152 * g + 0.0722 * b for r, g, b in pixels) / len(pixels)
    dark = sum(1 for r, g, b in pixels if 0.2126 * r + 0.7152 * g + 0.0722 * b < 16) / len(pixels)
    return {"width": width, "height": height, "samples": len(pixels), "colors": colors,
            "mean_luma": round(luma, 1), "dark_fraction": round(dark, 3)}


def judge_screen(stats: dict | None) -> dict:
    """What a screenshot says about the picture, stated as a reading. Thresholds, and why: a blank
    frame is a handful of colours; a menu carries hundreds; a drawn frame carried thousands even on a
    dark scene (Celeste's title: 1671 colours at 640, mean luma 7.1, in this port's own measurement).
    So fewer than 200 colours is not a drawn frame, and a thousand or more is. `blank` is the only
    state that reads as a failure, and it means what it says: one colour, not a dark scene."""
    if not stats or "error" in stats:
        return {"state": "unknown", "why": (stats or {}).get("error", "no screenshot")}
    if stats["colors"] <= 8 or (stats["mean_luma"] < 4 and stats["dark_fraction"] > 0.99):
        return {"state": "blank", "why": "near-black screen"}
    if stats["colors"] < 200:
        return {"state": "sparse", "why": "few colours: a menu, a loading screen, or a flat surface"}
    if stats["colors"] >= 1000:
        return {"state": "rich", "why": "many colours: something is being drawn"}
    return {"state": "unclear", "why": "between a menu and a drawn frame"}


# ── fingerprints: what makes a report re-checkable ──────────────────────────────────────────────

def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def judge_fingerprint() -> str:
    """A hash of the code that turns readings into a verdict, not of the whole script. The evidence
    rule rejects reports from an older judge; hashing the entire file would also reject them for a
    changed help text, which says nothing about how a run was judged."""
    import inspect
    parts = [inspect.getsource(fn)
             for fn in (parse_hilog, read_crash, judge, judge_screen, run_window)]
    return sha256_text("\n".join(parts))


def tool_fingerprint() -> dict:
    me = Path(__file__).resolve()
    return {"script": me.name, "sha256": sha256_file(me),
            "judge_sha256": judge_fingerprint(),
            "python": sys.version.split()[0], "platform": sys.platform}


def _git(repo: Path, *args: str) -> str | None:
    try:
        p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                           timeout=20, encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout.strip() if p.returncode == 0 else None


def build_fingerprint() -> dict:
    """Which source and binaries produced this run. A report that cannot name its host build cannot
    say whether a later run is comparable: a different libdmhost.so moves every host offset and can
    change behaviour, and a dirty tree is not the commit its SHA names."""
    def one(repo: Path):
        sha = _git(repo, "rev-parse", "HEAD")
        if not sha:
            return None
        return {"sha": sha, "dirty": bool(_git(repo, "status", "--porcelain"))}

    lib = NESTED / "dm" / "ohos" / "out" / "runtime" / "libdmhost.so"
    hap = REPO / ".tmp" / "hap_build" / "dmhost-signed.hap"
    return {
        "outer": one(REPO), "nested": one(NESTED),
        "libdmhost_sha256": sha256_file(lib) if lib.is_file() else None,
        "hap_sha256": sha256_file(hap) if hap.is_file() else None,
    }


def data_stamp(dev: Device, tid: str) -> str | None:
    """The data pack's stamp (the .nxpk's SHA-1), so a report says which data it ran against."""
    stamp = dev.shell(f"cat {GAMES_DIR}/{tid}/.stamp 2>/dev/null").strip()
    return stamp or None


def seal_report(report: dict) -> dict:
    """The report's own fingerprint: sha256 over the canonical JSON without this field. A reader
    recomputes it and sees whether a reading was edited after the run."""
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    report["report_sha256"] = sha256_text(json.dumps(body, ensure_ascii=False, sort_keys=True))
    return report


def run_window(seconds: int) -> int:
    """The seconds a verification actually watches: --seconds, capped at MAX_RUN_SECONDS."""
    return max(1, min(int(seconds), MAX_RUN_SECONDS))


# ── the report the host leaves behind ────────────────────────────────────────────────────────────

CRASH_KEYS = ("addr", "pc", "lr", "sp")


def parse_crash_text(text: str) -> dict:
    """A crash report's text as facts. `faults` counts reports, not entries into the handler: the
    handler writes its heartbeat ("=== on_crash") before the page-fault hooks run, and the
    write-protect tracker's faults are handled there and return, so a healthy game produces dozens of
    heartbeats and zero reports (Celeste: 64 heartbeats in one run, no [gate] line). A real crash
    always leaves `[gate]` (the report path) or `[dirty]`; an incomplete one leaves at least the
    heartbeat, which is reported separately as `heartbeats`."""
    out: dict = {"present": bool(text.strip()), "raw": text, "ready": False,
                 "faults": 0, "heartbeats": 0, "gate": False, "report": None, "dirty": None}
    if not text.strip():
        return out
    out["ready"] = "[crash-ready]" in text
    out["gate"] = "[gate]" in text
    out["heartbeats"] = sum(1 for ln in text.splitlines() if ln.startswith("=== on_crash"))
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
    out["faults"] = 1 if (out["gate"] or out["dirty"] or report) else 0
    return out


def read_crash(dev: Device, title_id: str) -> dict:
    """The crash report as a dict, plus the raw text."""
    path = f"{GAMES_DIR}/{title_id}/crash.txt"
    out = parse_crash_text(dev.shell(f"cat {path} 2>/dev/null"))
    out["path"] = path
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
    stop_app(dev)
    # Clear the old report first: a stale one makes "did this run crash?" unanswerable.
    dev.shell(f"rm -f {GAMES_DIR}/{tid}/crash.txt")
    dev.shell("hilog -r")
    started = dev.shell(f"aa start -b {BUNDLE} -a {ABILITY}")
    if "successfully" not in started:
        print(f"launch failed: {started.strip()}")
        print("  fix: unlock the device (a locked screen refuses aa start), then retry")
        return EXIT_FAIL
    print(f"launched {BUNDLE} for {tid}")
    if getattr(args, "navigate", False):
        navigate_to_game(dev, game_name(dev, tid))
        print(f"  next: nxctl watch --title {tid}")
    else:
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


def judge(run: RunLog, crash: dict, process_gone: bool, was_running: bool, stalled: int = 0) -> dict:
    """The verdict, and the readings behind it. Deliberately conservative: anything it cannot tell
    from a reading is reported as unknown rather than as a pass. A stall (the process alive, no new
    fps line for `stalled` seconds) is its own state: the run neither crashed nor kept playing."""
    if crash.get("present") and crash.get("faults"):
        detail = f"{crash['faults']} fault(s) recorded"
        if crash.get("report"):
            detail += f", pc={crash['report'].get('pc')}"
        return {"state": "crashed", "why": detail, "fps": run.best_fps}
    if stalled:
        detail = f"no new fps line for {stalled}s while the process stayed alive"
        if run.frames:
            detail += f" (last sample {run.frames[-1].fps:.0f} fps)"
        return {"state": "stalled", "why": detail, "fps": run.best_fps}
    if process_gone:
        detail = (f"process gone after {len(run.frames)} fps sample(s) with no crash report"
                  if run.frames else "process gone with no fps samples and no crash report")
        return {"state": "exited", "why": detail, "fps": run.best_fps}
    if run.frames:
        return {"state": "played", "why": f"{len(run.frames)} fps samples, best {run.best_fps:.0f} fps, "
                                           f"best frame {run.best_frame_ms:.1f} ms", "fps": run.best_fps}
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
    print(f"{tid}: {c['faults']} fault(s), {c['heartbeats']} handler heartbeat(s)")
    if not c["faults"] and c["heartbeats"]:
        print("  the heartbeats are page faults the write-protect tracker handled, not a crash")
    if not c["ready"]:
        print("  WARNING no [crash-ready] line: this report predates the self-check, or the file is stale")
    if c["report"]:
        r = c["report"]
        print(f"  pc={r.get('pc')} lr={r.get('lr')} addr={r.get('addr')} sp={r.get('sp')}")
    elif not c["faults"] and c["heartbeats"]:
        print("  no report, and none was due: every heartbeat was a handled page fault")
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
    if run.coverage:
        print(f"shader coverage {run.coverage['percent']:.1f}%: "
              f"{run.coverage['in_bundle']} of {run.coverage['requested']} requested programs, "
              f"{run.coverage['missing']} missing")
    return EXIT_OK


def capture(dev: Device, out: str | Path) -> Path | None:
    """A screenshot of the device, pulled to `out`. None when it could not be taken: a picture is
    evidence, never a reason to fail a run."""
    out = Path(out).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    remote = "/data/local/tmp/nxctl-shot.jpeg"
    dev.shell(f"snapshot_display -f {remote}")
    dev.run("file", "recv", remote, str(out))
    return out if out.is_file() else None


def cmd_capture(dev: Device, args) -> int:
    if not dev.connect():
        print(f"device {dev.target}: not reachable")
        return EXIT_UNREACHABLE
    out = capture(dev, args.file)
    if not out:
        print("capture failed: snapshot_display wrote nothing (is a screen focused?)")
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


def version_code(now: float | None = None) -> str:
    """A versionCode above the installed 2099000035 and below the platform's 2100000000 ceiling.
    `2099` + the last 8 digits of the epoch overflowed int32 and mkhap rejected the manifest; the
    minute-resolution stamp changes every build and stays inside the range for decades."""
    return str(2099000000 + (int(now if now is not None else time.time()) // 60) % 1000000)


def cmd_build(dev: Device, args) -> int:
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    steps = [("compile runtime library", [sys.executable, "dm/ohos/build_ohos.py", "--lib"])]
    if args.install:
        env["DM_VERSION_CODE"] = version_code()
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
    evidence someone else can re-check: it records the readings and the verdict together, keeps the
    log and a screenshot beside the report, and fingerprints all three."""
    if not dev.connect():
        print(f"device {dev.target}: not reachable")
        return EXIT_UNREACHABLE
    tid = resolve_title(dev, args.title)
    if not tid:
        return EXIT_FAIL
    route = route_path = None
    if args.route:
        try:
            route, route_path = load_route(args.route, tid)
        except RouteError as e:
            print(f"route: {e}")
            return EXIT_FAIL
    seconds = run_window(args.seconds)
    if seconds != args.seconds:
        print(f"  --seconds {args.seconds} capped at {MAX_RUN_SECONDS} s (one run's budget)")
    out = Path(args.out or (REPO / ".tmp" / "verify" / f"{tid}-{time.strftime('%Y%m%d-%H%M%S')}.json"))
    out.parent.mkdir(parents=True, exist_ok=True)
    dev.wake()
    stop_app(dev)
    dev.shell(f"rm -f {GAMES_DIR}/{tid}/crash.txt")
    dev.shell("hilog -r")
    r = dev.shell(f"aa start -b {BUNDLE} -a {ABILITY}")
    if "successfully" not in r:
        print(f"launch failed: {r.strip()}")
        return EXIT_FAIL
    print(f"launched for {tid}; watching {seconds}s")
    route_done: list[dict] = []
    route_error = None
    if args.navigate or route:
        time.sleep(2)                                # let the first page settle before reading it
        if route and route.get("before_launch"):
            wait_for_library(dev)
            try:
                run_steps(dev, route["before_launch"], log=print)
            except RouteError as e:
                route_error = f"before_launch: {e}"
                print(f"  route: {route_error}")
        nav_ok = False
        if not route_error:
            if route and route.get("skip_navigation"):
                nav_ok = True                        # the route's before_launch starts the game itself
            else:
                meta = game_meta(dev, tid)
                wants = [meta.get("name"), meta.get("name_zh"), game_name(dev, tid), tid]
                nav_ok = navigate_to_game(dev, [w for w in wants if w])
                if not nav_ok:
                    print("  (navigation failed; the readings below cover the library screen)")
        if route and nav_ok and not route_error:
            try:
                route_done = run_steps(dev, route["steps"],
                                       capture_fn=lambda: capture(dev, out.with_suffix(".mark.jpeg")),
                                       stats_fn=screen_stats,
                                       pad_fn=lambda combo, hold: send_pad_ctl(dev, tid, combo, hold),
                                       log=print)
                print(f"  route {route.get('name') or route_path.stem}: {len(route_done)} step(s) done")
            except RouteError as e:
                route_error = str(e)
                print(f"  route failed: {route_error}")
    elif not args.navigate:
        print("  (the library page is up: this only measures once the game itself is running)")
    deadline = time.time() + seconds
    samples, last_change, stalled = 0, time.time(), 0
    while time.time() < deadline:
        time.sleep(args.interval)
        if not dev.alive():
            print("  process gone")
            break
        run = parse_hilog(dev.shell(f"hilog -x -T {DMHOST_TAG} 2>/dev/null"))
        if len(run.frames) > samples:
            samples = len(run.frames)
            last_change = time.time()
            print(f"  {run.frames[-1].fps:.0f} fps")
        elif args.stall and samples and time.time() - last_change >= args.stall:
            stalled = args.stall
            print(f"  no new fps line for {stalled}s: recording a stall")
            break
    log = dev.shell(f"hilog -x -T {DMHOST_TAG} 2>/dev/null")
    run = parse_hilog(log)
    crash = read_crash(dev, tid)
    verdict = judge(run, crash, process_gone=not dev.alive(), was_running=bool(samples),
                    stalled=stalled)
    stats = None
    vision = None
    shot = capture(dev, out.with_suffix(".jpeg"))
    if shot:
        stats = screen_stats(shot)
        ref_arg = getattr(args, "ref", None)
        vision = nxvision.analyze_image(shot, ref_path=ref_arg)
        if getattr(args, "vlm", False):
            vision["vlm"] = nxvision.vlm_judge(shot, ref_path=ref_arg)
    red_tiers = nxvision.classify_red_lines(run.red)
    telemetry = read_device_telemetry(dev)
    quality = nxvision.quality_summary(
        verdict=verdict["state"],
        best_fps=run.best_fps,
        mean_fps=run.mean_fps,
        timing=run.timing,
        vision=vision,
        red_tiers=red_tiers,
        telemetry=telemetry,
    )
    # Write the log before fingerprinting it: the hash must be of the bytes on disk. Windows'
    # text-mode newline translation once made the in-memory hash differ from the file's.
    log_path = out.with_suffix(".log")
    log_path.write_bytes(log.encode("utf-8"))
    mark = out.with_suffix(".mark.jpeg")
    report = {
        "format": "nxohos.verify.v2",
        "when": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "device": dev.target, "device_model": dev.device_model(),
        "app": dev.app_version(), "game": game_meta(dev, tid),
        "build": build_fingerprint(), "data": {"stamp": data_stamp(dev, tid)},
        "title": tid,
        "verdict": verdict["state"], "why": verdict["why"],
        "readings": {
            "seconds_watched": seconds, "stalled": bool(stalled),
            "fps_samples": len(run.frames), "best_fps": run.best_fps, "mean_fps": run.mean_fps,
            "best_frame_ms": run.best_frame_ms, "red_lines": len(run.red),
            "red_tiers": red_tiers,
            "timing": run.timing,
            "telemetry": telemetry,
            "crash_faults": crash.get("faults", 0),
            "crash_heartbeats": crash.get("heartbeats", 0),
            "crash_pc": (crash.get("report") or {}).get("pc"),
            "shader_coverage": run.coverage,
            "screen": stats,
            "screen_reading": judge_screen(stats),
            "vision": vision,
            "quality": quality,
        },
        "route": ({
            "name": route.get("name"), "path": str(route_path), "sha256": sha256_file(route_path),
            "steps": len(route_done), "executed": route_done, "error": route_error,
            "mark": ({"path": str(mark), "sha256": sha256_file(mark)} if mark.is_file() else None),
        } if route else None),
        "red": run.red[:20],
        "evidence": {
            "log": {"path": str(log_path), "sha256": sha256_file(log_path)},
            "screenshot": ({"path": str(shot), "sha256": sha256_file(shot)} if shot else None),
        },
        "tool": tool_fingerprint(),
    }
    seal_report(report)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print()
    if route_error:
        print(f"route    failed: {route_error}")
    print(f"verdict  {verdict['state']}: {verdict['why']}")
    if run.coverage:
        print(f"shaders  {run.coverage['in_bundle']} of {run.coverage['requested']} requested programs "
              f"in the bundle ({run.coverage['percent']:.1f}%), {run.coverage['missing']} missing")
    if stats and "error" in stats:
        print(f"screen   not judged: {stats['error']}")
    elif stats:
        print(f"screen   {stats['colors']} colours, mean luma {stats['mean_luma']} -> "
              f"{judge_screen(stats)['state']}")
    print(f"report   {out}")
    print(f"fingerprint {report['report_sha256'][:16]}…")
    outer = (report["build"].get("outer") or {})
    print(f"build    {str(outer.get('sha', '?'))[:7]}{' (dirty)' if outer.get('dirty') else ''}  "
          f"lib {str(report['build'].get('libdmhost_sha256') or '?')[:8]}  "
          f"stamp {str(report['data'].get('stamp') or '?')[:12]}")
    record_run(tid, verdict, run, crash)
    return EXIT_OK if (verdict["state"] == "played" and not route_error) else EXIT_FAIL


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
    p.add_argument("--navigate", action="store_true",
                   help="tap through the library to the game (coordinates from the layout dump)")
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
    p.add_argument("--seconds", type=int, default=120,
                   help=f"how long to watch (capped at {MAX_RUN_SECONDS})")
    p.add_argument("--interval", type=float, default=4.0)
    p.add_argument("--navigate", action="store_true",
                   help="tap through the library to the game before watching")
    p.add_argument("--route", default=None,
                   help="a route (path, name under scripts/routes/, or 'auto' for this title's file) "
                        "that reaches a playable scene; implies --navigate")
    p.add_argument("--stall", type=int, default=DEFAULT_STALL_SECONDS,
                   help=f"call it stalled when no fps line arrives for this many seconds (0 off; "
                        f"default {DEFAULT_STALL_SECONDS})")
    p.add_argument("--ref", default=None, help="optional reference screenshot for visual similarity")
    p.add_argument("--vlm", action="store_true", help="also run optional VLM semantic judge (requires NX_VLM_URL)")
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
