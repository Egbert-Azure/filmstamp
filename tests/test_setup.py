from pathlib import Path

import pytest

import filmstamp as fs


def _setup(tmp_path: Path) -> Path:
    profile = tmp_path / "config" / "roll-profile.toml"
    assert fs.main(["setup", "--profile", str(profile), "--photos", str(tmp_path / 'Pho"tos'),
                    "--downloads", str(tmp_path / "Downloads"), "--artist", "Jane Doe",
                    "--copyright", "© 2026 Jane Doe"]) == 0
    return profile


def _camera(profile, name="Zeiss Ikon Contina ", *extra):
    return fs.main(["add-camera", name, "--profile", str(profile), "--make", "Zeiss Ikon",
                    "--model", "Contina", "--film-format", "6x6", *extra])


def test_setup_creates_a_valid_file_and_never_replaces_one(tmp_path):
    path = _setup(tmp_path)
    profile = fs.load_profile(path)
    assert fs.validate_profile(profile) == []
    assert profile["safety_root"] == str(tmp_path / 'Pho"tos')
    assert profile["identity"]["artist"] == "Jane Doe" and not profile.get("cameras")
    assert fs.resolve_film_stock("R1 Ilford XP2 Super 400", profile)[0]["name"] == "Ilford XP2 Super 400"
    before = path.read_bytes()
    assert fs.main(["setup", "--profile", str(path), "--photos", "x", "--downloads", "y", "--artist", "z"]) == 1
    assert path.read_bytes() == before


def test_add_fixed_lens_camera(tmp_path):
    path = _setup(tmp_path)
    before = path.read_text()
    assert _camera(path, "Zeiss Ikon Contina ", "--fixed-lens", "--lens-model", "Novar 45mm f/3.5",
                   "--focal-length", "45") == 0
    profile = fs.load_profile(path)
    _, camera = fs.resolve_camera("Zeiss Ikon Contina ", profile)
    assert camera["fixed_lens"] and fs.resolve_lens("", camera, profile)[1]["model"] == "Novar 45mm f/3.5"
    assert path.read_text().startswith(before)  # only adds
    assert path.with_name(path.name + ".bak").read_text() == before


def test_add_lens_and_another_spelling_of_it(tmp_path):
    path = _setup(tmp_path)
    assert _camera(path, "Pentacon") == 0
    assert fs.main(["add-lens", "Biometar 2.8/80", "--profile", str(path), "--model", "Biometar 80mm f/2.8"]) == 0
    assert fs.main(["add-lens", "Carl Zeis", "--profile", str(path), "--same-as", "biometar 2.8/80"]) == 0
    profile = fs.load_profile(path)
    _, camera = fs.resolve_camera("Pentacon", profile)
    assert fs.resolve_lens("Carl Zeis", camera, profile)[1]["model"] == "Biometar 80mm f/2.8"


@pytest.mark.parametrize("args", [
    ["add-camera", "Pentacon", "--make", "a", "--model", "b", "--film-format", "6x6"],  # exists
    ["add-camera", "Other", "--make", "a", "--model", "b", "--film-format", "35mm"],    # no sheet layout
    ["add-camera", "Other", "--make", "a", "--model", "b", "--film-format", "6x6", "--fixed-lens"],
    ["add-lens", "New", "--same-as", "nothing"],
    ["add-lens", "New"],
])
def test_a_refused_addition_changes_nothing(tmp_path, args):
    path = _setup(tmp_path)
    assert _camera(path, "Pentacon") == 0
    before = path.read_bytes()
    assert fs.main([*args, "--profile", str(path)]) == 1
    assert path.read_bytes() == before
