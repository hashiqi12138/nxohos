"""Unit tests and negative controls for porter.platform_ohos, toolchain, and cli."""

from __future__ import annotations

import json
import subprocess
import types
from pathlib import Path

import pytest

from porter import cli, platform_ohos, toolchain
from porter.upstream import BuildError


def _make_fake_port(tmp_path: Path):
    aw = tmp_path / "work"
    logs = tmp_path / "logs"
    out = tmp_path / "out"
    data = tmp_path / "data"
    for d in (aw, logs, out, data):
        d.mkdir(parents=True, exist_ok=True)
    return types.SimpleNamespace(
        aw=aw,
        logs=logs,
        env={"PYTHONUTF8": "1"},
        o=types.SimpleNamespace(debug=False, jobs=4, out=out, touch=False, device="1.2.3.4:5555"),
        g=types.SimpleNamespace(id="01007EF00011E000"),
        hap_stem="botw",
        data_path=data,
        package="org.nx2a.botw",
        result={},
    )


def test_platform_ohos_stages_and_runtime_host_contract(tmp_path: Path, monkeypatch):
    """Negative control contract: platform_ohos.host MUST build runtime library (--lib without --game)."""
    names = [s.name for s in platform_ohos.STAGES]
    assert names == ["rewrite", "shaders", "host", "datapack", "hap", "install"]

    port = _make_fake_port(tmp_path)
    seen_cmds = []

    def fake_run(cmd, log_path, env=None):
        seen_cmds.append(cmd)
        out_dir = Path(cmd[cmd.index("--out") + 1])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "libdmhost.so").write_bytes(b"\x7fELF")

    monkeypatch.setattr(platform_ohos.nsp, "run", fake_run)
    platform_ohos.host(port)
    assert port.so.is_file()
    cmd = seen_cmds[0]
    assert "--lib" in cmd and "--release" in cmd
    assert "--game" not in cmd, "platform_ohos.host must NEVER bake a single game profile into the shipped HAP!"


def test_platform_ohos_hap_ships_external_nxpk_not_split_data(tmp_path: Path, monkeypatch):
    """Negative control contract: platform_ohos.hap MUST pack .nxpk externally and NEVER pass --data to mkhap."""
    port = _make_fake_port(tmp_path)
    port.so = tmp_path / "libdmhost.so"
    port.so.write_bytes(b"\x7fELF")
    cmds = []

    def fake_run(cmd, log_path, env=None):
        cmds.append(cmd)
        if "pack_game.py" in cmd[1]:
            Path(cmd[cmd.index("--out") + 1]).write_bytes(b"NXPK")
        elif "mkhap.py" in cmd[1]:
            out_dir = Path(cmd[cmd.index("--out") + 1])
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "dmhost-signed.hap").write_bytes(b"PK\x03\x04")

    monkeypatch.setattr(platform_ohos.nsp, "run", fake_run)
    platform_ohos.hap(port)
    assert port.nxpk_path.is_file()
    assert port.hap_path.is_file()
    mkhap_cmd = [c for c in cmds if "mkhap.py" in c[1]][0]
    assert "--data" not in mkhap_cmd


def test_platform_ohos_install_single_hap_and_no_device(tmp_path: Path, monkeypatch):
    port = _make_fake_port(tmp_path)
    port.hap_path = tmp_path / "botw.hap"
    port.hap_path.write_bytes(b"PK")
    port.nxpk_path = tmp_path / "botw.nxpk"
    port.nxpk_path.write_bytes(b"NXPK")

    hdc_bin = tmp_path / "hdc.exe"
    hdc_bin.write_bytes(b"")
    monkeypatch.setattr(platform_ohos, "find_hdc", lambda: hdc_bin)

    class P:
        def __init__(self, rc=0, out="install success"):
            self.returncode = rc
            self.stdout = out
            self.stderr = ""

    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: P(0, "1.2.3.4:5555\nsuccess"))
    platform_ohos.install(port)

    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: P(0, "[Empty]"))
    with pytest.raises(BuildError, match="no device on hdc"):
        platform_ohos.install(port)


def test_toolchain_sdk_discovery_and_dotnet_parse(tmp_path: Path, monkeypatch):
    sdk = tmp_path / "sdk"
    clang = sdk / "native" / "llvm" / "bin" / "clang"
    clang.parent.mkdir(parents=True)
    clang.write_bytes(b"")
    assert toolchain._has_clang(sdk) is True
    assert toolchain.find_ohos_sdk({"sdk": str(sdk)}) == sdk

    class P:
        stdout = "10.0.100 [/usr/share/dotnet/sdk]\n"
        returncode = 0

    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: P())
    assert toolchain.dotnet_sdks("dotnet") == {"10.0.100": "/usr/share/dotnet/sdk"}


