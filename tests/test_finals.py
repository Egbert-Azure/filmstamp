"""Finished files ("<scan name>-final.tif"): one frame per name, ignored by every tab
except Fill's final-files mode, which replaces camera data with Exif Notes values."""
import json
import re
import struct
import subprocess
from pathlib import Path

import pytest
from PIL import Image
from PIL.TiffImagePlugin import ImageFileDirectory_v2

import filmstamp as fs
from test_exifnotes import PROFILE, _frame, _roll, _write

NAMES = ["Pentacon R64 001.tif", "Pentacon R64 001-positive.tif", "Harbor R64 001-positive-final.tif",
         "Harbor R64 001-positive-final-2.tif"]


def _tif(path, *tags):
    Image.new("RGB", (16, 16)).save(path)
    if tags:
        subprocess.run(["exiftool", "-q", "-overwrite_original", *tags, str(path)], check=True)
    return path


def _tags(path, *names):
    out = subprocess.run(["exiftool", "-json", "-G1", "-a", *names, str(path)],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)[0]


@pytest.mark.parametrize("name", NAMES + ["R64-001-final.tif", "R64-001-final-2.tif"])
def test_every_version_belongs_to_the_same_frame(name):
    assert fs.parse_frame_number(name) == 1
    assert fs.parse_frame_ref(name) == ("64", 1)


@pytest.fixture
def folder(tmp_path):
    folder = tmp_path / "root" / "Cam" / "R64-1234"
    folder.mkdir(parents=True)
    for name in NAMES:
        _tif(folder / name)
    return folder


def test_stamp_sheet_and_positives_ignore_finals(folder):
    mapping, errors, _ = fs.build_mapping(folder, [1], 0, None, fs.DEFAULT_EXTENSIONS)
    assert not errors
    assert [p.name for p in mapping[1]] == ["Pentacon R64 001-positive.tif", "Pentacon R64 001.tif"]
    assert fs.select_sheet_files(folder, "64")[1].path.name == "Pentacon R64 001-positive.tif"
    (folder / "Pentacon R64 001-positive.tif").unlink()
    assert fs.select_sheet_files(folder, "64")[1].path.name == "Pentacon R64 001.tif"
    assert [p.name for p in fs.folder_images(folder)] == ["Pentacon R64 001.tif"]
    (folder / "sub").mkdir()
    _tif(folder / "sub" / "Pentacon R64 001.tif")
    _tif(folder / "sub" / "Pentacon R64 001-final.tif")
    plan = fs.plan_positives(folder, "64")
    assert not plan.problems
    assert [(m.source.name, m.target.name) for m in plan.moves] == [
        ("Pentacon R64 001.tif", "Pentacon R64 001-positive.tif")]


OLD = ["-EXIF:DateTimeOriginal=2020:01:01 10:00:00", "-EXIF:FNumber=2.8", "-EXIF:ISO=400",
       "-EXIF:LensModel=Old Lens", "-GPSLatitude=1", "-GPSLatitudeRef=N", "-GPSLongitude=2",
       "-GPSLongitudeRef=E", "-XMP-photoshop:DateCreated=2020:01:01 10:00:00",
       "-IPTC:DateCreated=2020:01:01", "-XMP-dc:Title=My title", "-XMP-dc:Description=My caption",
       "-XMP-xmp:Label=Green", "-XMP-dc:Subject=Mine", "-IPTC:Keywords=Mine"]
MINE = ["-XMP-dc:Title", "-XMP-dc:Description", "-XMP-xmp:Label", "-XMP-dc:Subject", "-IPTC:Keywords",
        "-XMP-lr:all", "-Artist", "-Copyright"]


def _still_there(before, after):
    """Every value and every list entry of `before` is still in `after`."""
    return all(set(fs._as_list(v)) <= set(fs._as_list(after.get(t))) for t, v in before.items())


