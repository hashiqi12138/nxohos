"""Tests for nxctl's judgement, which is the part that has to be right when no device is attached.

The device calls are thin wrappers; the parsing and the verdict are where a wrong answer would be
believed. Each case below is a shape this port actually produced in a log or a crash report.
"""
import json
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


def test_a_sample_with_no_frame_time_is_not_the_best_frame():
    # A run's first or last sample can carry avg 0.0 ms; taking it as the minimum reported "best frame
    # 0.0 ms" for a real 34 ms run (seen on the device, Celeste).
    text = "\n".join([
        "[dm] [vk] fps: 0 frames/s, avg 0.0 ms, max 0.0 ms, 0 slow (>33.3 ms)",
        "[dm] [vk] fps: 31 frames/s, avg 34.1 ms, max 41.0 ms, 3 slow (>33.3 ms)",
    ])
    log = nxctl.parse_hilog(text)
    assert log.best_frame_ms == 34.1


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
    run = nxctl.parse_hilog("[dm] [vk] fps: 46 frames/s, avg 22.4 ms, max 28.0 ms, 0 slow (>33.3 ms)")
    v2 = nxctl.judge(run, {"present": False}, process_gone=True, was_running=True)
    assert v2["state"] == "exited"
    assert "1 fps sample(s)" in v2["why"]


def test_nothing_at_all_is_unknown_not_a_pass():
    v = nxctl.judge(nxctl.RunLog(), {"present": False}, process_gone=False, was_running=False)
    assert v["state"] == "unknown"


def test_a_process_with_no_frames_yet_is_running():
    v = nxctl.judge(nxctl.RunLog(), {"present": False}, process_gone=False, was_running=True)
    assert v["state"] == "running"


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


def test_handled_page_faults_are_heartbeats_not_a_crash():
    # The handler writes its heartbeat before the fault hooks; the write-protect tracker's faults
    # return there. Celeste produced 64 heartbeats and no report in one healthy run, which a plain
    # line count called a crash.
    text = ("[crash-ready] crash.txt open; a crash from here writes here\n"
            + "".join(f"=== on_crash sig=11 tid=60809 n={i} ===\n" for i in range(1, 65)))
    class D:
        def shell(self, cmd, timeout=60):
            return text
    c = nxctl.read_crash(D(), "01002B30028F6000")
    assert c["heartbeats"] == 64
    assert c["faults"] == 0
    run = nxctl.parse_hilog("[dm] [vk] fps: 28 frames/s, avg 35.0 ms, max 40.0 ms, 1 slow (>33.3 ms)")
    assert nxctl.judge(run, c, process_gone=False, was_running=True)["state"] == "played"


def test_parse_crash_text_counts_the_report_path_as_a_fault():
    text = ("[crash-ready] crash.txt open; a crash from here writes here\n"
            "=== on_crash sig=11 tid=7 n=1 ===\n"
            "[gate] sig=11 tid=7 entered report path\n"
            "[dm] CRASH sig=11\n addr=0x1000 pc=sdk+0x702968 lr=main+0x6271c\n sp=0x2000\n")
    c = nxctl.parse_crash_text(text)
    assert c["faults"] == 1 and c["gate"] and c["ready"]
    assert c["report"]["pc"] == "sdk+0x702968" and c["report"]["sp"] == "0x2000"


def test_parse_crash_text_a_dirty_line_is_a_fault_even_without_the_gate():
    text = ("[crash-ready]\n[dirty][r3 base=0x1 off=0x2 state=1 pins=0] inRanges=1 writable=0\n")
    c = nxctl.parse_crash_text(text)
    assert c["faults"] == 1 and not c["gate"] and "state=1" in c["dirty"]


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


# ── layout navigation ───────────────────────────────────────────────────────────────────────────

def _node(text, bounds, visible="true", children=()):
    return {"attributes": {"text": text, "bounds": bounds, "visible": visible},
            "children": list(children)}


def _layout(*children, bundle=nxctl.BUNDLE):
    return {"attributes": {"bundleName": bundle, "bounds": "[0,0][2844,1260]", "visible": "true"},
            "children": list(children)}


def test_bounds_parse_and_reject_degenerate_boxes():
    assert nxctl.parse_bounds("[10,20][30,40]") == (10, 20, 30, 40)
    assert nxctl.parse_bounds("[30,40][10,20]") is None      # r <= l
    assert nxctl.parse_bounds("") is None


def test_navigation_taps_the_smallest_node_with_the_card_text():
    # A card's title is repeated by the containers around it. Tapping the outermost would hit the
    # list; the smallest node with the text is the title itself.
    tree = _layout(_node("Fast Fusion", "[100,100][800,500]",
                         children=[_node("Fast Fusion", "[600,700][900,900]")]))
    plan = nxctl.plan_library_launch(tree, "Fast Fusion")
    assert plan[0]["x"] == 750 and plan[0]["y"] == 800
    assert plan[0]["why"] == "game card 'Fast Fusion'"


def test_navigation_refuses_a_window_that_is_not_this_app():
    tree = _layout(_node("Fast Fusion", "[600,700][900,900]"), bundle="com.huawei.desktop")
    with pytest.raises(nxctl.NavigationError) as e:
        nxctl.plan_library_launch(tree, "Fast Fusion")
    assert "com.huawei.desktop" in str(e.value)


def test_a_missing_card_lists_what_is_on_screen():
    tree = _layout(_node("The Legend of Zelda", "[600,700][900,900]"))
    with pytest.raises(nxctl.NavigationError) as e:
        nxctl.plan_library_launch(tree, "Fast Fusion")
    assert "The Legend of Zelda" in str(e.value)


def test_start_button_is_found_and_absent_is_empty():
    tree = _layout(_node("启动游戏", "[1200,800][1600,900]"))
    plan = nxctl.plan_start_button(tree)
    assert plan[0]["x"] == 1400 and plan[0]["y"] == 850
    assert nxctl.plan_start_button(_layout()) == []


def test_a_running_game_is_not_a_navigation_failure():
    # A verification that resumed into a running game sees the full-screen page, not the library;
    # that is the destination, not a miss.
    game = {"attributes": {"pagePath": "pages/Index", "bounds": "[0,0][2844,1260]"},
            "children": []}
    assert nxctl.is_game_page(_layout(game))
    overlay = _layout(_node("31 fps · 34.1 ms", "[0,0][300,60]"))
    assert nxctl.has_fps_text(overlay)
    # The library's cards carry a "60 fps" badge; that is not a running game.
    badge = _layout(_node("60 fps", "[600,700][900,760]"))
    assert not nxctl.has_fps_text(badge)
    assert not nxctl.is_game_page(_layout(_node("Celeste", "[600,700][900,900]")))


def test_taps_are_not_sent_when_another_app_is_in_front():
    # The device is shared: a game that exited on its own leaves the desktop in front, and a tap
    # meant for the library would open whatever icon is under those coordinates.
    class Dev:
        def __init__(self):
            self.taps = []
        def foreground_bundle(self):
            return "com.huawei.desktop"
        def tap(self, x, y):
            self.taps.append((x, y))
    dev = Dev()
    with pytest.raises(nxctl.NavigationError):
        nxctl.execute_taps(dev, [{"x": 1, "y": 2, "why": "game card"}])
    assert dev.taps == []


def test_stop_waits_until_the_old_process_is_gone():
    # Starting again while the old process lives resumes its task; the library never opens.
    class Dev:
        def __init__(self):
            self.pids = ["52219", "52219", ""]
            self.stopped = False
        def shell(self, cmd, timeout=60):
            self.stopped = True
            return ""
        def pid(self):
            return self.pids.pop(0) if self.pids else ""
    dev = Dev()
    assert nxctl.stop_app(dev, timeout=2.0)
    assert dev.stopped


