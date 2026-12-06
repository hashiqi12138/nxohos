"""Integration tests: the whole loop, with a fake device standing in for hdc.

Each case drives the real commands end to end — no mocked judgement and no hand-written report — and
then checks the artefact the next step would consume. That is the seam a unit test cannot cover: a
`verify` report has to be one the ledger will accept, a `create` bundle has to be one `repro` can
restore, and a crash bundle has to survive `repro` without a verdict to compare against.
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import nxctl
import nxreport
import verify_ledger
from fakes import FakeDevice, TID, DEFAULT_LOG


def _overlay():
    return {"attributes": {"bundleName": nxctl.BUNDLE, "bounds": "[0,0][2844,1260]"},
            "children": [{"attributes": {"text": "31 fps · 34.1 ms", "bounds": "[0,0][300,60]",
                                         "visible": "true"}, "children": []}]}


@pytest.fixture(autouse=True)
def _no_settle(monkeypatch):
    """The 2 s navigation settle is for a real Lua-side page; the fake device is already there.
    The watch loop still runs its real one second, which is the minimum a run may claim to watch."""
    monkeypatch.setattr(nxctl.time, "sleep", lambda s: None)


def _device(**kw):
    # stop_app reads one pid and then sees the process gone; the run itself is alive by config.
    return FakeDevice(pid="", pids=["123"], alive_value=True, log=DEFAULT_LOG,
                      layout=_overlay(), **kw)


def _verify(tmp_path, monkeypatch, name):
    monkeypatch.setattr(nxctl, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(nxctl, "build_fingerprint", lambda: {
        "outer": {"sha": "a" * 40, "dirty": False}, "nested": {"sha": "b" * 40, "dirty": False},
        "libdmhost_sha256": None, "hap_sha256": None})
    out = tmp_path / name
    args = __import__("argparse").Namespace(
        title=TID, seconds=1, interval=0.01, navigate=True, route=None, stall=0, out=str(out))
    code = nxctl.cmd_verify(_device(), args)
    return code, out


def test_two_verifications_become_one_verified_group_in_the_ledger(tmp_path, monkeypatch):
    stamps = iter(["2026-12-06T10:00:00", "2026-12-06T10:00:01",
                   "2026-12-06T11:00:00", "2026-12-06T11:00:01"])
    monkeypatch.setattr(nxctl.time, "strftime", lambda fmt: next(stamps))
    code1, report1 = _verify(tmp_path, monkeypatch, "run1.json")
    code2, report2 = _verify(tmp_path, monkeypatch, "run2.json")
    assert (code1, code2) == (nxctl.EXIT_OK, nxctl.EXIT_OK)

    result = verify_ledger.classify([report1, report2])
    assert result["counts"]["verified"] == 2
    assert result["groups"][0]["state"] == "verified"
    assert result["groups"][0]["runs"] == 2

    assert verify_ledger.main(["--dir", str(tmp_path)]) == 0


def test_a_create_bundle_carries_a_report_a_repro_can_compare(tmp_path, monkeypatch):
    monkeypatch.setattr(nxreport, "BUNDLES", tmp_path / "bundles")
    monkeypatch.setattr(nxctl, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(nxctl, "build_fingerprint", lambda: {
        "outer": {"sha": "a" * 40, "dirty": False}, "nested": None,
        "libdmhost_sha256": None, "hap_sha256": None})
    bundle_path = tmp_path / "create.nxreport"
    args = __import__("argparse").Namespace(
        title=TID, route=None, seconds=1, interval=0.01, run=True, out=str(bundle_path))
    assert nxreport.cmd_create(_device(), args) == 0
    manifest, report = nxreport.verify_bundle(bundle_path)
    assert report["verdict"] == "played"
    assert manifest["save"] == "save/diag-save.nxsave"

    # The bundled report is one the evidence rule accepts: the bundle is a usable baseline.
    assert verify_ledger.integrity(report) == []
    extracted = tmp_path / "extracted.json"
    extracted.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    assert verify_ledger.classify([extracted])["groups"][0]["state"] == "candidate"

    out = tmp_path / "repro"
    repro_args = __import__("argparse").Namespace(
        bundle=str(bundle_path), route=None, seconds=1, interval=0.01, out=str(out))
    assert nxreport.cmd_repro(_device(), repro_args) == 0
    comparison = json.loads((out / "repro.json").read_text(encoding="utf-8"))
    assert comparison["reproduced"] is True
    assert comparison["verdict"] == "played"
    assert (out / "report.json").is_file()


def test_a_crash_bundle_replays_without_a_verdict_to_compare(tmp_path, monkeypatch):
    monkeypatch.setattr(nxreport, "BUNDLES", tmp_path / "bundles")
    monkeypatch.setattr(nxreport, "latest_verify_report", lambda *a, **k: None)
    monkeypatch.setattr(nxctl, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(nxctl, "build_fingerprint", lambda: {
        "outer": {"sha": "a" * 40, "dirty": False}, "nested": None,
        "libdmhost_sha256": None, "hap_sha256": None})
    crash_text = ("[crash-ready]\n=== on_crash sig=11 tid=7 n=1 ===\n[gate] sig=11 tid=7\n"
                  "[dm] CRASH sig=11\n addr=0x1 pc=sdk+0x702968 lr=main+0x3\n"
                  "[dirty] state=1\n")
    dev = _device(crash_text=crash_text)
    bundle_path = tmp_path / "crash.nxreport"
    assert nxreport.cmd_crash(dev, __import__("argparse").Namespace(
        title=TID, note="died in the shrine", out=str(bundle_path))) == 0
    manifest, _ = nxreport.verify_bundle(bundle_path)
    assert manifest["crash"]["pc"] == "sdk+0x702968"
    assert manifest["save"]

    out = tmp_path / "repro"
    assert nxreport.cmd_repro(_device(crash_text=crash_text),
                              __import__("argparse").Namespace(
                                  bundle=str(bundle_path), route=None, seconds=1,
                                  interval=0.01, out=str(out))) == 0
    comparison = json.loads((out / "repro.json").read_text(encoding="utf-8"))
    assert comparison["reproduced"] is None            # an in-game/crash bundle has no verdict
    assert comparison["verdict"] in ("played", "crashed")


def test_an_in_game_pull_becomes_a_bundle_show_accepts(tmp_path, monkeypatch):
    monkeypatch.setattr(nxreport, "BUNDLES", tmp_path / "bundles")
    dev = FakeDevice(
        reports=["1796548900000"],
        report_listing={"1796548900000": ["state.json", "save.nxsave", "input.keys",
                                          "crash.txt", "env.txt"]},
        receivers={"state.json": json.dumps({"saveFiles": 2, "when": "2026-12-06T17:00:00",
                                             "fps": 31}).encode(),
                   "save.nxsave": b"NXSAVE",
                   "input.keys": b"f0:A~f2,\nf3:B~f1,\n",
                   "crash.txt": b"[crash-ready]\n[dirty] state=1\n",
                   "env.txt": b"DM_AUDIO=1\n"})
    out = tmp_path / "ingame.nxreport"
    assert nxreport.cmd_pull(dev, __import__("argparse").Namespace(
        title=TID, note="画面闪", out=str(out))) == 0

    manifest, report = nxreport.verify_bundle(out)
    assert manifest["trigger"] == "in-game"
    assert manifest["save"] == "ingame/save.nxsave"
    assert report == {}
    assert nxreport.cmd_show(None, __import__("argparse").Namespace(bundle=str(out))) == 0


def test_a_report_whose_evidence_disappeared_is_rejected_by_the_ledger(tmp_path, monkeypatch):
    _code, path = _verify(tmp_path, monkeypatch, "gone.json")
    report = json.loads(Path(path).read_text(encoding="utf-8"))
    Path(report["evidence"]["log"]["path"]).unlink()
    result = verify_ledger.classify([Path(path)])
    assert result["counts"]["rejected"] == 1
    assert "missing" in result["records"][0]["why"]
    assert verify_ledger.main(["--dir", str(tmp_path)]) == 1