@pytest.fixture
def filled(tmp_path, folder):
    """A folder with old data everywhere, one logged frame, and a run function."""
    for name in NAMES:
        _tif(folder / name, *OLD)
    _tif(folder / "Harbor R64 002-final.tif", *OLD)
    downloads = tmp_path / "dl"
    downloads.mkdir()
    _write(downloads / "R64.zip", _roll([_frame(1, lens=None)]))
    profile = tmp_path / "p.toml"
    text = PROFILE.read_text()
    text = re.sub(r"(?m)^safety_root *=.*$", f'safety_root = "{tmp_path / "root"}"', text)
    text = re.sub(r"(?m)^downloads_dir *=.*$", f'downloads_dir = "{downloads}"', text)
    profile.write_text(text)

    def run(*more):
        return fs.run_fill(["R64", "--finals", "--profile", str(profile), *more])

    return folder, run


def test_finals_dry_run_shows_old_and_new_and_writes_nothing(filled, capsys):
    folder, run = filled
    before = {p.name: p.read_bytes() for p in folder.iterdir()}
    assert run() == 0
    out = capsys.readouterr().out
    assert "2020:01:01 10:00:00 → 2026:03:02 10:01:07" in out
    assert "2 of 3 final file(s) would change." in out
    assert "not in the film log" in out
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == before


def test_finals_write_replaces_camera_data_only(filled, capsys):
    folder, run = filled
    untouched = {n: (folder / n).read_bytes() for n in NAMES[:2] + ["Harbor R64 002-final.tif"]}
    finals = [folder / n for n in NAMES[2:]]
    mine = [_tags(p, *MINE) for p in finals]
    assert run("--write") == 0
    for path, kept in zip(finals, mine):
        assert _still_there(kept, _tags(path, *MINE))
        got = _tags(path, "-EXIF:DateTimeOriginal", "-EXIF:FNumber", "-EXIF:ISO", "-EXIF:LensModel",
                    "-EXIF:GPSLatitude", "-XMP-photoshop:DateCreated", "-IPTC:DateCreated", "-EXIF:Model")
        assert got["ExifIFD:DateTimeOriginal"] == "2026:03:02 10:01:07"
        assert got["XMP-photoshop:DateCreated"].startswith("2026:03:02 10:01:07")
        assert got["IPTC:DateCreated"] == "2026:03:02"
        assert got["ExifIFD:FNumber"] == 5.6
        assert got["ExifIFD:ISO"] == 200
        assert got["IFD0:Model"] == "Pentacon Six TL"
        # nothing logged for lens or place: the old values stay
        assert got["ExifIFD:LensModel"] == "Old Lens"
        assert "GPS:GPSLatitude" in got
    assert {n: (folder / n).read_bytes() for n in untouched} == untouched
    capsys.readouterr()
    assert run() == 0
    assert "0 of 3 final file(s) would change." in capsys.readouterr().out


def test_finals_refuses_an_afilm_export_and_hand_chosen_gear(filled):
    folder, run = filled
    with pytest.raises(fs.FilmstampError, match="Final files"):
        run("--camera", "pentacon", "--film", "kodak gold")
    afilm = Path(__file__).resolve().parent / "fixtures" / "R11.zip"
    with pytest.raises(fs.FilmstampError, match="Exif Notes"):
        fs.run_fill([str(afilm), str(folder), "--finals", "--profile", str(folder.parents[2] / "p.toml")])


def test_finals_west_longitude_settles_and_subseconds_stay_with_an_unchanged_time(filled, capsys):
    folder, run = filled
    downloads = folder.parents[2] / "dl"
    _write(downloads / "R64.zip", _roll([_frame(1, lens=None, location={"latitude": 47.7047556, "longitude": -122.1135463})]))
    final = folder / "Harbor R64 001-positive-final.tif"
    _tif(final, "-EXIF:DateTimeOriginal=2026:03:02 10:01:07", "-EXIF:SubSecTimeOriginal=532",
         "-GPSLatitude=47.7047556", "-GPSLatitudeRef=N", "-GPSLongitude=122.1135463", "-GPSLongitudeRef=W")
    assert run() == 0
    block = capsys.readouterr().out.split(f"{final.name}:")[1].split("  1  ")[0]
    assert "SubSec" not in block and "GPSL" not in block
    assert run("--write") == 0
    got = _tags(final, "-EXIF:SubSecTimeOriginal", "-EXIF:GPSLongitudeRef")
    assert str(got["ExifIFD:SubSecTimeOriginal"]) == "532"
    assert got["GPS:GPSLongitudeRef"] == "West"
    capsys.readouterr()
    assert run() == 0
    assert "0 of 3 final file(s) would change." in capsys.readouterr().out


