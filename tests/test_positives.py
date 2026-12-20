"""`filmstamp positives`: converted files move from subfolders into the roll folder."""

import os
import sys
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import filmstamp as fs  # noqa: E402


def _touch_img(path: Path, size: tuple[int, int] = (8, 8)) -> None:
    Image.new("RGB", size, color=(10, 20, 30)).save(path)


def _profile(tmp_path: Path) -> tuple[Path, Path]:
    """(safety root, profile path): a minimal profile that only sets the two paths."""
    root = tmp_path / "Local-RAW-Files"
    root.mkdir(exist_ok=True)
    profile = tmp_path / "roll-profile-test.toml"
    profile.write_text(
        f'safety_root = "{root}"\ndownloads_dir = "{tmp_path}"\n', encoding="utf-8"
    )
    return root, profile


def _colour_roll(tmp_path: Path, frames: int = 3, sub: str = "TIFF") -> tuple[Path, Path]:
    """A roll folder as SmartConvert leaves it: masters in the folder, the converted
    TIFFs under the same names in a subfolder."""
    root, profile = _profile(tmp_path)
    folder = root / "Pentacon" / "R56-7403"
    (folder / sub).mkdir(parents=True)
    for i in range(1, frames + 1):
        _touch_img(folder / f"Pentacon Six TL R56 {i:03d}.tif")
        _touch_img(folder / sub / f"Pentacon Six TL R56 {i:03d}.tif")
    return folder, profile


def _positives(folder: Path, profile: Path, *extra: str) -> int:
    return fs.main(["positives", str(folder), "--profile", str(profile), *extra])


def test_dry_run_moves_nothing(tmp_path, capsys):
    folder, profile = _colour_roll(tmp_path)
    assert _positives(folder, profile) == 0
    out = capsys.readouterr().out
    assert "Frame 1: TIFF/Pentacon Six TL R56 001.tif -> Pentacon Six TL R56 001-positive.tif" in out
    assert "Dry run: nothing moved" in out
    assert not list(folder.glob("*-positive.tif"))
    assert len(list((folder / "TIFF").iterdir())) == 3


def test_write_moves_files_and_removes_the_empty_subfolder(tmp_path):
    folder, profile = _colour_roll(tmp_path)
    assert _positives(folder, profile, "--write") == 0
    assert sorted(p.name for p in folder.glob("*-positive.tif")) == [
        f"Pentacon Six TL R56 {i:03d}-positive.tif" for i in (1, 2, 3)
    ]
    assert not (folder / "TIFF").exists()
    chosen = fs.select_sheet_files(folder, "56")
    assert all(f.tier == fs.TIER_POSITIVE for f in chosen.values())


def test_newest_file_per_frame_wins(tmp_path, capsys):
    folder, profile = _colour_roll(tmp_path, frames=1)
    cleaned = folder / "Cleaned" / "Pentacon Six TL R56 001 clean.tif"
    cleaned.parent.mkdir()
    _touch_img(cleaned)
    converted = folder / "TIFF" / "Pentacon Six TL R56 001.tif"
    os.utime(converted, (1_000_000, 1_000_000))
    os.utime(cleaned, (2_000_000, 2_000_000))
    assert _positives(folder, profile, "--write") == 0
    out = capsys.readouterr().out
    assert "Cleaned/Pentacon Six TL R56 001 clean.tif -> Pentacon Six TL R56 001-positive.tif" in out
    assert "older TIFF/Pentacon Six TL R56 001.tif is left where it is" in out
    assert converted.exists() and not cleaned.exists()


def test_same_age_is_refused(tmp_path, capsys):
    folder, profile = _colour_roll(tmp_path, frames=1)
    other = folder / "TIFF" / "Pentacon Six TL R56 001 copy.tif"
    _touch_img(other)
    stamp = (1_500_000, 1_500_000)
    os.utime(other, stamp)
    os.utime(folder / "TIFF" / "Pentacon Six TL R56 001.tif", stamp)
    assert _positives(folder, profile, "--write") == 1
    assert "no single newest file" in capsys.readouterr().err
    assert not list(folder.glob("*-positive.tif"))


def test_existing_positive_is_kept_unless_force(tmp_path, capsys):
    folder, profile = _colour_roll(tmp_path, frames=1)
    existing = folder / "Pentacon Six TL R56 001-positive.tif"
    _touch_img(existing, size=(4, 4))
    assert _positives(folder, profile, "--write") == 0
    out = capsys.readouterr().out
    assert "already exists" in out
    assert "Nothing to move: 1 frame(s) already have a -positive.tif." in out
    assert Image.open(existing).size == (4, 4)

    assert _positives(folder, profile, "--write", "--force") == 0
    assert Image.open(existing).size == (8, 8)
    parked = folder / "TIFF" / "Pentacon Six TL R56 001-positive.replaced.tif"
    assert parked.exists() and Image.open(parked).size == (4, 4)


def test_export_raw_and_hidden_folders_are_ignored(tmp_path, capsys):
    folder, profile = _colour_roll(tmp_path, frames=1, sub="Export")
    for sub in ("RAW", ".cache"):
        (folder / sub).mkdir()
        _touch_img(folder / sub / "Pentacon Six TL R56 001.tif")
    assert _positives(folder, profile, "--write") == 0
    assert "nothing to move" in capsys.readouterr().out
    assert not list(folder.glob("*-positive.tif"))


def test_problems_block_the_whole_write(tmp_path, capsys):
    folder, profile = _colour_roll(tmp_path, frames=2)
    (folder / "Pentacon Six TL R56 002.tif").unlink()  # frame 2 has no master
    _touch_img(folder / "TIFF" / "Pentacon Six TL R44 003.tif")  # another roll's frame
    assert _positives(folder, profile, "--write") == 1
    err = capsys.readouterr().err
    assert "Frame 2" in err and "no master scan" in err
    assert "the name says R44" in err
    assert not list(folder.glob("*-positive.tif"))
    assert len(list((folder / "TIFF").iterdir())) == 3


def test_old_roll_without_subfolders_changes_nothing(tmp_path, capsys):
    root, profile = _profile(tmp_path)
    folder = root / "Pentacon" / "R20-8008"
    folder.mkdir(parents=True)
    _touch_img(folder / "Pentacon Six TL R20 001.tif")
    (folder / "Export").mkdir()
    _touch_img(folder / "Export" / "Title R20-001.jpg")
    (folder / "R20.pdf").write_bytes(b"x")
    assert _positives(folder, profile, "--write") == 0
    assert "nothing to move" in capsys.readouterr().out
    assert sorted(p.name for p in folder.iterdir()) == ["Export", "Pentacon Six TL R20 001.tif", "R20.pdf"]
