"""Tests for nxctl's judgement, which is the part that has to be right when no device is attached.

The device calls are thin wrappers; the parsing and the verdict are where a wrong answer would be
believed. Each case below is a shape this port actually produced in a log or a crash report.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import nxctl


# ── hilog parsing ────────────────────────────────────────────────────────────────────────────────

def test_parses_the_fps_line_the_host_actually_writes():
    line = ("12-01 02:19:27.534 11406 12441 I A00201/dev.eden_emu.ohos/dmhost: "
            "[dm] [vk] fps: 24 frames/s, avg 45.0 ms, max 46.9 ms, 24 slow (>33.3 ms)")
    log = nxctl.parse_hilog(line)
    assert len(log.frames) == 1
    f = log.frames[0]
    assert (f.fps, f.avg_ms, f.max_ms, f.slow) == (24.0, 45.0, 46.9, 24)


def test_best_fps_and_best_frame_come_from_different_samples():
    # Fast Fusion's real shape: the menu sits at 24 fps and the race peaks at 62. A verdict that took
    # both numbers from one sample would report a frame time that never happened.
    text = "\n".join([
        "[dm] [vk] fps: 24 frames/s, avg 43.0 ms, max 46.9 ms, 24 slow (>33.3 ms)",
        "[dm] [vk] fps: 62 frames/s, avg 16.6 ms, max 20.1 ms, 0 slow (>33.3 ms)",
    ])
    log = nxctl.parse_hilog(text)
    assert log.best_fps == 62.0
    assert log.best_frame_ms == 16.6
    assert log.mean_fps == pytest.approx(43.0)


def test_collects_red_lines_once_each_and_keeps_the_text():
    text = ("[dm] [RED] NVN unimplemented function called: nvnDlssParametersSetOverlayFullScreen (x0=0x1)\n"
            "[dm] [RED] NVN unimplemented function called: nvnDlssParametersSetOverlayFullScreen (x0=0x1)\n"
            "[dm] [RED] something else\n")
    log = nxctl.parse_hilog(text)
    assert len(log.red) == 3                       # parsing does not dedupe; the caller does
    assert "nvnDlssParametersSetOverlayFullScreen" in log.red[0]


def test_empty_log_has_no_frames():
    log = nxctl.parse_hilog("")
    assert log.frames == [] and log.best_fps == 0.0 and log.mean_fps == 0.0


# ── the verdict ──────────────────────────────────────────────────────────────────────────────────

def test_a_crash_report_with_faults_outranks_frames():
    # A run can render for minutes and then fault; the crash is the finding, not the frame rate.
    run = nxctl.parse_hilog("[dm] [vk] fps: 62 frames/s, avg 16.6 ms, max 20.1 ms, 0 slow (>33.3 ms)")
    crash = {"present": True, "faults": 3, "report": {"pc": "sdk+0x702968"}}
    v = nxctl.judge(run, crash, process_gone=True, was_running=True)
    assert v["state"] == "crashed"
    assert "sdk+0x702968" in v["why"]


def test_frames_without_a_crash_is_played():
    run = nxctl.parse_hilog("[dm] [vk] fps: 46 frames/s, avg 22.4 ms, max 28.0 ms, 0 slow (>33.3 ms)")
    v = nxctl.judge(run, {"present": False}, process_gone=False, was_running=True)
    assert v["state"] == "played"
    assert v["fps"] == 46.0


def test_process_gone_with_nothing_recorded_is_exited_not_played():
    v = nxctl.judge(nxctl.RunLog(), {"present": False}, process_gone=True, was_running=True)
    assert v["state"] == "exited"


def test_nothing_at_all_is_unknown_not_a_pass():
    v = nxctl.judge(nxctl.RunLog(), {"present": False}, process_gone=False, was_running=False)
    assert v["state"] == "unknown"


def test_a_crash_file_with_no_faults_is_not_a_crash():
    # [crash-ready] with nothing after it: the handler ran, no fault happened. Treating the file's
    # existence as a crash would call every clean run a crash.
    run = nxctl.parse_hilog("[dm] [vk] fps: 30 frames/s, avg 33.0 ms, max 40.0 ms, 0 slow (>33.3 ms)")
    v = nxctl.judge(run, {"present": True, "faults": 0}, process_gone=False, was_running=True)
    assert v["state"] == "played"


# ── crash report parsing ─────────────────────────────────────────────────────────────────────────

REPORT = """[crash-ready] crash.txt open; a crash from here writes here
=== on_crash sig=11 tid=33911 n=1 ===
[gate] sig=11 tid=33911 entered report path
[dm] CRASH sig=11
 addr=0x607f2b7200 pc=sdk+0x702968 lr=main+0x6271c
 sp=0x610de74c30