def test_alive_confirms_a_miss_once_before_calling_the_process_gone():
    # `pidof` over WiFi hdc returns empty now and then; one empty read ended a verification as
    # "process gone" while the game was running.
    class Dev:
        def __init__(self, reads):
            self.reads = list(reads)
        def pid(self):
            return self.reads.pop(0) if self.reads else ""
    assert nxctl.Device.alive(Dev(["", "57658"]), retry=0.01)
    assert not nxctl.Device.alive(Dev(["", ""]), retry=0.01)




# ── routes ─────────────────────────────────────────────────────────────────────────────────────

def test_the_botw_route_is_present_and_valid():
    route, path = nxctl.load_route("auto", "01007EF00011E000")
    assert path.name == "01007EF00011E000.json"
    assert route["steps"][-1]["assert_screen"]["min_colors"] >= 1000


def test_a_route_typo_is_refused_before_any_tap():
    with pytest.raises(nxctl.RouteError):
        nxctl.validate_route({"steps": [{"tpa": [1, 2]}]})
    with pytest.raises(nxctl.RouteError):
        nxctl.validate_route({"steps": [{"tap": [1]}]})
    with pytest.raises(nxctl.RouteError):
        nxctl.validate_route({"steps": []})


def test_an_unknown_route_name_lists_where_it_looked():
    with pytest.raises(nxctl.RouteError) as e:
        nxctl.load_route("does-not-exist", "01007EF00011E000")
    assert "scripts" in str(e.value) or "routes" in str(e.value)


class RouteDev:
    def __init__(self, front=nxctl.BUNDLE):
        self.front = front
        self.taps = []
        self.swipes = []
        self.keys = []
    def foreground_bundle(self):
        return self.front
    def tap(self, x, y):
        self.taps.append((x, y))
    def swipe(self, x1, y1, x2, y2, ms=300):
        self.swipes.append((x1, y1, x2, y2, ms))
    def key(self, code):
        self.keys.append(code)


def test_a_route_runs_its_steps_in_order():
    steps = [
        {"swipe": [1, 2, 3, 4], "ms": 500},
        {"tap": [10, 20], "times": 2, "interval": 0},
        {"key": "DPAD_DOWN", "times": 2, "interval": 0},
        {"wait": 0.5},
        {"mark": "scene"},
    ]
    dev = RouteDev()
    sleeps = []
    done = nxctl.run_steps(dev, steps, sleep=sleeps.append, log=lambda *_: None)
    assert dev.swipes == [(1, 2, 3, 4, 500)]
    assert dev.taps == [(10, 20), (10, 20)]
    assert dev.keys == [2013, 2013]
    assert sleeps == [0, 0, 0.5]
    assert [d["kind"] for d in done] == ["swipe", "tap", "key", "wait", "mark"]


def test_a_swipe_is_not_sent_to_another_app():
    dev = RouteDev(front="com.huawei.desktop")
    with pytest.raises(nxctl.RouteError):
        nxctl.run_steps(dev, [{"swipe": [1, 2, 3, 4]}], sleep=lambda _s: None, log=lambda *_: None)
    assert dev.swipes == []


def test_assert_screen_fails_the_route_on_a_black_frame():
    stats = {"colors": 10, "mean_luma": 0.5, "dark_fraction": 0.99}
    dev = RouteDev()
    with pytest.raises(nxctl.RouteError) as e:
        nxctl.run_steps(dev, [{"assert_screen": {"min_colors": 1000}}],
                        sleep=lambda _s: None, log=lambda *_: None,
                        capture_fn=lambda: "shot.jpeg", stats_fn=lambda _p: stats)
    assert "black" in str(e.value) or "10 colours" in str(e.value)


def test_assert_screen_passes_on_a_drawn_scene():
    stats = {"colors": 5000, "mean_luma": 60.0, "dark_fraction": 0.1}
    done = nxctl.run_steps(RouteDev(), [{"assert_screen": {"min_colors": 1000, "min_luma": 20}}],
                           sleep=lambda _s: None, log=lambda *_: None,
                           capture_fn=lambda: "shot.jpeg", stats_fn=lambda _p: stats)
    assert done[0]["kind"] == "assert_screen"


# ── the run's numbers ───────────────────────────────────────────────────────────────────────────

def test_shader_coverage_line_is_read_with_its_denominator():
    line = ("[dm] [vk] shader coverage: 26680 of 26809 requested programs in the bundle "
            "(99.5%), 129 missing")
    log = nxctl.parse_hilog(line)
    assert log.coverage == {"in_bundle": 26680, "requested": 26809, "percent": 99.5, "missing": 129}


def test_run_window_is_capped_at_300_seconds():
    assert nxctl.run_window(60) == 60
    assert nxctl.run_window(9999) == nxctl.MAX_RUN_SECONDS
    assert nxctl.run_window(0) == 1


def test_a_stall_is_its_own_verdict_and_a_crash_still_outranks_it():
    run = nxctl.parse_hilog("[dm] [vk] fps: 30 frames/s, avg 33.0 ms, max 40.0 ms, 0 slow (>33.3 ms)")
    stalled = nxctl.judge(run, {"present": True, "faults": 0}, process_gone=False,
                          was_running=True, stalled=90)
    assert stalled["state"] == "stalled"
    assert "90s" in stalled["why"] and "30 fps" in stalled["why"]
    crashed = nxctl.judge(run, {"present": True, "faults": 1, "report": {"pc": "sdk+0x1"}},
                          process_gone=True, was_running=True, stalled=90)
    assert crashed["state"] == "crashed"


# ── screenshot reading ──────────────────────────────────────────────────────────────────────────

def _save_rgb(path, pixels, size):
    pytest.importorskip("PIL")
    from PIL import Image
    im = Image.new("RGB", size)
    im.putdata(pixels)
    im.save(path)


def test_a_black_screenshot_reads_as_blank(tmp_path):
    p = tmp_path / "shot.jpeg"
    _save_rgb(p, [(0, 0, 0)] * (320 * 200), (320, 200))
    stats = nxctl.screen_stats(p)
    assert nxctl.judge_screen(stats)["state"] == "blank"


def test_a_dark_drawn_scene_is_not_called_blank():
    # Celeste's title measured 1671 colours at mean luma 7.1 on this port's device. A threshold on
    # brightness alone called a drawn dark scene a black screen; the colour count is what separates
    # them (a black frame is one colour, not a thousand).
    stats = {"colors": 1671, "mean_luma": 7.1, "dark_fraction": 0.97}
    assert nxctl.judge_screen(stats)["state"] == "rich"
    assert nxctl.judge_screen({"colors": 1, "mean_luma": 0.0, "dark_fraction": 1.0})["state"] == "blank"
    assert nxctl.judge_screen({"colors": 120, "mean_luma": 40.0, "dark_fraction": 0.0})["state"] == "sparse"


def test_a_drawn_frame_reads_as_rich(tmp_path):
    # A gradient carries thousands of distinct colours, which is what a rendered frame looks like
    # next to a black screen (one colour) or a menu (hundreds).
    size = (640, 360)
    pixels = [((x * 3) % 256, (y * 5) % 256, (x + y) % 256)
              for y in range(size[1]) for x in range(size[0])]
    p = tmp_path / "shot.jpeg"
    _save_rgb(p, pixels, size)
    stats = nxctl.screen_stats(p)
    assert stats["colors"] >= 2000
    assert nxctl.judge_screen(stats)["state"] == "rich"


def test_an_unreadable_screenshot_is_reported_not_judged(tmp_path):
    stats = nxctl.screen_stats(tmp_path / "absent.jpeg")
    assert "error" in stats
    assert nxctl.judge_screen(stats)["state"] == "unknown"


# ── fingerprints ───────────────────────────────────────────────────────────────────────────────

def test_the_report_fingerprint_catches_an_edited_reading():
    import json
    report = {"format": "nxohos.verify.v2", "readings": {"best_fps": 60.0}}
    nxctl.seal_report(report)
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    assert report["report_sha256"] == nxctl.sha256_text(
        json.dumps(body, ensure_ascii=False, sort_keys=True))
    report["readings"]["best_fps"] = 99.0
    edited = {k: v for k, v in report.items() if k != "report_sha256"}
    assert report["report_sha256"] != nxctl.sha256_text(
        json.dumps(edited, ensure_ascii=False, sort_keys=True))


