"""Tests for the support bundle: its hashes, its comparison, and the two agent-facing pieces.

The device-side flow (export through the app, restore over HTTP) is exercised on a real device; the
parts tested here are the ones that decide whether a bundle can be trusted and whether a replay
came back the same.
"""
import json
import sys
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import nxreport


def _stage(tmp_path, files):
    root = tmp_path / "stage"
    bundle = nxreport.Bundle(root, "01002B30028F6000")
    for name, data in files.items():
        bundle.add(name, data)
    bundle.manifest = {"format": nxreport.FORMAT, "title": "01002B30028F6000",
                       "report": None, "files": {}}
    return bundle.finish(tmp_path / "bundle.nxreport")


def test_a_bundle_round_trips_and_its_hashes_are_checked(tmp_path):
    out = _stage(tmp_path, {"a.txt": b"hello", "save/x.nxsave": b"NXSAVE"})
    manifest, _report = nxreport.verify_bundle(out)
    assert manifest["files"]["a.txt"] == {"sha256": nxreport.sha256_bytes(b"hello"), "bytes": 5}
    assert manifest["files"]["save/x.nxsave"]["bytes"] == 6


def test_a_member_changed_after_the_manifest_is_rejected(tmp_path):
    out = _stage(tmp_path, {"a.txt": b"hello"})
    tampered = tmp_path / "tampered.nxreport"
    with zipfile.ZipFile(out) as src, zipfile.ZipFile(tampered, "w") as dst:
        for name in src.namelist():
            dst.writestr(name, b"HELLO" if name == "a.txt" else src.read(name))
    with pytest.raises(ValueError) as e:
        nxreport.verify_bundle(tampered)
    assert "a.txt" in str(e.value)


def test_a_zip_without_a_manifest_is_not_a_bundle(tmp_path):
    out = tmp_path / "plain.zip"
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("readme.txt", b"hi")
    with pytest.raises(ValueError):
        nxreport.verify_bundle(out)


def test_compare_reports_calls_the_same_verdict_reproduced():
    old = {"verdict": "crashed", "readings": {"crash_pc": "sdk+0x702968", "best_fps": 0.0}}
    same = {"verdict": "crashed", "readings": {"crash_pc": "sdk+0x702968", "best_fps": 0.0}}
    assert nxreport.compare_reports(old, same)["reproduced"]
    other = {"verdict": "played", "readings": {"crash_pc": None, "best_fps": 60.0}}
    cmp = nxreport.compare_reports(old, other)
    assert not cmp["reproduced"]
    changed = {f["field"] for f in cmp["fields"] if not f["same"]}
    assert {"verdict", "crash_pc", "best_fps"} <= changed


