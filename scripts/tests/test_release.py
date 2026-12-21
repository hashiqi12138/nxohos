"""Unit tests for scripts/release.py (HAP integrity + GitHub Release asset/changelog verification)."""
from __future__ import annotations

import json
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import release  # noqa: E402


def _make_hap(path: Path, *, with_so: bool = True, size_pad: int = 128) -> Path:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("module.json", "{}")
        if with_so:
            zf.writestr("libs/arm64-v8a/libdmhost.so", b"\x7fELF" + b"\0" * size_pad)
    return path


def test_validate_hap_file_ok(tmp_path: Path):
    hap = _make_hap(tmp_path / "dmhost-signed.hap", with_so=True, size_pad=4096)
    info = release.validate_hap_file(hap, min_bytes=1024)
    assert info["has_libdmhost"] is True
    assert info["size"] >= 1024


def test_validate_hap_file_rejects_missing_small_corrupt_or_no_so(tmp_path: Path):
    with pytest.raises(RuntimeError, match="not found"):
        release.validate_hap_file(tmp_path / "missing.hap", min_bytes=10)

    tiny = tmp_path / "tiny.hap"
    tiny.write_bytes(b"abc")
    with pytest.raises(RuntimeError, match="too small"):
        release.validate_hap_file(tiny, min_bytes=100)

    bad_zip = tmp_path / "bad.hap"
    bad_zip.write_bytes(b"not-a-zip" * 50)
    with pytest.raises(RuntimeError, match="not a valid ZIP"):
        release.validate_hap_file(bad_zip, min_bytes=10)

    no_so = _make_hap(tmp_path / "noso.hap", with_so=False, size_pad=100)
    with pytest.raises(RuntimeError, match="libdmhost.so"):
        release.validate_hap_file(no_so, min_bytes=10)


def test_verify_release_assets_pass_and_failures(monkeypatch):
    full_payload = {
        "tagName": "v0.8.0",
        "body": "## v0.8.0\n\n**Full Changelog**: https://github.com/hashiqi12138/nxohos/compare/v0.7.0...v0.8.0",
        "assets": [
            {"name": "dmhost-signed.hap", "size": 5_900_000},
            {"name": "libdmhost.so", "size": 3_560_000},
            {"name": "nxohos-runtime-v0.8.0.tar.gz", "size": 7_750_000},
            {"name": "nx2ohos-Studio-windows-x64.zip", "size": 147_500_000},
            {"name": "SHA256SUMS.txt", "size": 174},
        ],
    }

    def _fake_run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(full_payload), stderr="")

    monkeypatch.setattr(release.subprocess, "run", _fake_run)
    assert release.verify_release_assets("v0.8.0", expected_prev_tag="v0.7.0") == []

    # Missing HAP + wrong changelog compare
    broken_payload = {
        "tagName": "v0.8.0",
        "body": "**Full Changelog**: https://github.com/hashiqi12138/nxohos/compare/v0.6.1...v0.8.0",
        "assets": [
            {"name": "libdmhost.so", "size": 3_560_000},
            {"name": "nxohos-runtime-v0.8.0.tar.gz", "size": 7_750_000},
            {"name": "SHA256SUMS.txt", "size": 174},
        ],
    }
    monkeypatch.setattr(
        release.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(broken_payload), stderr=""),
    )
    errs = release.verify_release_assets("v0.8.0", expected_prev_tag="v0.7.0")
    assert any("dmhost-signed.hap" in e for e in errs)
    assert any("nx2ohos-Studio-windows-x64.zip" in e for e in errs)
    assert any("v0.6.1...v0.8.0" in e for e in errs)


def test_check_previous_tag_ancestor_raises_when_not_ancestor(monkeypatch):
    monkeypatch.setattr(
        release.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr=""),
    )
    with pytest.raises(RuntimeError, match="NOT an ancestor"):
        release.check_previous_tag_ancestor("v0.7.0")
