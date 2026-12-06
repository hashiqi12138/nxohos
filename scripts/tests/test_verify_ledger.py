"""Tests for the ledger's rule: what a folder of reports proves, and what it does not.

Every case here is a way a report can look fine and mean nothing — an edited reading, evidence that
no longer matches, a verdict from an older judge, one run standing in for two. The tool's job is to
say so, and the tests pin that down.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import nxctl
import verify_ledger


def make_report(tmp_path, name, *, verdict="played", when="2026-12-06T17:00:00",
                title="01002B30028F6000", build="v589824", model="HBN-AL80",
                tool_sha=None, tamper=None, missing_evidence=False, no_judge=False):
    log = tmp_path / f"{name}.log"
    log.write_bytes(b"[dm] [vk] fps: 60 frames/s, avg 16.7 ms\n")
    shot = tmp_path / f"{name}.jpeg"
    shot.write_bytes(b"\xff\xd8 fake jpeg")
    evidence = {
        "log": {"path": str(log), "sha256": nxctl.sha256_file(log)},
        "screenshot": ({"path": str(tmp_path / "gone.jpeg"), "sha256": "0" * 64}
                       if missing_evidence else {"path": str(shot), "sha256": nxctl.sha256_file(shot)}),
    }
    report = {
        "format": "nxohos.verify.v2", "when": when, "title": title,
        "device": "192.168.2.158:42213", "device_model": model,
        "app": {"version_code": "2099000040", "version_name": "0.2.0"},
        "game": {"build": build, "display": "1.4.1"},
        "verdict": verdict, "why": "test", "readings": {"best_fps": 60.0},
        "evidence": evidence,
        "tool": {"script": "nxctl.py", "sha256": "a" * 64,
                 "judge_sha256": tool_sha or verify_ledger.current_tool_sha()},
    }
    if no_judge:
        report["tool"].pop("judge_sha256", None)    # a report from before the judge was fingerprinted
    nxctl.seal_report(report)
    if tamper:
        report.update(tamper)                       # the seal now describes what the run said
    path = tmp_path / f"{name}.json"
    path.write_text(__import__("json").dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def test_two_independent_agreeing_runs_make_a_group_verified(tmp_path):
    a = make_report(tmp_path, "a", when="2026-12-06T17:00:00")
    b = make_report(tmp_path, "b", when="2026-12-06T18:00:00")
    result = verify_ledger.classify([a, b])
    assert result["groups"][0]["state"] == "verified"
    assert result["groups"][0]["runs"] == 2
    assert result["counts"]["verified"] == 2


def test_two_runs_that_disagree_are_a_conflict_not_a_majority(tmp_path):
    a = make_report(tmp_path, "a", verdict="played", when="2026-12-06T17:00:00")
    b = make_report(tmp_path, "b", verdict="crashed", when="2026-12-06T18:00:00")
    result = verify_ledger.classify([a, b])
    assert result["groups"][0]["state"] == "conflict"
    assert result["groups"][0]["verdicts"] == ["crashed", "played"]
    assert result["counts"]["conflict"] == 2


def test_one_report_is_only_a_candidate(tmp_path):
    result = verify_ledger.classify([make_report(tmp_path, "a")])
    assert result["groups"][0]["state"] == "candidate"
    assert result["counts"]["candidate"] == 1


def test_the_same_run_counted_twice_is_not_two_runs(tmp_path):
    a = make_report(tmp_path, "a", when="2026-12-06T17:00:00")
    b = make_report(tmp_path, "b", when="2026-12-06T17:00:00")     # a copy, not a second run
    result = verify_ledger.classify([a, b])
    assert result["groups"][0]["state"] == "candidate"
    assert result["groups"][0]["runs"] == 1


def test_a_reading_edited_after_the_run_is_rejected(tmp_path):
    a = make_report(tmp_path, "a", tamper={"verdict": "played", "readings": {"best_fps": 999.0}})
    result = verify_ledger.classify([a])
    assert result["counts"]["rejected"] == 1
    assert "fingerprint" in result["records"][0]["why"]


def test_a_report_from_an_older_judge_is_not_counted(tmp_path):
    a = make_report(tmp_path, "a", tool_sha="f" * 64)
    result = verify_ledger.classify([a])
    assert result["counts"]["outdated"] == 1
    assert result["groups"] == []


def test_a_report_without_a_judge_hash_is_outdated_not_trusted(tmp_path):
    a = make_report(tmp_path, "a", no_judge=True)
    result = verify_ledger.classify([a])
    assert result["counts"]["outdated"] == 1


def test_missing_or_mismatched_evidence_is_rejected(tmp_path):
    a = make_report(tmp_path, "a", missing_evidence=True)
    result = verify_ledger.classify([a])
    assert result["counts"]["rejected"] == 1
    assert "evidence" in result["records"][0]["why"]


def test_groups_are_split_by_device_model_and_build(tmp_path):
    a = make_report(tmp_path, "a", model="HBN-AL80")
    b = make_report(tmp_path, "b", model="ABC-LX1", when="2026-12-06T18:00:00")
    c = make_report(tmp_path, "c", build="v999", when="2026-12-06T19:00:00")
    result = verify_ledger.classify([a, b, c])
    assert len(result["groups"]) == 3
    assert all(g["state"] == "candidate" for g in result["groups"])


def test_the_command_exits_nonzero_for_a_conflict_and_zero_for_candidates(tmp_path, capsys):
    make_report(tmp_path, "a", verdict="played", when="2026-12-06T17:00:00")
    make_report(tmp_path, "b", verdict="crashed", when="2026-12-06T18:00:00")
    assert verify_ledger.main(["--dir", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "conflict" in out


def test_an_empty_folder_is_refused_with_a_next_step(tmp_path, capsys):
    assert verify_ledger.main(["--dir", str(tmp_path)]) == 2
    assert "run a verification first" in capsys.readouterr().out


def _write(path, obj):
    import json
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    return path


def test_a_report_without_the_current_seal_format_is_rejected(tmp_path):
    path = _write(tmp_path / "old.json", {"format": "nxohos.verify.v1", "verdict": "played"})
    result = verify_ledger.classify([path])
    assert result["counts"]["rejected"] == 1
    assert "seal" in result["records"][0]["why"]


def test_a_sealed_report_with_no_fingerprint_is_rejected(tmp_path):
    # The format says v2 but the field is absent: nothing proves the readings are the run's.
    report = {"format": "nxohos.verify.v2", "title": "T", "verdict": "played",
              "tool": {"judge_sha256": verify_ledger.current_tool_sha()}}
    path = _write(tmp_path / "noseal.json", report)
    result = verify_ledger.classify([path])
    assert result["counts"]["rejected"] == 1
    assert "no report_sha256" in result["records"][0]["why"]


def test_a_report_with_no_evidence_is_rejected(tmp_path):
    report = {"format": "nxohos.verify.v2", "title": "T", "verdict": "played",
              "evidence": {}, "tool": {"judge_sha256": verify_ledger.current_tool_sha()}}
    nxctl.seal_report(report)
    path = _write(tmp_path / "noevidence.json", report)
    result = verify_ledger.classify([path])
    assert result["counts"]["rejected"] == 1
    assert "no evidence" in result["records"][0]["why"]


def test_an_empty_evidence_entry_is_skipped_not_counted_as_a_gap(tmp_path):
    log = tmp_path / "a.log"
    log.write_bytes(b"fps\n")
    report = {"format": "nxohos.verify.v2", "title": "T", "verdict": "played",
              "evidence": {"log": {"path": str(log), "sha256": nxctl.sha256_file(log)},
                           "screenshot": None},
              "tool": {"judge_sha256": verify_ledger.current_tool_sha()}}
    nxctl.seal_report(report)
    path = _write(tmp_path / "a.json", report)
    result = verify_ledger.classify([path])
    assert result["counts"]["candidate"] == 1


def test_evidence_whose_bytes_changed_is_rejected(tmp_path):
    log = tmp_path / "a.log"
    log.write_bytes(b"fps\n")
    report = {"format": "nxohos.verify.v2", "title": "T", "verdict": "played",
              "evidence": {"log": {"path": str(log), "sha256": "0" * 64}},
              "tool": {"judge_sha256": verify_ledger.current_tool_sha()}}
    nxctl.seal_report(report)
    path = _write(tmp_path / "a.json", report)
    result = verify_ledger.classify([path])
    assert result["counts"]["rejected"] == 1
    assert "hash does not match" in result["records"][0]["why"]


def test_a_file_that_is_not_json_is_a_rejected_record(tmp_path):
    path = tmp_path / "broken.json"
    path.write_text("{not json", encoding="utf-8")
    result = verify_ledger.classify([path])
    assert result["counts"]["rejected"] == 1
    assert "unreadable" in result["records"][0]["why"]


def test_the_table_calls_out_rejected_and_outdated_files(tmp_path, capsys):
    make_report(tmp_path, "a", tamper={"verdict": "crashed"})
    make_report(tmp_path, "b", tool_sha="f" * 64)
    assert verify_ledger.main(["--dir", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "rejected" in out and "outdated" in out


def test_the_json_output_is_the_classification(tmp_path, capsys):
    import json
    make_report(tmp_path, "a")
    assert verify_ledger.main(["--dir", str(tmp_path), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["reports"] == 1 and data["groups"][0]["state"] == "candidate"


def test_a_folder_that_does_not_exist_is_refused(tmp_path, capsys):
    assert verify_ledger.main(["--dir", str(tmp_path / "absent")]) == 2
    assert "no report folder" in capsys.readouterr().out


def test_the_script_entry_point_reads_the_default_folder(tmp_path, monkeypatch):
    import runpy
    monkeypatch.setattr(sys, "argv", ["verify_ledger.py", "--dir", str(tmp_path)])
    with pytest.raises(SystemExit) as e:
        runpy.run_path(str(Path(verify_ledger.__file__)), run_name="__main__")
    assert e.value.code == 2