@pytest.mark.parametrize("ext", ["tif", "jpg"])
def test_finals_write_verifies_a_file_without_metadata(filled, capsys, ext):
    folder, run = filled
    _write(folder.parents[2] / "dl" / "R64.zip",
           _roll([_frame(1, location={"latitude": 47.7047556, "longitude": -122.1135463})]))
    for p in folder.glob("*-final*"):
        p.unlink()
    final = _tif(folder / f"Harbor R64 001-final.{ext}")
    assert run("--write") == 0, capsys.readouterr().err
    assert _tags(final, "-EXIF:GPSLongitudeRef")["GPS:GPSLongitudeRef"] == "West"


@pytest.mark.parametrize("tag, value", [("EXIF:FNumber", 2.8), ("EXIF:ColorSpace", 1)])
def test_finals_write_fails_when_a_value_reads_back_wrong(filled, capsys, monkeypatch, tag, value):
    folder, run = filled
    read, calls = fs._read_grouped, []

    def altered(paths, numeric):
        result = read(paths, numeric)
        calls.append(numeric)
        if len(calls) == 3:  # the read after the write
            for tags in result.values():
                assert tag in tags
                tags[tag] = value
        return result

    monkeypatch.setattr(fs, "_read_grouped", altered)
    assert run("--write") == 1
    err = capsys.readouterr().err
    assert "VERIFICATION FAILED" in err and tag in err


def test_finals_replace_every_copy_of_a_serial_one_digit_off(filled, capsys):
    folder, run = filled
    final = folder / "Harbor R64 001-positive-final.tif"
    copies = ["EXIF:SerialNumber", "XMP-aux:SerialNumber", "XMP-exifEX:SerialNumber"]
    _tif(final, *[f"-{tag}=100002" for tag in copies])  # the profile has 100001
    assert run("--write") == 0, capsys.readouterr().err
    got = _tags(final, *[f"-{tag}" for tag in copies])
    got.pop("SourceFile")
    assert len(got) == 3 and set(map(str, got.values())) == {"100001"}


OLD_ISO = ["EXIF:RecommendedExposureIndex", "XMP-exif:ISO", "XMP-exifEX:PhotographicSensitivity",
           "XMP-exifEX:RecommendedExposureIndex"]
OLD_LENS = {
    "EXIF:LensInfo": "50 50 1.8 1.8", "XMP-aux:LensInfo": "50 50 1.8 1.8", "XMP-exifEX:LensInfo": "50 50 1.8 1.8",
    "XMP-aux:LensID": "42", "EXIF:LensSerialNumber": "777", "XMP-aux:LensSerialNumber": "777",
    "XMP-exifEX:LensSerialNumber": "777", "EXIF:FocalLengthIn35mmFormat": "50",
    "XMP-exif:FocalLengthIn35mmFormat": "50", "EXIF:MaxApertureValue": "1.8", "XMP-exif:MaxApertureValue": "1.8",
}
OLD_PLACE = {"EXIF:GPSAltitude": "300", "EXIF:GPSAltitudeRef": "0", "XMP-exif:GPSAltitude": "300",
             "XMP-exif:GPSAltitudeRef": "0"}
MIR = {"id": 2, "make": "Arsenal", "model": "MIR-38B f3.5 65mm"}  # no serial in the profile
PLACE = {"latitude": 47.7047556, "longitude": -122.1135463}


def _with_leftovers(folder, *more):
    values = {**dict.fromkeys(OLD_ISO, "400"), **OLD_LENS, **OLD_PLACE}
    return _tif(folder / "Harbor R64 001-positive-final.tif", *OLD, "-Artist=Me", "-XMP-xmp:Rating=4",
                "-XMP-exif:DateTimeDigitized=2020:01:01 10:00:00",
                *[f"-{t}#={v}" for t, v in values.items()], *more)


def _log(folder, **frame):
    _write(folder.parents[2] / "dl" / "R64.zip", _roll([_frame(1, **frame)]))


