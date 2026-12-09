"""Unit tests for scripts/gen_changelog.py."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gen_changelog  # noqa: E402


def test_parse_commit_line_variants():
    assert gen_changelog.parse_commit_line("feat(ohos): add gamepad axes") == ("feat", "[ohos] add gamepad axes")
    assert gen_changelog.parse_commit_line("fix!: crash on exit") == ("fix", "crash on exit")
    assert gen_changelog.parse_commit_line("perf(vk): chunk uploads") == ("perf", "[vk] chunk uploads")
    assert gen_changelog.parse_commit_line("docs: update README") == ("docs", "update README")
    assert gen_changelog.parse_commit_line("chore(ci): bump cache") == ("other", "[ci] bump cache")
    assert gen_changelog.parse_commit_line("plain commit message") == ("other", "plain commit message")


def test_git_handles_failure():
    fake = mock.Mock(returncode=1, stdout="ignored")
    with mock.patch.object(gen_changelog.subprocess, "run", return_value=fake):
        assert gen_changelog._git(Path("."), ["status"]) == ""


def test_list_tags_and_ls_tree():
    def fake_git(_repo, args):
        if args[0] == "tag":
            return "v0.1.0|2026-11-08\nbadline\n|2026-01-01\nv0.2.0|2026-11-21\n"
        if args[0] == "ls-tree":
            return "160000 commit deadbeef1234\tnx2ohos/nxnative\n"
        return ""

    with mock.patch.object(gen_changelog, "_git", side_effect=fake_git):
        assert gen_changelog.list_tags(Path(".")) == [("v0.1.0", "2026-11-08"), ("v0.2.0", "2026-11-21")]
        assert gen_changelog._submodule_sha(Path("."), "v0.2.0") == "deadbeef1234"


def test_collect_and_render(tmp_path: Path):
    outer = tmp_path / "outer"
    nested = outer / "nx2ohos" / "nxnative"
    nested.mkdir(parents=True)

    def fake_git(repo, args):
        cmd = args[0]
        if repo == outer:
            if cmd == "tag":
                return "v0.1.0|2026-11-08\n"
            if cmd == "rev-parse":
                return "aaa111\n" if args[1] == "HEAD" else "000111\n"
            if cmd == "show":
                return "2026-12-10\n"
            if cmd == "ls-tree":
                return "160000 commit sub111\tnx2ohos/nxnative\n"
            if cmd == "log":
                if args[-1] == "v0.1.0":
                    return "feat(ohos): initial boot\nchore(list): regenerate\n"
                return "fix(ui): focus routing\nfeat(ohos): initial boot\n"
        else:
            if cmd == "rev-parse":
                return "sub222\n"
            if cmd == "log":
                return "perf(vk): 8MB sync upload\nchore(changelog): update\n"
        return ""

    with mock.patch.object(gen_changelog, "_git", side_effect=fake_git):
        releases = gen_changelog.collect_releases(outer=outer, nested=nested, next_tag="v0.3.0")

    assert [r["version"] for r in releases] == ["v0.3.0", "v0.1.0"]
    assert releases[0]["date"] == "2026-12-10"
    assert any(s["key"] == "perf" for s in releases[0]["sections"])

    md_all = gen_changelog.render_markdown(releases)
    assert "# 更新日志 (Changelog)" in md_all
    assert "## v0.3.0 (2026-12-10)" in md_all
    md_one = gen_changelog.render_markdown(releases, only_version="v0.3.0")
    assert "# 更新日志" not in md_one
    assert "### 性能优化" in md_one


def test_main_outputs_files_and_notes(tmp_path: Path, capsys):
    sample = [{"version": "v0.3.0", "date": "2026-12-10", "sections": [{"key": "feat", "title": "新特性", "items": ["x"]}]}]
    md_out = tmp_path / "CHANGELOG.md"
    json_out = tmp_path / "rawfile" / "changelog.json"
    with mock.patch.object(gen_changelog, "collect_releases", return_value=sample):
        rc = gen_changelog.main(["--md-out", str(md_out), "--json-out", str(json_out)])
        assert rc == 0
        assert md_out.exists()
        data = json.loads(json_out.read_text(encoding="utf-8"))
        assert data["releases"][0]["version"] == "v0.3.0"

        rc2 = gen_changelog.main(["--notes", "v0.3.0"])
        assert rc2 == 0
        assert "## v0.3.0 (2026-12-10)" in capsys.readouterr().out
