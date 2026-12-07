"""Unit tests and negative controls for scripts/nxautoplay.py (100% statement coverage)."""

from __future__ import annotations

import json
from pathlib import Path

import nxautoplay
import nxctl


class _FakeDev:
    def __init__(self, *, connected=True, alive_seq=None, crash_txt="", hilog="", games_out="01007EF00011E000\n", launch="start ability successfully"):
        self.target = "1.2.3.4:5555"
        self._connected = connected
        self._alive_seq = list(alive_seq) if alive_seq is not None else [True] * 20
        self._crash = crash_txt
        self._hilog = hilog
        self._games_out = games_out
        self._launch = launch
        self.keys = []
        self.taps = []

    def connect(self):
        return self._connected

    def wake(self):
        pass

    def pid(self):
        return ""

    def alive(self):
        return self._alive_seq.pop(0) if self._alive_seq else True

    def foreground_bundle(self):
        return nxctl.BUNDLE

    def key(self, code):
        self.keys.append(code)

    def tap(self, x, y):
        self.taps.append((x, y))

    def shell(self, cmd, timeout=60):
        if "crash.txt" in cmd:
            return self._crash
        if "hilog" in cmd:
            return self._hilog
        if cmd.startswith("ls -1 "):
            return self._games_out
        if "aa start" in cmd:
            return self._launch
        return ""


def test_probe_actions_and_compress_and_build_route():
    acts = nxautoplay.probe_actions(2844, 1260)
    assert any("key" in a for a in acts) and any("tap" in a for a in acts)

    merged = nxautoplay.compress_steps([{"wait": 4}, {"wait": 5}, {"key": "ENTER"}, {"wait": 3}])
    assert merged == [{"wait": 9.0}, {"key": "ENTER"}, {"wait": 3}]

    route = nxautoplay.build_route("01007ef00011e000", "BOTW", [{"wait": 4}, {"key": "ENTER"}])
    assert route["title"] == "01007EF00011E000"
    assert any("assert_screen" in s for s in route["steps"])


def test_explore_game_reaches_scene_and_handles_failures(tmp_path: Path):
    hilog_ok = "fps: 30 frames/s, avg 33.0 ms, max 35.0 ms, 0 slow\n"
    dev = _FakeDev(hilog=hilog_ok)

    # Round 1: dark title; Round 2: transitions to rich scene; Round 3: stays rich -> reached!
    vis_seq = [
        {"state": "blank", "colors": 5, "mean_luma": 1.0, "width": 2844, "height": 1260},
        {"state": "rich", "colors": 5000, "mean_luma": 40.0, "width": 2844, "height": 1260},
        {"state": "rich", "colors": 5200, "mean_luma": 41.0, "width": 2844, "height": 1260},
    ]
    sim_seq = [{"score": 0.4}, {"score": 0.96}]

    def fake_cap(p: Path):
        p.write_bytes(b"img")
        return p

    res = nxautoplay.explore_game(
        dev,
        "01007EF00011E000",
        name="BOTW",
        max_rounds=5,
        out_dir=tmp_path / "run1",
        sleep=lambda s: None,
        capture_fn=fake_cap,
        analyze_fn=lambda p: vis_seq.pop(0),
        sim_fn=lambda a, b: sim_seq.pop(0),
    )
    assert res["status"] == "reached"
    assert res["route"] is not None
    assert len(dev.keys) >= 1

    # Negative control: process exits immediately
    dev_exit = _FakeDev(alive_seq=[False])
    res_exit = nxautoplay.explore_game(dev_exit, "01007EF00011E000", out_dir=tmp_path / "e", sleep=lambda s: None)
    assert res_exit["status"] == "exited"

    # Negative control: crash detected
    dev_crash = _FakeDev(crash_txt="[gate]\n[dm] CRASH sig=11\n pc=0xdead\n")
    res_crash = nxautoplay.explore_game(dev_crash, "01007EF00011E000", out_dir=tmp_path / "c", sleep=lambda s: None)
    assert res_crash["status"] == "crashed" and "0xdead" in res_crash["why"]

    # Negative control: timeout on permanently blank screen (exercises both key and tap multi-press actions)
    dev_to = _FakeDev(hilog="")
    res_to = nxautoplay.explore_game(
        dev_to,
        "01007EF00011E000",
        max_rounds=7,
        out_dir=tmp_path / "t",
        sleep=lambda s: None,
        capture_fn=fake_cap,
        analyze_fn=lambda p: {"state": "blank", "colors": 1, "mean_luma": 0.0, "width": 2844, "height": 1260},
        sim_fn=lambda a, b: {"score": 1.0},
    )
    assert res_to["status"] == "timeout"
    assert dev_to.taps and dev_to.keys


def test_cli_paths(tmp_path: Path, monkeypatch, capsys):
    # Unreachable
    monkeypatch.setattr(nxctl, "Device", lambda target=None: _FakeDev(connected=False))
    assert nxautoplay.main(["BOTW"]) == nxctl.EXIT_UNREACHABLE

    # Unknown title
    monkeypatch.setattr(nxctl, "Device", lambda target=None: _FakeDev(games_out=""))
    assert nxautoplay.main(["BOTW"]) == nxctl.EXIT_FAIL

    # Launch failed
    monkeypatch.setattr(nxctl, "Device", lambda target=None: _FakeDev(launch="error: locked"))
    assert nxautoplay.main(["01007EF00011E000"]) == nxctl.EXIT_FAIL

    # Navigate failed
    monkeypatch.setattr(nxctl, "Device", lambda target=None: _FakeDev())
    monkeypatch.setattr(nxctl, "navigate_to_game", lambda dev, wants: False)
    assert nxautoplay.main(["01007EF00011E000"]) == nxctl.EXIT_FAIL

    # Success + --save + --json
    monkeypatch.setattr(nxctl, "navigate_to_game", lambda dev, wants: True)
    monkeypatch.setattr(
        nxautoplay,
        "explore_game",
        lambda *a, **kw: {
            "status": "reached",
            "title": "01007EF00011E000",
            "why": "ok",
            "rounds": [],
            "route": {"title": "01007EF00011E000", "steps": [{"wait": 1}, {"assert_screen": {"min_colors": 1000}}]},
        },
    )
    out_route = tmp_path / "route.json"
    assert nxautoplay.main(["01007EF00011E000", "--out", str(out_route)]) == nxctl.EXIT_OK
    assert out_route.is_file()
    capsys.readouterr()
    assert nxautoplay.main(["01007EF00011E000", "--json"]) == nxctl.EXIT_OK
    assert json.loads(capsys.readouterr().out)["status"] == "reached"