def test_finals_leave_no_value_that_contradicts_the_log(filled, capsys):
    folder, run = filled
    _log(folder, lens=MIR, location=PLACE)
    final = _with_leftovers(folder)
    before = fs._read_grouped([final], True)[final.name]
    assert set(OLD_ISO) | set(OLD_LENS) | set(OLD_PLACE) <= set(before)
    mine = _tags(final, *MINE, "-XMP-xmp:Rating")
    assert run() == 0
    out = capsys.readouterr().out
    assert "XMP-aux:LensID: 42 → (removed)" in out
    assert "EXIF:GPSAltitude: 300 m → (removed)" in out
    assert run("--write") == 0, capsys.readouterr().err
    after = fs._read_grouped([final], True)[final.name]
    assert not (set(OLD_LENS) | set(OLD_PLACE)) & set(after)
    assert {str(after[t]) for t in OLD_ISO} == {"200"}
    assert after["XMP-exif:DateTimeDigitized"].startswith("2026:03:02 10:01:07")
    assert after["EXIF:LensModel"] == "MIR 38B 65mm f/3.5"
    assert _still_there(mine, _tags(final, *MINE, "-XMP-xmp:Rating"))
    capsys.readouterr()
    assert run() == 0
    assert "0 of 3 final file(s) would change." in capsys.readouterr().out


@pytest.mark.parametrize("logged", [False, True])
def test_finals_keep_lens_and_place_details_when_neither_changes(filled, capsys, logged):
    folder, run = filled
    if logged:  # the log names the lens and place the file already has
        _log(folder, lens=MIR, location=PLACE)
        final = _with_leftovers(folder, "-EXIF:LensModel=MIR 38B 65mm f/3.5", "-GPSLatitude=47.7047556",
                                "-GPSLongitude=122.1135463", "-GPSLongitudeRef=W")
    else:
        _log(folder, lens=None)
        final = _with_leftovers(folder)
    before = fs._read_grouped([final], True)[final.name]
    assert run("--write") == 0, capsys.readouterr().err
    after = fs._read_grouped([final], True)[final.name]
    for tag in [*OLD_LENS, *OLD_PLACE]:
        assert after[tag] == before[tag], tag


def test_finals_write_fails_when_a_removed_value_is_still_there(filled, capsys, monkeypatch):
    folder, run = filled
    _log(folder, lens=MIR)
    _with_leftovers(folder)
    read, calls = fs._read_grouped, []

    def altered(paths, numeric):
        result = read(paths, numeric)
        calls.append(numeric)
        if len(calls) == 3:  # the read after the write
            result["Harbor R64 001-positive-final.tif"]["XMP-aux:LensID"] = 42
        return result

    monkeypatch.setattr(fs, "_read_grouped", altered)
    assert run("--write") == 1
    assert "XMP-aux:LensID: not removed" in capsys.readouterr().err


def _box(kind, data):
    return struct.pack(">I", len(data) + 8) + kind + data


def _superbox(kind, label, *content):
    uuid = kind + bytes.fromhex("00110010800000aa00389b71")
    return _box(b"jumb", _box(b"jumd", uuid + b"\x03" + label + b"\0") + b"".join(content))


CREDENTIALS = _superbox(b"c2pa", b"c2pa", _superbox(
    b"c2ma", b"urn:test",
    _superbox(b"cbor", b"c2pa.actions", _box(b"cbor", b"\xa1\x66action\x67created")),
    _superbox(b"json", b"test.json", _box(b"json", b'{"a":"b"}'))))


def _with_credentials(path):
    """A picture with a minimal Content Credentials block."""
    image = Image.new("RGB", (16, 16))
    if path.suffix == ".tif":
        ifd = ImageFileDirectory_v2()
        ifd.tagtype[0xCD41] = 7  # undefined bytes
        ifd[0xCD41] = CREDENTIALS
        image.save(path, tiffinfo=ifd)
    else:
        image.save(path)
        data = path.read_bytes()
        segment = b"JP" + struct.pack(">HI", 1, 1) + CREDENTIALS
        path.write_bytes(data[:2] + b"\xff\xeb" + struct.pack(">H", len(segment) + 2) + segment + data[2:])
    return path