def test_the_restore_server_serves_exactly_one_name():
    server = nxreport.serve_bytes(b"save bytes", "diag-restore.nxsave")
    try:
        port = server.server_address[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/diag-restore.nxsave") as r:
            assert r.read() == b"save bytes"
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(f"http://127.0.0.1:{port}/other.nxsave")
    finally:
        server.shutdown()
        server.server_close()


class FakeDev:
    def __init__(self, marker):
        self.marker = marker
        self.commands = []

    def shell(self, cmd, timeout=60):
        self.commands.append(cmd)
        if cmd.startswith("cat "):
            return json.dumps(self.marker) if self.marker else ""
        return "start ability successfully"


def test_the_trigger_and_the_marker_are_matched_by_seq():
    dev = FakeDev({"seq": "42", "ok": True, "files": 2, "bytes": 100})
    assert nxreport.trigger(dev, "export-save", "01002B30028F6000", "42")
    assert any("--ps nx2a.cmd export-save" in c for c in dev.commands)
    assert nxreport.wait_marker(dev, "01002B30028F6000", "42", timeout=1)["files"] == 2
    assert nxreport.wait_marker(dev, "01002B30028F6000", "43", timeout=0.01) is None


def test_local_ip_for_a_loopback_device_is_an_address():
    assert isinstance(nxreport.local_ip_for("127.0.0.1"), str)


def test_the_newest_in_game_report_is_the_numeric_name():
    class Dev:
        def shell(self, cmd, timeout=60):
            return "1796548800000\n1796548900000\nnot-a-report\n"
    assert nxreport.latest_report_dir(Dev(), "01002B30028F6000").endswith("1796548900000")


def test_no_in_game_report_is_none():
    class Dev:
        def shell(self, cmd, timeout=60):
            return ""
    assert nxreport.latest_report_dir(Dev(), "01002B30028F6000") is None


def test_collect_input_counts_the_recorded_steps(tmp_path):
    class Dev:
        def run(self, *args, timeout=60):
            local = Path(args[3])
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(b"f0:A~f2,\nf2:B~f1,\n")
    bundle = nxreport.Bundle(tmp_path / "stage", "T")
    info = nxreport.collect_input(Dev(), "T", bundle)
    assert info["steps"] == 2 and "input/input.keys" in bundle.files


def test_a_recorded_timeline_replaces_the_route():
    assert nxreport.choose_route(None, True, True) is None
    assert nxreport.choose_route(None, False, True) == "auto"
    assert nxreport.choose_route("auto", True, False) == "auto"
    assert nxreport.choose_route(None, False, False) is None


# ── crash: the scene after the process is gone ─────────────────────────────────────────────────

def _verify_report(tmp_path, name, when, *, verdict="played", judge_sha=None, tamper=False,
                   title="T1"):
    log = tmp_path / f"{name}.log"
    log.write_bytes(b"fps line\n")
    report = {
        "format": "nxohos.verify.v2", "when": when, "title": title, "verdict": verdict,
        "readings": {"best_fps": 30.0},
        "evidence": {"log": {"path": str(log), "sha256": nxreport.sha256_path(log)}},
        "tool": {"judge_sha256": judge_sha or nxreport.nxctl.judge_fingerprint()},
    }
    nxreport.nxctl.seal_report(report)
    if tamper:
        report["verdict"] = "crashed"                 # after the seal
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    return path


def test_the_baseline_is_the_newest_report_this_judge_wrote(tmp_path):
    _verify_report(tmp_path, "T1-old", "2026-12-06T10:00:00")
    newer = _verify_report(tmp_path, "T1-new", "2026-12-06T12:00:00", verdict="crashed")
    best = nxreport.latest_verify_report("T1", nxreport.nxctl.judge_fingerprint(), tmp_path)
    assert best and best[0] == newer and best[1]["verdict"] == "crashed"


def test_a_baseline_from_an_older_judge_or_with_edited_readings_is_skipped(tmp_path):
    _verify_report(tmp_path, "T1-stale", "2026-12-06T12:00:00", judge_sha="f" * 64)
    _verify_report(tmp_path, "T1-edited", "2026-12-06T13:00:00", tamper=True)
    good = _verify_report(tmp_path, "T1-good", "2026-12-06T09:00:00")
    best = nxreport.latest_verify_report("T1", nxreport.nxctl.judge_fingerprint(), tmp_path)
    assert best and best[0] == good


def test_only_libdmhost_frames_are_resolved_not_guest_modules():
    text = ("pc=libdmhost.so+0x702968 lr=main+0x6271c\n"
            "stack scan: [ +8]libdmhost.so+0x1234 [ +16]sdk+0x99\n"
            "[+24]libdmhost.so+0x702968\n")
    assert nxreport.host_frames(text) == [0x1234, 0x702968]


def test_symbols_on_a_report_without_host_frames_says_so(tmp_path, capsys):
    out = _stage(tmp_path, {"crash/crash.txt": b"pc=sdk+0x1 lr=main+0x2\n"})
    code = nxreport.cmd_symbols(None, argparse_namespace(bundle=str(out)))
    assert code == 0
    assert "no host frames" in capsys.readouterr().out


def argparse_namespace(**kw):
    import argparse
    return argparse.Namespace(**kw)


CRASH_TEXT = """[crash-ready] crash.txt open; a crash from here writes here
=== on_crash sig=11 tid=7 n=1 ===
[gate] sig=11 tid=7 entered report path
[dm] CRASH sig=11
 addr=0x607f2b7200 pc=libdmhost.so+0x702968 lr=main+0x6271c
 sp=0x610de74c30
[dirty] [r3 base=0x607f2b0000 off=0x7200 state=1 pins=0] inRanges=1 writable=0
"""


class CrashDev:
    """A device that crashed: crash.txt is present, the app can still start and export its save."""
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.seq = ""
        self.target = "fake:0"

    def device_model(self):
        return nxreport.nxctl.Device.device_model(self)

    def app_version(self):
        return nxreport.nxctl.Device.app_version(self)

    def connect(self):
        return True

    def shell(self, cmd, timeout=60):
        import re
        m = re.search(r"--ps nx2a.seq (\S+)", cmd)
        if m:
            self.seq = m.group(1)
            return "start ability successfully"
        if cmd.startswith("cat ") and cmd.endswith("/crash.txt 2>/dev/null") or "crash.txt" in cmd:
            return CRASH_TEXT
        if ".nx2a-diag.json" in cmd:
            return json.dumps({"seq": self.seq, "ok": True, "files": 2, "bytes": 100})
        if cmd.startswith("ls -1") and "/games" in cmd:
            return "01002B30028F6000"
        if "nx2a-data.json" in cmd:
            return json.dumps({"name": "Celeste", "name_zh": "蔚蓝", "version": "v1"})
        if "param get const.product.model" in cmd:
            return "HBN-AL80"
        if "bm dump" in cmd:
            return '"versionCode": 2099942482,\n"versionName": "1.0.0"\n'
        if cmd.startswith("hilog"):
            return "[dm] [vk] fps: 30 frames/s, avg 33.0 ms, max 40.0 ms\n"
        return ""

    def run(self, *args, timeout=60):
        import subprocess
        if args and args[0] == "file" and len(args) >= 4 and args[1] == "recv":
            remote, local = args[2], Path(args[3])
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(b"NXSAVE\x00\x00" + b"\x00" * 40 if "save" in remote else b"\xff\xd8jpeg")
        return subprocess.CompletedProcess(args, 0, "", "")


def test_crash_bundles_the_report_the_save_and_a_baseline(tmp_path, monkeypatch):
    monkeypatch.setattr(nxreport, "BUNDLES", tmp_path / "reports")
    monkeypatch.setattr(nxreport, "latest_verify_report", lambda *a, **k: None)
    out = tmp_path / "crash.nxreport"
    code = nxreport.cmd_crash(CrashDev(tmp_path),
                              argparse_namespace(title="Celeste", note="died in the shrine",
                                                 out=str(out)))
    assert code == 0
    manifest, report = nxreport.verify_bundle(out)
    assert manifest["trigger"] == "crash"
    assert manifest["crash"]["pc"] == "libdmhost.so+0x702968"
    assert manifest["crash"]["gate"] is True and manifest["crash"]["dirty"]
    assert manifest["save"] == "save/diag-save.nxsave"
    assert report == {}                                  # a crash bundle has no verdict of its own


def test_crash_refuses_a_healthy_run_with_heartbeats_only(tmp_path, monkeypatch, capsys):
    class Healthy(CrashDev):
        def shell(self, cmd, timeout=60):
            if "crash.txt" in cmd:
                return "[crash-ready]\n" + "".join(
                    f"=== on_crash sig=11 tid=1 n={i} ===\n" for i in range(1, 10))
            return super().shell(cmd, timeout)
    monkeypatch.setattr(nxreport, "BUNDLES", tmp_path / "reports")
    code = nxreport.cmd_crash(Healthy(tmp_path), argparse_namespace(title="Celeste", note="",
                                                                    out=str(tmp_path / "x.nxreport")))
    assert code == 1
    assert "no crash report" in capsys.readouterr().out


# ── small edges of the bundle format ────────────────────────────────────────────────────────────

import argparse
import runpy
import subprocess

from fakes import FakeDevice, TID, DEFAULT_LOG


def test_a_marker_that_is_not_json_reads_as_absent():
    class Dev:
        def shell(self, cmd, timeout=60):
            return "garbage"

    assert nxreport.read_marker(Dev(), TID) is None


def test_trigger_carries_a_url_when_it_is_given():
    dev = FakeDevice()
    assert nxreport.trigger(dev, "import-save", TID, "7", "http://192.0.2.1:28899/save.nxsave")
    assert any("--ps nx2a.url http://192.0.2.1:28899/save.nxsave" in c for c in dev.commands)


def test_add_file_of_a_missing_source_is_false(tmp_path):
    bundle = nxreport.Bundle(tmp_path / "stage", TID)
    assert bundle.add_file("x", tmp_path / "absent") is False


def test_a_bundle_that_does_not_exist_is_rejected(tmp_path):
    with pytest.raises(ValueError) as e:
        nxreport.verify_bundle(tmp_path / "absent.nxreport")
    assert "no bundle" in str(e.value)


def test_a_bundle_with_another_format_is_rejected(tmp_path):
    out = _stage(tmp_path, {"a.txt": b"x"})
    tampered = tmp_path / "other-format.nxreport"
    with zipfile.ZipFile(out) as src, zipfile.ZipFile(tampered, "w") as dst:
        for name in src.namelist():
            data = src.read(name)
            if name == nxreport.MANIFEST:
                manifest = json.loads(data)
                manifest["format"] = "other"
                data = json.dumps(manifest).encode()
            dst.writestr(name, data)
    with pytest.raises(ValueError) as e:
        nxreport.verify_bundle(tampered)
    assert "format" in str(e.value)


def test_a_manifest_that_lists_a_missing_member_is_rejected(tmp_path):
    out = tmp_path / "partial.nxreport"
    with zipfile.ZipFile(out, "w") as z:
        z.writestr(nxreport.MANIFEST, json.dumps({
            "format": nxreport.FORMAT, "files": {"a.txt": {"sha256": "0" * 64, "bytes": 1}}}))
    with pytest.raises(ValueError) as e:
        nxreport.verify_bundle(out)
    assert "missing from the zip" in str(e.value)


def test_local_ip_falls_back_to_loopback_when_the_socket_cannot_connect(monkeypatch):
    def boom(*a, **kw):
        raise OSError("no network")

    monkeypatch.setattr(nxreport.socket, "socket", boom)
    assert nxreport.local_ip_for("192.0.2.1") == "127.0.0.1"


def test_device_host_without_a_port_is_the_whole_target():
    class Dev:
        target = "192.0.2.1"

    assert nxreport.device_host(Dev()) == "192.0.2.1"


def test_the_restore_server_falls_back_when_its_port_is_taken():
    import socket as s
    hold = s.socket()
    try:
        hold.bind(("0.0.0.0", 0))
        hold.listen(1)
        port = hold.getsockname()[1]
        server = nxreport.serve_bytes(b"x", "x.nxsave", port=port)
        try:
            assert server.server_address[1] != port
        finally:
            server.shutdown()
            server.server_close()
    finally:
        hold.close()


def test_collect_readable_can_skip_the_frame_dumps(tmp_path):
    dev = FakeDevice()
    bundle = nxreport.Bundle(tmp_path / "stage", TID)
    nxreport.collect_readable(dev, TID, bundle, frames=False)
    assert not any(k.startswith("frames/") for k in bundle.files)


def test_collect_input_returns_none_when_the_device_has_no_timeline(tmp_path):
    bundle = nxreport.Bundle(tmp_path / "stage", TID)
    assert nxreport.collect_input(FakeDevice(write_recv=False), TID, bundle) is None


def test_an_unreadable_candidate_report_is_skipped(tmp_path):
    (tmp_path / f"{TID}-broken.json").write_text("{bad", encoding="utf-8")
    good = _verify_report(tmp_path, f"{TID}-good", "2026-12-06T10:00:00", title=TID)
    best = nxreport.latest_verify_report(TID, nxreport.nxctl.judge_fingerprint(), tmp_path)
    assert best and best[0] == good


def test_addr2line_comes_from_the_environment_first(tmp_path, monkeypatch):
    tool = tmp_path / "llvm-addr2line.exe"
    tool.write_text("")
    monkeypatch.setenv("LLVM_ADDR2LINE", str(tool))
    assert nxreport.find_addr2line() == str(tool)


def test_addr2line_comes_from_the_DevEco_layout(tmp_path, monkeypatch):
    home = tmp_path / "deveco"
    tool = home / "sdk/default/openharmony/native/llvm/bin/llvm-addr2line.exe"
    tool.parent.mkdir(parents=True)
    tool.write_text("")
    monkeypatch.delenv("LLVM_ADDR2LINE", raising=False)
    monkeypatch.setenv("DEVECO_HOME", str(home))
    assert nxreport.find_addr2line() == str(tool)


def test_addr2line_falls_back_to_PATH_or_to_nothing(monkeypatch):
    class NoPath:
        def __init__(self, p):
            self.p = str(p)

        def __truediv__(self, other):
            return NoPath(self.p + "/" + str(other))

        def is_file(self):
            return False

    monkeypatch.delenv("LLVM_ADDR2LINE", raising=False)
    monkeypatch.delenv("DEVECO_HOME", raising=False)
    monkeypatch.setattr(nxreport, "Path", NoPath)
    monkeypatch.setattr(nxreport.shutil, "which", lambda name: "/which/llvm-addr2line")
    assert nxreport.find_addr2line() == "/which/llvm-addr2line"
    monkeypatch.setattr(nxreport.shutil, "which", lambda name: None)
    assert nxreport.find_addr2line() is None


def test_the_host_library_is_the_runtime_build():
    assert nxreport.host_lib().name == "libdmhost.so"


# ── create: run, collect, bundle ───────────────────────────────────────────────────────────────

def _create_args(**kw):
    base = {"title": TID, "route": None, "seconds": 1, "interval": 0.01, "run": True, "out": None}
    base.update(kw)
    return argparse.Namespace(**base)


def _report_json(verdict="played", readings=None):
    return {"format": "nxohos.verify.v2", "verdict": verdict, "why": "test",
            "readings": readings or {"best_fps": 46.0, "crash_pc": None}}


def _write_fake_verify(report, code=0):
    def run(dev, args):
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report), encoding="utf-8")
        out.with_suffix(".log").write_text("host log\n", encoding="utf-8")
        out.with_suffix(".jpeg").write_bytes(b"\xff\xd8 shot")
        return code
    return run