def test_the_tool_fingerprint_names_the_script_and_its_hash():
    fp = nxctl.tool_fingerprint()
    assert fp["script"] == "nxctl.py"
    assert len(fp["sha256"]) == 64


def test_app_version_takes_the_application_block_not_a_module_zero():
    # `bm dump` prints module blocks with versionCode 0 first; the application block is the one
    # with the real code (2099942482 on this device).
    class Dev:
        def shell(self, cmd, timeout=60):
            return ('"versionCode": 0,\n"versionName": ""\n'
                    '"versionCode": 0,\n"versionName": ""\n'
                    '"versionCode": 2099942482,\n"versionName": "1.0.0"\n')
    assert nxctl.Device.app_version(Dev()) == {"version_code": "2099942482",
                                               "version_name": "1.0.0"}


def test_the_version_code_fits_the_platform_limit_and_moves_forward():
    # 2099 + the last 8 epoch digits was 12 digits and above int32; hvigor rejected the manifest.
    code = int(nxctl.version_code(1796540000.0))
    assert 2099000000 < code < 2100000000
    assert int(nxctl.version_code(1796540000.0)) > 2099000035     # above what the device has
    assert nxctl.version_code(1796540000.0) == nxctl.version_code(1796540000.9)


def test_build_fingerprint_names_the_commits_and_the_built_library():
    b = nxctl.build_fingerprint()
    assert b["outer"] and len(b["outer"]["sha"]) == 40
    assert b["nested"] and len(b["nested"]["sha"]) == 40
    assert isinstance(b["outer"]["dirty"], bool)
    assert b["libdmhost_sha256"] is None or len(b["libdmhost_sha256"]) == 64


def test_data_stamp_is_the_packs_sha1():
    class Dev:
        def shell(self, cmd, timeout=60):
            return "3beef8693428d8\n"
    assert nxctl.data_stamp(Dev(), "01002B30028F6000") == "3beef8693428d8"


# ── finding and driving hdc ─────────────────────────────────────────────────────────────────────

def test_hdc_is_found_from_the_HDC_environment(tmp_path, monkeypatch):
    fake = tmp_path / "hdc"
    fake.write_text("")
    monkeypatch.setenv("HDC", str(fake))
    assert nxctl.Device._find_hdc() == str(fake)


def test_hdc_falls_back_to_PATH(tmp_path, monkeypatch):
    monkeypatch.delenv("HDC", raising=False)
    monkeypatch.setattr(nxctl, "DEFAULT_HDC", str(tmp_path / "absent-hdc"))
    monkeypatch.setattr(nxctl.shutil, "which", lambda name: "/usr/bin/hdc")
    assert nxctl.Device._find_hdc() == "/usr/bin/hdc"


def test_a_missing_hdc_is_a_loud_error(tmp_path, monkeypatch):
    monkeypatch.delenv("HDC", raising=False)
    monkeypatch.setattr(nxctl, "DEFAULT_HDC", str(tmp_path / "absent-hdc"))
    monkeypatch.setattr(nxctl.shutil, "which", lambda name: None)
    with pytest.raises(SystemExit) as e:
        nxctl.Device._find_hdc()
    assert "NX_HDC" in str(e.value)


def test_device_defaults_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("NX_DEVICE", "10.0.0.9:1234")
    monkeypatch.setenv("NX_HDC", "fake-hdc")
    dev = nxctl.Device()
    assert (dev.target, dev.hdc) == ("10.0.0.9:1234", "fake-hdc")


def test_device_run_wraps_hdc_and_honours_check(monkeypatch):
    seen = []

    class P:
        returncode = 1
        stderr = "boom"
        stdout = ""

    monkeypatch.setattr(nxctl.subprocess, "run", lambda cmd, **kw: (seen.append(cmd), P())[1])
    dev = nxctl.Device("10.0.0.9:1234", hdc="hdc")
    assert dev.run("shell", "echo hi").returncode == 1
    with pytest.raises(RuntimeError) as e:
        dev.run("shell", "echo hi", check=True)
    assert "boom" in str(e.value)
    assert seen[0][:3] == ["hdc", "-t", "10.0.0.9:1234"]


def test_connect_returns_false_when_tconn_times_out(monkeypatch):
    dev = nxctl.Device("10.0.0.9:1234", hdc="hdc")

    def boom(*a, **kw):
        raise nxctl.subprocess.TimeoutExpired("hdc", 20)

    monkeypatch.setattr(nxctl.subprocess, "run", boom)
    assert dev.connect() is False


def test_connect_retries_a_probe_that_never_answers(monkeypatch):
    import subprocess

    class P:
        returncode = 0
        stdout = ""

    def run(cmd, **kw):
        if "shell" in cmd:
            raise subprocess.TimeoutExpired("hdc", 15)
        return P()

    monkeypatch.setattr(nxctl.subprocess, "run", run)
    monkeypatch.setattr(nxctl.time, "sleep", lambda s: None)
    dev = nxctl.Device("10.0.0.9:1234", hdc="hdc")
    assert dev.connect(tries=2) is False


def test_connect_is_true_after_a_shell_round_trip(monkeypatch):
    class P:
        returncode = 0
        stdout = "ok\n"

    monkeypatch.setattr(nxctl.subprocess, "run", lambda cmd, **kw: P())
    assert nxctl.Device("10.0.0.9:1234", hdc="hdc").connect(tries=1) is True


def test_gesture_and_layout_wrappers_send_the_expected_commands():
    class Dev:
        def __init__(self, out="{}"):
            self.cmds = []
            self.out = out

        def shell(self, cmd, timeout=60):
            self.cmds.append(cmd)
            return self.out

    dev = Dev()
    nxctl.Device.wake(dev)
    nxctl.Device.tap(dev, 10, 20)
    nxctl.Device.swipe(dev, 1, 2, 3, 4, 500)
    nxctl.Device.key(dev, 2054)
    assert dev.cmds == ["power-shell wakeup", "uitest uiInput keyEvent 205",
                        "uitest uiInput click 10 20", "uitest uiInput swipe 1 2 3 4 500",
                        "uitest uiInput keyEvent 2054"]
    assert nxctl.Device.layout(Dev('{"a": 1}')) == {"a": 1}
    assert nxctl.Device.layout(Dev("not json")) is None
    assert nxctl.Device.pid(Dev(" 42 \n")) == "42"


def test_alive_is_true_on_the_first_read():
    class Dev:
        def pid(self):
            return "123"

    assert nxctl.Device.alive(Dev(), retry=0.01)


def test_foreground_bundle_and_device_model_are_read_from_the_screen_and_param():
    class Dev:
        def __init__(self, tree, model):
            self.tree = tree
            self.model = model

        def layout(self):
            return self.tree

        def shell(self, cmd, timeout=60):
            return self.model

    tree = {"attributes": {"bundleName": nxctl.BUNDLE}, "children": []}
    assert nxctl.Device.foreground_bundle(Dev(tree, "")) == nxctl.BUNDLE
    assert nxctl.Device.foreground_bundle(Dev(None, "")) is None
    assert nxctl.Device.device_model(Dev(tree, "HBN-AL80\n")) == "HBN-AL80"
    assert nxctl.Device.device_model(Dev(tree, "\n")) is None


def test_app_version_falls_back_when_the_fields_are_not_paired():
    class Dev:
        def __init__(self, out):
            self.out = out

        def shell(self, cmd, timeout=60):
            return self.out

    only_code = nxctl.Device.app_version(Dev('"versionCode": 7\n'))
    assert only_code == {"version_code": "7", "version_name": None}
    nothing = nxctl.Device.app_version(Dev(""))
    assert nothing == {"version_code": None, "version_name": None}


def test_game_meta_without_a_readable_file_is_empty():
    class Dev:
        def shell(self, cmd, timeout=60):
            return "not json"

    assert nxctl.game_meta(Dev(), "01002B30028F6000") == {}