@pytest.mark.parametrize("ext, removed", [("tif", True), ("jpg", False)])
def test_finals_write_says_when_content_credentials_go(filled, capsys, ext, removed):
    folder, run = filled
    for p in folder.glob("*-final*"):
        p.unlink()
    final = _with_credentials(folder / f"Harbor R64 001-final.{ext}")
    assert any(t.startswith("CBOR:") for t in fs._read_grouped([final], True)[final.name])
    assert run() == 0
    assert ("Writing will remove the Content Credentials from 1 of them." in capsys.readouterr().out) == removed
    assert run("--write") == 0, capsys.readouterr().err
    done = re.search(r"^Replaced and verified in .+$", capsys.readouterr().out, re.M).group()
    assert ("Content Credentials were removed from 1 of them" in done) == removed
    left = any(t.startswith("JUMBF:") for t in fs._read_grouped([final], True)[final.name])
    assert left != removed


def test_finals_write_fails_when_content_credentials_are_only_partly_gone(filled, capsys, monkeypatch):
    folder, run = filled
    final = _with_credentials(folder / "Harbor R64 001-positive-final.tif")
    read, calls = fs._read_grouped, []

    def altered(paths, numeric):
        result = read(paths, numeric)
        calls.append(numeric)
        if len(calls) == 3:  # the read after the write
            result[final.name]["JUMBF:JUMDLabel"] = "c2pa"
        return result

    monkeypatch.setattr(fs, "_read_grouped", altered)
    assert run("--write") == 1
    assert "CBOR:Action: changed though it should not" in capsys.readouterr().err


def test_finals_write_accepts_a_new_iptc_envelope_version(filled, capsys):
    folder, run = filled
    final = folder / "Harbor R64 001-positive-final.tif"
    _tif(final, *OLD, "-IPTC:CodedCharacterSet=UTF8")
    subprocess.run(["exiftool", "-q", "-overwrite_original", "-IPTC:EnvelopeRecordVersion=", str(final)], check=True)
    before = fs._read_grouped([final], True)[final.name]
    assert "IPTC:CodedCharacterSet" in before and "IPTC:EnvelopeRecordVersion" not in before
    assert run("--write") == 0, capsys.readouterr().err
    assert "IPTC:EnvelopeRecordVersion" in fs._read_grouped([final], True)[final.name]


def test_finals_name_a_lens_that_is_not_in_the_settings(filled, capsys):
    folder, run = filled
    _log(folder, lens={"id": 3, "make": "Zeiss Ikon", "model": "Flektogon 50mm f/4"})
    assert run() == 0
    out = capsys.readouterr().out
    assert out.count("unknown lens 'Flektogon 50mm f/4'; lens tags not written") == 2  # one per final
    assert not re.search(r"not in the log: .*lens", out)
    assert out.count('filmstamp add-lens "Flektogon 50mm f/4" --same-as <settings key>') == 1
    assert out.count('filmstamp add-lens "Flektogon 50mm f/4" --model') == 1
    assert "filmstamp lenses" in out