[dirty] [r3 base=0x607f2b0000 off=0x7200 state=1 pins=0] inRanges=1 writable=0 mpBegun=99 mpDone=99
"""


def test_reads_the_report_this_port_writes():
    class D:
        def shell(self, cmd, timeout=60):
            return REPORT
    c = nxctl.read_crash(D(), "040041E0212AE000")
    assert c["present"] and c["ready"]
    assert c["faults"] == 1
    assert c["report"]["pc"] == "sdk+0x702968"
    assert c["report"]["lr"] == "main+0x6271c"
    assert c["report"]["addr"] == "0x607f2b7200"
    assert "state=1" in c["dirty"]


def test_an_absent_report_is_reported_as_absent():
    class D:
        def shell(self, cmd, timeout=60):
            return ""
    c = nxctl.read_crash(D(), "040041E0212AE000")
    assert not c["present"] and c["faults"] == 0 and c["report"] is None


def test_a_stale_report_without_the_ready_line_is_flagged():
    # The shape the port produced before fputs was mapped: the CRASH line, then nothing. `sig` is
    # all that is there, and the absence of addr/pc/lr is the finding.
    class D:
        def shell(self, cmd, timeout=60):
            return "=== on_crash sig=11 tid=1 n=1 ===\n[dm] CRASH sig=11\n"
    c = nxctl.read_crash(D(), "040041E0212AE000")
    assert c["present"] and not c["ready"]
    assert c["report"] == {"sig": "11"}
    assert "pc" not in c["report"]


# ── title resolution ────────────────────────────────────────────────────────────────────────────

GAMES = [{"id": "040041E0212AE000", "name": "Fast Fusion", "size": "1G"},
         {"id": "01007EF00011E000", "name": "The Legend of Zelda", "size": "9G"}]


class LibDevice:
    """A device whose only real answer is its game list: `ls` names the folders, `cat` gives the
    metadata the way nx2a-data.json does on the device."""
    def __init__(self, games):
        self.games = games

    def shell(self, cmd, timeout=60):
        if cmd.startswith("ls -1"):
            return "\n".join(g["id"].lower() for g in self.games)
        if cmd.startswith("cat "):
            tid = cmd.split("/games/", 1)[1].split("/", 1)[0].upper()
            for g in self.games:
                if g["id"].upper() == tid:
                    return '{"name": "%s"}' % g["name"]
            return ""
        return ""


def test_resolves_a_full_title_id():
    assert nxctl.resolve_title(LibDevice(GAMES), "040041E0212AE000") == "040041E0212AE000"


def test_resolves_a_unique_name_fragment_case_insensitively():
    assert nxctl.resolve_title(LibDevice(GAMES), "fast") == "040041E0212AE000"
    assert nxctl.resolve_title(LibDevice(GAMES), "ZELDA") == "01007EF00011E000"


def test_an_ambiguous_fragment_resolves_to_nothing(capsys):
    # Picking the first match would silently run the wrong game, so it refuses and lists them.
    games = GAMES + [{"id": "0100000000000001", "name": "Fast Racing", "size": "2G"}]
    assert nxctl.resolve_title(LibDevice(games), "fast") is None
    assert "matches 2 games" in capsys.readouterr().out


def test_an_unknown_name_resolves_to_nothing(capsys):
    assert nxctl.resolve_title(LibDevice(GAMES), "nothing here") is None
    assert "no game on the device matches" in capsys.readouterr().out
