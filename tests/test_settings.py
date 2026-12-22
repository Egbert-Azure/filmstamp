import json
from pathlib import Path

import pytest

import filmstamp as fs

EXAMPLE = Path(__file__).resolve().parent / "fixtures" / "roll-profile.toml"


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "roll-profile.toml"
    p.write_text(EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
    return p


def _set(path, section, key, **values):
    return fs.main(["settings-set", section, key, json.dumps(values), "--profile", str(path)])


def _remove(path, section, key):
    return fs.main(["settings-remove", section, key, "--profile", str(path)])


def _changed_lines(before: str, after: str) -> list[str]:
    old = before.splitlines()
    return [line for line in after.splitlines() if line not in old]


def test_settings_lists_every_section(path, capsys):
    assert fs.main(["settings", "--profile", str(path)]) == 0
    data = json.loads(capsys.readouterr().out)
    assert set(data) == {"general", "camera", "lens", "film", "filter"}
    ikonta = next(c for c in data["camera"] if c["key"] == "zeiss ikon ikonta")
    assert ikonta["fixed_lens"] == "true" and ikonta["default_lens"] == "tessar-105"


def test_changing_one_value_keeps_comments_and_every_other_line(path):
    before = path.read_text(encoding="utf-8")
    assert _set(path, "camera", "pentacon", body_serial="555") == 0
    after = path.read_text(encoding="utf-8")
    assert len(_changed_lines(before, after)) == 1 and '"555"' in _changed_lines(before, after)[0]
    assert len(after.splitlines()) == len(before.splitlines())
    assert path.with_name(path.name + ".bak").read_text(encoding="utf-8") == before


def test_general_and_typed_values(path):
    assert _set(path, "general", "", artist="New Name", timezone="Europe/Berlin") == 0
    assert _set(path, "camera", "pentacon", expected_frames="12", body_serial="") == 0
    profile = fs.load_profile(path)
    assert profile["identity"]["artist"] == "New Name" and profile["time"]["timezone"] == "Europe/Berlin"
    assert profile["cameras"]["pentacon"]["expected_frames"] == 12
    assert "body_serial" not in profile["cameras"]["pentacon"]


@pytest.mark.parametrize("section,key,values,table", [
    ("lens", "Novar 45", {"model": "Novar 45mm", "focal_length_mm": "45"}, "lenses"),
    ("camera", "Contina", {"make": "Zeiss Ikon", "model": "Contina", "film_format": "35mm"}, "cameras"),
    ("film", "Fomapan", {"name": "Fomapan 100", "type": "bw"}, "film_stocks"),
    ("filter", "orange", {"name": "orange filter"}, "filters"),
])
def test_add_and_remove_an_entry(path, section, key, values, table):
    assert _set(path, section, key, **values) == 0
    assert key.lower() in fs.load_profile(path)[table]
    assert _remove(path, section, key.lower()) == 0
    assert key.lower() not in fs.load_profile(path)[table]


@pytest.mark.parametrize("action", [
    lambda p: _remove(p, "lens", "tessar-105"),          # a camera uses it
    lambda p: _remove(p, "lens", "biometar-80"),         # other spellings point to it
    lambda p: _set(p, "camera", "pentacon", model=""),
    lambda p: _set(p, "camera", "pentacon", default_lens="nothing"),
    lambda p: _set(p, "camera", "pentacon", film_format="4x5"),
    lambda p: _set(p, "camera", "pentacon", expected_frames="many"),
    lambda p: _set(p, "general", "", timezone="Mars/Base"),
    lambda p: _set(p, "camera", "pentacon", colour="red"),
    lambda p: _remove(p, "film", "nothing"),
])
def test_a_refused_change_leaves_the_file_alone(path, action):
    before = path.read_bytes()
    assert action(path) == 1
    assert path.read_bytes() == before


def test_a_36_frame_roll_lays_out_in_strips_of_six():
    per_strip = fs.FRAMES_PER_STRIP["35mm"]
    pages = fs.sheet_pages(fs.sheet_strips(36, per_strip))
    assert per_strip == 6 and len(pages) == 1
    assert sorted(n for row in pages[0] for n in row if n) == list(range(1, 37))
