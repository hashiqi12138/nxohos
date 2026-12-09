#!/usr/bin/env python3
"""nxreport — one command that turns a run into a support bundle, and one that replays it.

The loop the S2Arm comparison described, made operable by an agent:

    create   run a verification, export the save through the app's own door, collect the log, crash
             report, screenshot and frame dumps, and write one .nxreport (a zip with a manifest of
             sha256 hashes). The save cannot be read from the shell (files/save is 0700 and SELinux
             keeps the shell out), so the app copies it into the shared games folder on request.
    show     what a bundle says about itself, after re-checking every hash.
    repro    restore the bundle's save (the app fetches it over HTTP — the shell cannot write into
             the sandbox either), run the same verification, and write a comparison: did the same
             verdict come back?

    python scripts/nxreport.py create "Celeste" [--route auto] [--seconds 60] [--no-run]
    python scripts/nxreport.py pull   "Celeste" --note "画面在神庙里闪"
    python scripts/nxreport.py crash  "Celeste" --note "进战斗就退出了"
    python scripts/nxreport.py symbols .tmp/reports/....nxreport
    python scripts/nxreport.py show   .tmp/reports/01002B30028F6000-20261206-172000.nxreport
    python scripts/nxreport.py repro  .tmp/reports/....nxreport [--route auto] [--seconds 60]
    python scripts/nxreport.py frames "Celeste" [--export]

The frame histories (frames/): the host keeps a 1 fps 320x180 timeline of the whole run and the last
~20 s at 10 fps 640x360 in GPU memory. A report (or `frames`) exports both; `pull`/`repro` pull them
beside the .nxreport rather than into it, and judge every frame (black / flash / jump / static).

The in-game half: the player taps 菜单 then 上报问题（存档+日志）; the app packs its own save and
copies the readable diagnostics into files/games/<title>/reports/<epoch-ms>/, and `pull` collects it.

Exit codes: 0 = the command did what it says, 1 = the bundle was rejected or the run failed,
2 = bad use / nothing to do, 3 = device unreachable.
"""

from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import nxctl  # noqa: E402
import verify_ledger  # noqa: E402

REPO = HERE.parent
BUNDLES = REPO / ".tmp" / "reports"
MANIFEST = "manifest.json"
FORMAT = "nxohos.nxreport.v1"


# ── the app's agent door ────────────────────────────────────────────────────────────────────────

def marker_path(tid: str) -> str:
    return f"{nxctl.GAMES_DIR}/{tid}/.nx2a-diag.json"


def read_marker(dev, tid: str) -> dict | None:
    text = dev.shell(f"cat {marker_path(tid)} 2>/dev/null")
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def trigger(dev, cmd: str, tid: str, seq: str, url: str = "") -> bool:
    """Ask the app to copy its save out, or restore one, through the ability's want parameters.
    A cold start runs it in onCreate, a running app in onNewWant; both write the same marker."""
    line = (f"aa start -b {nxctl.BUNDLE} -a {nxctl.ABILITY} "
            f"--ps nx2a.cmd {cmd} --ps nx2a.title {tid} --ps nx2a.seq {seq}")
    if url:
        line += f" --ps nx2a.url {url}"
    return "successfully" in dev.shell(line)


def wait_marker(dev, tid: str, seq: str, timeout: float = 90.0) -> dict | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        m = read_marker(dev, tid)
        if m and str(m.get("seq")) == str(seq):
            return m
        time.sleep(1.0)
    return None


def next_seq() -> str:
    return str(int(time.time() * 1000))


# ── bundle contents ────────────────────────────────────────────────────────────────────────────

def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_path(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


class Bundle:
    """A staging folder plus the manifest that will describe it."""

    def __init__(self, root: Path, title: str):
        self.root = root
        self.title = title
        self.files: dict[str, dict] = {}
        self.manifest: dict = {}

    def add(self, member: str, data: bytes) -> None:
        path = self.root / member
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        self.files[member] = {"sha256": sha256_bytes(data), "bytes": len(data)}

    def add_file(self, member: str, src: Path) -> bool:
        try:
            self.add(member, src.read_bytes())
            return True
        except OSError:
            return False

    def finish(self, out: Path) -> Path:
        self.manifest["files"] = self.files
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / MANIFEST).write_text(json.dumps(self.manifest, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
        out.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            # Only what add()/add_file() listed: a capture's raw frames are hundreds of MB and live
            # beside the zip (root/frames), not in it. Zipping every file under root used to pull them in.
            for member in sorted(self.files):
                z.write(self.root / member, member)
            z.write(self.root / MANIFEST, MANIFEST)
        return out


def _find_manifest(names: set[str]) -> tuple[str | None, str]:
    """Locate manifest.json at root or inside a single top-level folder (OHOS zlib.compressFile)."""
    if MANIFEST in names:
        return MANIFEST, ""
    for n in sorted(names):
        if n.endswith("/" + MANIFEST) and n.count("/") == 1:
            return n, n[:-len(MANIFEST)]
    return None, ""


def verify_bundle(path: Path) -> tuple[dict, dict]:
    """Read a bundle and re-check every hash/length. Returns (manifest, report); raises ValueError
    with the first reason it cannot be trusted."""
    if not path.is_file():
        raise ValueError(f"no bundle at {path}")
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        man_name, prefix = _find_manifest(names)
        if not man_name:
            raise ValueError("no manifest.json: not an .nxreport bundle")
        manifest = json.loads(z.read(man_name).decode("utf-8"))
        if manifest.get("format") != FORMAT:
            raise ValueError(f"bundle format {manifest.get('format')!r} is not {FORMAT}")
        for member, meta in (manifest.get("files") or {}).items():
            full = prefix + member
            if full not in names:
                raise ValueError(f"{member}: listed in the manifest but missing from the zip")
            data = z.read(full)
            want_sha = meta.get("sha256")
            if len(data) != meta.get("bytes") or (want_sha and sha256_bytes(data) != want_sha):
                raise ValueError(f"{member}: bytes do not match the manifest")
        report_member = manifest.get("report")
        report_full = (prefix + report_member) if report_member else ""
        report = json.loads(z.read(report_full).decode("utf-8")) if report_full in names else {}
    return manifest, report


def compare_reports(old: dict, new: dict) -> dict:
    """Did the replay come back the same? Verdict and the few readings a support decision rests on;
    every field is printed with both values so a person can disagree with the conclusion."""
    def get(r, *keys, default=None):
        cur = r
        for k in keys:
            if not isinstance(cur, dict) or k not in cur:
                return default
            cur = cur[k]
        return cur

    fields = [
        ("verdict", ("verdict",)),
        ("best_fps", ("readings", "best_fps")),
        ("best_frame_ms", ("readings", "best_frame_ms")),
        ("red_lines", ("readings", "red_lines")),
        ("crash_faults", ("readings", "crash_faults")),
        ("crash_pc", ("readings", "crash_pc")),
        ("screen", ("readings", "screen_reading", "state")),
        ("shader_coverage", ("readings", "shader_coverage")),
    ]
    diffs = []
    for name, keys in fields:
        a, b = get(old, *keys), get(new, *keys)
        diffs.append({"field": name, "before": a, "after": b, "same": a == b})
    same_verdict = get(old, "verdict") == get(new, "verdict")
    same_crash = get(old, "readings", "crash_pc") == get(new, "readings", "crash_pc")
    return {"same_verdict": same_verdict, "same_crash_pc": same_crash,
            "reproduced": same_verdict and same_crash, "fields": diffs}


# ── one-file HTTP server for the restore ──────────────────────────────────────────────────────

class _OneFile(http.server.BaseHTTPRequestHandler):
    payload: bytes = b""
    name: str = "save.nxsave"

    def do_GET(self):                                     # noqa: N802 - BaseHTTPRequestHandler API
        if self.path.rsplit("/", 1)[-1] != self.name:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(self.payload)))
        self.end_headers()
        self.wfile.write(self.payload)

    def log_message(self, *args):
        pass


