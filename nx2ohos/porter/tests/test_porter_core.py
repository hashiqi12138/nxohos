"""Unit tests and negative controls for porter.config, paths, profiles, datapack, and fpslocker."""

from __future__ import annotations

import json
import types
from pathlib import Path

import pytest

from porter import config, datapack, fpslocker, paths, profiles
from porter.upstream import BuildError


def test_config_roundtrip_and_unknown_key(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(config, "user_dir", lambda: tmp_path)
    empty = config.load()
    assert set(empty.keys()) == set(config.KEYS.keys())
    assert all(v == "" for v in empty.values())

    config.set_value("keys", "/tmp/prod.keys")
    assert config.load()["keys"] == "/tmp/prod.keys"

    with pytest.raises(KeyError, match="unknown setting"):
        config.set_value("nonexistent_key", "1")


def test_paths_constants():
    assert paths.NXNATIVE.is_dir()
    assert paths.DM.is_dir()
    assert (paths.DM / "games").is_dir()


def test_profiles_lookup_and_entries():
    g, p = profiles.by_title(0x01007EF00011E000)
    assert g is not None and g.id == "01007EF00011E000"
    assert profiles.by_title(0) == (None, None)

    e = profiles.entry(g, None)
    assert e.ported is False and e.status == "not ported"
    assert e.as_dict()["id"] == "01007EF00011E000"

    all_rows = profiles.all_entries(ported_only=False)
    assert len(all_rows) >= 400


def test_datapack_build_and_ohos_relative_path_negative_control(tmp_path: Path):
    patched = tmp_path / "mods_src"
    romfs = tmp_path / "romfs_src"
    aoc = tmp_path / "aoc_src" / "1"
    patched.mkdir()
    romfs.mkdir()
    aoc.mkdir(parents=True)
    (patched / "main.patched.bin").write_bytes(b"MOD")
    (romfs / "data.bin").write_bytes(b"ROM")
    (aoc / "dlc.bin").write_bytes(b"DLC")
    shaders = tmp_path / "shaders.dmsv"
    shaders.write_bytes(b"DMSV")
    extra = tmp_path / "fpslock.tsv"
    extra.write_text("row\n", encoding="utf-8")

    prof = types.SimpleNamespace(
        id="01007EF00011E000",
        name="BOTW",
        package="org.nx2a.botw",
        env=["DM_AUDIO=1"],
        settings={"fps": "60"},
        requires=[],
    )
    dst = tmp_path / "pack"
    man = datapack.build(
        dst,
        profile=prof,
        version="v1114112",
        display="1.9.0",
        patched=patched,
        romfs=romfs,
        shaders=shaders,
        aoc=tmp_path / "aoc_src",
        language="zh-Hans",
        env=["DM_EXTRA=extra.bin"],
        settings={"touch": "0"},
        files={"fpslock.tsv": extra},
        dev_root="",
        name_zh="塞尔达传说：旷野之息",
    )
    assert man["name_zh"] == "塞尔达传说：旷野之息"
    assert man["dlc"] == [1]
    assert (dst / "env.txt").is_file()
    assert "DM_AOC_DIR=aoc\n" in (dst / "env.txt").read_text(encoding="utf-8")
    assert datapack.read_manifest(dst)["version"] == "v1114112"
    assert datapack.read_manifest(tmp_path / "missing") is None

    # Negative control: OHOS pack (dev_root='') MUST refuse absolute paths in env.txt!
    with pytest.raises(BuildError, match="absolute path"):
        datapack.build(
            tmp_path / "pack_bad",
            profile=prof,
            version="v1",
            display="1.0",
            patched=patched,
            romfs=romfs,
            shaders=shaders,
            env=["DM_SHARED_FONT_EXT=/data/local/tmp/font.ttf"],
            dev_root="",
        )


def test_fpslocker_evaluate_values_and_negative_controls(tmp_path: Path):
    assert "01007EF00011E000/CD57B23FA4BBAD65.yaml" in fpslocker.url("01007ef00011e000", "cd57b23fa4bbad65803d")
    assert fpslocker.evaluate("FPS_TARGET", 60) == 60
    assert pytest.approx(fpslocker.evaluate("TruncDec(1000 / FPS_TARGET, 2)", 60)) == 16.66
    assert fpslocker.evaluate("2^3", 30) == 8
    assert fpslocker.values(["FPS_TARGET", 30], "uint32", 60, True) == [60, 30]
    assert fpslocker.fmt([60, 30], "uint32") == "60,30"

    # Negative controls: bool, unknown func, syntax error, overflow, invalid NSO
    with pytest.raises(fpslocker.Refused):
        fpslocker.evaluate(True, 60)
    with pytest.raises(fpslocker.Refused):
        fpslocker.evaluate("__import__('os')", 60)
    with pytest.raises(fpslocker.Refused):
        fpslocker.evaluate("1 + * 2", 60)
    with pytest.raises(fpslocker.Refused):
        fpslocker.values([999], "uint8", 60, False)
    with pytest.raises(fpslocker.Refused):
        fpslocker.chain(["MAIN"], "addr")

    bad_nso = tmp_path / "bad.nso"
    bad_nso.write_bytes(b"NOPE")
    with pytest.raises(fpslocker.Refused, match="not an NSO"):
        fpslocker.nso_image(bad_nso)