def test_parse_hilog_marks_the_guest_start_and_crash_lines():
    log = nxctl.parse_hilog("[dm] game thread started\n[dm] CRASH sig=11\n")
    assert log.started and log.crash_lines


def test_screen_bundle_without_a_name_is_none():
    assert nxctl.screen_bundle({"attributes": {}, "children": []}) is None
    assert nxctl.screen_bundle(None) is None


def test_a_hidden_node_is_not_a_tap_target():
    hidden = _node("Fast Fusion", "[1,1][9,9]", visible="false")
    assert nxctl.find_text_target(_layout(hidden), ["Fast Fusion"]) is None


def test_start_button_refuses_a_foreign_window():
    tree = _layout(_node("启动游戏", "[1,1][9,9]"), bundle="com.huawei.desktop")
    with pytest.raises(nxctl.NavigationError):
        nxctl.plan_start_button(tree)


def test_execute_taps_with_no_steps_does_not_even_read_the_screen():
    class Dev:
        def foreground_bundle(self):
            raise AssertionError("should not be called")

    nxctl.execute_taps(Dev(), [])


# ── navigation loops ────────────────────────────────────────────────────────────────────────────

class NavDev:
    def __init__(self, layouts, front=nxctl.BUNDLE):
        self.layouts = list(layouts)
        self.front = front
        self.taps = []
        self.swipes = []

    def layout(self):
        if len(self.layouts) > 1:
            return self.layouts.pop(0)
        return self.layouts[0] if self.layouts else None

    def foreground_bundle(self):
        return self.front

    def tap(self, x, y):
        self.taps.append((x, y))

    def swipe(self, x1, y1, x2, y2, ms=300):
        self.swipes.append((x1, y1, x2, y2, ms))


def _library(*texts):
    return _layout(*[_node(t, "[0,0][100,100]") for t in texts])


def _game_page():
    return {"attributes": {"pagePath": "pages/Index", "bounds": "[0,0][2844,1260]"},
            "children": []}


def test_plan_library_launch_matches_title_id_prefix():
    tree = {"attributes": {"bundleName": nxctl.BUNDLE}, "children": [
        {"attributes": {"text": "040041E0", "bounds": "[862,1178][1039,1218]"}, "children": []},
    ]}
    plan = nxctl.plan_library_launch(tree, ["Fast Fusion", "040041E0212AE000"])
    assert plan[0]["x"] == 950 and plan[0]["y"] == 1198


def test_plan_start_button_prefers_modal_over_background_hero():
    tree = {"attributes": {"bundleName": nxctl.BUNDLE}, "children": [
        {"attributes": {"text": "启动游戏", "bounds": "[2435,470][2787,592]"}, "children": []},
        {"attributes": {"text": "游戏详情", "bounds": "[255,150][500,200]"}, "children": []},
        {"attributes": {"text": "启动游戏", "bounds": "[255,590][1265,740]"}, "children": []},
    ]}
    plan = nxctl.plan_start_button(tree)
    assert plan[0]["x"] == 760 and plan[0]["y"] == 665


def test_navigation_taps_the_card_then_the_start_button(monkeypatch):
    monkeypatch.setattr(nxctl.time, "sleep", lambda s: None)
    dev = NavDev([_library("Celeste"), _library("启动游戏"), _game_page()])
    assert nxctl.navigate_to_game(dev, "Celeste", settle=0, timeout=5)
    assert dev.taps


def test_navigation_notices_a_game_already_on_screen(monkeypatch):
    monkeypatch.setattr(nxctl.time, "sleep", lambda s: None)
    dev = NavDev([None, _layout(_node("31 fps · 34.1 ms", "[0,0][300,60]"))])
    assert nxctl.navigate_to_game(dev, "Celeste", settle=0, timeout=5)


def test_navigation_scrolls_a_list_that_does_not_show_the_card(monkeypatch):
    monkeypatch.setattr(nxctl.time, "sleep", lambda s: None)
    dev = NavDev([_library("Other game")])
    assert not nxctl.navigate_to_game(dev, "Celeste", settle=0, timeout=0.05)
    assert dev.swipes


def test_wait_start_button_times_out_on_a_page_without_one(monkeypatch):
    monkeypatch.setattr(nxctl.time, "sleep", lambda s: None)
    assert not nxctl.wait_start_button(NavDev([_library("Celeste")]), timeout=0.02, settle=0)
    assert nxctl.wait_start_button(NavDev([_game_page()]), timeout=0.02, settle=0)


def test_wait_start_button_stops_when_another_app_is_in_front(monkeypatch):
    monkeypatch.setattr(nxctl.time, "sleep", lambda s: None)
    foreign = _layout(_node("启动游戏", "[0,0][9,9]"), bundle="com.huawei.desktop")
    assert not nxctl.wait_start_button(NavDev([foreign]), timeout=0.02, settle=0)


def test_wait_for_library_reads_the_library_page(monkeypatch):
    monkeypatch.setattr(nxctl.time, "sleep", lambda s: None)
    assert nxctl.wait_for_library(NavDev([_library("游戏库")]), timeout=0.02, settle=0)
    assert not nxctl.wait_for_library(NavDev([_library("something else")]), timeout=0.02, settle=0)


def test_game_name_falls_back_to_the_title_id():
    class Dev:
        def shell(self, cmd, timeout=60):
            return ""

    assert nxctl.game_name(Dev(), "01002B30028F6000") == "01002B30028F6000"
    assert nxctl.game_name(LibDevice(GAMES), "040041E0212AE000") == "Fast Fusion"


def test_stop_app_reports_when_the_process_never_goes(monkeypatch):
    class Dev:
        def shell(self, cmd, timeout=60):
            return ""

        def pid(self):
            return "123"

    monkeypatch.setattr(nxctl.time, "sleep", lambda s: None)
    assert nxctl.stop_app(Dev(), timeout=0.02) is False


# ── route shape ────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("route", [
    [],
    {"before_launch": "nope", "steps": [{"mark": "a"}]},
    {"steps": [1]},
    {"steps": [{}]},
    {"steps": [{"tap": [1]}]},
    {"steps": [{"swipe": [1, 2, 3]}]},
    {"steps": [{"key": "NOPE"}]},
    {"steps": [{"wait": -1}]},
    {"steps": [{"mark": ""}]},
    {"steps": [{"assert_screen": "yes"}]},
    {"steps": [{"mark": "a"}], "skip_navigation": "yes"},
])
def test_every_malformed_route_shape_is_refused(route):
    with pytest.raises(nxctl.RouteError):
        nxctl.validate_route(route)


def test_a_route_can_be_loaded_by_path(tmp_path):
    path = tmp_path / "route.json"
    path.write_text(json.dumps({"name": "t", "steps": [{"mark": "x"}]}), encoding="utf-8")
    route, got = nxctl.load_route(str(path), "T")
    assert got == path and route["steps"] == [{"mark": "x"}]


def test_a_route_that_is_not_json_says_which_file(tmp_path):
    path = tmp_path / "route.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(nxctl.RouteError) as e:
        nxctl.load_route(str(path), "T")
    assert "not JSON" in str(e.value)


def test_assert_screen_without_a_picture_fails_the_route():
    with pytest.raises(nxctl.RouteError) as e:
        nxctl.run_steps(RouteDev(), [{"assert_screen": {}}], sleep=lambda _s: None,
                        log=lambda *_: None, capture_fn=lambda: "shot.jpeg",
                        stats_fn=lambda _p: {"error": "no screenshot"})
    assert "not readable" in str(e.value)


# ── screen statistics without a real Pillow ─────────────────────────────────────────────────────

def test_without_pillow_the_report_says_so(monkeypatch):
    monkeypatch.setitem(sys.modules, "PIL", None)
    stats = nxctl.screen_stats("whatever.jpeg")
    assert "error" in stats and "Pillow" in stats["error"]


