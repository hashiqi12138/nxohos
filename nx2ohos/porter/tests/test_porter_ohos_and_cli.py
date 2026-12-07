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