def test_finals_get_film_stock_filter_and_a_missing_artist(filled, capsys):
    folder, run = filled
    profile = folder.parents[2] / "p.toml"
    profile.write_text(profile.read_text() + '\n[keywords.parents]\nfilm_stock = "~FILM|~Filmstock"\n'
                       'filter = "~PHOTOGRAPHY|~Filter"\n')
    _log(folder, note="yellow filter", timeZoneId="Mars/Base", filters=[{"make": "Hoya", "model": "UV"}])
    first, second = (folder / n for n in NAMES[2:])
    flat = ["XMP-dc:Subject", "IPTC:Keywords", "XMP-lr:WeightedFlatSubject"]
    _tif(first, *OLD, "-XMP-lr:WeightedFlatSubject=Mine", "-XMP-lr:HierarchicalSubject=Film|Kodak Gold 200")
    _tif(second, "-XMP-dc:Subject=Mine", "-XMP-dc:Subject=Ilford FP4 Plus 125", "-IPTC:By-line=Someone Else")
    unlogged = (folder / "Harbor R64 002-final.tif").read_bytes()
    assert run() == 0
    out = capsys.readouterr().out
    assert out.count("IPTC:Keywords: add 'Kodak Gold 200', 'yellow filter'") == 1
    assert "EXIF:Artist: (none) → Jane Doe" in out
    assert "'Mars/Base' is not known" in out and "'Hoya UV' is not in [filters]" in out
    assert "expected 13" not in out and "no scan file mapped" not in out
    assert run("--write") == 0, capsys.readouterr().err

    new = ["Kodak Gold 200", "yellow filter"]
    got = fs._read_grouped([first, second], True)
    for tag in flat:
        assert got[first.name][tag] == ["Mine", *new], tag
    assert got[first.name]["XMP-lr:HierarchicalSubject"] == ["Film|Kodak Gold 200", "~PHOTOGRAPHY|~Filter|yellow filter"]
    assert got[first.name]["EXIF:Artist"] == got[first.name]["XMP-dc:Creator"] == "Jane Doe"
    # a keyword list made from nothing also repeats the keywords the file already has
    assert got[second.name]["XMP-dc:Subject"] == got[second.name]["IPTC:Keywords"] == ["Mine", "Ilford FP4 Plus 125", *new]
    assert "XMP-lr:WeightedFlatSubject" not in got[second.name]
    assert got[second.name]["XMP-lr:HierarchicalSubject"] == [
        "~FILM|~Filmstock|Kodak Gold 200", "~PHOTOGRAPHY|~Filter|yellow filter"]
    assert not {"EXIF:Artist", "XMP-dc:Creator"} & set(got[second.name])
    assert (folder / "Harbor R64 002-final.tif").read_bytes() == unlogged
    capsys.readouterr()
    assert run() == 0
    assert "0 of 3 final file(s) would change." in capsys.readouterr().out


def test_finals_get_only_the_missing_copyright_year(filled, capsys):
    folder, run = filled
    profile = folder.parents[2] / "p.toml"
    profile.write_text(profile.read_text().replace("© 2026 Jane Doe", "© {year} Jane Doe"))
    copies = ["EXIF:Copyright", "XMP-dc:Rights", "IPTC:CopyrightNotice"]
    first, second = (folder / n for n in NAMES[2:])
    third = folder / "Harbor R64 001-positive-final-3.tif"
    _tif(first, "-IPTC:CodedCharacterSet=UTF8", *[f"-{t}=© Jane Doe" for t in copies])
    _tif(second, "-EXIF:Copyright=© Jane Doe")
    _tif(third, "-EXIF:Copyright=© 2024 Jane Doe", "-XMP-dc:Rights=© Jane Doe")  # another year: all stays
    assert run() == 0
    out = capsys.readouterr().out
    assert out.count("Copyright: © Jane Doe → © 2026 Jane Doe") == 2
    assert out.count("copyright left as it is: '© 2024 Jane Doe'") == 1
    assert run("--write") == 0, capsys.readouterr().err
    got = fs._read_grouped([first, second, third], True)
    assert [got[first.name].get(t) for t in copies] == ["© 2026 Jane Doe"] * 3
    assert [got[second.name].get(t) for t in copies] == ["© 2026 Jane Doe", None, None]
    assert [got[third.name].get(t) for t in copies] == ["© 2024 Jane Doe", "© Jane Doe", None]
    capsys.readouterr()
    assert run() == 0
    assert "0 of 4 final file(s) would change." in capsys.readouterr().out


def test_finals_keep_a_copyright_in_another_language(filled, capsys):
    """ExifTool drops the other languages when the default text is written."""
    folder, run = filled
    profile = folder.parents[2] / "p.toml"
    profile.write_text(profile.read_text().replace("© 2026 Jane Doe", "© {year} Jane Doe"))
    path = folder / NAMES[2]
    _tif(path, "-EXIF:Copyright=© Jane Doe", "-XMP-dc:Rights=© Jane Doe", "-XMP-dc:Rights-de=© Jane Doe",
         "-XMP-dc:Rights-fr=© Jane Doe, tous droits réservés")
    copies = ["-EXIF:Copyright", "-XMP-dc:all"]
    before = {t: v for t, v in _tags(path, *copies).items() if "ight" in t}
    assert len(before) == 4
    assert run() == 0
    assert "copyright left as it is: the file also has it in another language (de, fr)" in capsys.readouterr().out
    assert run("--write") == 0, capsys.readouterr().err
    assert {t: v for t, v in _tags(path, *copies).items() if "ight" in t} == before