def test_an_image_with_no_pixels_is_an_error_not_a_blank_screen(monkeypatch, tmp_path):
    import types

    class FakeImage:
        size = (0, 0)

        def convert(self, mode):
            return self

        def thumbnail(self, size):
            pass

        def getdata(self):
            return []

        def getcolors(self, maxcolors):
            return None

    mod = types.ModuleType("PIL")
    mod.Image = type("Image", (), {"open": staticmethod(lambda path: FakeImage())})
    monkeypatch.setitem(sys.modules, "PIL", mod)
    stats = nxctl.screen_stats(tmp_path / "empty.jpeg")
    assert "no pixels" in stats["error"]


def test_a_frame_between_a_menu_and_a_scene_is_unclear():
    assert nxctl.judge_screen({"colors": 500, "mean_luma": 30.0, "dark_fraction": 0.2})["state"] == "unclear"


# ── fingerprints when git is not there ─────────────────────────────────────────────────────────

def test_a_git_call_that_cannot_run_is_none(monkeypatch):
    def boom(*a, **kw):
        raise OSError("no git")

    monkeypatch.setattr(nxctl.subprocess, "run", boom)
    assert nxctl._git(Path("."), "rev-parse", "HEAD") is None


def test_build_fingerprint_without_git_names_no_commit(monkeypatch):
    monkeypatch.setattr(nxctl, "_git", lambda *a, **kw: None)
    b = nxctl.build_fingerprint()
    assert b["outer"] is None and b["nested"] is None


# ── commands ───────────────────────────────────────────────────────────────────────────────────

import argparse
import runpy

from fakes import FakeDevice, TID, DEFAULT_LOG


def _args(**kw):
    base = {"title": TID, "seconds": 1, "interval": 0.01, "navigate": False, "route": None,
            "stall": 0, "out": None, "lines": 40, "file": None, "raw": False, "install": False}
    base.update(kw)
    return argparse.Namespace(**base)


def test_status_reports_a_device_that_is_not_there(capsys):
    dev = FakeDevice(connected=False)
    assert nxctl.cmd_status(dev, None) == nxctl.EXIT_UNREACHABLE
    assert "not reachable" in capsys.readouterr().out


def test_status_names_the_app_games_and_last_run(capsys, monkeypatch):
    dev = FakeDevice(pid="123", games=[{"id": TID, "name": "Celeste"}])
    monkeypatch.setattr(nxctl, "last_run",
                        lambda: {"title": TID, "when": "2026-12-06T10:00:00", "verdict": "played"})
    assert nxctl.cmd_status(dev, None) == nxctl.EXIT_OK
    out = capsys.readouterr().out
    assert "running, pid 123" in out and "last run" in out


def test_status_without_any_recorded_run_says_so(capsys, monkeypatch):
    monkeypatch.setattr(nxctl, "last_run", lambda: None)
    assert nxctl.cmd_status(FakeDevice(), None) == nxctl.EXIT_OK
    assert "none recorded" in capsys.readouterr().out


def test_games_lists_what_is_installed_and_refuses_an_empty_library(capsys):
    dev = FakeDevice(games=[])
    assert nxctl.cmd_games(dev, None) == nxctl.EXIT_FAIL
    assert "no games" in capsys.readouterr().out
    dev = FakeDevice(games=[{"id": TID, "name": "Celeste"}])
    assert nxctl.cmd_games(dev, None) == nxctl.EXIT_OK
    assert TID in capsys.readouterr().out


def test_games_marks_an_unknown_size(monkeypatch, capsys):
    class Dev(FakeDevice):
        def shell(self, cmd, timeout=60):
            if cmd.startswith("du -sh"):
                return ""
            return super().shell(cmd, timeout)

    assert nxctl.cmd_games(Dev(), None) == nxctl.EXIT_OK
    assert "?" in capsys.readouterr().out


def test_list_games_ignores_entries_that_are_not_title_ids():
    class Dev(FakeDevice):
        def shell(self, cmd, timeout=60):
            if cmd.startswith("ls -1"):
                return "not-a-title\n" + TID.lower() + "\n"
            return super().shell(cmd, timeout)

    assert [g["id"] for g in nxctl.list_games(Dev())] == [TID]


def test_games_is_unreachable_without_a_device(capsys):
    assert nxctl.cmd_games(FakeDevice(connected=False), None) == nxctl.EXIT_UNREACHABLE


def test_play_launches_and_clears_the_old_report(capsys, monkeypatch):
    monkeypatch.setattr(nxctl, "stop_app", lambda dev, timeout=8.0: True)
    dev = FakeDevice()
    assert nxctl.cmd_play(dev, _args(title="celeste")) == nxctl.EXIT_OK
    assert any(c.startswith("aa start") for c in dev.commands)
    assert any("/crash.txt" in c and c.startswith("rm -f") for c in dev.commands)
    assert "launched" in capsys.readouterr().out


def test_play_with_navigate_taps_through_the_library(monkeypatch, capsys):
    monkeypatch.setattr(nxctl, "stop_app", lambda dev, timeout=8.0: True)
    called = []
    monkeypatch.setattr(nxctl, "navigate_to_game", lambda dev, want: called.append(want) or True)
    assert nxctl.cmd_play(FakeDevice(), _args(title=TID, navigate=True)) == nxctl.EXIT_OK
    assert called


def test_play_refuses_an_unknown_game_and_a_failed_launch(capsys, monkeypatch):
    monkeypatch.setattr(nxctl, "stop_app", lambda dev, timeout=8.0: True)
    assert nxctl.cmd_play(FakeDevice(), _args(title="nothing")) == nxctl.EXIT_FAIL
    dev = FakeDevice(launch="launch failed")
    assert nxctl.cmd_play(dev, _args(title=TID)) == nxctl.EXIT_FAIL
    assert "unlock the device" in capsys.readouterr().out


def test_play_is_unreachable_without_a_device():
    assert nxctl.cmd_play(FakeDevice(connected=False), _args()) == nxctl.EXIT_UNREACHABLE


