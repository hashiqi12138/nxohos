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