def local_ip_for(host: str) -> str:
    """The interface this PC would use to reach the device. `gethostbyname(hostname)` picks the
    wrong NIC on a machine with several; a UDP connect only asks the routing table."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((host, 9))
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        return "127.0.0.1"


def device_host(dev) -> str:
    return dev.target.rsplit(":", 1)[0] if ":" in dev.target else dev.target


def serve_bytes(data: bytes, name: str, port: int = 0):
    """A background server, and its port. Stop with server.shutdown(). Port 28899 is tried first
    because the port the pack server uses is already allowed through this PC's firewall."""
    handler = type("OneFile", (_OneFile,), {"payload": data, "name": name})
    try:
        server = http.server.ThreadingHTTPServer(("0.0.0.0", port), handler)
    except OSError:
        server = http.server.ThreadingHTTPServer(("0.0.0.0", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def collect_readable(dev, tid: str, bundle: "Bundle", frames: bool = True) -> None:
    """The parts of a bundle the shell can read directly: crash report, environment, metadata,
    hilog, a screenshot, and the first frame dumps when the run made them."""
    for member, remote in (
        ("device/crash.txt", f"{nxctl.GAMES_DIR}/{tid}/crash.txt"),
        ("device/env.txt", f"{nxctl.GAMES_DIR}/{tid}/env.txt"),
        ("device/nx2a-data.json", f"{nxctl.GAMES_DIR}/{tid}/nx2a-data.json"),
        ("device/profile.tsv", f"{nxctl.GAMES_DIR}/{tid}/profile.tsv"),
    ):
        data = dev.shell(f"cat {remote} 2>/dev/null").encode("utf-8")
        if data:
            bundle.add(member, data)
    bundle.add("device/hilog-dmhost.txt",
               dev.shell(f"hilog -x -T {nxctl.DMHOST_TAG} 2>/dev/null").encode("utf-8"))
    shot = bundle.root / "device" / "screen.jpeg"
    if nxctl.capture(dev, shot):
        bundle.add_file("device/screen.jpeg", shot)
    if not frames:
        return
    for i in range(3):                                    # DM_VK_SHOT's first frames, when the run made them
        local = bundle.root / "device" / f"shot-frame{i}.ppm"
        local.parent.mkdir(parents=True, exist_ok=True)
        dev.run("file", "recv", f"{nxctl.GAMES_DIR}/{tid}/frame{i}.ppm", str(local), timeout=60)
        if local.is_file() and local.stat().st_size > 0:
            bundle.add_file(f"device/shot-frame{i}.ppm", local)


# ── frames: the history between two moments ───────────────────────────────────────────────────
# The host keeps two histories (gfx_vk_present_ohos.c): a 1 fps 320x180 timeline of the whole run,
# and the last ~20 s at 10 fps 640x360 in GPU memory. A report exports both as a frames folder, and
# the facts a person cannot describe - a black window that arrived between two taps, a flash, a
# freeze - are read off every frame instead of off the one screenshot taken when they noticed.
#
# The readings are printed with the frame they came from and can be exported to look at. What is
# called "anomalous" here is a measurement (a luma jump, a run of identical frames), not a verdict:
# a fade is a jump too, so the frame itself is the evidence, not the label.

def remote_has(dev, path: str) -> bool:
    return dev.shell(f"[ -f {path} ] && echo yes || echo no").strip() == "yes"


def wait_remote(dev, path: str, timeout: float = 120.0, interval: float = 2.0) -> bool:
    """Wait for a file the app is writing (the frame export runs on a worker thread)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if remote_has(dev, path):
            return True
        time.sleep(interval)
    return False


def pull_remote_dir(dev, remote: str, local: Path) -> bool:
    """A whole folder from the sandbox. `hdc file recv` handles a directory; when it does not, fall
    back to listing the files, because the capture is the point and one hdc quirk should not lose it."""
    local = Path(local)
    local.mkdir(parents=True, exist_ok=True)
    dev.run("file", "recv", remote, str(local), timeout=600)
    # `hdc file recv <dir> <target>` copies the directory itself into target: target/frames/... .
    # The callers want the folder's contents at target, so lift them out of that one wrapper.
    nested = local / Path(remote.rstrip("/")).name
    if nested.is_dir() and not any(p != nested for p in local.iterdir()):
        for child in list(nested.iterdir()):
            shutil.move(str(child), str(local / child.name))
        nested.rmdir()
    if any(local.rglob("*")):
        return True
    files = [ln.strip() for ln in dev.shell(f"find {remote} -type f 2>/dev/null").splitlines() if ln.strip()]
    for path in files:
        rel = path[len(remote):].lstrip("/")
        if not rel:
            continue
        dest = local / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dev.run("file", "recv", path, str(dest), timeout=600)
    return any(local.rglob("*"))


def _read_ppm(path: Path) -> tuple[int, int, bytes] | None:
    """P6 8-bit, as the host writes it (three header lines, then RGB)."""
    try:
        data = path.read_bytes()
        parts = data.split(b"\n", 3)
        if len(parts) != 4 or parts[0].strip() != b"P6":
            return None
        w, h = (int(v) for v in parts[1].split())
        if int(parts[2]) != 255 or len(parts[3]) < w * h * 3:
            return None
        return w, h, parts[3]
    except (OSError, ValueError):
        return None


def _metrics(buf, off: int, w: int, h: int, stride: int, bpp: int) -> dict:
    """Mean luma, dark share, distinct (4-bit) colours and the sampled grey vector of one frame."""
    luma = 0.0
    dark = 0
    n = 0
    colors = set()
    greys = []
    for y in range(0, h, stride):
        base = off + y * w * bpp
        for x in range(0, w, stride):
            i = base + x * bpp
            r, g, b = buf[i], buf[i + 1], buf[i + 2]
            v = 0.2126 * r + 0.7152 * g + 0.0722 * b
            luma += v
            n += 1
            if v < 16:
                dark += 1
            colors.add((r, g, b))
            greys.append(v)
    return {"luma": round(luma / n, 1) if n else 0.0,
            "dark": round(dark / n, 3) if n else 0.0,
            "colors": len(colors), "greys": greys}


def _judge(entries: list[dict]) -> dict:
    """Add `diff` (mean grey change from the previous frame) and classify. black: near-black in mean
    luma and palette; flash: a large change in and back again; jump: a single large change (a scene
    cut or a fade); static: four or more identical frames in a row (a freeze, or a still menu)."""
    prev = None
    for e in entries:
        if prev is None:
            e["diff"] = None
        else:
            e["diff"] = round(sum(abs(a - b) for a, b in zip(prev, e["greys"])) / max(1, len(e["greys"])), 1)
        prev = e["greys"]
        e["black"] = e["luma"] < 4 and (e["colors"] <= 8 or e["dark"] >= 0.99)
    for i, e in enumerate(entries):
        e["state"] = "black" if e["black"] else ("sparse" if e["colors"] < 200 else "rich")
    for i, e in enumerate(entries):
        if e["black"] or e["diff"] is None:
            continue
        if 0 < i < len(entries) - 1:
            into = abs(e["luma"] - entries[i - 1]["luma"])
            back = abs(entries[i + 1]["luma"] - e["luma"])
            if into >= 35 and back >= 15:
                e["state"] = "flash"
                continue
        if e["diff"] >= 60:
            e["state"] = "jump"
    run = 0
    for i, e in enumerate(entries):
        if i and e["diff"] is not None and e["diff"] < 0.5:
            run += 1
        else:
            run = 0
        if run >= 3:
            # A frozen black screen is black first: without this the "identical frames" rule relabels
            # a whole black run as "static" and the black count under-reports the incident.
            if entries[i]["state"] != "black":
                entries[i]["state"] = "static"
            if entries[i - 1]["state"] != "black":
                entries[i - 1]["state"] = "static"
    anomalies = [{"index": i, "present": e.get("present"), "state": e["state"],
                  "luma": e["luma"], "diff": e["diff"], "black": e["black"]}
                 for i, e in enumerate(entries) if e["state"] in ("black", "flash", "jump")]
    for e in entries:
        e.pop("greys", None)
    return {"frames": entries, "anomalies": anomalies, "count": len(entries)}


def _export_ring_ppm(folder: Path, index: dict, picks: set[int]) -> list[str]:
    data = folder / "ring.rgba"
    if not picks or not data.is_file():
        return []
    w, h = int(index.get("width", 640)), int(index.get("height", 360))
    frame_bytes = w * h * 4
    out = []
    with data.open("rb") as f:
        for i, entry in enumerate(index.get("frames", [])):
            if i not in picks:
                continue
            f.seek(int(entry["slot"]) * frame_bytes)
            pixels = f.read(frame_bytes)
            if len(pixels) < frame_bytes:
                continue
            path = folder / f"frame_{int(entry.get('present') or i):010d}.ppm"
            buf = bytearray(w * h * 3)
            for p in range(w * h):
                buf[p * 3:p * 3 + 3] = pixels[p * 4:p * 4 + 3]
            path.write_bytes(b"P6\n%d %d\n255\n" % (w, h) + bytes(buf))
            out.append(path.name)
    return out


def analyze_frames(folder: Path, export_anomalies: bool = False) -> dict:
    """Judge the ring (10 fps) and the timeline (1 fps) of one frames folder. Writes analysis.json."""
    folder = Path(folder)
    result: dict = {"format": "nxohos.frame-analysis.v1", "folder": str(folder)}
    index_path = folder / "index.json"
    try:
        index = json.loads(index_path.read_text(encoding="utf-8")) if index_path.is_file() else {}
    except ValueError:
        index = {}
    ring_meta = index.get("ring") or {}
    entries: list[dict] = []
    data = folder / "ring.rgba"
    if data.is_file() and ring_meta.get("frames"):
        w, h = int(ring_meta.get("width", 640)), int(ring_meta.get("height", 360))
        frame_bytes = w * h * 4
        with data.open("rb") as f:
            for entry in ring_meta["frames"]:
                f.seek(int(entry["slot"]) * frame_bytes)
                pixels = f.read(frame_bytes)
                if len(pixels) < frame_bytes:
                    continue
                m = _metrics(pixels, 0, w, h, 8, 4)
                m.update({"slot": int(entry["slot"]), "present": int(entry.get("present") or 0),
                          "ms": float(entry.get("ms") or 0)})
                entries.append(m)
    if entries:
        result["ring"] = _judge(entries)
        result["ring"]["width"], result["ring"]["height"] = ring_meta.get("width"), ring_meta.get("height")
    tl: list[dict] = []
    tdir = folder / "timeline"
    if tdir.is_dir():
        def order(p: Path) -> int:
            try:
                return int(p.stem.split("_")[-1])
            except ValueError:
                return 0
        for path in sorted(tdir.glob("tl_*.ppm"), key=order):
            ppm = _read_ppm(path)
            if not ppm:
                continue
            w, h, pixels = ppm
            m = _metrics(pixels, 0, w, h, 4, 3)
            m.update({"present": order(path), "file": path.name})
            tl.append(m)
        if tl:
            result["timeline"] = _judge(tl)
            result["timeline"]["width"], result["timeline"]["height"] = 320, 180
    # one line a reader can act on, with the denominator of what was looked at
    parts = []
    for name, key in (("ring", result.get("ring")), ("timeline", result.get("timeline"))):
        if key:
            states: dict[str, int] = {}
            for e in key["frames"]:
                states[e["state"]] = states.get(e["state"], 0) + 1
            parts.append(f"{name} {key['count']} frame(s): " +
                         ", ".join(f"{k} {v}" for k, v in sorted(states.items())))
    result["summary"] = " | ".join(parts) or "no frames were captured"
    if export_anomalies:
        picks = {a["index"] for a in (result.get("ring") or {}).get("anomalies", [])}
        if picks:
            result["ring"]["exported"] = _export_ring_ppm(folder, {"width": ring_meta.get("width"),
                                                                  "height": ring_meta.get("height"),
                                                                  "frames": ring_meta.get("frames", [])}, picks)
    try:
        (folder / "analysis.json").write_text(json.dumps(result, ensure_ascii=False, indent=2),
                                              encoding="utf-8")
    except OSError:
        pass
    return result


def frame_flicker_issues(analysis: dict | None) -> list[str]:
    """Return human-readable flicker/dropout issues from captured frame histories.
    Startup black frames before the first rich frame are normal loading; any black frame
    after a rich frame, any flash frame in the dense gameplay ring, repeated flashes (>=3)
    in the long timeline, or an all-black capture is a rendering dropout/flicker."""
    if not analysis:
        return []
    issues: list[str] = []
    for key in ("ring", "timeline"):
        frames = (analysis.get(key) or {}).get("frames") or []
        if not frames:
            continue
        flashes = sum(1 for f in frames if f.get("state") == "flash")
        flash_limit = 1 if key == "ring" else 3
        if flashes >= flash_limit:
            issues.append(f"{key}: {flashes} flash frame(s)")
        first_rich = next((i for i, f in enumerate(frames) if f.get("state") == "rich"), None)
        if first_rich is not None:
            post_black = sum(1 for f in frames[first_rich + 1:] if f.get("state") == "black")
            black_limit = 1 if key == "ring" else 2
            if post_black >= black_limit:
                issues.append(f"{key}: {post_black} black frame(s) after rich scene")
        elif all(f.get("state") == "black" for f in frames):
            issues.append(f"{key}: all {len(frames)} frame(s) black")
    return issues


def shell_games_path(path: str) -> str:
    """The app names its sandbox folder /data/storage/el2/base/haps/entry/files/...; the shell reads
    the same files as /data/app/el2/100/base/<bundle>/haps/entry/files/... (nxctl.GAMES_DIR). A marker
    written by the app therefore has to be translated before hdc can look at it."""
    marker = "/files/games/"
    i = path.find(marker)
    if i >= 0:
        return f"{nxctl.GAMES_DIR}/{path[i + len(marker):]}"
    return path


def capture_frames(dev, tid: str, local: Path, wait: float = 120.0,
                   export_anomalies: bool = False) -> tuple[dict | None, str]:
    """Ask the running game to export its frame histories, pull them, and judge them. The request
    goes through EntryAbility, which leaves a file the live game page picks up: the page owns the
    native module the running capture lives in."""
    if not dev.alive():
        return None, "the game is not running (start a replay first)"
    seq = next_seq()
    if not trigger(dev, "dump-frames", tid, seq):
        return None, "the app did not accept dump-frames"
    marker = wait_marker(dev, tid, seq, timeout=60)
    if not marker or not marker.get("ok"):
        return None, f"dump-frames failed: {(marker or {}).get('error') or 'no marker'}"
    remote = shell_games_path(str(marker.get("file") or ""))
    if remote and not remote.endswith("/frames"):
        remote = remote.rstrip("/") + "/frames"
    if not remote or not wait_remote(dev, f"{remote}/frames.json", timeout=wait):
        return None, f"the frame export did not finish within {int(wait)}s"
    if not pull_remote_dir(dev, remote, local):
        return None, f"the frames could not be pulled from {remote}"
    return analyze_frames(local, export_anomalies=export_anomalies), ""


def collect_input(dev, tid: str, bundle: "Bundle", member: str = "input/input.keys") -> dict | None:
    """The input timeline the host records as DM_KEYS steps. It is what lets a replay drive the
    game frame for frame instead of re-running a hand-written route."""
    local = bundle.root / member
    local.parent.mkdir(parents=True, exist_ok=True)
    dev.run("file", "recv", f"{nxctl.GAMES_DIR}/{tid}/input.keys", str(local), timeout=60)
    if not (local.is_file() and local.stat().st_size > 0):
        return None
    bundle.add(member, local.read_bytes())
    text = local.read_text(encoding="utf-8", errors="replace")
    return {"path": member, "bytes": local.stat().st_size,
            "steps": sum(1 for ln in text.splitlines() if ln.startswith("f"))}


# ── crash: the scene after the process is gone ─────────────────────────────────────────────────

def crash_summary(crash: dict) -> dict:
    report = crash.get("report") or {}
    return {
        "sig": report.get("sig"), "pc": report.get("pc"), "lr": report.get("lr"),
        "addr": report.get("addr"), "sp": report.get("sp"),
        "faults": crash.get("faults", 0), "heartbeats": crash.get("heartbeats", 0),
        "gate": crash.get("gate", False), "ready": crash.get("ready", False),
        "dirty": crash.get("dirty"),
    }


def latest_verify_report(tid: str, tool_sha: str, reports_dir: Path | None = None):
    """The newest verification report for this title that still passes the evidence rule: intact
    hashes, and a judge fingerprint that matches this nxctl. It is the baseline a replay compares
    against (for a crash: "this was a played run before, is it still?")."""
    folder = Path(reports_dir or (REPO / ".tmp" / "verify"))
    best = None
    for path in sorted(folder.glob(f"{tid}-*.json")):
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if report.get("title") != tid or verify_ledger.integrity(report):
            continue
        if (report.get("tool") or {}).get("judge_sha256") != tool_sha:
            continue
        if best is None or str(report.get("when", "")) > str(best[1].get("when", "")):
            best = (path, report)
    return best


HOST_FRAME_RE = re.compile(r"(?:libdmhost\.so|dmhost)\+0x([0-9a-fA-F]+)")


def host_frames(text: str) -> list[int]:
    """The offsets of host frames in a crash report, as the report prints them
    ("libdmhost.so+0x…"). Guest frames ("main+0x…", "sdk+0x…") are a different image and are not
    resolved here."""
    return sorted({int(m.group(1), 16) for m in HOST_FRAME_RE.finditer(text)})


def find_addr2line() -> str | None:
    """The SDK's llvm-addr2line, from an explicit env var or the DevEco layouts this machine uses."""
    cands = [os.environ.get("LLVM_ADDR2LINE")]
    home = os.environ.get("DEVECO_HOME")
    if home:
        cands.append(str(Path(home) / "sdk/default/openharmony/native/llvm/bin/llvm-addr2line.exe"))
    cands += [
        r"D:\dev-echo\open-sdk\20\native\llvm\bin\llvm-addr2line.exe",
        r"D:\dev-echo\DevEco Studio\sdk\default\openharmony\native\llvm\bin\llvm-addr2line.exe",
        r"E:\Program Files\Huawei\DevEco Studio\sdk\default\openharmony\native\llvm\bin\llvm-addr2line.exe",
    ]
    for c in cands:
        if c and Path(c).is_file():
            return c
    return shutil.which("llvm-addr2line")


def host_lib() -> Path:
    return REPO / "nx2ohos" / "nxnative" / "dm" / "ohos" / "out" / "runtime" / "libdmhost.so"


# ── commands ──────────────────────────────────────────────────────────────────────────────────

def cmd_create(dev, args) -> int:
    if not dev.connect():
        print(f"device {dev.target}: not reachable")
        return nxctl.EXIT_UNREACHABLE
    tid = nxctl.resolve_title(dev, args.title)
    if not tid:
        return nxctl.EXIT_FAIL
    stamp = time.strftime("%Y%m%d-%H%M%S")
    root = BUNDLES / f"{tid}-{stamp}"
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    bundle = Bundle(root, tid)
    out = Path(args.out or (BUNDLES / f"{tid}-{stamp}.nxreport"))

    route_info = None
    if args.route:
        try:
            route, route_path = nxctl.load_route(args.route, tid)
            route_info = {"spec": args.route, "name": route.get("name"), "path": str(route_path),
                          "sha256": sha256_path(route_path)}
        except nxctl.RouteError as e:
            print(f"route: {e}")
            return nxctl.EXIT_FAIL

    report_path = None
    if args.run:
        print(f"verify {tid} ({nxctl.game_name(dev, tid)})")
        verify_args = argparse.Namespace(
            title=tid, seconds=args.seconds, interval=args.interval, navigate=True,
            route=args.route, stall=nxctl.DEFAULT_STALL_SECONDS,
            out=str(root / "report" / "report.json"))
        code = nxctl.cmd_verify(dev, verify_args)
        report_path = Path(verify_args.out)
        if code not in (nxctl.EXIT_OK, nxctl.EXIT_FAIL):
            return code

    # The save: ask the app. It is the only thing that can read files/save.
    seq = next_seq()
    save_note = ""
    if trigger(dev, "export-save", tid, seq):
        marker = wait_marker(dev, tid, seq, timeout=60)
        if marker is None:
            save_note = "no marker: the app did not run the export"
        elif not marker.get("ok"):
            save_note = f"export failed: {marker.get('error')}"
        else:
            remote = f"{nxctl.GAMES_DIR}/{tid}/diag-save.nxsave"
            local = root / "save" / "diag-save.nxsave"
            local.parent.mkdir(parents=True, exist_ok=True)
            dev.run("file", "recv", remote, str(local), timeout=120)
            if local.is_file():
                bundle.add("save/diag-save.nxsave", local.read_bytes())
                save_note = f"{marker.get('files')} file(s), {marker.get('bytes')} bytes"
            else:
                save_note = "the app wrote the save but it could not be pulled"
    else:
        save_note = "the app did not accept the command"
    print(f"  save: {save_note}")

    # Everything else that is PC-readable.
    input_info = collect_input(dev, tid, bundle)
    collect_readable(dev, tid, bundle)

    if report_path and report_path.is_file():
        bundle.add_file("report/report.json", report_path)
        for suffix in (".log", ".jpeg", ".mark.jpeg"):
            side = report_path.with_suffix(suffix)
            if side.is_file():
                bundle.add_file("report/" + side.name, side)

    bundle.manifest = {
        "format": FORMAT,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "title": tid,
        "name": nxctl.game_name(dev, tid),
        "device": {"target": dev.target, "model": dev.device_model()},
        "app": dev.app_version(),
        "game": nxctl.game_meta(dev, tid),
        "build": nxctl.build_fingerprint(), "data": {"stamp": nxctl.data_stamp(dev, tid)},
        "tool": nxctl.tool_fingerprint(),
        "route": route_info,
        "report": "report/report.json" if "report/report.json" in bundle.files else None,
        "input": input_info,
        "save": "save/diag-save.nxsave" if "save/diag-save.nxsave" in bundle.files else None,
        "save_note": save_note,
    }
    out = bundle.finish(out)
    print(f"bundle   {out} ({out.stat().st_size} bytes, {len(bundle.files)} file(s))")
    return nxctl.EXIT_OK


def latest_report_dir(dev, tid: str) -> str | None:
    """The newest in-game report folder the app wrote, by its epoch-ms name."""
    out = dev.shell(f"ls -1 {nxctl.GAMES_DIR}/{tid}/reports 2>/dev/null")
    names = [n.strip() for n in out.splitlines() if n.strip().isdigit()]
    return f"{nxctl.GAMES_DIR}/{tid}/reports/{max(names, key=int)}" if names else None


def cmd_pull(dev, args) -> int:
    """Collect the report the player made in game (menu -> 上报问题) and turn it into a bundle."""
    if not dev.connect():
        print(f"device {dev.target}: not reachable")
        return nxctl.EXIT_UNREACHABLE
    tid = nxctl.resolve_title(dev, args.title)
    if not tid:
        return nxctl.EXIT_FAIL
    remote = latest_report_dir(dev, tid)
    if not remote:
        print(f"{tid}: no in-game report on the device")
        print("  in the game: tap 菜单 at the top, then 上报问题（存档+日志）")
        return nxctl.EXIT_USAGE
    listing = [n.strip() for n in dev.shell(f"ls -1 {remote} 2>/dev/null").splitlines() if n.strip()]
    if "state.json" not in listing:
        print(f"{remote}: incomplete (state.json is written last; is the game still packing?)")
        return nxctl.EXIT_FAIL

    stamp = time.strftime("%Y%m%d-%H%M%S")
    root = BUNDLES / f"{tid}-ingame-{stamp}"
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    bundle = Bundle(root, tid)
    local_dir = root / "ingame"
    local_dir.mkdir(parents=True)
    for name in listing:
        if name == "frames":              # hundreds of MB of frames: pulled beside the zip, never into it
            continue
        dev.run("file", "recv", f"{remote}/{name}", str(local_dir / name), timeout=120)
    if not (local_dir / "state.json").is_file():
        print(f"{remote}: the folder could not be pulled")
        return nxctl.EXIT_FAIL
    try:
        state = json.loads((local_dir / "state.json").read_text(encoding="utf-8"))
    except ValueError:
        state = {}
    for f in sorted(local_dir.iterdir()):
        if f.is_file():
            bundle.add(f"ingame/{f.name}", f.read_bytes())
    save_member = "ingame/save.nxsave" if (local_dir / "save.nxsave").is_file() else None
    if not save_member:
        print("  note: the report has no save.nxsave")
    input_info = None
    if (local_dir / "input.keys").is_file() and (local_dir / "input.keys").stat().st_size > 0:
        text = (local_dir / "input.keys").read_text(encoding="utf-8", errors="replace")
        input_info = {"path": "ingame/input.keys", "bytes": (local_dir / "input.keys").stat().st_size,
                      "steps": sum(1 for ln in text.splitlines() if ln.startswith("f"))}
    else:
        input_info = collect_input(dev, tid, bundle)

    collect_readable(dev, tid, bundle)
    frames_info = None
    if "frames" in listing and not getattr(args, "no_frames", False):
        if not wait_remote(dev, f"{remote}/frames/frames.json",
                           timeout=float(getattr(args, "frames_wait", 120))):
            print("  frames   the export did not finish; the other evidence is still valid")
        else:
            fdir = root / "frames"
            if pull_remote_dir(dev, f"{remote}/frames", fdir):
                analysis = analyze_frames(fdir, export_anomalies=getattr(args, "export_frames", False))
                print(f"  frames   {analysis['summary']}")
                if (fdir / "analysis.json").is_file():
                    bundle.add_file("frames/analysis.json", fdir / "analysis.json")
                frames_info = {"dir": str(fdir), "summary": analysis["summary"],
                               "ring": (analysis.get("ring") or {}).get("count", 0),
                               "timeline": (analysis.get("timeline") or {}).get("count", 0),
                               "anomalies": len((analysis.get("ring") or {}).get("anomalies", []))}
    bundle.manifest = {
        "format": FORMAT,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "trigger": "in-game",
        "note": args.note or "",
        "title": tid,
        "name": nxctl.game_name(dev, tid),
        "device": {"target": dev.target, "model": dev.device_model()},
        "app": dev.app_version(),
        "game": nxctl.game_meta(dev, tid),
        "build": nxctl.build_fingerprint(), "data": {"stamp": nxctl.data_stamp(dev, tid)},
        "tool": nxctl.tool_fingerprint(),
        "route": None,
        "report": None,
        "save": save_member,
        "save_note": f"{state.get('saveFiles', '?')} file(s) from the in-game report",
        "input": input_info,
        "frames": frames_info,
        "ingame": {"folder": remote, "when": state.get("when"), "fps": state.get("fps"),
                   "frame": state.get("frame")},
    }
    out = Path(args.out or (BUNDLES / f"{tid}-ingame-{stamp}.nxreport"))
    out = bundle.finish(out)
    print(f"bundle   {out} ({out.stat().st_size} bytes, {len(bundle.files)} file(s))")
    if args.note:
        print(f"note     {args.note}")
    return nxctl.EXIT_OK


def _parse_fault_ohos(raw: bytes) -> dict | None:
    try:
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
    except (ValueError, UnicodeDecodeError):
        return None
    groups = parsed.get("groups") if isinstance(parsed, dict) else parsed
    if not isinstance(groups, list):
        return None
    for g in groups:
        for ev in (g.get("appEventInfos") or []):
            p = ev.get("params") or {}
            exc = p.get("exception") or {}
            sig = exc.get("signal") or p.get("signal") or {}
            frames = [
                f"{Path(f.get('file') or '?').name}+0x{str(f.get('pc') or '0').lstrip('0') or '0'}"
                for f in (exc.get("frames") or [])[:6]
            ]
            return {
                "event": ev.get("name"),
                "crash_type": p.get("crash_type"),
                "pid": p.get("pid"),
                "signo": sig.get("signo"),
                "code": sig.get("code"),
                "address": sig.get("address"),
                "thread": exc.get("thread_name"),
                "tid": exc.get("tid"),
                "frames": frames,
            }
    return None


def cmd_crash(dev, args) -> int:
    """The scene after the process is gone: copy the crash report and the crash-time hilog/frames
    first (starting the app truncates crash.txt), then start the app just long enough that it can
    pack its own save, and write a bundle a replay can use."""
    if not dev.connect():
        print(f"device {dev.target}: not reachable")
        return nxctl.EXIT_UNREACHABLE
    tid = nxctl.resolve_title(dev, args.title)
    if not tid:
        return nxctl.EXIT_FAIL
    crash = nxctl.read_crash(dev, tid)

    stamp = time.strftime("%Y%m%d-%H%M%S")
    root = BUNDLES / f"{tid}-crash-{stamp}"
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    fault_ohos_bytes = b""
    fault_ohos_local = root / "crash" / "fault_ohos.json"
    fault_ohos_local.parent.mkdir(parents=True, exist_ok=True)
    fault_remotes = (f"{nxctl.GAMES_DIR}/{tid}/fault_ohos.json",
                     f"{nxctl.GAMES_DIR.rsplit('/', 1)[0]}/fault_ohos.json")
    for rpath in fault_remotes:
        dev.run("file", "recv", rpath, str(fault_ohos_local), timeout=30)
        if fault_ohos_local.is_file() and fault_ohos_local.stat().st_size > 0:
            fault_ohos_bytes = fault_ohos_local.read_bytes()
            break
    fault_ohos = _parse_fault_ohos(fault_ohos_bytes) if fault_ohos_bytes else None
    if not crash["faults"] and not fault_ohos:
        shutil.rmtree(root)
        print(f"{tid}: no crash report ({crash['heartbeats']} handler heartbeat(s), which are "
              f"handled page faults, not faults)")
        print("  for a live problem, make an in-game report and run: nxreport pull " + tid)
        return nxctl.EXIT_FAIL

    bundle = Bundle(root, tid)
    summary = crash_summary(crash)
    if fault_ohos:
        summary["fault_ohos"] = fault_ohos
    bundle.add("crash/crash.txt", crash["raw"].encode("utf-8"))
    bundle.add("crash/summary.json", json.dumps(summary, ensure_ascii=False, indent=2).encode("utf-8"))
    bundle.add("crash/hilog.txt",
               dev.shell(f"hilog -x -T {nxctl.DMHOST_TAG} 2>/dev/null").encode("utf-8"))
    for i in range(3):                                    # the last frames, when DM_VK_SHOT made them
        local = root / "crash" / f"frame{i}.ppm"
        dev.run("file", "recv", f"{nxctl.GAMES_DIR}/{tid}/frame{i}.ppm", str(local), timeout=60)
        if local.is_file() and local.stat().st_size > 0:
            bundle.add_file(f"crash/frame{i}.ppm", local)
    if fault_ohos_bytes:
        bundle.add("crash/fault_ohos.json", fault_ohos_bytes)
    sess_local = root / "crash" / "session_events.ndjson"
    dev.run("file", "recv", f"{nxctl.GAMES_DIR}/{tid}/session_events.ndjson", str(sess_local), timeout=30)
    if sess_local.is_file() and sess_local.stat().st_size > 0:
        bundle.add_file("crash/session_events.ndjson", sess_local)

    baseline = latest_verify_report(tid, nxctl.judge_fingerprint())
    if baseline:
        bundle.add_file("baseline/report.json", baseline[0])
        for suffix in (".log", ".jpeg"):
            side = baseline[0].with_suffix(suffix)
            if side.is_file():
                bundle.add_file("baseline/" + side.name, side)
        print(f"  baseline: {baseline[0].name} ({baseline[1].get('verdict')})")

    # The save survives the crash in the sandbox; only the app can read it, so start it just to pack.
    seq = next_seq()
    save_note = "the app did not accept the export command"
    if trigger(dev, "export-save", tid, seq):
        marker = wait_marker(dev, tid, seq, timeout=60)
        if marker is None:
            save_note = "no marker: the app did not finish the export"
        elif not marker.get("ok"):
            save_note = f"export failed: {marker.get('error')}"
        else:
            local = root / "save" / "diag-save.nxsave"
            local.parent.mkdir(parents=True, exist_ok=True)
            dev.run("file", "recv", f"{nxctl.GAMES_DIR}/{tid}/diag-save.nxsave", str(local), timeout=120)
            if local.is_file():
                bundle.add("save/diag-save.nxsave", local.read_bytes())
                save_note = f"{marker.get('files')} file(s), {marker.get('bytes')} bytes (the save at the crash)"
            else:
                save_note = "the app wrote the save but it could not be pulled"
    print(f"  save: {save_note}")

    collect_readable(dev, tid, bundle)
    input_info = collect_input(dev, tid, bundle)
    bundle.manifest = {
        "format": FORMAT,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "trigger": "crash",
        "note": args.note or "",
        "title": tid,
        "name": nxctl.game_name(dev, tid),
        "device": {"target": dev.target, "model": dev.device_model()},
        "app": dev.app_version(),
        "game": nxctl.game_meta(dev, tid),
        "build": nxctl.build_fingerprint(), "data": {"stamp": nxctl.data_stamp(dev, tid)},
        "tool": nxctl.tool_fingerprint(),
        "route": None,
        "report": "baseline/report.json" if "baseline/report.json" in bundle.files else None,
        "save": "save/diag-save.nxsave" if "save/diag-save.nxsave" in bundle.files else None,
        "save_note": save_note,
        "input": input_info,
        "crash": summary,
    }
    out = bundle.finish(Path(args.out or (BUNDLES / f"{tid}-crash-{stamp}.nxreport")))
    print()
    print(f"crash    sig={summary['sig']} pc={summary['pc']} lr={summary['lr']} addr={summary['addr']}")
    if summary["dirty"]:
        print(f"         dirty tracker: {summary['dirty']}")
    elif summary["gate"]:
        print("         report complete ([gate] present)")
    else:
        print("         INCOMPLETE: no [gate]/[dirty]; the handler stopped before the report")
    print(f"bundle   {out} ({out.stat().st_size} bytes, {len(bundle.files)} file(s))")
    print(f"next     nxreport symbols \"{out}\"   then nxreport repro \"{out}\"")
    return nxctl.EXIT_OK


def cmd_symbols(dev, args) -> int:
    """Resolve the host frames in a crash report with this machine's libdmhost.so."""
    path = Path(args.bundle)
    try:
        verify_bundle(path)
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
            _, prefix = _find_manifest(names)
            crash_member = next(
                (prefix + c for c in ("crash/crash.txt", "ingame/crash.txt", "ingame/crash_last.txt")
                 if (prefix + c) in names),
                None,
            )
            if not crash_member:
                raise KeyError("crash/crash.txt")
            text = z.read(crash_member).decode("utf-8", "replace")
    except (ValueError, KeyError, zipfile.BadZipFile) as e:
        print(f"rejected: {e}")
        return nxctl.EXIT_FAIL
    frames = host_frames(text)
    if not frames:
        print("no host frames (libdmhost.so+0x…) in this crash report")
        return nxctl.EXIT_OK
    tool, lib = find_addr2line(), host_lib()
    if not tool:
        print("llvm-addr2line not found: set LLVM_ADDR2LINE to the SDK's binary")
        return nxctl.EXIT_FAIL
    if not lib.is_file():
        print(f"no local {lib}: build it first (python dm/ohos/build_ohos.py --lib)")
        return nxctl.EXIT_FAIL
    print(f"symbols  {lib} (sha256 {sha256_path(lib)[:16]}…)")
    print("         the offsets are only this build's: if the device runs a different HAP they mislead")
    for a in frames:
        p = subprocess.run([tool, "-e", str(lib), "-f", "-C", "-i", hex(a)],
                           capture_output=True, text=True, timeout=30)
        lines = [ln for ln in p.stdout.splitlines() if ln.strip()]
        print(f"  libdmhost.so+0x{a:x}: {' | '.join(lines[:4]) if lines else (p.stderr.strip() or '??')}")
    return nxctl.EXIT_OK


def cmd_show(dev, args) -> int:
    try:
        manifest, report = verify_bundle(Path(args.bundle))
    except (ValueError, zipfile.BadZipFile) as e:
        print(f"rejected: {e}")
        return nxctl.EXIT_FAIL
    issues = verify_ledger.integrity(report) if report else []
    print(f"bundle   {args.bundle}")
    print(f"  created {manifest.get('created')}  title {manifest.get('title')} "
          f"({manifest.get('name')})")
    print(f"  device  {manifest.get('device', {}).get('model')}  "
          f"app {(manifest.get('app') or {}).get('version_code')}  "
          f"game build {(manifest.get('game') or {}).get('build')}")
    b = manifest.get("build") or {}
    outer = b.get("outer") or {}
    print(f"  build   {str(outer.get('sha', '?'))[:7]}{' (dirty)' if outer.get('dirty') else ''}  "
          f"lib {str(b.get('libdmhost_sha256') or '?')[:8]}  "
          f"stamp {str((manifest.get('data') or {}).get('stamp') or '?')[:12]}")
    inp = manifest.get("input") or {}
    if inp:
        print(f"  input   {inp.get('steps')} recorded step(s), {inp.get('bytes')} bytes")
    fr = manifest.get("frames") or {}
    if fr:
        print(f"  frames  {fr.get('summary')}")
        print(f"          raw: {fr.get('dir')}")
    if manifest.get("trigger"):
        print(f"  trigger {manifest['trigger']}")
    if manifest.get("note"):
        print(f"  note    {manifest['note']}")
    crash = manifest.get("crash") or {}
    if crash:
        print(f"  crash   sig={crash.get('sig')} faults={crash.get('faults')} "
              f"heartbeats={crash.get('heartbeats')}")
        print(f"          pc={crash.get('pc')} lr={crash.get('lr')} addr={crash.get('addr')}")
        if crash.get("dirty"):
            print(f"          dirty: {crash['dirty']}")
        elif crash.get("gate"):
            print("          report complete ([gate] present)")
        else:
            print("          INCOMPLETE: no [gate]/[dirty]; the handler stopped before the report")
        fo = crash.get("fault_ohos") or {}
        if fo:
            print(f"          hiAppEvent: {fo.get('event')} sig={fo.get('signo')} code={fo.get('code')} "
                  f"addr={fo.get('address')} thread={fo.get('thread')}")
            if fo.get("frames"):
                print(f"          frames: {' <- '.join(fo['frames'])}")
    print(f"  files   {len(manifest.get('files') or {})}, hashes ok")
    if report:
        print(f"  report  {report.get('verdict')}: {report.get('why')}")
        print(f"          best {report.get('readings', {}).get('best_fps')} fps, "
              f"{report.get('readings', {}).get('best_frame_ms')} ms")
        print(f"          seal {'ok' if not issues else 'BROKEN: ' + '; '.join(issues)}")
    else:
        print("  report  none (no verification run: an in-game report carries readings, not a verdict)")
    print(f"  save    {manifest.get('save_note')}")
    return nxctl.EXIT_OK if not issues else nxctl.EXIT_FAIL


def cmd_frames(dev, args) -> int:
    """Export the running game's frame histories and judge them: the black/flash/freeze evidence a
    single screenshot taken when a person noticed cannot give."""
    if not dev.connect():
        print(f"device {dev.target}: not reachable")
        return nxctl.EXIT_UNREACHABLE
    tid = nxctl.resolve_title(dev, args.title)
    if not tid:
        return nxctl.EXIT_FAIL
    stamp = time.strftime("%Y%m%d-%H%M%S")
    local = Path(getattr(args, "out", None) or (BUNDLES / f"{tid}-frames-{stamp}"))
    if local.exists():
        shutil.rmtree(local)
    local.mkdir(parents=True)
    export = bool(getattr(args, "export", False))
    analysis, err = capture_frames(dev, tid, local,
                                   wait=float(getattr(args, "wait", 120.0)), export_anomalies=export)
    if analysis is None:
        print(f"frames: {err}")
        return nxctl.EXIT_FAIL
    print(analysis["summary"])
    for name, key in (("ring", analysis.get("ring")), ("timeline", analysis.get("timeline"))):
        if not key:
            continue
        print(f"{name:<8} {key['count']} frame(s) at {key['width']}x{key['height']}")
        for a in key["anomalies"][:12]:
            print(f"  {a['state']:<6} frame {a['index']:>4}  present {a['present']}  "
                  f"luma {a['luma']}  diff {a['diff']}")
        if len(key["anomalies"]) > 12:
            print(f"  ... {len(key['anomalies']) - 12} more in analysis.json")
    print(f"evidence {local}")
    if export and (analysis.get("ring") or {}).get("exported"):
        print("  anomalous ring frames exported next to the evidence as frame_<present>.ppm")
    return nxctl.EXIT_OK


# A recorded step is one state: "f<frame>:<keys>~f<frames>," (hle_hid.c DM_REC). A replay has to
# line those frames up with the save it restores: the recording counts from its own launch, the
# restored save is from the report's frame. Without that the replayed input lands minutes late and
# the game looks like it is ignoring it.
STEP_RE = re.compile(r"^\s*f(\d+):(.*?)~f(\d+),?\s*$")


def parse_input_steps(text: str) -> list[dict]:
    steps = []
    for line in text.splitlines():
        m = STEP_RE.match(line)
        if m:
            steps.append({"from": int(m.group(1)), "keys": m.group(2), "hold": int(m.group(3))})
    return steps


def rebase_input(text: str, origin: int = 0, first: int = -1, last: int = -1,
                 compress: int = 0) -> tuple[str, dict]:
    """Keep the steps from `origin` (or the explicit [first, last) frame range) and move them so the
    replay starts at frame 0. Returns the new timeline and what was kept/dropped, including the long
    gaps: a gap is the recording saying "no input here", not a broken replay.

    `compress` shortens any no-input gap longer than that many frames to exactly that many, keeping
    every recorded action in order. A 30-minute idle stretch then does not make the replay wait 30
    minutes before the next real input; the game still sees the same sequence."""
    steps = parse_input_steps(text)
    if not steps:
        return text, {"steps": 0, "kept": 0, "origin": 0, "first": None, "last": None,
                      "gaps": [], "compressed": 0}
    lo = first if first >= 0 else max(0, origin)
    hi = last if last >= 0 else None
    kept = []
    for s in steps:
        a, b = s["from"], s["from"] + max(1, s["hold"])
        if b <= lo or (hi is not None and a >= hi):
            continue
        a2 = max(a, lo)
        hold = min(s["hold"], (hi - a2) if hi is not None else s["hold"])
        if hold <= 0:
            continue
        kept.append({"from": a2 - lo, "keys": s["keys"], "hold": hold})
    gaps = []
    for i in range(1, len(kept)):
        end = kept[i - 1]["from"] + kept[i - 1]["hold"]
        if kept[i]["from"] - end > 600:        # ~15 s at 40 fps: long enough that the screen sat still
            gaps.append([end, kept[i]["from"]])
    compressed = 0
    if compress > 0 and len(kept) > 1:
        shift = 0
        prev_end = kept[0]["from"] + kept[0]["hold"]
        for i in range(1, len(kept)):
            gap = kept[i]["from"] - prev_end
            if gap > compress:
                shift += gap - compress
                compressed += gap - compress
                kept[i]["from"] -= shift
            prev_end = kept[i]["from"] + kept[i]["hold"]
    out = "".join(f"f{s['from']}:{s['keys']}~f{s['hold']},\n" for s in kept)
    return out, {"steps": len(steps), "kept": len(kept), "origin": lo,
                 "first": steps[0]["from"], "last": steps[-1]["from"], "gaps": gaps,
                 "compressed": compressed}


def choose_route(cli_route: str | None, has_input: bool, has_route_file: bool) -> str | None:
    """Which route a replay runs. A recorded input timeline drives the game itself, so a route is
    not run beside it (the two would press different things); an explicit --route still wins."""
    if cli_route is not None:
        return cli_route
    if has_input:
        return None
    return "auto" if has_route_file else None


def cmd_repro(dev, args) -> int:
    path = Path(args.bundle)
    try:
        manifest, old = verify_bundle(path)
    except (ValueError, zipfile.BadZipFile) as e:
        print(f"rejected: {e}")
        return nxctl.EXIT_FAIL
    if not dev.connect():
        print(f"device {dev.target}: not reachable")
        return nxctl.EXIT_UNREACHABLE
    tid = manifest.get("title")
    if not tid:
        print("the bundle names no title")
        return nxctl.EXIT_FAIL
    if tid.upper() not in {g["id"] for g in nxctl.list_games(dev)}:
        print(f"{tid} is not on this device: import its data first")
        return nxctl.EXIT_FAIL

    save_member = manifest.get("save")
    if save_member:
        with zipfile.ZipFile(path) as z:
            payload = z.read(save_member)
        server = serve_bytes(payload, "diag-restore.nxsave", port=28899)
        try:
            ip = local_ip_for(device_host(dev))
            url = f"http://{ip}:{server.server_address[1]}/diag-restore.nxsave"
            seq = next_seq()
            print(f"restoring {save_member} ({len(payload)} bytes) from {url}")
            if not trigger(dev, "import-save", tid, seq, url):
                print("  the app did not accept the restore command")
                return nxctl.EXIT_FAIL
            marker = wait_marker(dev, tid, seq, timeout=120)
            if marker is None:
                print("  no marker: the app did not finish the restore")
                return nxctl.EXIT_FAIL
            if not marker.get("ok"):
                print(f"  restore failed: {marker.get('error')}")
                return nxctl.EXIT_FAIL
            print(f"  restored {marker.get('files')} file(s), backup kept by the app")
        finally:
            server.shutdown()
            server.server_close()
    else:
        print("no save in the bundle: running without restoring")

    input_member = (manifest.get("input") or {}).get("path")
    if not input_member:
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
        for candidate in ("ingame/input.keys", "input/input.keys", "input.keys"):
            if candidate in names:
                input_member = candidate
                break
    if input_member:
        with zipfile.ZipFile(path) as z:
            payload = z.read(input_member)
            state: dict = {}
            try:
                state = json.loads(z.read("ingame/state.json").decode("utf-8"))
            except (KeyError, ValueError):
                pass
        text = payload.decode("utf-8", "replace")
        origin = 0
        first = last = -1
        try:
            origin = int(state.get("frame") or 0)
        except (TypeError, ValueError):
            origin = 0
        frame_range = getattr(args, "frames", None)
        if frame_range:
            try:
                a, b = frame_range.split(":", 1)
                first = int(a) if a.strip() else 0
                last = int(b) if b.strip() else -1
            except ValueError:
                print("--frames wants START:END (recording frame numbers)")
                return nxctl.EXIT_USAGE
        if getattr(args, "no_rebase", False) and not frame_range:
            origin = 0
        compress = int(getattr(args, "compress_gaps", 0) or 0)
        rebased, info = rebase_input(text, origin=origin, first=first, last=last, compress=compress)
        if origin == 0 and "frame" not in state:
            print("  note: this bundle's save carries no frame, so the recording's own frame numbers "
                  "are used as they are (--frames or a newer in-game report lines them up)")
        if info["compressed"]:
            print(f"  idle     {info['compressed']} frame(s) of long gaps compressed to {compress} "
                  "frames each; every recorded action is still played, in order")
        print(f"input    {info['steps']} recorded step(s), frames {info['first']}..{info['last']}; "
              f"{info['kept']} kept, moved to start at 0 (save at frame {info['origin']})")
        if info["kept"] == 0 and info["steps"] and info["origin"] == 0:
            print("  the timeline has no usable step; replaying the file as recorded")
            rebased = text
        for a, b in info["gaps"][:5]:
            print(f"  gap      no input from frame {a} to {b} ({b - a} frames): the recording says the screen sat still")
        payload = rebased.encode("utf-8")
        if not payload:
            print("  no recorded steps after the save: skipping replay.keys")
        else:
            server = serve_bytes(payload, "replay.keys", port=28899)
            try:
                ip = local_ip_for(device_host(dev))
                url = f"http://{ip}:{server.server_address[1]}/replay.keys"
                seq = next_seq()
                if not trigger(dev, "import-replay", tid, seq, url):
                    print("  the app did not accept the replay command")
                    return nxctl.EXIT_FAIL
                marker = wait_marker(dev, tid, seq, timeout=120)
                if marker is None or not marker.get("ok"):
                    print(f"  replay file not placed: {(marker or {}).get('error') or 'no marker'}")
                    return nxctl.EXIT_FAIL
                print("  the next launch replays it once, then renames it")
            finally:
                server.shutdown()
                server.server_close()

    route = choose_route(args.route, bool(input_member),
                         (HERE / "routes" / f"{tid}.json").is_file())
    if input_member and args.route:
        print("  note: a route and a recorded timeline both drive input; the visuals may differ")

    stamp = time.strftime("%Y%m%d-%H%M%S")
    out = Path(args.out or (BUNDLES / f"repro-{tid}-{stamp}"))
    out.mkdir(parents=True, exist_ok=True)
    verify_args = argparse.Namespace(
        title=tid, seconds=args.seconds, interval=args.interval, navigate=True,
        route=route, stall=nxctl.DEFAULT_STALL_SECONDS, out=str(out / "report.json"))
    code = nxctl.cmd_verify(dev, verify_args)
    try:
        new = json.loads(Path(verify_args.out).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print("the replay wrote no readable report")
        return nxctl.EXIT_FAIL
    frames_result = None
    flicker_issues: list[str] = []
    if input_member and not getattr(args, "no_capture", False):
        # The replay is still on screen: export what it showed. The 1 fps timeline covers the whole
        # run; the ring covers the moment the run ended at 10 fps (a flash needs the denser one).
        fdir = out / "frames"
        analysis, err = capture_frames(dev, tid, fdir,
                                       wait=float(getattr(args, "frames_wait", 120.0)),
                                       export_anomalies=True)
        if analysis is None:
            print(f"frames   {err}")
        else:
            print(f"frames   {analysis['summary']}")
            flicker_issues = frame_flicker_issues(analysis)
            for issue in flicker_issues:
                print(f"flicker  {issue}")
            frames_result = {"dir": str(fdir), "summary": analysis["summary"],
                             "ring": (analysis.get("ring") or {}).get("count", 0),
                             "timeline": (analysis.get("timeline") or {}).get("count", 0),
                             "anomalies": (analysis.get("ring") or {}).get("anomalies", [])[:40]}
    cmp = compare_reports(old, new) if old else None
    result = {"format": "nxohos.repro.v1", "when": time.strftime("%Y-%m-%dT%H:%M:%S"),
              "bundle": str(path), "title": tid, "report": str(verify_args.out),
              "reproduced": (cmp or {}).get("reproduced"),
              "verdict": new.get("verdict"), "why": new.get("why"),
              "frames": frames_result}
    if flicker_issues:
        result["flicker_issues"] = flicker_issues
    if cmp:
        result["fields"] = cmp["fields"]
    (out / "repro.json").write_text(json.dumps(result, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
    print()
    if cmp:
        for f in cmp["fields"]:
            if not f["same"]:
                print(f"  {f['field']:<16} {f['before']} -> {f['after']}")
        print(f"reproduced: {'yes' if cmp['reproduced'] else 'no'}")
    else:
        # An in-game report has no verdict to compare against; what the replay proves is that the
        # save restores and the game runs.
        print(f"replayed: {new.get('verdict')}: {new.get('why')}")
    print(f"result   {out / 'repro.json'}")
    if not old and manifest.get("trigger") != "crash" and new.get("verdict") in ("crashed", "stalled"):
        print(f"fail     process {new.get('verdict')} during replay: {new.get('why')}")
        return nxctl.EXIT_FAIL
    if not old and new.get("verdict") == "played" and flicker_issues:
        print("fail     flicker/dropout detected during replay")
        return nxctl.EXIT_FAIL
    return nxctl.EXIT_OK if code in (nxctl.EXIT_OK, nxctl.EXIT_FAIL) else code


def cmd_fetch(dev, args) -> int:
    """Download a diagnostic bundle by short code (D-XXXX) from LAN pack_server or opt-in relay."""
    code = str(args.code).strip().upper()
    if not re.fullmatch(r"D-[A-Z0-9]{4}", code):
        print(f"invalid diagnostic code {code!r} (expected D-XXXX)")
        return nxctl.EXIT_USAGE
    base = (args.relay or os.environ.get("NX_DIAG_RELAY") or "http://127.0.0.1:28899").rstrip("/")
    url = f"{base}/report/{code}"
    out = Path(args.out or (BUNDLES / f"{code}.nxreport.zip"))
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:
            data = resp.read()
    except (OSError, urllib.error.URLError) as e:
        print(f"fetch {url} failed: {e}")
        return nxctl.EXIT_UNREACHABLE
    out.write_bytes(data)
    try:
        manifest, _ = verify_bundle(out)
    except (ValueError, zipfile.BadZipFile) as e:
        print(f"downloaded {out} ({len(data)} bytes) but rejected: {e}")
        return nxctl.EXIT_FAIL
    print(f"fetched  {code} -> {out} ({len(data)} bytes, title={manifest.get('title')})")
    return nxctl.EXIT_OK


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="nxreport", description=__doc__.split("\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("--device", help="hdc target (default: NX_DEVICE or the built-in one)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("create", help="run, collect save/log/crash/frames, write a bundle")
    p.add_argument("title")
    p.add_argument("--route", default=None,
                   help="route name or path ('auto' = this title's scripts/routes file)")
    p.add_argument("--seconds", type=int, default=60)
    p.add_argument("--interval", type=float, default=4.0)
    p.add_argument("--no-run", action="store_true", help="collect without running a verification")
    p.add_argument("--out", default=None)
    p.set_defaults(fn=cmd_create, run=True)

    p = sub.add_parser("show", help="check a bundle's hashes and show what it says")
    p.add_argument("bundle")
    p.set_defaults(fn=cmd_show)

    p = sub.add_parser("pull", help="collect the report the player made in game")
    p.add_argument("title")
    p.add_argument("--note", default="", help="what the player said the problem was")
    p.add_argument("--no-frames", action="store_true", help="skip the frame histories (they are large)")
    p.add_argument("--frames-wait", type=float, default=120.0,
                   help="seconds to wait for the app's frame export to finish")
    p.add_argument("--export-frames", action="store_true",
                   help="write the anomalous ring frames as PPM next to the capture")
    p.add_argument("--out", default=None)
    p.set_defaults(fn=cmd_pull)

    p = sub.add_parser("crash", help="bundle a crash: report, crash-time log/frames, its save")
    p.add_argument("title")
    p.add_argument("--note", default="", help="what happened just before the crash")
    p.add_argument("--out", default=None)
    p.set_defaults(fn=cmd_crash)

    p = sub.add_parser("symbols", help="resolve host frames with the local libdmhost.so")
    p.add_argument("bundle")
    p.set_defaults(fn=cmd_symbols)

    p = sub.add_parser("repro", help="restore the bundle's save and re-run the verification")
    p.add_argument("bundle")
    p.add_argument("--route", default=None, help="override the route")
    p.add_argument("--seconds", type=int, default=60)
    p.add_argument("--interval", type=float, default=4.0)
    p.add_argument("--frames", default=None, metavar="START:END",
                   help="replay only this recording frame range, moved to start at 0")
    p.add_argument("--no-rebase", action="store_true",
                   help="replay the recorded frame numbers as they are, not lined up with the save")
    p.add_argument("--compress-gaps", type=int, default=0, metavar="FRAMES",
                   help="shorten no-input gaps longer than FRAMES to FRAMES (keeps every action)")
    p.add_argument("--no-capture", action="store_true", help="do not export the replay's frame histories")
    p.add_argument("--frames-wait", type=float, default=120.0)
    p.add_argument("--out", default=None)
    p.set_defaults(fn=cmd_repro)

    p = sub.add_parser("frames", help="export and judge the running game's frame histories")
    p.add_argument("title")
    p.add_argument("--wait", type=float, default=120.0,
                   help="seconds to wait for the frame export to finish")
    p.add_argument("--export", action="store_true", help="write anomalous ring frames as PPM")
    p.add_argument("--out", default=None)
    p.set_defaults(fn=cmd_frames)

    p = sub.add_parser("fetch", help="download a bundle by short code (D-XXXX) from LAN/relay")
    p.add_argument("code", help="short diagnostic code, e.g. D-A7K2")
    p.add_argument("--relay", default=None, help="base URL (default: NX_DIAG_RELAY or http://127.0.0.1:28899)")
    p.add_argument("--out", default=None)
    p.set_defaults(fn=cmd_fetch)

    args = ap.parse_args(argv)
    if getattr(args, "no_run", False):
        args.run = False
    dev = nxctl.Device(args.device)
    try:
        return args.fn(dev, args)
    except KeyboardInterrupt:
        print("\nstopped")
        return nxctl.EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