def test_watch_reports_frames_then_the_verdict(capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(nxctl, "RUNS_DIR", tmp_path / "runs")
    log = (DEFAULT_LOG
           + "[dm] [RED] NVN unimplemented function called: nvnX\n"
           + "[dm] [RED] NVN unimplemented function called: nvnX\n")
    dev = FakeDevice(pid="111", pids=["111", "111"], log=log)
    assert nxctl.cmd_watch(dev, _args(title=TID, seconds=0.2, interval=0.001)) == nxctl.EXIT_OK
    out = capsys.readouterr().out
    assert "fps" in out and "[RED]" in out and "verdict  played" in out
    assert nxctl.last_run()["verdict"] == "played"


def test_watch_reads_a_crash_and_prints_where_it_died(capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(nxctl, "RUNS_DIR", tmp_path / "runs")
    crash = ("[crash-ready]\n=== on_crash sig=11 tid=7 n=1 ===\n[gate] sig=11 tid=7\n"
             "[dm] CRASH sig=11\n addr=0x1 pc=sdk+0x2 lr=main+0x3\n")
    dev = FakeDevice(pid="111", pids=["111", ""], log=DEFAULT_LOG, crash_text=crash)
    assert nxctl.cmd_watch(dev, _args(title=TID, seconds=0.2, interval=0.001)) == nxctl.EXIT_FAIL
    out = capsys.readouterr().out
    assert "crashed at pc=sdk+0x2" in out


def test_watch_without_a_title_does_not_record_a_run(capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(nxctl, "RUNS_DIR", tmp_path / "runs")
    dev = FakeDevice(pid="", log=DEFAULT_LOG)
    assert nxctl.cmd_watch(dev, _args(title=None, seconds=0.05, interval=0.001)) == nxctl.EXIT_OK
    assert not (tmp_path / "runs" / "index.jsonl").exists()


def test_watch_is_unreachable_without_a_device():
    assert nxctl.cmd_watch(FakeDevice(connected=False), _args()) == nxctl.EXIT_UNREACHABLE


def test_crash_reads_the_report_the_run_left(capsys):
    crash = ("[crash-ready]\n=== on_crash sig=11 tid=7 n=1 ===\n[gate] sig=11 tid=7\n"
             "[dm] CRASH sig=11\n addr=0x1 pc=sdk+0x2 lr=main+0x3 sp=0x4\n[dirty] state=1\n")
    assert nxctl.cmd_crash(FakeDevice(crash_text=crash), _args(title=TID, raw=True)) == nxctl.EXIT_OK
    out = capsys.readouterr().out
    assert "pc=sdk+0x2" in out and "dirty tracker" in out and "CRASH sig=11" in out


def test_crash_explains_heartbeats_and_a_stale_report(capsys):
    heartbeats = ("[crash-ready]\n"
                  + "".join(f"=== on_crash sig=11 tid=1 n={i} ===\n" for i in range(1, 4)))
    assert nxctl.cmd_crash(FakeDevice(crash_text=heartbeats), _args(title=TID)) == nxctl.EXIT_OK
    out = capsys.readouterr().out
    assert "page faults the write-protect tracker handled" in out
    stale = "a stale report with no heartbeat and no report\n"
    assert nxctl.cmd_crash(FakeDevice(crash_text=stale), _args(title=TID)) == nxctl.EXIT_OK
    out = capsys.readouterr().out
    assert "no [crash-ready]" in out and "did not reach the report" in out


def test_crash_without_a_report_or_a_game_is_not_an_error(capsys):
    assert nxctl.cmd_crash(FakeDevice(crash_text=""), _args(title=TID)) == nxctl.EXIT_OK
    assert "no crash report" in capsys.readouterr().out
    assert nxctl.cmd_crash(FakeDevice(games=[], crash_text=""), _args(title=None)) == nxctl.EXIT_FAIL
    assert "no games" in capsys.readouterr().out


def test_crash_refuses_a_title_it_cannot_resolve(capsys):
    assert nxctl.cmd_crash(FakeDevice(), _args(title="zzz")) == nxctl.EXIT_FAIL
    assert "no game on the device matches" in capsys.readouterr().out
    assert nxctl.cmd_crash(FakeDevice(connected=False), _args()) == nxctl.EXIT_UNREACHABLE


def test_log_prints_the_tail_frames_red_lines_and_shader_coverage(capsys):
    log = "\n".join(DEFAULT_LOG.splitlines() + [
        "[dm] [RED] NVN unimplemented function called: nvnX",
        "[dm] [vk] shader coverage: 10 of 12 requested programs in the bundle (83.3%), 2 missing",
    ])
    assert nxctl.cmd_log(FakeDevice(log=log), _args(lines=2)) == nxctl.EXIT_OK
    out = capsys.readouterr().out
    assert "last fps" in out and "[RED] line(s)" in out and "shader coverage 83.3%" in out
    assert nxctl.cmd_log(FakeDevice(connected=False), _args()) == nxctl.EXIT_UNREACHABLE


def test_capture_pulls_a_screenshot_or_says_it_could_not(capsys, tmp_path):
    out = tmp_path / "shot.jpeg"
    assert nxctl.cmd_capture(FakeDevice(), _args(file=str(out))) == nxctl.EXIT_OK
    assert out.is_file()
    assert nxctl.cmd_capture(FakeDevice(write_recv=False), _args(file=str(tmp_path / "x.jpeg"))) == nxctl.EXIT_FAIL
    assert "capture failed" in capsys.readouterr().out
    assert nxctl.cmd_capture(FakeDevice(connected=False), _args()) == nxctl.EXIT_UNREACHABLE


def test_diag_writes_one_folder_with_the_log_games_and_crash(capsys, tmp_path):
    crash = "[crash-ready]\n[gate] sig=11\n[dm] CRASH sig=11\n pc=sdk+0x1\n"
    dev = FakeDevice(games=[{"id": TID, "name": "Celeste"}], crash_text=crash)
    out = tmp_path / "diag"
    assert nxctl.cmd_diag(dev, _args(out=str(out))) == nxctl.EXIT_OK
    names = {p.name for p in out.iterdir()}
    assert {"games.json", "hilog-dmhost.txt", "meta.json", f"crash-{TID}.txt"} <= names
    assert nxctl.cmd_diag(FakeDevice(connected=False), _args()) == nxctl.EXIT_UNREACHABLE


def test_diag_survives_a_capture_that_raises(monkeypatch, tmp_path):
    def boom(dev, args):
        raise RuntimeError("no screen")

    monkeypatch.setattr(nxctl, "cmd_capture", boom)
    out = tmp_path / "diag"
    assert nxctl.cmd_diag(FakeDevice(), _args(out=str(out))) == nxctl.EXIT_OK
    assert (out / "screen-error.txt").read_text(encoding="utf-8") == "no screen"


def test_build_compiles_and_installs_or_reports_each_failure(monkeypatch, capsys, tmp_path):
    class P:
        returncode = 0

    calls = []
    monkeypatch.setattr(nxctl.subprocess, "run", lambda cmd, **kw: (calls.append(cmd), P())[1])
    monkeypatch.setattr(nxctl, "REPO", tmp_path)
    monkeypatch.setattr(nxctl, "NESTED", tmp_path / "nested")
    assert nxctl.cmd_build(FakeDevice(), _args()) == nxctl.EXIT_OK
    assert calls and "build_ohos.py" in " ".join(calls[0])

    hap = tmp_path / ".tmp" / "hap_build" / "dmhost-signed.hap"
    hap.parent.mkdir(parents=True)
    hap.write_bytes(b"hap")
    dev = FakeDevice()
    assert nxctl.cmd_build(dev, _args(install=True)) == nxctl.EXIT_OK
    assert any(c.startswith("bm install") for c in dev.commands)

    class Fail:
        returncode = 1

    monkeypatch.setattr(nxctl.subprocess, "run", lambda cmd, **kw: Fail())
    assert nxctl.cmd_build(FakeDevice(), _args()) == nxctl.EXIT_FAIL

    hap.unlink()
    monkeypatch.setattr(nxctl.subprocess, "run", lambda cmd, **kw: P())
    assert nxctl.cmd_build(FakeDevice(), _args(install=True)) == nxctl.EXIT_FAIL
    assert "no HAP" in capsys.readouterr().out


def test_build_reports_an_install_the_device_refused(monkeypatch, tmp_path):
    class P:
        returncode = 0

    monkeypatch.setattr(nxctl.subprocess, "run", lambda cmd, **kw: P())
    monkeypatch.setattr(nxctl, "REPO", tmp_path)
    monkeypatch.setattr(nxctl, "NESTED", tmp_path / "nested")
    hap = tmp_path / ".tmp" / "hap_build" / "dmhost-signed.hap"
    hap.parent.mkdir(parents=True)
    hap.write_bytes(b"hap")
    dev = FakeDevice(install="failed to install")
    assert nxctl.cmd_build(dev, _args(install=True)) == nxctl.EXIT_FAIL


def _verify_out(tmp_path):
    return str(tmp_path / "verify" / f"{TID}-report.json")


def _verify_dev(**kw):
    # stop_app waits for the process it force-stopped to disappear: one pid read, then none. The
    # run itself is alive by configuration, so the watch loop is driven by --seconds, not by pidof.
    return FakeDevice(pid="", pids=["123"], alive_value=True,
                      log=DEFAULT_LOG + (
                          "[dm] [vk] shader coverage: 10 of 12 requested programs in the bundle "
                          "(83.3%), 2 missing\n"),
                      **kw)


def test_verify_writes_a_report_whose_seal_and_evidence_recheck(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(nxctl, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(nxctl, "build_fingerprint", lambda: {
        "outer": {"sha": "a" * 40, "dirty": True}, "nested": None,
        "libdmhost_sha256": None, "hap_sha256": None})
    out = _verify_out(tmp_path)
    assert nxctl.cmd_verify(_verify_dev(), _args(out=out)) == nxctl.EXIT_OK
    report = json.loads(Path(out).read_text(encoding="utf-8"))
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    assert report["report_sha256"] == nxctl.sha256_text(
        json.dumps(body, ensure_ascii=False, sort_keys=True))
    assert Path(report["evidence"]["log"]["path"]).is_file()
    assert report["readings"]["shader_coverage"]["missing"] == 2
    assert report["verdict"] == "played"
    printed = capsys.readouterr().out
    assert "shaders" in printed and "screen" in printed and "build    aaaaaaa (dirty)" in printed


def test_verify_judges_a_real_screenshot_reading(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(nxctl, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(nxctl, "build_fingerprint", lambda: {"outer": None, "nested": None,
                                                             "libdmhost_sha256": None,
                                                             "hap_sha256": None})

    def fake_capture(dev, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"shot")
        return path

    monkeypatch.setattr(nxctl, "capture", fake_capture)
    monkeypatch.setattr(nxctl, "screen_stats",
                        lambda p: {"colors": 5000, "mean_luma": 60.0, "dark_fraction": 0.1})
    out = _verify_out(tmp_path)
    assert nxctl.cmd_verify(_verify_dev(), _args(out=out)) == nxctl.EXIT_OK
    assert "5000 colours" in capsys.readouterr().out


def test_verify_caps_seconds_and_says_so(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(nxctl, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(nxctl, "build_fingerprint", lambda: {"outer": None, "nested": None,
                                                             "libdmhost_sha256": None,
                                                             "hap_sha256": None})
    monkeypatch.setattr(nxctl, "run_window", lambda seconds: 1)
    out = _verify_out(tmp_path)
    assert nxctl.cmd_verify(_verify_dev(), _args(out=out, seconds=5)) == nxctl.EXIT_OK
    assert "capped at" in capsys.readouterr().out


def test_verify_navigates_and_runs_a_route(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(nxctl, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(nxctl.time, "sleep", lambda s: None)
    monkeypatch.setattr(nxctl, "build_fingerprint", lambda: {"outer": None, "nested": None,
                                                             "libdmhost_sha256": None,
                                                             "hap_sha256": None})
    route = tmp_path / "route.json"
    route.write_text(json.dumps({"name": "t", "steps": [{"mark": "scene"}]}), encoding="utf-8")
    layout = _layout(_node("31 fps · 34.1 ms", "[0,0][300,60]"))
    out = _verify_out(tmp_path)
    assert nxctl.cmd_verify(_verify_dev(layout=layout),
                            _args(out=out, navigate=True, route=str(route))) == nxctl.EXIT_OK
    report = json.loads(Path(out).read_text(encoding="utf-8"))
    assert report["route"]["steps"] == 1
    assert "route t: 1 step(s) done" in capsys.readouterr().out


def test_verify_runs_before_launch_steps_and_skips_navigation(tmp_path, monkeypatch):
    monkeypatch.setattr(nxctl, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(nxctl.time, "sleep", lambda s: None)
    monkeypatch.setattr(nxctl, "build_fingerprint", lambda: {"outer": None, "nested": None,
                                                             "libdmhost_sha256": None,
                                                             "hap_sha256": None})
    route = tmp_path / "route.json"
    route.write_text(json.dumps({"name": "t", "skip_navigation": True,
                                 "before_launch": [{"mark": "ready"}],
                                 "steps": [{"mark": "scene"}]}), encoding="utf-8")
    out = _verify_out(tmp_path)
    assert nxctl.cmd_verify(_verify_dev(layout=_library("游戏库")),
                            _args(out=out, navigate=True, route=str(route))) == nxctl.EXIT_OK
    report = json.loads(Path(out).read_text(encoding="utf-8"))
    assert [d["kind"] for d in report["route"]["executed"]] == ["mark"]


def test_verify_fails_the_report_when_the_route_cannot_show_the_scene(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(nxctl, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(nxctl.time, "sleep", lambda s: None)
    monkeypatch.setattr(nxctl, "build_fingerprint", lambda: {"outer": None, "nested": None,
                                                             "libdmhost_sha256": None,
                                                             "hap_sha256": None})
    route = tmp_path / "route.json"
    route.write_text(json.dumps({"steps": [{"assert_screen": {}}]}), encoding="utf-8")
    out = _verify_out(tmp_path)
    layout = _layout(_node("31 fps · 34.1 ms", "[0,0][300,60]"))
    code = nxctl.cmd_verify(_verify_dev(layout=layout), _args(out=out, route=str(route)))
    assert code == nxctl.EXIT_FAIL
    report = json.loads(Path(out).read_text(encoding="utf-8"))
    assert report["route"]["error"] and report["route"]["steps"] == 0
    assert "route failed" in capsys.readouterr().out


def test_verify_reports_before_launch_failure_without_navigating(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(nxctl, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(nxctl, "build_fingerprint", lambda: {"outer": None, "nested": None,
                                                             "libdmhost_sha256": None,
                                                             "hap_sha256": None})
    monkeypatch.setattr(nxctl.time, "sleep", lambda s: None)
    route = tmp_path / "route.json"
    route.write_text(json.dumps({"before_launch": [{"swipe": [1, 2, 3, 4]}],
                                 "steps": [{"mark": "x"}]}), encoding="utf-8")
    out = _verify_out(tmp_path)
    dev = _verify_dev()
    # The library is this app's; the tree the swipe guard reads belongs to the desktop.
    dev._layout = [_library("游戏库"),
                   _layout(_node("desktop", "[0,0][10,10]"), bundle="com.huawei.desktop")]
    assert nxctl.cmd_verify(dev, _args(out=out, route=str(route))) == nxctl.EXIT_FAIL
    report = json.loads(Path(out).read_text(encoding="utf-8"))
    assert report["route"]["error"].startswith("before_launch")


def test_verify_refuses_a_route_it_cannot_load_and_a_launch_that_failed(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(nxctl, "RUNS_DIR", tmp_path / "runs")
    out = _verify_out(tmp_path)
    assert nxctl.cmd_verify(_verify_dev(), _args(out=out, route="does-not-exist")) == nxctl.EXIT_FAIL
    assert "route:" in capsys.readouterr().out
    assert nxctl.cmd_verify(FakeDevice(launch="nope"), _args(out=out)) == nxctl.EXIT_FAIL
    assert "launch failed" in capsys.readouterr().out


def test_verify_records_a_process_that_was_already_gone(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(nxctl, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(nxctl, "build_fingerprint", lambda: {"outer": None, "nested": None,
                                                             "libdmhost_sha256": None,
                                                             "hap_sha256": None})
    out = _verify_out(tmp_path)
    dev = FakeDevice(pid="", pids=["123"], alive_value=False, log="")
    assert nxctl.cmd_verify(dev, _args(out=out)) == nxctl.EXIT_FAIL
    assert "process gone" in capsys.readouterr().out


def test_verify_records_a_stall(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(nxctl, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(nxctl, "build_fingerprint", lambda: {"outer": None, "nested": None,
                                                             "libdmhost_sha256": None,
                                                             "hap_sha256": None})
    out = _verify_out(tmp_path)
    log = "[dm] [vk] fps: 30 frames/s, avg 33.0 ms, max 40.0 ms, 0 slow (>33.3 ms)\n"
    dev = FakeDevice(pid="", pids=["123"], alive_value=True, log=log)
    code = nxctl.cmd_verify(dev, _args(out=out, seconds=2, interval=0.01, stall=0.05))
    assert code == nxctl.EXIT_FAIL
    report = json.loads(Path(out).read_text(encoding="utf-8"))
    assert report["verdict"] == "stalled" and report["readings"]["stalled"] is True
    assert "recording a stall" in capsys.readouterr().out


def test_verify_without_navigation_says_it_only_measures_the_game(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(nxctl, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(nxctl, "build_fingerprint", lambda: {"outer": None, "nested": None,
                                                             "libdmhost_sha256": None,
                                                             "hap_sha256": None})
    out = _verify_out(tmp_path)
    assert nxctl.cmd_verify(_verify_dev(), _args(out=out)) == nxctl.EXIT_OK
    assert "library page is up" in capsys.readouterr().out


def test_verify_is_unreachable_and_refuses_an_unknown_title(capsys):
    assert nxctl.cmd_verify(FakeDevice(connected=False), _args()) == nxctl.EXIT_UNREACHABLE
    assert nxctl.cmd_verify(FakeDevice(), _args(title="zzz")) == nxctl.EXIT_FAIL


def test_verify_reports_when_navigation_never_reached_the_game(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(nxctl, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(nxctl, "build_fingerprint", lambda: {"outer": None, "nested": None,
                                                             "libdmhost_sha256": None,
                                                             "hap_sha256": None})
    monkeypatch.setattr(nxctl.time, "sleep", lambda s: None)
    monkeypatch.setattr(nxctl, "navigate_to_game", lambda dev, want: False)
    route = tmp_path / "route.json"
    route.write_text(json.dumps({"steps": [{"mark": "x"}]}), encoding="utf-8")
    out = _verify_out(tmp_path)
    assert nxctl.cmd_verify(_verify_dev(), _args(out=out, route=str(route))) == nxctl.EXIT_OK
    assert "navigation failed" in capsys.readouterr().out


def test_next_walks_through_every_state(capsys, monkeypatch, tmp_path):
    assert nxctl.cmd_next(FakeDevice(connected=False), None) == nxctl.EXIT_UNREACHABLE
    assert "connect the device" in capsys.readouterr().out

    assert nxctl.cmd_next(FakeDevice(games=[]), None) == nxctl.EXIT_OK
    assert "put a game on the device" in capsys.readouterr().out

    crash = "[crash-ready]\n[gate] sig=11\n[dm] CRASH sig=11\n pc=sdk+0x1\n"
    assert nxctl.cmd_next(FakeDevice(pid="1", crash_text=crash), None) == nxctl.EXIT_OK
    assert "read the crash" in capsys.readouterr().out

    assert nxctl.cmd_next(FakeDevice(pid="1"), None) == nxctl.EXIT_OK
    assert "run is in progress" in capsys.readouterr().out

    monkeypatch.setattr(nxctl, "last_run", lambda: {"verdict": "crashed", "why": "fault",
                                                    "title": TID})
    assert nxctl.cmd_next(FakeDevice(), None) == nxctl.EXIT_OK
    assert "last run crashed" in capsys.readouterr().out

    monkeypatch.setattr(nxctl, "last_run", lambda: None)
    assert nxctl.cmd_next(FakeDevice(), None) == nxctl.EXIT_OK
    assert "start a game" in capsys.readouterr().out


def test_run_records_are_appended_and_read_back(tmp_path, monkeypatch):
    monkeypatch.setattr(nxctl, "RUNS_DIR", tmp_path / "runs")
    assert nxctl.last_run() is None
    run = nxctl.parse_hilog(DEFAULT_LOG)
    nxctl.record_run(TID, {"state": "played", "why": "ok"}, run, {})
    assert nxctl.last_run()["verdict"] == "played"
    (tmp_path / "runs" / "index.jsonl").write_text("\n\n", encoding="utf-8")
    assert nxctl.last_run() is None


def test_main_dispatches_and_survives_interrupts(monkeypatch, capsys):
    monkeypatch.setattr(nxctl, "Device", lambda target: FakeDevice(pid=""))
    monkeypatch.setattr(nxctl, "last_run", lambda: None)
    assert nxctl.main(["status"]) == nxctl.EXIT_OK

    class Interrupt:
        target = "x:1"

        def connect(self):
            raise KeyboardInterrupt

    monkeypatch.setattr(nxctl, "Device", lambda target: Interrupt())
    assert nxctl.main(["status"]) == nxctl.EXIT_OK
    assert "stopped" in capsys.readouterr().out

    import subprocess

    class Timeout:
        target = "x:1"

        def connect(self):
            raise subprocess.TimeoutExpired("hdc", 1)

    monkeypatch.setattr(nxctl, "Device", lambda target: Timeout())
    assert nxctl.main(["status"]) == nxctl.EXIT_UNREACHABLE
    assert "timed out" in capsys.readouterr().out


def test_the_script_entry_point_runs_help(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["nxctl.py", "--help"])
    with pytest.raises(SystemExit) as e:
        runpy.run_path(str(Path(nxctl.__file__)), run_name="__main__")
    assert e.value.code == 0


def test_parse_hilog_timing_and_device_telemetry_and_vlm_verify(tmp_path, monkeypatch):
    line = "timing up to frame 600: frame time p50 16.7 / p95 22.1 / max 31.4 ms; GPU p50 8.2 ms, replay p50 4.1 ms\n"
    run = nxctl.parse_hilog(line)
    assert run.timing == {
        "frames": 600, "frame_p50_ms": 16.7, "frame_p95_ms": 22.1,
        "frame_max_ms": 31.4, "gpu_p50_ms": 8.2, "replay_p50_ms": 4.1,
    }
    tel = nxctl.parse_telemetry("capacity: 82\ntemperature: 365\ncurrentNow: -450000\n", "42500\n")
    assert tel == {"battery_pct": 82, "battery_temp_c": 36.5, "current_ma": -450.0, "soc_temp_c": 42.5}

    # Exercise --vlm branch inside cmd_verify
    monkeypatch.setattr(nxctl, "stop_app", lambda dev, timeout=8.0: True)
    monkeypatch.setattr(nxctl, "record_run", lambda *a, **kw: None)
    monkeypatch.setattr(nxctl, "time", type("T", (), {
        "time": staticmethod(lambda: 1000.0), "sleep": staticmethod(lambda s: None),
        "strftime": staticmethod(lambda fmt: "2026-12-07T12:00:00"),
    })())
    shot = tmp_path / "shot.jpeg"
    from PIL import Image
    Image.new("RGB", (40, 40), (10, 20, 30)).save(shot)
    monkeypatch.setattr(nxctl, "capture", lambda dev, out: shot)
    monkeypatch.setattr(nxctl.nxvision, "vlm_judge", lambda p, ref_path=None: {"configured": False, "state": "unconfigured"})
    dev = FakeDevice()
    out_rep = tmp_path / "vlm_rep.json"
    nxctl.cmd_verify(dev, _args(out=str(out_rep), seconds=1, vlm=True))
    rep = json.loads(out_rep.read_text(encoding="utf-8"))
    assert rep["readings"]["vision"]["vlm"]["state"] == "unconfigured"
    assert rep["readings"]["quality"]["overall"] in ("pass", "warn", "fail")


def test_route_pad_combo_validation_and_execution(tmp_path):
    # Validation checks
    for bad in (
        {"steps": [{"pad": ""}]},
        {"steps": [{"pad": "L+R", "hold": 0}]},
        {"steps": [{"pad": "L+R", "hold": "bad"}]},
    ):
        with pytest.raises(nxctl.RouteError):
            nxctl.validate_route(bad)

    route = nxctl.validate_route({"steps": [{"pad": "L+R", "hold": 0.25}, {"assert_screen": {"min_colors": 1}}]})
    sent = []
    done = nxctl.run_steps(
        FakeDevice(), route["steps"],
        capture_fn=lambda: tmp_path / "shot.jpeg",
        stats_fn=lambda p: {"colors": 100, "mean_luma": 10.0},
        pad_fn=lambda combo, hold: sent.append((combo, hold)),
    )
    assert sent == [("L+R", 0.25)] and done[0]["kind"] == "pad"

    with pytest.raises(nxctl.RouteError, match="requires a game title"):
        nxctl.run_steps(FakeDevice(), [{"pad": "L+R"}])

    # send_pad_ctl reads existing ctl.txt and sends updated file via hdc file send
    dev = FakeDevice()
    dev.shell = lambda cmd, timeout=30: "# header" if "cat " in cmd else ""
    recorded = []
    dev.run = lambda *args, timeout=30: recorded.append(args) or type("R", (), {"stdout": "", "returncode": 0})()
    nxctl.send_pad_ctl(dev, "040041E0212AE000", "L+R", 0.25)
    assert recorded and recorded[0][0:2] == ("file", "send")



