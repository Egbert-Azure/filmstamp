"""Exif Notes roll exports: one <name>.json with a list of frames, plus <uuid>.jpg pictures."""
import base64
import json
import re
import subprocess
import zipfile
from pathlib import Path

import pytest
from PIL import Image

import filmstamp as fs

PROFILE = Path(__file__).resolve().parent / "fixtures" / "roll-profile.toml"
BIOMETAR = {"id": 1, "make": "Somebody", "model": "Biometar 80mm f/2.8 Zebra ", "serialNumber": "1"}


@pytest.fixture(autouse=True)
def no_viewer(monkeypatch):
    monkeypatch.setattr(fs, "open_in_viewer", lambda path: None)


@pytest.fixture
def profile():
    return fs.load_profile(PROFILE)


def _frame(count, **values):
    frame = {
        "id": count, "rollId": 1, "count": count, "date": f"2026-03-02T10:{count:02d}:07",
        "shutter": "1/125", "aperture": "5.6", "noOfExposures": 1, "flashUsed": False,
        "lightSource": "Unknown", "lens": BIOMETAR, **values,
    }
    return {k: v for k, v in frame.items() if v is not None}


def _roll(frames=None, **values):
    roll = {
        "id": 1, "name": "R64 Kodak Gold", "date": "2026-03-01T09:00",
        "camera": {"id": 1, "make": "VEB  Pentacon ", "model": " Pentacon Six TL", "serialNumber": "1"},
        "iso": 200, "format": "MediumFormat66", "archived": False,
        "filmStock": {"id": 1, "make": "Kodak", "model": "Gold 200", "iso": 200},
        "frames": frames if frames is not None else [_frame(1), _frame(2)],
        "artist": "Somebody Else", "copyright": "Somebody Else", **values,
    }
    return {k: v for k, v in roll.items() if v is not None}


def _write(path, roll, pictures=()):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(f"{roll.get('name', 'Roll')}.json", json.dumps(roll, indent=4))
        for name in pictures:
            zf.writestr(name, b"picture " + name.encode())
    return path


def _load(tmp_path, roll):
    return fs.load_export(_write(tmp_path / "R64.zip", roll))[0]


def _records(tmp_path, profile, roll, **kwargs):
    loaded = _load(tmp_path, roll)
    _, camera = fs.roll_camera(loaded, profile)
    mapping = {int(n): [Path(f"R64 {int(n):03d}.tif")] for n in loaded["frames"]}
    tz = kwargs.pop("tz", None)
    records, warnings, _ = fs.build_frame_records(loaded, profile, camera, mapping, None, tz, **kwargs)
    return records, warnings


def _setup(tmp_path, roll, pictures=(), frames=2):
    """An export in Downloads, a scan folder with generated scans, and a profile for both."""
    downloads, scans = tmp_path / "Downloads", tmp_path / "Scans" / "Pentacon" / "R64-0001"
    downloads.mkdir()
    scans.mkdir(parents=True)
    for n in range(1, frames + 1):
        Image.new("RGB", (8, 8), color=(9, 8, 7)).save(scans / f"Pentacon Six R64 {n:03d}.tif")
    text = PROFILE.read_text(encoding="utf-8")
    text = re.sub(r"(?m)^safety_root = .*$", f'safety_root = "{tmp_path / "Scans"}"', text)
    text = re.sub(r"(?m)^downloads_dir = .*$", f'downloads_dir = "{downloads}"', text)
    path = tmp_path / "profile.toml"
    path.write_text(text, encoding="utf-8")
    return _write(downloads / "R64.zip", roll, pictures), scans, str(path)


# --- detection ----------------------------------------------------------------------

