"""Unit tests for scripts/nxissue.py."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

import nxissue


def _cp(stdout: str = "", stderr: str = "", rc: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["fake"], returncode=rc, stdout=stdout, stderr=stderr)


def test_classify_issue_feature_and_approval():
    issue = {
        "number": 3,
        "title": "希望支持一些功能",
        "body": "希望支持金手指，插帧，画面比例设置，fps显示设置",
        "author": {"login": "seek-sin"},
        "labels": [],
        "comments": [],
    }
    res = nxissue.classify_issue(issue)
    assert res["kind"] == "feature"
    assert res["needs_confirmation"] is True
    assert res["approved"] is False
    names = {f["feature"] for f in res["features"]}
    assert "FPS 显示设置" in names
    assert "画面比例设置（Aspect Ratio / 缩放模式）" in names
    assert "金手指（Cheats / 内存修改）" in names
    assert "插帧（Frame Generation / 帧插值）" in names

    # Maintainer /approve comment triggers approval
    issue["comments"] = [
        {"author": {"login": "hashiqi12138"}, "body": "/approve 画面比例设置"},
    ]
    res2 = nxissue.classify_issue(issue)
    assert res2["approved"] is True
    assert res2["approved_scope"] == "画面比例设置"
    assert res2["needs_confirmation"] is False


def test_classify_issue_bug_and_draft_reply():
    issue = {
        "number": 12,
        "title": "Celeste 进关卡闪退",
        "body": "打开第二章直接崩溃黑屏",
        "author": {"login": "tester"},
        "labels": [{"name": "bug"}],
        "comments": [],
    }
    res = nxissue.classify_issue(issue)
    assert res["kind"] == "bug"
    assert res["is_bug"] is True
    assert res["suggested_branch"].startswith("fix/issue-12-")

    reply = nxissue.draft_reply(issue, res)
    assert "@tester" in reply
    assert ".nxreport" in reply


def test_poll_issues_tracks_new_updated_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state_file = tmp_path / "seen.json"
    sample = [
        {
            "number": 3,
            "title": "希望支持一些功能",
            "body": "fps显示设置",
            "state": "OPEN",
            "author": {"login": "seek-sin"},
            "url": "https://github.com/hashiqi12138/nxohos/issues/3",
            "comments": [],
        }
    ]
    monkeypatch.setattr(nxissue, "fetch_issues", lambda **kw: sample)

    r1 = nxissue.poll_issues(state_path=state_file)
    assert len(r1["new"]) == 1
    assert len(r1["updated"]) == 0
    assert state_file.is_file()

    r2 = nxissue.poll_issues(state_path=state_file)
    assert len(r2["new"]) == 0
    assert len(r2["unchanged"]) == 1

    sample[0]["comments"] = [{"id": "c1", "updatedAt": "2026-12-17T00:00:00Z", "body": "/approve"}]
    r3 = nxissue.poll_issues(state_path=state_file)
    assert len(r3["updated"]) == 1


def test_branch_and_verify_dry_run():
    br = nxissue.create_branch(3, kind="feat", slug="aspect-ratio", dry_run=True)
    assert br["branch"] == "feat/issue-3-aspect-ratio"
    assert br["dry_run"] is True

    vr = nxissue.run_verify(3, title_id="01007EF00011E000", build_hap=True, dry_run=True)
    assert vr["ok"] is True
    step_names = [s["name"] for s in vr["steps"]]
    assert step_names == ["offline_gates", "build_install_hap", "device_verify"]


def test_post_reply_uses_gh_cli(monkeypatch: pytest.MonkeyPatch):
    calls: list[list[str]] = []

    def fake_run(cmd, cwd=nxissue.REPO, timeout=30, retries=0):
        calls.append(cmd)
        return _cp(stdout="https://github.com/hashiqi12138/nxohos/issues/3#issuecomment-1")

    monkeypatch.setattr(nxissue, "_run", fake_run)
    res = nxissue.post_reply(3, "hello", label="triaged")
    assert res["posted"] is True
    assert calls[0][:4] == ["gh", "issue", "comment", "3"]
    assert calls[1][:4] == ["gh", "issue", "edit", "3"]


def test_cli_reply_preview_does_not_post(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    monkeypatch.setattr(
        nxissue,
        "fetch_issue",
        lambda num, repo: {
            "number": num,
            "title": "希望支持一些功能",
            "body": "希望支持金手指，插帧，画面比例设置，fps显示设置",
            "author": {"login": "seek-sin"},
            "labels": [],
            "comments": [],
        },
    )
    rc = nxissue.main(["reply", "3", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["posted"] is False
    assert "FPS 显示设置" in payload["draft"]