def test_create_runs_a_verification_and_bundles_its_evidence(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(nxreport, "BUNDLES", tmp_path / "bundles")
    monkeypatch.setattr(nxreport.nxctl, "cmd_verify", _write_fake_verify(_report_json()))
    out = tmp_path / "create.nxreport"
    dev = FakeDevice()
    assert nxreport.cmd_create(dev, _create_args(out=str(out))) == 0
    manifest, report = nxreport.verify_bundle(out)
    assert manifest["report"] == "report/report.json"
    assert manifest["save"] == "save/diag-save.nxsave"
    assert manifest["input"]["steps"] == 2
    assert report["verdict"] == "played"
    assert "report/report.log" in manifest["files"]


def test_create_without_running_collects_only_what_is_there(tmp_path, monkeypatch):
    monkeypatch.setattr(nxreport, "BUNDLES", tmp_path / "bundles")
    out = tmp_path / "no-run.nxreport"
    assert nxreport.cmd_create(FakeDevice(), _create_args(run=False, out=str(out))) == 0
    manifest, report = nxreport.verify_bundle(out)
    assert manifest["report"] is None and report == {}
    assert manifest["save"]


def test_create_returns_the_verification_code_when_the_device_was_unreachable(tmp_path, monkeypatch):
    monkeypatch.setattr(nxreport, "BUNDLES", tmp_path / "bundles")
    monkeypatch.setattr(nxreport.nxctl, "cmd_verify",
                        _write_fake_verify(_report_json(), nxreport.nxctl.EXIT_UNREACHABLE))
    assert nxreport.cmd_create(FakeDevice(), _create_args(out=str(tmp_path / "x.nxreport"))) == \
        nxreport.nxctl.EXIT_UNREACHABLE


def test_create_records_a_route_and_refuses_a_bad_one(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(nxreport, "BUNDLES", tmp_path / "bundles")
    route = tmp_path / "route.json"
    route.write_text(json.dumps({"name": "t", "steps": [{"mark": "x"}]}), encoding="utf-8")
    out = tmp_path / "route.nxreport"
    assert nxreport.cmd_create(FakeDevice(), _create_args(run=False, route=str(route),
                                                          out=str(out))) == 0
    manifest, _ = nxreport.verify_bundle(out)
    assert manifest["route"]["name"] == "t"
    assert nxreport.cmd_create(FakeDevice(), _create_args(run=False, route="nope",
                                                          out=str(tmp_path / "bad.nxreport"))) == 1
    assert "route:" in capsys.readouterr().out


def test_create_says_why_the_save_is_missing_in_each_case(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(nxreport, "BUNDLES", tmp_path / "bundles")
    out = tmp_path / "bundle.nxreport"

    # the app refused the command
    assert nxreport.cmd_create(FakeDevice(launch="refused"),
                               _create_args(run=False, out=str(out))) == 0
    assert "did not accept" in capsys.readouterr().out

    # the app accepted it but never wrote the marker
    monkeypatch.setattr(nxreport, "wait_marker", lambda *a, **k: None)
    assert nxreport.cmd_create(FakeDevice(), _create_args(run=False, out=str(out))) == 0
    assert "no marker" in capsys.readouterr().out

    # the export failed on the device
    monkeypatch.undo()
    monkeypatch.setattr(nxreport, "BUNDLES", tmp_path / "bundles")
    assert nxreport.cmd_create(FakeDevice(marker_ok=False),
                               _create_args(run=False, out=str(out))) == 0
    assert "export failed" in capsys.readouterr().out

    # the app wrote it but the shell could not pull it
    assert nxreport.cmd_create(FakeDevice(write_recv=False),
                               _create_args(run=False, out=str(out))) == 0
    assert "could not be pulled" in capsys.readouterr().out


def test_create_is_unreachable_and_refuses_an_unknown_title(capsys):
    assert nxreport.cmd_create(FakeDevice(connected=False), _create_args()) == 3
    assert nxreport.cmd_create(FakeDevice(), _create_args(title="zzz")) == 1


# ── pull: the report the player made in game ──────────────────────────────────────────────────

def _pull_args(**kw):
    base = {"title": TID, "note": "", "out": None}
    base.update(kw)
    return argparse.Namespace(**base)


def test_pull_needs_a_report_on_the_device(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(nxreport, "BUNDLES", tmp_path / "bundles")
    assert nxreport.cmd_pull(FakeDevice(connected=False), _pull_args()) == 3
    assert nxreport.cmd_pull(FakeDevice(), _pull_args(title="zzz")) == 1
    assert nxreport.cmd_pull(FakeDevice(reports=[]), _pull_args()) == nxreport.nxctl.EXIT_USAGE
    assert "no in-game report" in capsys.readouterr().out


def test_pull_refuses_a_folder_that_is_still_being_written(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(nxreport, "BUNDLES", tmp_path / "bundles")
    dev = FakeDevice(reports=["1796548900000"],
                     report_listing={"1796548900000": ["log.txt", "save.nxsave"]})
    assert nxreport.cmd_pull(dev, _pull_args()) == 1
    assert "incomplete" in capsys.readouterr().out


def test_pull_fails_when_the_files_cannot_be_pulled(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(nxreport, "BUNDLES", tmp_path / "bundles")
    dev = FakeDevice(reports=["1796548900000"],
                     report_listing={"1796548900000": ["state.json"]},
                     write_recv=False)
    assert nxreport.cmd_pull(dev, _pull_args()) == 1
    assert "could not be pulled" in capsys.readouterr().out


def test_pull_bundles_the_in_game_save_and_its_timeline(tmp_path, monkeypatch):
    monkeypatch.setattr(nxreport, "BUNDLES", tmp_path / "bundles")
    dev = FakeDevice(
        reports=["1796548900000"],
        report_listing={"1796548900000": ["state.json", "save.nxsave", "input.keys", "log.txt"]},
        receivers={"state.json": json.dumps({"saveFiles": 3, "when": "2026-12-06T17:00:00",
                                             "fps": 31}).encode(),
                   "save.nxsave": b"NXSAVE",
                   "input.keys": b"f0:A~f2,\nf3:B~f1,\n"})
    out = tmp_path / "ingame.nxreport"
    assert nxreport.cmd_pull(dev, _pull_args(note="画面闪", out=str(out))) == 0
    manifest, _ = nxreport.verify_bundle(out)
    assert manifest["trigger"] == "in-game" and manifest["note"] == "画面闪"
    assert manifest["save"] == "ingame/save.nxsave"
    assert manifest["input"]["steps"] == 2
    assert manifest["ingame"]["folder"].endswith("1796548900000")


def test_pull_accepts_a_report_without_save_or_timeline(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(nxreport, "BUNDLES", tmp_path / "bundles")
    dev = FakeDevice(reports=["1796548900000"],
                     report_listing={"1796548900000": ["state.json"]},
                     receivers={"state.json": b"not json"})
    out = tmp_path / "ingame.nxreport"
    assert nxreport.cmd_pull(dev, _pull_args(out=str(out))) == 0
    manifest, _ = nxreport.verify_bundle(out)
    assert manifest["save"] is None
    assert manifest["input"]["path"] == "input/input.keys"
    assert "no save.nxsave" in capsys.readouterr().out


def test_pull_replaces_a_staging_folder_from_the_same_second(tmp_path, monkeypatch):
    monkeypatch.setattr(nxreport, "BUNDLES", tmp_path / "bundles")
    monkeypatch.setattr(nxreport.time, "strftime", lambda fmt: "20260101-000000")
    dev = FakeDevice(reports=["1796548900000"],
                     report_listing={"1796548900000": ["state.json"]},
                     receivers={"state.json": b"{}"})
    assert nxreport.cmd_pull(dev, _pull_args(out=str(tmp_path / "a.nxreport"))) == 0
    stale = tmp_path / "bundles" / f"{TID}-ingame-20260101-000000" / "stale.txt"
    stale.write_text("from the first pull", encoding="utf-8")
    assert nxreport.cmd_pull(dev, _pull_args(out=str(tmp_path / "b.nxreport"))) == 0
    assert not stale.exists()


# ── crash: the remaining branches ─────────────────────────────────────────────────────────────

def _crash_args(**kw):
    base = {"title": TID, "note": "", "out": None}
    base.update(kw)
    return argparse.Namespace(**base)


CRASH_FULL = ("[crash-ready]\n=== on_crash sig=11 tid=7 n=1 ===\n[gate] sig=11 tid=7\n"
              "[dm] CRASH sig=11\n addr=0x1 pc=sdk+0x2 lr=main+0x3\n")


def test_crash_is_unreachable_and_refuses_an_unknown_title():
    assert nxreport.cmd_crash(FakeDevice(connected=False), _crash_args()) == 3
    assert nxreport.cmd_crash(FakeDevice(), _crash_args(title="zzz")) == 1


def test_crash_bundles_a_baseline_when_one_passes_the_evidence_rule(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(nxreport, "BUNDLES", tmp_path / "bundles")
    base = _verify_report(tmp_path, f"{TID}-base", "2026-12-06T10:00:00", title=TID)
    base.with_suffix(".log").write_bytes(b"log")
    base.with_suffix(".jpeg").write_bytes(b"\xff\xd8")
    monkeypatch.setattr(nxreport, "latest_verify_report", lambda *a, **k: (base, {"verdict": "played"}))
    out = tmp_path / "crash.nxreport"
    dev = FakeDevice(crash_text=CRASH_FULL)
    assert nxreport.cmd_crash(dev, _crash_args(out=str(out))) == 0
    manifest, _ = nxreport.verify_bundle(out)
    assert manifest["report"] == "baseline/report.json"
    assert any(k.startswith("baseline/") and k.endswith(".log") for k in manifest["files"])
    assert "baseline" in capsys.readouterr().out


def test_crash_records_why_the_save_could_not_be_exported(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(nxreport, "BUNDLES", tmp_path / "bundles")
    monkeypatch.setattr(nxreport, "latest_verify_report", lambda *a, **k: None)
    out = tmp_path / "crash.nxreport"

    monkeypatch.setattr(nxreport, "wait_marker", lambda *a, **k: None)
    assert nxreport.cmd_crash(FakeDevice(crash_text=CRASH_FULL), _crash_args(out=str(out))) == 0
    assert "no marker" in capsys.readouterr().out

    monkeypatch.undo()
    monkeypatch.setattr(nxreport, "BUNDLES", tmp_path / "bundles")
    monkeypatch.setattr(nxreport, "latest_verify_report", lambda *a, **k: None)
    assert nxreport.cmd_crash(FakeDevice(crash_text=CRASH_FULL, marker_ok=False),
                              _crash_args(out=str(out))) == 0
    assert "export failed" in capsys.readouterr().out

    assert nxreport.cmd_crash(FakeDevice(crash_text=CRASH_FULL, write_recv=False),
                              _crash_args(out=str(out))) == 0
    assert "could not be pulled" in capsys.readouterr().out


def test_crash_prints_whether_the_report_is_complete(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(nxreport, "BUNDLES", tmp_path / "bundles")
    monkeypatch.setattr(nxreport, "latest_verify_report", lambda *a, **k: None)
    gate_only = ("[crash-ready]\n[gate] sig=11\n[dm] CRASH sig=11\n addr=0x1 pc=sdk+0x2\n")
    assert nxreport.cmd_crash(FakeDevice(crash_text=gate_only),
                              _crash_args(out=str(tmp_path / "a.nxreport"))) == 0
    assert "report complete" in capsys.readouterr().out
    incomplete = "[crash-ready]\n[dm] CRASH sig=11\n addr=0x1 pc=sdk+0x2\n"
    assert nxreport.cmd_crash(FakeDevice(crash_text=incomplete),
                              _crash_args(out=str(tmp_path / "b.nxreport"))) == 0
    assert "INCOMPLETE" in capsys.readouterr().out


# ── symbols ────────────────────────────────────────────────────────────────────────────────────

def test_symbols_rejects_a_bad_bundle(tmp_path, capsys):
    assert nxreport.cmd_symbols(None, argparse_namespace(bundle=str(tmp_path / "absent"))) == 1
    assert "rejected" in capsys.readouterr().out


def _crash_bundle(tmp_path, text):
    return _stage(tmp_path, {"crash/crash.txt": text.encode()})


def test_symbols_says_what_is_missing_before_resolving(tmp_path, monkeypatch, capsys):
    out = _crash_bundle(tmp_path, "pc=libdmhost.so+0x702968\n")
    monkeypatch.setattr(nxreport, "find_addr2line", lambda: None)
    assert nxreport.cmd_symbols(None, argparse_namespace(bundle=str(out))) == 1
    assert "not found" in capsys.readouterr().out

    monkeypatch.setattr(nxreport, "find_addr2line", lambda: "addr2line")
    monkeypatch.setattr(nxreport, "host_lib", lambda: tmp_path / "absent.so")
    assert nxreport.cmd_symbols(None, argparse_namespace(bundle=str(out))) == 1
    assert "build it first" in capsys.readouterr().out


def test_symbols_resolves_the_host_frames_with_the_local_library(tmp_path, monkeypatch, capsys):
    out = _crash_bundle(tmp_path, "pc=libdmhost.so+0x702968 lr=libdmhost.so+0x1234\n")
    lib = tmp_path / "libdmhost.so"
    lib.write_bytes(b"so")
    monkeypatch.setattr(nxreport, "find_addr2line", lambda: "addr2line")
    monkeypatch.setattr(nxreport, "host_lib", lambda: lib)
    replies = [subprocess.CompletedProcess([], 0, "nvnFoo\nfile.c:1\n", ""),
               subprocess.CompletedProcess([], 0, "", "??")]

    def run(cmd, **kw):
        return replies.pop(0)

    monkeypatch.setattr(nxreport.subprocess, "run", run)
    assert nxreport.cmd_symbols(None, argparse_namespace(bundle=str(out))) == 0
    printed = capsys.readouterr().out
    assert "libdmhost.so+0x1234" in printed and "nvnFoo" in printed and "??" in printed


# ── show ──────────────────────────────────────────────────────────────────────────────────────

def _manifest_bundle(tmp_path, manifest, files):
    bundle = nxreport.Bundle(tmp_path / "stage", manifest.get("title", TID))
    for name, data in files.items():
        bundle.add(name, data)
    bundle.manifest = {"format": nxreport.FORMAT, **manifest}
    return bundle.finish(tmp_path / "out.nxreport")


def _sealed_report(tmp_path):
    log = tmp_path / "evidence.log"
    log.write_bytes(b"fps\n")
    report = {"format": "nxohos.verify.v2", "when": "2026-12-06T10:00:00", "title": TID,
              "verdict": "played", "why": "60 fps",
              "readings": {"best_fps": 60.0, "best_frame_ms": 16.6},
              "evidence": {"log": {"path": str(log), "sha256": nxreport.sha256_path(log)}},
              "tool": {"judge_sha256": nxreport.nxctl.judge_fingerprint()}}
    nxreport.nxctl.seal_report(report)
    return report


def _show_base_manifest(**kw):
    manifest = {
        "format": nxreport.FORMAT, "created": "2026-12-06T10:00:00", "title": TID,
        "name": "Celeste", "device": {"target": "x", "model": "HBN-AL80"},
        "app": {"version_code": "2099", "version_name": "1.0"},
        "game": {"build": "v1", "display": "1.4"},
        "build": {"outer": {"sha": "a" * 40, "dirty": True}, "libdmhost_sha256": "b" * 64},
        "data": {"stamp": "3beef8693428d8"}, "input": {"steps": 2, "bytes": 10},
    }
    manifest.update(kw)
    return manifest


def test_show_prints_a_complete_bundle(tmp_path, capsys):
    report = _sealed_report(tmp_path)
    out = _manifest_bundle(tmp_path, _show_base_manifest(
        trigger="crash", note="died", save_note="2 file(s)",
        crash={"sig": "11", "faults": 1, "heartbeats": 2, "pc": "sdk+0x1", "lr": "main+0x2",
               "addr": "0x3", "dirty": "state=1"}),
        {"crash/crash.txt": b"x", "report/report.json": json.dumps(report).encode()})
    # The manifest's report member points at the report file so show can re-check its seal.
    manifest = json.loads(zipfile.ZipFile(out).read(nxreport.MANIFEST))
    manifest["report"] = "report/report.json"
    out = _repackage(out, manifest)
    assert nxreport.cmd_show(None, argparse_namespace(bundle=str(out))) == 0
    printed = capsys.readouterr().out
    assert "trigger crash" in printed and "note    died" in printed
    assert "dirty: state=1" in printed and "seal ok" in printed


def _repackage(src, manifest):
    dst = src.with_name("with-report.nxreport")
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w") as zout:
        for name in zin.namelist():
            zout.writestr(name, json.dumps(manifest).encode() if name == nxreport.MANIFEST
                          else zin.read(name))
    return dst


def test_show_flags_a_report_whose_seal_was_broken(tmp_path, capsys):
    report = _sealed_report(tmp_path)
    report["verdict"] = "crashed"                     # after the seal
    manifest = _show_base_manifest(report="report/report.json")
    out = _manifest_bundle(tmp_path, manifest,
                           {"report/report.json": json.dumps(report).encode()})
    assert nxreport.cmd_show(None, argparse_namespace(bundle=str(out))) == 1
    assert "seal BROKEN" in capsys.readouterr().out


def test_show_handles_a_bundle_without_a_report_or_complete_crash(tmp_path, capsys):
    out = _manifest_bundle(tmp_path, _show_base_manifest(
        report=None, crash={"sig": "11", "faults": 1, "gate": True}), {"crash/crash.txt": b"x"})
    assert nxreport.cmd_show(None, argparse_namespace(bundle=str(out))) == 0
    printed = capsys.readouterr().out
    assert "report  none" in printed and "report complete" in printed
    incomplete = _manifest_bundle(tmp_path, _show_base_manifest(
        report=None, crash={"sig": "11", "faults": 1}), {"crash/crash.txt": b"x"})
    assert nxreport.cmd_show(None, argparse_namespace(bundle=str(incomplete))) == 0
    assert "INCOMPLETE" in capsys.readouterr().out


def test_show_rejects_a_bundle_that_does_not_verify(tmp_path, capsys):
    assert nxreport.cmd_show(None, argparse_namespace(bundle=str(tmp_path / "absent"))) == 1
    assert "rejected" in capsys.readouterr().out


# ── repro ────────────────────────────────────────────────────────────────────────────────────

def _repro_bundle(tmp_path, *, save=b"NXSAVE", input_keys=b"f0:A~f2,\n", report=None,
                  title=TID, out_name="repro-src.nxreport"):
    stem = Path(out_name).stem
    bundle = nxreport.Bundle(tmp_path / f"stage-{stem}", title)
    manifest = {"format": nxreport.FORMAT, "created": "2026-12-06T10:00:00", "title": title}
    if save is not None:
        bundle.add("save/diag-save.nxsave", save)
        manifest["save"] = "save/diag-save.nxsave"
    if input_keys is not None:
        bundle.add("input/input.keys", input_keys)
        manifest["input"] = {"path": "input/input.keys", "steps": 1, "bytes": len(input_keys)}
    if report is not None:
        bundle.add("report/report.json", json.dumps(report).encode())
        manifest["report"] = "report/report.json"
    bundle.manifest = manifest
    return bundle.finish(tmp_path / out_name)


def _repro_args(**kw):
    base = {"bundle": None, "route": None, "seconds": 1, "interval": 0.01, "out": None}
    base.update(kw)
    return argparse.Namespace(**base)


def test_repro_rejects_a_bad_bundle_and_refuses_missing_inputs(tmp_path, monkeypatch, capsys):
    assert nxreport.cmd_repro(FakeDevice(), _repro_args(bundle=str(tmp_path / "absent"))) == 1
    assert "rejected" in capsys.readouterr().out

    out = _repro_bundle(tmp_path)
    assert nxreport.cmd_repro(FakeDevice(connected=False), _repro_args(bundle=str(out))) == 3

    no_title = _repro_bundle(tmp_path, title=None, out_name="no-title.nxreport")
    assert nxreport.cmd_repro(FakeDevice(), _repro_args(bundle=str(no_title))) == 1
    assert "names no title" in capsys.readouterr().out

    assert nxreport.cmd_repro(FakeDevice(games=[]), _repro_args(bundle=str(out))) == 1
    assert "import its data first" in capsys.readouterr().out


def test_repro_restores_the_save_and_compares_the_verdict(tmp_path, monkeypatch, capsys):
    out = _repro_bundle(tmp_path, report=_report_json())
    result = tmp_path / "repro-out"
    monkeypatch.setattr(nxreport.nxctl, "cmd_verify", _write_fake_verify(_report_json()))
    assert nxreport.cmd_repro(FakeDevice(), _repro_args(
        bundle=str(out), out=str(result))) == 0
    data = json.loads((result / "repro.json").read_text(encoding="utf-8"))
    assert data["reproduced"] is True and data["verdict"] == "played"
    printed = capsys.readouterr().out
    assert "restored" in printed and "reproduced: yes" in printed


def test_repro_says_when_the_save_cannot_be_restored(tmp_path, monkeypatch, capsys):
    out = _repro_bundle(tmp_path, input_keys=None, report=_report_json())

    assert nxreport.cmd_repro(FakeDevice(launch="refused"), _repro_args(bundle=str(out))) == 1
    assert "did not accept" in capsys.readouterr().out

    monkeypatch.setattr(nxreport, "wait_marker", lambda *a, **k: None)
    assert nxreport.cmd_repro(FakeDevice(), _repro_args(bundle=str(out))) == 1
    assert "did not finish" in capsys.readouterr().out

    monkeypatch.undo()
    assert nxreport.cmd_repro(FakeDevice(marker_ok=False), _repro_args(bundle=str(out))) == 1
    assert "restore failed" in capsys.readouterr().out


def test_repro_says_when_the_timeline_cannot_be_placed(tmp_path, monkeypatch, capsys):
    out = _repro_bundle(tmp_path, save=None, report=_report_json())
    monkeypatch.setattr(nxreport.nxctl, "cmd_verify", _write_fake_verify(_report_json()))

    assert nxreport.cmd_repro(FakeDevice(launch="refused"), _repro_args(bundle=str(out))) == 1
    assert "did not accept the replay" in capsys.readouterr().out

    monkeypatch.setattr(nxreport, "wait_marker", lambda *a, **k: None)
    assert nxreport.cmd_repro(FakeDevice(), _repro_args(bundle=str(out))) == 1
    assert "replay file not placed" in capsys.readouterr().out


def test_repro_without_a_save_runs_anyway_and_flags_a_second_route(tmp_path, monkeypatch, capsys):
    out = _repro_bundle(tmp_path, save=None, input_keys=b"f0:A~f2,\n", report=_report_json())
    monkeypatch.setattr(nxreport.nxctl, "cmd_verify", _write_fake_verify(_report_json()))
    result = tmp_path / "repro-out"
    assert nxreport.cmd_repro(FakeDevice(), _repro_args(
        bundle=str(out), out=str(result), route="auto")) == 0
    printed = capsys.readouterr().out
    assert "running without restoring" in printed
    assert "a route and a recorded timeline" in printed


def test_repro_of_an_in_game_report_has_no_verdict_to_compare(tmp_path, monkeypatch, capsys):
    out = _repro_bundle(tmp_path, report=None)
    monkeypatch.setattr(nxreport.nxctl, "cmd_verify", _write_fake_verify(_report_json()))
    result = tmp_path / "repro-out"
    assert nxreport.cmd_repro(FakeDevice(), _repro_args(
        bundle=str(out), out=str(result))) == 0
    data = json.loads((result / "repro.json").read_text(encoding="utf-8"))
    assert data["reproduced"] is None
    assert "replayed: played" in capsys.readouterr().out


def test_repro_fails_when_the_replay_wrote_no_report_or_the_device_was_unreachable(
        tmp_path, monkeypatch, capsys):
    out = _repro_bundle(tmp_path, report=_report_json())
    monkeypatch.setattr(nxreport.nxctl, "cmd_verify", lambda dev, args: 0)
    assert nxreport.cmd_repro(FakeDevice(), _repro_args(bundle=str(out))) == 1
    assert "no readable report" in capsys.readouterr().out

    monkeypatch.setattr(nxreport.nxctl, "cmd_verify",
                        _write_fake_verify(_report_json(), nxreport.nxctl.EXIT_UNREACHABLE))
    assert nxreport.cmd_repro(FakeDevice(), _repro_args(bundle=str(out))) == 3


def test_repro_prints_which_readings_moved_when_the_verdict_changed(tmp_path, monkeypatch, capsys):
    out = _repro_bundle(tmp_path, report=_report_json("played"))
    monkeypatch.setattr(nxreport.nxctl, "cmd_verify",
                        _write_fake_verify(_report_json("crashed", {"best_fps": 0.0,
                                                                    "crash_pc": "sdk+0x1"})))
    result = tmp_path / "repro-out"
    assert nxreport.cmd_repro(FakeDevice(), _repro_args(bundle=str(out), out=str(result))) == 0
    printed = capsys.readouterr().out
    assert "verdict" in printed and "->" in printed
    assert "reproduced: no" in printed


# ── the command line ─────────────────────────────────────────────────────────────────────────

def test_the_command_line_dispatches_and_honours_no_run(monkeypatch, tmp_path):
    seen = {}

    def fake_create(dev, args):
        seen["run"] = args.run
        return 0

    monkeypatch.setattr(nxreport, "cmd_create", fake_create)
    monkeypatch.setattr(nxreport.nxctl, "Device", lambda target: FakeDevice())
    assert nxreport.main(["create", TID, "--no-run"]) == 0
    assert seen["run"] is False

    monkeypatch.setattr(nxreport, "cmd_show", lambda dev, args: 0)
    assert nxreport.main(["show", str(tmp_path / "x")]) == 0


def test_the_command_line_survives_a_ctrl_c(monkeypatch, capsys):
    def interrupt(dev, args):
        raise KeyboardInterrupt

    monkeypatch.setattr(nxreport, "cmd_show", interrupt)
    monkeypatch.setattr(nxreport.nxctl, "Device", lambda target: FakeDevice())
    assert nxreport.main(["show", "x"]) == 0
    assert "stopped" in capsys.readouterr().out


def test_the_script_entry_point_runs_help(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["nxreport.py", "--help"])
    with pytest.raises(SystemExit) as e:
        runpy.run_path(str(Path(nxreport.__file__)), run_name="__main__")
    assert e.value.code == 0