@pytest.mark.parametrize("files", [
    {"notes.txt": "x"},
    {"data.json": json.dumps({"name": "R64"})},
    {"R64.json": json.dumps({"frames": {}})},
    {"R64.json": json.dumps({"frames": []}), "other.json": json.dumps({"frames": []})},
    {"R64.json": "{"},
    {"sub/R64.json": json.dumps({"frames": []})},
])
def test_anything_else_stops_clearly(tmp_path, files):
    path = tmp_path / "R64.zip"
    with zipfile.ZipFile(path, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    with pytest.raises(fs.FilmstampError, match=r"R64\.zip is not a roll export"):
        fs.load_export(path)


def test_a_file_that_is_no_zip_stops_clearly(tmp_path):
    path = tmp_path / "R64.zip"
    path.write_bytes(b"not a zip")
    with pytest.raises(fs.FilmstampError, match="is not a roll export"):
        fs.load_export(path)


# --- the whole way through ----------------------------------------------------------

def test_dry_run_reads_the_roll_and_its_pictures(tmp_path, capsys):
    frames = [_frame(1, pictureFilename="aaaa.jpg", note=" boat "), _frame(2, date="2026-03-02T10:30")]
    export, scans, profile = _setup(tmp_path, _roll(frames), ["aaaa.jpg"])
    assert fs.main(["R64", "--profile", profile]) == 0
    out = capsys.readouterr().out
    assert "R64 Kodak Gold (roll 64) — Pentacon Six TL — 2 frame(s)" in out
    assert "Biometar 80mm f/2.8 Zebra" in out and "2026:03:02 10:30:00 -08:00" in out and "boat" in out
    html = (scans / "R64.html").read_text(encoding="utf-8")
    assert base64.b64encode(b"picture aaaa.jpg").decode() in html
    assert [p.name for p in export.parent.iterdir()] == ["R64.zip"]


def test_pictures_are_mapped_to_frames_in_the_temp_folder(tmp_path):
    roll = _roll([_frame(3, pictureFilename="bbbb.jpg"), _frame(7, pictureFilename="gone.jpg")])
    _, snaps, tmpdir = fs.load_export(_write(tmp_path / "R64.zip", roll, ["bbbb.jpg"]))
    try:
        assert {p.name: p.read_bytes() for p in snaps.glob("*.jpg")} == {"3.jpg": b"picture bbbb.jpg"}
    finally:
        tmpdir.cleanup()


def test_write_uses_the_profile_not_the_exports_artist(tmp_path):
    _, scans, profile = _setup(tmp_path, _roll([_frame(1, shutter='4"'), _frame(2, shutter='0.5"')], pushPull="+1"))
    assert fs.main(["R64", "--profile", profile, "--write"]) == 0
    tags = fs.read_tags_for_verification(sorted(scans.glob("*.tif")))
    first, second = tags["Pentacon Six R64 001.tif"], tags["Pentacon Six R64 002.tif"]
    assert float(first["ExposureTime"]) == 4 and float(second["ExposureTime"]) == 0.5
    assert first["Artist"] == "Jane Doe" and first["ISO"] == 400 and first["LensMake"] == "Zeiss Ikon"
    assert "Kodak Gold 200" in first["Subject"]


def test_same_frame_number_twice_stops_and_names_it(tmp_path):
    with pytest.raises(fs.FilmstampError, match="Frame 4 is in the export twice"):
        _load(tmp_path, _roll([_frame(4), _frame(5), _frame(4)]))


def test_a_frame_number_that_is_no_number_stops(tmp_path):
    with pytest.raises(fs.FilmstampError, match="is not a whole number"):
        _load(tmp_path, _roll([{**_frame(1), "count": "../1"}]))


def test_everything_optional_may_be_missing(tmp_path, profile):
    bare = {"id": 1, "count": 1, "date": "2026-03-02T10:01:00", "shutter": "1/60", "aperture": "8"}
    roll = _load(tmp_path, {"id": 1, "date": "2026-03-01T09:00", "iso": 100, "frames": [bare]})
    source, = fs.load_frames(roll, profile)
    assert (source.lens_name, source.note, source.location) == ("", "", None)
    assert fs.roll_film_stock(roll, profile)[0] is None
    with pytest.raises(fs.FilmstampError, match="names no camera"):
        fs.roll_camera(roll, profile)


# --- camera and lens ----------------------------------------------------------------

def _twins(profile):
    """Two bodies and two lenses of one model, told apart by serial number only."""
    profile["cameras"]["second body"] = {**profile["cameras"]["pentacon"], "body_serial": "100002"}
    profile["lenses"]["biometar-80-b"] = {**profile["lenses"]["biometar-80"], "lens_serial": "300009"}


def _camera(serial="1", **values):
    return {"make": "Wrong", "model": "Pentacon Six TL", "serialNumber": serial, **values}


def test_serial_only_breaks_a_tie(tmp_path, profile):
    roll = _load(tmp_path, _roll([_frame(1, lens={**BIOMETAR, "serialNumber": "300009"})], camera=_camera("100002")))
    assert fs.roll_camera(roll, profile)[0] == "pentacon"  # one entry of that model: any serial
    _twins(profile)
    assert fs.roll_camera(roll, profile)[0] == "second body"
    assert fs.load_frames(roll, profile)[0].lens_name == "biometar-80-b"
    roll = _load(tmp_path, _roll([_frame(1)], camera=_camera("7")))
    with pytest.raises(fs.FilmstampError, match="fits several entries"):
        fs.roll_camera(roll, profile)
    with pytest.raises(fs.FilmstampError, match="fits several entries"):
        fs.load_frames(roll, profile)


def test_profile_key_is_tried_first(tmp_path, profile):
    roll = _load(tmp_path, _roll([_frame(1, lens={"make": "Carl", "model": "Zeiss"})],
                                 camera={"make": "Zeiss Ikon", "model": "Ikonta"}))
    assert fs.roll_camera(roll, profile)[0] == "zeiss ikon ikonta"
    assert fs.load_frames(roll, profile)[0].lens_name == "carl zeiss"


def test_unknown_gear_is_reported_as_the_app_expects_it(tmp_path, profile):
    roll = _load(tmp_path, _roll([_frame(1, lens={"make": "X", "model": "Flektogon"})], camera={"model": "Contina"}))
    with pytest.raises(fs.FilmstampError, match=r"Unresolved camera 'Contina' \(normalised"):
        fs.roll_camera(roll, profile)
    camera = profile["cameras"]["pentacon"]
    with pytest.raises(fs.UnknownLensError, match=r"Unresolved lens 'Flektogon' \(normalised"):
        fs.build_frame_records(roll, profile, camera, {1: [Path("a.tif")]}, None, None)


def test_fixed_lens_camera_gets_its_default_lens(tmp_path, profile):
    camera = {"make": "Zeiss Ikon", "model": "Ikonta 521/2", "lens": {"make": "Zeiss Ikon", "model": "Ikonta 521/2"}}
    lens = {"make": "Zeiss Ikon", "model": "Ikonta 521/2"}
    record, = _records(tmp_path, profile, _roll([_frame(1, lens=lens)], camera=camera))[0]
    assert record.lens_key == "tessar-105" and "LENS-FALLBACK" not in record.flags


def test_fixed_lens_roll_with_a_lens_on_the_camera_only(tmp_path, capsys):
    camera = {"make": "Zeiss Ikon", "model": "Ikonta 521/2", "serialNumber": "1",
              "lens": {"make": "Zeiss Ikon", "model": "Tessar 105mm f/4.5", "serialNumber": "2"}}
    roll = _roll([_frame(1, lens=None, shutter="1/50", aperture="6.3")], name="R64 Ilford FP 4", camera=camera,
                 filmStock={"make": "ILFORD", "model": "FP4 PLUS", "iso": 125}, iso=125)
    assert "lens" not in roll["frames"][0] and "location" not in roll["frames"][0]
    _, scans, profile = _setup(tmp_path, roll, frames=1)
    assert fs.main(["R64", "--profile", profile, "--write"]) == 0
    assert "Film stock" not in capsys.readouterr().out
    tags, = fs.read_tags_for_verification(list(scans.glob("*.tif"))).values()
    assert tags["LensModel"] == "Tessar 105mm f/4.5" and str(tags["LensSerialNumber"]) == "200001"
    assert "Ilford FP4 Plus" in tags["Subject"] and tags["FNumber"] == 6.3 and tags["ISO"] == 125
    assert "GPSLatitude" not in tags


# --- film stock and ISO -------------------------------------------------------------

@pytest.mark.parametrize("name,field,expected,warns", [
    ("R64 Kodak Gold", None, "Kodak Gold 200", False),
    ("R64 Kodak Gold", ("Kodak", "Gold 200"), "Kodak Gold 200", False),
    ("R64", ("ILFORD", "XP2 Super"), "Ilford XP2 Super 400", False),
    ("R64 Kodak Gold", ("ILFORD", "XP2 Super"), "Kodak Gold 200", True),
    ("R64", None, None, True),
])
def test_film_stock_from_the_name_then_the_field(tmp_path, profile, name, field, expected, warns):
    stock = {"make": field[0], "model": field[1]} if field else None
    roll = _load(tmp_path, _roll(name=name, filmStock=stock))
    found, warnings = fs.roll_film_stock(roll, profile)
    assert (found and found["name"]) == expected and bool(warnings) is warns


@pytest.mark.parametrize("push,expected", [
    (None, 400), ("0", 400), ("+1", 800), ("-2", 100), ("+1 1/3", 1008), ("+1 1/2", 1131), ("-2/3", 252),
    ("-1 2/3", 126),
])
def test_push_and_pull_are_calculated_exactly(tmp_path, profile, push, expected):
    records, _ = _records(tmp_path, profile, _roll(iso=400, pushPull=push))
    assert records[0].iso == expected


def test_malformed_push_stops():
    for raw in ("one", "1/0", "1.5", ""):
        with pytest.raises(fs.FilmstampError, match="pullPush"):
            fs.parse_iso(400, raw)


def test_iso_falls_back_to_the_film_stock_then_stops(tmp_path, profile):
    film = {"make": "ILFORD", "model": "XP2 Super", "iso": 400}
    assert _records(tmp_path, profile, _roll(iso=None, filmStock=film))[0][0].iso == 400
    with pytest.raises(fs.FilmstampError, match="no ISO"):
        _records(tmp_path, profile, _roll(iso=0, filmStock=None))


# --- exposure -----------------------------------------------------------------------

def test_bulb_and_missing_values_are_asked_for_in_the_apps_format(tmp_path, profile):
    roll = _load(tmp_path, _roll([_frame(1, shutter="B"), _frame(2, shutter=None, aperture=None), _frame(3)]))
    with pytest.raises(fs.FilmstampError) as err:
        fs.load_frames(roll, profile)
    asked = re.findall(r"Frame (\d+): (shutter speed|aperture) (.+) is not readable\.", str(err.value))
    assert asked == [("1", "shutter speed", "'B'"), ("2", "aperture", "'not recorded'"),
                     ("2", "shutter speed", "'not recorded'")]


@pytest.mark.parametrize("raw,seconds", [('4"', "4"), ('0.5"', "0.5"), ("1/30", "1/30"), ("4”", "4")])
def test_seconds_are_marked_with_a_quote(raw, seconds):
    assert fs.parse_shutter(raw) == seconds


@pytest.mark.parametrize("raw", ["B", '0"', '"', '1/4"', "4"])
def test_other_shutter_values_stop(raw):
    with pytest.raises(fs.FilmstampError):
        fs.parse_shutter(raw)


# --- filters and accessories --------------------------------------------------------

def test_filters_match_the_profile_and_accessories_only_warn(tmp_path, profile):
    filters = [
        [{"make": "Hoya", "model": "Yellow", "type": "Filter"}],
        [{"make": "Hoya", "model": "Moss", "type": "Filter"}],
        [{"model": "2x", "type": "Teleconverter", "factor": 2.0}],
        [],
    ]
    frames = [_frame(n + 1, filters=f) for n, f in enumerate(filters)]
    frames[3]["note"] = "red filter"
    records, warnings = _records(tmp_path, profile, _roll(frames))
    assert [fs.filter_label(r, []) for r in records] == ["yellow filter", "none", "none", "red filter"]
    assert any("Frame 2" in w and "'Hoya Moss'" in w and "not in [filters]" in w for w in warnings)
    assert any("Frame 3" in w and "teleconverter '2x'" in w for w in warnings)
    assert records[2].fnumber == 5.6 and records[2].lens["focal_length_mm"] == 80


# --- time zone ----------------------------------------------------------------------

BERLIN = {"latitude": 52.5, "longitude": 13.4}


def test_recorded_zone_wins_over_gps_and_tz_over_both(tmp_path, profile):
    roll = _roll([_frame(1, timeZoneId="Asia/Tokyo", location=BERLIN), _frame(2, location=BERLIN),
                  _frame(3, timeZoneId="Europe/London"), _frame(4, date="2026-03-03T10:00:00", location=BERLIN)])
    records, warnings = _records(tmp_path, profile, roll)
    assert [r.offset_time_original for r in records] == ["+09:00", "+09:00", "+00:00", "+01:00"]
    assert any("several time zones" in w for w in warnings)
    records, _ = _records(tmp_path, profile, roll, tz="America/New_York")
    assert {r.offset_time_original for r in records} == {"-05:00"}


def test_unknown_recorded_zone_warns_and_falls_back(tmp_path, profile):
    records, warnings = _records(tmp_path, profile, _roll([_frame(1, timeZoneId="Nowhere/Land", location=BERLIN)]))
    assert records[0].offset_time_original == "+01:00"
    assert any("'Nowhere/Land'" in w for w in warnings)


# --- archive and correction ---------------------------------------------------------

def test_export_is_kept_beside_the_scans_and_found_again(tmp_path, capsys):
    export, scans, profile = _setup(tmp_path, _roll())
    assert fs.main(["R64", "--profile", profile, "--write"]) == 0
    archive = scans / "R64.exifnotes.zip"
    assert archive.read_bytes() == export.read_bytes() and not list(scans.glob("*.afilm*"))
    export.unlink()

    settings = fs.load_profile(Path(profile))
    assert fs.find_roll_export(scans, "64", settings) == archive
    assert fs.has_roll_export(scans, "64", settings)
    capsys.readouterr()
    assert fs.main(["audit", "R64", "--profile", profile]) == 0
    assert "2 fully stamped" in capsys.readouterr().out
    fs.subprocess.run(["exiftool", "-q", "-overwrite_original", "-XMP-dc:Title=Boat", "-EXIF:ISO=",
                       *map(str, scans.glob("*.tif"))], check=True)
    assert fs.main(["fill", "R64", "--profile", profile]) == 0
    assert "2 of 2 file(s) would get additions" in capsys.readouterr().out
    fs.subprocess.run(["exiftool", "-q", "-overwrite_original", "-Model=", *map(str, scans.glob("*.tif"))], check=True)
    assert fs.main(["sheet", "R64", "--profile", profile, "--no-open"]) == 0
    assert "Filled in from R64.exifnotes.zip: camera" in capsys.readouterr().out


def test_correct_writes_into_the_exif_notes_json(tmp_path):
    roll = _roll([_frame(1, shutter="B", pictureFilename="aaaa.jpg"), _frame(2, aperture=None)])
    export = _write(tmp_path / "R64.zip", roll, ["aaaa.jpg"])
    original = export.read_bytes()
    for bad in ("1:shutter=B", "9:shutter=1/60", "1:shutter=30"):
        assert fs.main(["correct", str(export), "2:aperture=8", bad]) == 1
    assert export.read_bytes() == original and len(list(tmp_path.iterdir())) == 1

    assert fs.main(["correct", str(export), '1:shutter=30"', "2:aperture=f/8"]) == 0
    with zipfile.ZipFile(export) as zf:
        assert zf.namelist() == ["R64 Kodak Gold.json", "aaaa.jpg"] and zf.read("aaaa.jpg") == b"picture aaaa.jpg"
        saved = json.loads(zf.read("R64 Kodak Gold.json"))
    roll["frames"][0]["shutter"], roll["frames"][1]["aperture"] = '30"', "8"
    assert saved == roll
    assert (tmp_path / "R64.zip.orig").read_bytes() == original
    assert fs.main(["correct", str(export), "1:shutter=2.5"]) == 0  # Exif Notes marks seconds with a quote
    assert json.loads(zipfile.ZipFile(export).read("R64 Kodak Gold.json"))["frames"][0]["shutter"] == '2.5"'


# --- the film log setting -----------------------------------------------------------

AFILM_ROLL = {
    "name": "R64 Kodak Gold", "iso": 200, "pullPush": "0", "cameraName": "Pentacon",
    "frames": {str(n): {"lensName": "Biometar 2.8/80", "aperture": "f/8", "shutterSpeed": "1/60",
                        "date": f"2026-03-02T10:0{n}:00", "note": "", "location": None} for n in (1, 2)},
}


def _afilm(path):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("data.json", json.dumps(AFILM_ROLL))
    return path


def _choose(profile, value):
    return fs.main(["settings-set", "general", "", json.dumps({"film_log": value}), "--profile", profile])


def test_film_log_setting_decides_between_two_formats(tmp_path, capsys):
    native, scans, profile = _setup(tmp_path, _roll())
    afilm = _afilm(native.with_name("R64 Kodak Gold.zip"))

    def resolved():
        capsys.readouterr()
        assert fs.main(["resolve", "R64", "--profile", profile]) == 0
        return json.loads(capsys.readouterr().out)

    assert resolved()["export"] == str(afilm)  # not set: afilm
    assert _choose(profile, "exifnotes") == 0
    assert resolved()["export"] == str(native)
    assert fs.main(["R64", "--profile", profile]) == 0
    captured = capsys.readouterr()
    assert "1/125" in captured.out and "R64.zip is used" in captured.err

    _write(native.with_name("R64 2.zip"), _roll())
    found = resolved()
    assert found["export"] is None and "R64 2.zip" in found["errors"][0] and "R64.zip" in found["errors"][0]
    assert _choose(profile, "afilm") == 0
    assert resolved()["export"] == str(afilm)
    afilm.unlink()
    native.unlink()
    assert resolved()["export"].endswith("R64 2.zip")  # the other format is still read

    kept = [_afilm(scans / "R64.afilm.zip"), _write(scans / "R64.exifnotes.zip", _roll())]
    for value, expected in zip(("afilm", "exifnotes"), kept):
        assert _choose(profile, value) == 0
        assert fs.find_roll_export(scans, "64", fs.load_profile(Path(profile))) == expected


def test_a_zip_of_no_known_format_is_never_passed_over(tmp_path, profile):
    _afilm(tmp_path / "R64 Kodak Gold.zip")
    (tmp_path / "R64 scans.zip").write_bytes(b"x")
    with pytest.raises(fs.FilmstampError, match=r"R64 scans\.zip"):
        fs.resolve_export_shorthand("R64", tmp_path)


def test_film_log_setting_is_checked_and_defaults_to_afilm(tmp_path, capsys):
    _, _, profile = _setup(tmp_path, _roll())
    before = Path(profile).read_text(encoding="utf-8")
    assert fs.main(["settings", "--profile", profile]) == 0
    assert json.loads(capsys.readouterr().out)["general"]["film_log"] == "afilm"
    assert _choose(profile, "paper") == 1
    assert Path(profile).read_text(encoding="utf-8") == before
    assert _choose(profile, "exifnotes") == 0
    assert fs.load_profile(Path(profile))["film_log"] == "exifnotes"
    root = Path(fs.__file__).resolve().parent
    for name in ("roll-profile.example.toml", "templates/profile-starter.toml"):
        assert '\nfilm_log = "afilm"' in (root / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("kind", ["afilm", "exifnotes"])
def test_the_newest_kept_export_is_used(tmp_path, kind, capsys):
    export, scans, profile = _setup(tmp_path, _roll())
    export.unlink()
    settings = fs.load_profile(Path(profile))

    def keep(name, aperture):
        path = scans / f"R64.{kind}{name}.zip"
        if kind == "exifnotes":
            return _write(path, _roll([_frame(1, aperture=aperture), _frame(2)]))
        roll = json.loads(json.dumps(AFILM_ROLL))
        roll["frames"]["1"]["aperture"] = f"f/{aperture}"
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("data.json", json.dumps(roll))
        return path

    for name in ("", ".20260301-090000", ".20260302-090000", ".20260302-090000-2", ".20260302-090000-10"):
        newest = keep(name, "16")
        assert fs.archived_export(scans, "64", kind) == newest
        assert fs.find_roll_export(scans, "64", settings) == newest
        assert fs.finished_roll_export("R64", scans, export.parent, "afilm") == newest

    keep(".20260303-090000", "4.5")
    scan = scans / "Pentacon Six R64 001.tif"
    fs.subprocess.run(["exiftool", "-q", "-overwrite_original", "-XMP-dc:Title=Boat", str(scan)], check=True)
    assert fs.main(["fill", "R64", "--profile", profile, "--write"]) == 0
    assert fs.read_tags_for_verification([scan])[scan.name]["FNumber"] == 4.5


def test_resolve_names_the_export_each_command_uses(tmp_path, capsys):
    native, scans, profile = _setup(tmp_path, _roll([_frame(1, shutter="B"), _frame(2)]))

    def resolved(*extra):
        capsys.readouterr()
        assert fs.main(["resolve", "R64", "--profile", profile, *extra]) == 0
        found = json.loads(capsys.readouterr().out)
        return [found[k] and Path(found[k]).name for k in ("export", "fill_export", "sheet_export")], found["both_formats"]

    assert resolved() == (["R64.zip"] * 3, False)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    dropped = _afilm(elsewhere / "R64.zip")
    assert resolved("--export", str(dropped)) == (["R64.zip"] * 3, True)

    kept = _afilm(scans / "R64.afilm.zip")
    assert resolved() == (["R64.zip", "R64.zip", "R64.afilm.zip"], True)
    _afilm(native.with_name("R64 Kodak Gold.zip"))
    assert resolved() == (["R64 Kodak Gold.zip", "R64 Kodak Gold.zip", "R64.afilm.zip"], True)

    for path in native.parent.iterdir():
        path.unlink()
    assert resolved() == ([None, "R64.afilm.zip", "R64.afilm.zip"], False)
    kept.unlink()
    assert resolved() == ([None, None, None], False)


# --- copyright year -------------------------------------------------------------------

def test_copyright_year_comes_from_the_frame_date(tmp_path, capsys):
    frames = [_frame(1, date="2025-12-31T23:30:00"), _frame(2, date="2026-01-01T10:00:00")]
    _, scans, path = _setup(tmp_path, _roll(frames))
    settings = Path(path)
    assert fs.main(["R64", "--profile", path]) == 0  # the fixed year of the settings is 2026
    assert re.search(r"copyright setting says 2026, but frame\(s\) 1 are from 2025", capsys.readouterr().out)

    settings.write_text(settings.read_text(encoding="utf-8").replace("© 2026 Jane Doe", "© {year} Jane Doe"), encoding="utf-8")
    assert fs.main(["R64", "--profile", path, "--write"]) == 0
    assert "copyright setting" not in capsys.readouterr().out
    tags = fs.read_tags_for_verification(sorted(scans.glob("*.tif")))
    for name, year in (("Pentacon Six R64 001.tif", 2025), ("Pentacon Six R64 002.tif", 2026)):
        assert tags[name]["Copyright"] == tags[name]["Rights"] == f"© {year} Jane Doe"
    assert fs.main(["audit", "R64", "--profile", path]) == 0
    assert "2 fully stamped" in capsys.readouterr().out

    for text, undated in (("© {year} Jane Doe", "© Jane Doe"), ("Jane Doe, {year}. All rights reserved", "Jane Doe. All rights reserved"),
                          ("© Jane Doe ({year})", "© Jane Doe"), ("© 2026 Jane  Doe", "© 2026 Jane  Doe")):
        assert fs.copyright_notice({"copyright": text}, "") == undated

    profile = fs.load_profile(settings)
    assert fs.validate_profile(profile) == []
    profile["identity"]["copyright"] = "© {Year} Jane Doe"
    assert "{Year}" in " ".join(fs.validate_profile(profile))

    record = fs.manual_records({1: []}, "", {})[0]
    for copy in ("Copyright", "Rights", "CopyrightNotice"):  # any copy keeps Fill from adding another
        add, _, _ = fs.fill_plan(record, {"make": "M", "model": "X"}, profile["identity"], [], "~WHERE", {copy: "© Someone"}, [])
        assert not {"EXIF:Copyright", "XMP-dc:Rights"} & set(add)


def test_fill_adds_no_second_copyright_to_an_iptc_one(tmp_path):
    _, scans, path = _setup(tmp_path, _roll([_frame(1)]), frames=1)
    scan = next(scans.glob("*.tif"))
    subprocess.run(["exiftool", "-q", "-overwrite_original", "-XMP-dc:Title=Harbor",
                    "-IPTC:CopyrightNotice=Someone", str(scan)], check=True)
    assert fs.main(["fill", "R64", "--profile", path, "--write"]) == 0
    got = fs._read_grouped([scan], True)[scan.name]
    assert got["EXIF:Model"] == "Pentacon Six TL"  # the fill did write to the file
    assert got["IPTC:CopyrightNotice"] == "Someone"
    assert not {"EXIF:Copyright", "XMP-dc:Rights"} & set(got)


def test_fill_adds_no_second_copyright_to_one_in_another_language(tmp_path, capsys):
    _, scans, path = _setup(tmp_path, _roll([_frame(1)]), frames=1)
    scan = next(scans.glob("*.tif"))
    subprocess.run(["exiftool", "-q", "-overwrite_original", "-XMP-dc:Title=Harbor",
                    "-XMP-dc:Rights-de=Jemand", str(scan)], check=True)
    said = "note: copyright left as it is: the file has it in another language (de); the settings give '© 2026 Jane Doe'"
    assert fs.main(["fill", "R64", "--profile", path]) == 0
    dry_run = capsys.readouterr().out
    status = fs.main(["fill", "R64", "--profile", path, "--write"])
    output = capsys.readouterr()
    assert status == 0, output.err
    assert said in dry_run and said in output.out
    got = fs._read_grouped([scan], True)[scan.name]
    assert got["EXIF:Model"] == "Pentacon Six TL"  # the fill did write to the file
    assert got["XMP-dc:Rights-de"] == "Jemand"
    assert not {"EXIF:Copyright", "XMP-dc:Rights", "IPTC:CopyrightNotice"} & set(got)
