from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

from porter import updater


def test_normalize_and_compare_versions():
    assert updater.normalize_version("v0.9.0") == "0.9.0"
    assert updater.normalize_version("V1.2.3-rc1+build4") == "1.2.3"
    assert updater.compare_versions("0.9.0", "0.8.4") > 0
    assert updater.compare_versions("v0.8.4", "0.8.4") == 0
    assert updater.compare_versions("0.8.3", "0.8.4") < 0
    assert updater.compare_versions("1.0", "0.9.9") > 0


def test_parse_github_release_picks_exe_asset():
    payload = {
        "tag_name": "v0.9.0",
        "name": "nx2ohos v0.9.0",
        "body": "<!-- comment -->\n- 新增应用内更新提示\n- 优化 Vulkan 管线缓存",
        "html_url": "https://github.com/hashiqi12138/nxohos/releases/tag/v0.9.0",
        "published_at": "2026-12-26T08:00:00Z",
        "assets": [
            {"name": "nxohos-0.9.0.hap", "browser_download_url": "https://example.com/app.hap"},
            {"name": "nx2ohos-Studio-0.9.0.exe", "browser_download_url": "https://example.com/studio.exe"},
        ],
    }
    res = updater.parse_github_release(payload, "0.8.4")
    assert res["ok"] is True
    assert res["has_update"] is True
    assert res["release"]["version"] == "0.9.0"
    assert res["release"]["download_url"] == "https://example.com/studio.exe"
    assert res["release"]["published_at"] == "2026-12-26"
    assert "新增应用内更新提示" in res["release"]["notes"]


def test_cooldown_and_dismissal(tmp_path: Path, monkeypatch):
    state_file = tmp_path / "update_state.json"
    assert updater.should_auto_check({"last_check_ts": 0}, now_ts=1000) is True
    assert updater.should_auto_check({"last_check_ts": 900}, now_ts=1000, interval_sec=3600) is False
    assert updater.should_auto_check({"last_check_ts": 900}, now_ts=5000, interval_sec=3600) is True

    fake_resp = MagicMock()
    fake_resp.__enter__.return_value = fake_resp
    fake_resp.read.return_value = json.dumps({
        "tag_name": "v0.9.0",
        "name": "v0.9.0",
        "body": "Release notes",
        "html_url": "https://github.com/hashiqi12138/nxohos/releases/tag/v0.9.0",
    }).encode("utf-8")
    monkeypatch.setattr(updater.urllib.request, "urlopen", lambda req, timeout=8.0: fake_resp)

    # First auto check finds v0.9.0
    r1 = updater.fetch_latest_release("0.8.4", force=False, state_path=state_file)
    assert r1["ok"] is True and r1["has_update"] is True

    # Immediate second auto check is skipped by 24h cooldown
    r2 = updater.fetch_latest_release("0.8.4", force=False, state_path=state_file)
    assert r2["ok"] is True and r2["skipped"] is True and r2["has_update"] is False

    # Dismiss v0.9.0; forced manual check still shows it
    updater.dismiss_version("0.9.0", path=state_file)
    assert updater.is_version_dismissed("0.9.0", updater.load_update_state(state_file)) is True
    r3 = updater.fetch_latest_release("0.8.4", force=True, state_path=state_file)
    assert r3["ok"] is True and r3["has_update"] is True