def test_cli_doctor_and_profiles_json(monkeypatch, capsys):
    monkeypatch.setattr(
        toolchain,
        "checks",
        lambda keys=None: [toolchain.Check(name="python", ok=True, detail="3.13")],
    )
    assert cli.main(["doctor", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["ok"] is True

    assert cli.main(["profiles", "--all", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) >= 400


def test_find_host_clang_env_override(tmp_path: Path, monkeypatch):
    fake_clang = tmp_path / "clang.exe"
    fake_clang.write_bytes(b"MZ")
    monkeypatch.setenv("DM_HOST_CLANG", str(fake_clang))
    assert toolchain.find_host_clang() == fake_clang


def test_win_arm32_xlate_ascii_temp_and_missing_clang(tmp_path: Path, monkeypatch):
    import sys
    if sys.platform != "win32":
        pytest.skip("Windows-only arm32_xlate shim")
    from porter.upstream import nsp

    repo = tmp_path / "中文仓库"
    (repo / "dm" / "tools").mkdir(parents=True)
    (repo / "dm" / "host").mkdir(parents=True)
    (repo / "dm" / "tools" / "arm32_xlate.c").write_text("int main(void){return 0;}\n", encoding="utf-8")
    (repo / "dm" / "host" / "arm32.h").write_text("#pragma once\n", encoding="utf-8")
    dst = tmp_path / "马力欧赛车8豪华版" / "port"
    logs = tmp_path / "马力欧赛车8豪华版" / "logs"

    # Negative control: missing clang raises actionable BuildError.
    monkeypatch.setattr(toolchain, "find_host_clang", lambda cfg=None: None)
    with pytest.raises(BuildError, match="DM_HOST_CLANG"):
        nsp.ensure_arm32_xlate(repo, dst, logs)

    # Positive control: compiles in pure ASCII temp dir and copies into Chinese dst path.
    fake_clang = tmp_path / "clang.exe"
    fake_clang.write_bytes(b"MZ")
    monkeypatch.setattr(toolchain, "find_host_clang", lambda cfg=None: fake_clang)
    calls = []

    def fake_run(cmd, log_path, env=None):
        calls.append(cmd)
        out_path = Path(cmd[cmd.index("-o") + 1])
        src_path = Path(cmd[-3])
        assert str(out_path).isascii(), f"output path must be ASCII: {out_path}"
        assert str(src_path).isascii(), f"source path must be ASCII: {src_path}"
        out_path.write_bytes(b"MZ_FAKE_XLATE")

    monkeypatch.setattr(nsp, "run", fake_run)
    exe = nsp.ensure_arm32_xlate(repo, dst, logs)
    assert exe == dst / "arm32_xlate"
    assert exe.read_bytes() == b"MZ_FAKE_XLATE"
    assert len(calls) == 1

    # Cache hit on second call.
    exe2 = nsp.ensure_arm32_xlate(repo, dst, logs)
    assert exe2 == exe
    assert len(calls) == 1


def test_pipeline_rewrite_appends_clang_to_path(tmp_path: Path, monkeypatch):
    import os
    import sys
    if sys.platform != "win32":
        pytest.skip("Windows-only PATH append test")
    from porter import pipeline

    fake_clang = tmp_path / "mingw64" / "bin" / "clang.exe"
    fake_clang.parent.mkdir(parents=True)
    fake_clang.write_bytes(b"MZ")
    monkeypatch.setattr(toolchain, "find_host_clang", lambda cfg=None: fake_clang)

    captured_env = {}

    def fake_rewrite(py, repo, exe_dir, out, env, logs, g, provisional=False):
        captured_env.update(env)
        return g

    monkeypatch.setattr(pipeline.nsp, "rewrite", fake_rewrite)
    fake_port = types.SimpleNamespace(
        aw=tmp_path / "aw",
        pkg_ver="v0",
        game=tmp_path / "game",
        logs=tmp_path / "logs",
        env={"PATH": r"C:\Python313"},
        g=types.SimpleNamespace(),
        provisional=False,
        derived=False,
    )
    pipeline.Port.rewrite(fake_port)
    parts = captured_env["PATH"].split(os.pathsep)
    assert parts[0] == r"C:\Python313"
    assert parts[-1] == str(fake_clang.parent)


def test_scan_nxpk_library_reads_embedded_icon_jpg(tmp_path: Path):
    import io
    import tarfile
    from porter import gui

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w") as tf:
        meta = json.dumps({"name": "Mario Kart 8 Deluxe", "name_zh": "马力欧赛车8 豪华版"}).encode("utf-8")
        ti = tarfile.TarInfo("nx2a-data.json")
        ti.size = len(meta)
        tf.addfile(ti, io.BytesIO(meta))
        fake_jpg = b"\xff\xd8\xff\xe0FAKE_JPEG_DATA\xff\xd9"
        ti2 = tarfile.TarInfo("icon.jpg")
        ti2.size = len(fake_jpg)
        tf.addfile(ti2, io.BytesIO(fake_jpg))

    hdr = b"NXPK" + (1).to_bytes(4, "little") + b"0100152000022000" + b"\x00" * 56
    nxpk = tmp_path / "MarioKart8Deluxe.nxpk"
    nxpk.write_bytes(hdr + tar_buf.getvalue())

    items = gui.scan_nxpk_library(tmp_path)
    assert len(items) == 1
    assert items[0]["name"] == "马力欧赛车8 豪华版"
    assert items[0]["icon_bytes"] == fake_jpg
