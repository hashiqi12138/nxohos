"""Tests for survey_game's extraction and diff.

No game files are available here (they live outside the repository), so the fixtures are synthetic
modules with the string shapes the real ones carry. The point of each case is the decision the tool
makes, not the bytes: what counts as a service name, what counts as answered, and what it refuses
to claim.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import survey_game


def test_service_names_are_found_in_module_bytes(tmp_path):
    mod = tmp_path / "main.nso"
    # The shapes Horizon code carries: a plain name, a :u0 port, a :gc suffix.
    mod.write_bytes(b"\x00\x01fsp-srv\x00\x00hid\x00nvdrv:gc\x00acc:u0\x00")
    names = survey_game.module_strings(mod)
    assert "fsp-srv" in names
    assert "nvdrv:gc" in names
    assert "acc:u0" in names


def test_ordinary_words_are_not_reported_as_services(tmp_path):
    # A survey that calls every short lowercase word a service is useless: the missing list fills with
    # noise and nobody reads it.
    mod = tmp_path / "main.nso"
    mod.write_bytes(b"\x00the\x00and\x00for\x00result\x00buffer\x00")
    names = survey_game.module_strings(mod)
    for word in ("the", "and", "for"):
        assert word not in names


def test_host_services_come_from_the_source():
    have = survey_game.host_services()
    # Names this port demonstrably answers (they appear in hle_*.c); if extraction breaks, this fails
    # rather than the survey quietly reporting everything as missing.
    assert have, "no service names extracted from dm/host/*.c"
    assert any("-srv" in s or s in ("hid", "acc:u0", "nvdrv:gc") for s in have), sorted(have)[:10]


def test_a_name_the_host_mentions_is_answered():
    # Pick a host name that the module side will also recognise, so the case tests the diff rather
    # than the extraction rules (which the cases above cover).
    have = [s for s in survey_game.host_services()
            if survey_game.SERVICE_HINT.search(s) or s.split(":")[0] in survey_game.KNOWN_BARE]
    assert have, "no service-shaped names in the host"
    sample = sorted(have)[0]
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        p = Path(d)
        (p / "m.nso").write_bytes(("\x00%s\x00" % sample).encode())
        r = survey_game.survey(d)
    assert any(sample in a for a in r["answered"]), (sample, r["answered"][:5], r["missing"][:5])


def test_a_made_up_service_is_missing():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        p = Path(d)
        (p / "m.nso").write_bytes(b"\x00zzq-nonexistent-srv\x00")
        r = survey_game.survey(d)
    assert "zzq-nonexistent-srv" in r["missing"]


def test_a_port_name_whose_stem_is_answered_counts_as_answered():
    # "acc:u1" when the host answers "acc:u0" is not a gap worth reporting: the stem is what the
    # dispatch matches. Marked so a reader can tell it apart from an exact hit.
    have = survey_game.host_services()
    stem = next((s for s in sorted(have) if s.endswith(":u0")), None)
    if not stem:
        pytest.skip("the host has no :u0 port to derive a case from")
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        p = Path(d)
        (p / "m.nso").write_bytes(("\x00%s:u1\x00" % stem.split(":")[0]).encode())
        r = survey_game.survey(d)
    assert any("stem answered" in a for a in r["answered"]), r["answered"]


def test_an_empty_folder_surveys_to_nothing_without_error():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        r = survey_game.survey(d)
    assert r["modules"] == 0 and r["services_wanted"] == 0
    assert r["missing"] == [] and r["answered"] == []


def test_an_unknown_title_id_is_refused_with_a_message():
    with pytest.raises(SystemExit) as e:
        survey_game.survey("0000000000000000")
    assert "no profile" in str(e.value)


# ── NVN entry points ───────────────────────────────────────────────────────────────────────────

def _nvn_dir(tmp_path, names, *sources):
    d = tmp_path / "nvn"
    d.mkdir()
    (d / "names.txt").write_text("\n".join(names) + "\n", encoding="utf-8")
    for i, src in enumerate(sources):
        (d / f"s{i}.c").write_text(src, encoding="utf-8")
    return d


def test_host_nvn_set_comes_from_the_definitions(tmp_path):
    # A real definition registers with NVN(...), an empty one is named in g_nops. Both are answered.
    d = _nvn_dir(tmp_path, ["nvnFoo", "nvnBar", "nvnBaz"], """
