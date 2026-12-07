"""Unit tests and negative controls for scripts/shader_loop.py (100% statement coverage)."""

from __future__ import annotations

import hashlib
import json
import struct
from pathlib import Path

import nxctl
import shader_loop


def _make_dmsc(directory: Path, ctl: bytes = b"CTL1234", code: bytes = b"CODE5678") -> tuple[Path, str]:
    key = hashlib.sha256(ctl + code).hexdigest()[:16]
    p = directory / f"{key}.bin"
    p.write_bytes(b"DMSC" + struct.pack("<II", len(ctl), len(code)) + ctl + code)
    return p, key


def test_extract_missing_from_log():
    log = (
        "[dm] [vk] [RED] shader 0123456789abcdef (stage 1) is not in the bundle\n"
        "[dm] [vk] [RED] shader 0123456789abcdef is not in the bundle: saved to /x/0123456789abcdef.bin, the next port translates it\n"
        "[dm] [vk] [RED] shader fedcba9876543210 is not in the bundle: captured in /x/fedcba9876543210.bin by an earlier run\n"
        "[dm] [vk] shader coverage: 98 of 100 requested programs in the bundle (98.0%), 2 missing\n"
    )
    res = shader_loop.extract_missing_from_log(log)
    assert res["missing_count"] == 2
    assert res["missing_keys"] == ["0123456789abcdef", "fedcba9876543210"]
    assert res["captured_keys"] == ["0123456789abcdef", "fedcba9876543210"]


def test_validate_dmsc_pass_and_negative_controls(tmp_path: Path):
    good, key = _make_dmsc(tmp_path)
    r = shader_loop.validate_dmsc(good)
    assert r["ok"] is True and r["key"] == key

    # Non-hex name
    bad_name = tmp_path / "nothex.bin"
    bad_name.write_bytes(b"DMSC")
    assert shader_loop.validate_dmsc(bad_name)["ok"] is False

    # Missing file
    assert shader_loop.validate_dmsc(tmp_path / "0123456789abcdef.bin")["ok"] is False

    # Bad magic
    bad_magic = tmp_path / "1111111111111111.bin"
    bad_magic.write_bytes(b"NOPE00000000")
    assert shader_loop.validate_dmsc(bad_magic)["ok"] is False

    # Size mismatch (truncated capture)
    trunc = tmp_path / "2222222222222222.bin"
    trunc.write_bytes(b"DMSC" + struct.pack("<II", 10, 10) + b"short")
    assert "size mismatch" in shader_loop.validate_dmsc(trunc)["reason"]

    # SHA-256 mismatch
    wrong_hash = tmp_path / "3333333333333333.bin"
    wrong_hash.write_bytes(b"DMSC" + struct.pack("<II", 2, 2) + b"ABCD")
    assert "SHA-256" in shader_loop.validate_dmsc(wrong_hash)["reason"]


def test_pull_and_incremental_apply(tmp_path: Path):
    src_dir = tmp_path / "remote"
    src_dir.mkdir()
    good, key = _make_dmsc(src_dir)
    bad = src_dir / "4444444444444444.bin"
    bad.write_bytes(b"BAD")

    class FakeDev:
        target = "1.2.3.4:5555"

        def shell(self, cmd, timeout=60):
            return f"{good.name}\n{bad.name}\nreadme.txt\n"

        def run(self, *args, timeout=60):
            # file recv <remote> <local>
            name = Path(args[2]).name
            Path(args[3]).write_bytes((src_dir / name).read_bytes())

    pulled = shader_loop.pull_captured_shaders(FakeDev(), "01007EF00011E000", tmp_path / "local")
    assert pulled["found"] == 2
    assert len(pulled["valid"]) == 1 and len(pulled["invalid"]) == 1

    cmds = shader_loop.build_incremental_commands("01007EF00011E000", tmp_path / "local", pkg_dir=tmp_path / "pkg")
    assert len(cmds) == 2

    class P:
        def __init__(self, rc):
            self.returncode = rc
            self.stdout = "ok"
            self.stderr = ""

    assert all(r["returncode"] == 0 for r in shader_loop.apply_incremental(cmds, runner=lambda *a, **kw: P(0)))
    # Stop on first failure
    fail_res = shader_loop.apply_incremental(cmds, runner=lambda *a, **kw: P(1))
    assert len(fail_res) == 1 and fail_res[0]["returncode"] == 1


def test_cli_inspect_and_pull(tmp_path: Path, monkeypatch, capsys):
    # Inspect log
    log_p = tmp_path / "run.log"
    log_p.write_text(
        "[RED] shader 0123456789abcdef is not in the bundle\n"
        "shader coverage: 9 of 10 requested programs in the bundle (90.0%), 1 missing\n",
        encoding="utf-8",
    )
    assert shader_loop.main(["inspect", str(log_p)]) == 1
    assert shader_loop.main(["inspect", str(log_p), "--json"]) == 1

    # Inspect verify JSON pointing to log file
    rep_with_log = tmp_path / "rep1.json"
    rep_with_log.write_text(json.dumps({"evidence": {"log": {"path": str(log_p)}}}), encoding="utf-8")
    assert shader_loop.main(["inspect", str(rep_with_log)]) == 1

    # Inspect verify JSON without log file on disk (fallback to readings.shader_coverage + red)
    rep_nolog = tmp_path / "rep2.json"
    rep_nolog.write_text(json.dumps({
        "red": [],
        "readings": {"shader_coverage": {"in_bundle": 10, "requested": 10, "percent": 100.0, "missing": 0}},
    }), encoding="utf-8")
    assert shader_loop.main(["inspect", str(rep_nolog)]) == 0

    # Invalid JSON / missing file
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{broken", encoding="utf-8")
    assert shader_loop.main(["inspect", str(bad_json)]) == 2

    # Pull CLI: unreachable, unknown title, ok, --apply without --pkg, --apply with --pkg, --json
    class FakeDev:
        target = "1.2.3.4:5555"

        def __init__(self, conn=True, games="01007EF00011E000\n"):
            self._conn = conn
            self._games = games

        def connect(self):
            return self._conn

        def shell(self, cmd, timeout=60):
            return self._games if cmd.startswith("ls -1 ") else ""

    monkeypatch.setattr(nxctl, "Device", lambda target=None: FakeDev(conn=False))
    assert shader_loop.main(["pull", "BOTW"]) == nxctl.EXIT_UNREACHABLE

    monkeypatch.setattr(nxctl, "Device", lambda target=None: FakeDev(games=""))
    assert shader_loop.main(["pull", "BOTW"]) == nxctl.EXIT_FAIL

    monkeypatch.setattr(nxctl, "Device", lambda target=None: FakeDev())
    monkeypatch.setattr(
        shader_loop,
        "pull_captured_shaders",
        lambda dev, tid, out_dir: {"title": tid, "remote_dir": "/r", "local_dir": str(out_dir), "found": 0, "valid": [], "invalid": []},
    )
    assert shader_loop.main(["pull", "01007EF00011E000", "--out", str(tmp_path / "out")]) == 0
    assert shader_loop.main(["pull", "01007EF00011E000", "--out", str(tmp_path / "out"), "--apply"]) == 2

    monkeypatch.setattr(shader_loop, "apply_incremental", lambda cmds: [{"step": "translate_shaders", "returncode": 0, "tail": "ok"}])
    capsys.readouterr()
    assert shader_loop.main(["pull", "01007EF00011E000", "--out", str(tmp_path / "out"), "--pkg", str(tmp_path), "--apply", "--json"]) == 0
    assert "applied" in json.loads(capsys.readouterr().out)