NVN(nvnFoo, void, int a) { (void)a; }
NVN_NOPROTO(nvnBar, int, int a) { (void)a; return 0; }
static const char *const g_nops[] = { "nvnBaz" };
""")
    assert survey_game.host_nvn_implemented(d) == {"nvnFoo", "nvnBar", "nvnBaz"}


def test_module_nvn_names_keep_only_real_entry_points(tmp_path):
    d = _nvn_dir(tmp_path, ["nvnFoo", "nvnBar"])
    mod = tmp_path / "main.nso"
    mod.write_bytes(b"\x00nvnFoo\x00nvnNotAnEntryPoint\x00nvnBar\x00")
    assert survey_game.module_nvn_names(mod, survey_game.nvn_universe(d)) == {"nvnFoo", "nvnBar"}


def test_nvn_survey_reports_the_entry_points_the_host_lacks(tmp_path, monkeypatch):
    d = _nvn_dir(tmp_path, ["nvnFoo", "nvnBar", "nvnNeverUsed"],
                 "NVN(nvnFoo, void, int a) { (void)a; }\n")
    monkeypatch.setattr(survey_game, "NVN_DIR", d)
    monkeypatch.setattr(survey_game, "NVN_NAMES", d / "names.txt")
    mod = tmp_path / "main.nso"
    mod.write_bytes(b"\x00nvnFoo\x00nvnBar\x00")
    r = survey_game.nvn_survey([mod])
    assert (r["universe"], r["wanted"], r["implemented"]) == (3, 2, 1)
    assert r["missing"] == ["nvnBar"]                  # nvnNeverUsed is not asked for here


def test_the_real_tree_defines_most_of_the_nvn_surface():
    # Anchors the extraction to the repository: if the macros or names.txt move, this fails rather
    # than the survey quietly reporting every call as missing.
    universe = survey_game.nvn_universe()
    have = survey_game.host_nvn_implemented()
    assert len(universe) > 500
    assert "nvnDeviceInitialize" in have
    assert len(have) > 300


# ── the coarse edges: missing files, profiles, and the command's own output ─────────────────────

def test_a_module_that_cannot_be_read_contributes_nothing(tmp_path):
    assert survey_game.module_strings(tmp_path / "gone.nso") == set()


def test_a_title_id_is_found_as_its_profile_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(survey_game, "GAMES", tmp_path)
    prof = tmp_path / "01002B30028F6000"
    prof.mkdir()
    (prof / "main.nso").write_bytes(b"hid")
    (prof / "readme.txt").write_text("not a module", encoding="utf-8")
    files, label = survey_game.modules_for("01002b30028f6000")
    assert label == "01002B30028F6000"
    assert [f.name for f in files] == ["main.nso"]


def test_missing_nvn_tables_and_modules_are_empty_not_errors(tmp_path):
    assert survey_game.nvn_universe(tmp_path / "nowhere") == set()
    assert survey_game.module_nvn_names(tmp_path / "gone.nso") == set()


def test_a_module_with_no_service_names_is_left_out_of_the_per_module_list(tmp_path):
    (tmp_path / "empty.nso").write_bytes(b"the and for result buffer")
    (tmp_path / "real.nso").write_bytes(b"hid")
    r = survey_game.survey(str(tmp_path))
    assert "empty.nso" not in r["per_module"]
    assert "real.nso" in r["per_module"]


def test_a_port_whose_stem_the_host_answers_is_marked_as_such(tmp_path, monkeypatch):
    monkeypatch.setattr(survey_game, "host_services", lambda: {"acc"})
    (tmp_path / "m.nso").write_bytes(b"acc:u1")
    r = survey_game.survey(str(tmp_path))
    assert "acc:u1 (stem answered)" in r["answered"]


def test_the_command_prints_a_summary_and_json(tmp_path, capsys):
    (tmp_path / "m.nso").write_bytes(b"hid")
    assert survey_game.main([str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "module(s)" in out and "NVN:" in out and "starting point" not in out
    assert survey_game.main([str(tmp_path), "--json"]) == 0
    import json
    data = json.loads(capsys.readouterr().out)
    assert data["target"].endswith(tmp_path.name)


def test_the_command_truncates_long_missing_lists_unless_all_is_given(tmp_path, capsys):
    names = [f"zzqq-{i:02d}-srv" for i in range(45)]
    universe = survey_game.nvn_universe()
    implemented = survey_game.host_nvn_implemented()
    nvn_missing = sorted(universe - implemented)[:45]
    (tmp_path / "m.nso").write_bytes(b"\x00".join(
        [n.encode() for n in names] + [n.encode() for n in nvn_missing]))
    assert survey_game.main([str(tmp_path)]) == 0
    short = capsys.readouterr().out
    assert "more (--all)" in short
    assert survey_game.main([str(tmp_path), "--all"]) == 0
    full = capsys.readouterr().out
    assert "more (--all)" not in full
    assert names[-1] in full and nvn_missing[-1] in full


def test_the_script_entry_point_surveys_a_folder(tmp_path, monkeypatch):
    import runpy
    (tmp_path / "m.nso").write_bytes(b"hid")
    monkeypatch.setattr(sys, "argv", ["survey_game.py", str(tmp_path)])
    with pytest.raises(SystemExit) as e:
        runpy.run_path(str(Path(survey_game.__file__)), run_name="__main__")
    assert e.value.code == 0


def test_classify_nvn_missing_and_host_service_commands(tmp_path):
    tiers = survey_game.classify_nvn_missing([
        "nvnCommandBufferDrawArrays",
        "nvnDlssParametersSetOverlayFullScreen",
        "nvnTextureGetWidth",
    ])
    assert tiers == {
        "P0": ["nvnCommandBufferDrawArrays"],
        "P1": ["nvnTextureGetWidth"],
        "P2": ["nvnDlssParametersSetOverlayFullScreen"],
    }
    (tmp_path / "hle_demo.c").write_text("switch (cmd) { case 1: break; case 200000: break; } if (cmd == 42) {}\n", encoding="utf-8")
    cmds = survey_game.host_service_commands(tmp_path)
    assert cmds == {"hle_demo": [1, 42]}


def test_sdk_symbol_survey_and_truncation(tmp_path, capsys):
    host_dir = tmp_path / "host"
    host_dir.mkdir()
    (host_dir / "hle_acc.c").write_text('HLE_FORCE("_ZN2nn7account10InitializeEv", "init", void, f, void) {}\n', encoding="utf-8")
    assert "_ZN2nn7account10InitializeEv" in survey_game.host_hle_symbols(host_dir)

    mod_dir = tmp_path / "exefs"
    mod_dir.mkdir()
    missing_syms = [f"_ZN2nn3hid10MissingFn{i:02d}Ev".encode() for i in range(45)]
    (mod_dir / "main.nso").write_bytes(b"\x00_ZN2nn7account10InitializeEv\x00" + b"\x00".join(missing_syms))
    res = survey_game.sdk_survey([mod_dir / "main.nso"], host_dir=host_dir)
    assert res["wanted"] == 46
    assert "_ZN2nn7account10InitializeEv" not in res["missing"]
    assert len(res["missing"]) == 45

    # Missing file returns empty set
    assert survey_game.module_sdk_symbols(tmp_path / "missing.nso") == set()

    # CLI truncation vs --all for SDK symbols
    (mod_dir / "sdk_only.nso").write_bytes(b"\x00".join(missing_syms))
    assert survey_game.main([str(mod_dir)]) == 0
    out_short = capsys.readouterr().out
    assert "SDK (nn::*):" in out_short and "more (--all)" in out_short
    assert survey_game.main([str(mod_dir), "--all"]) == 0
    out_all = capsys.readouterr().out
    assert missing_syms[-1].decode() in out_all


