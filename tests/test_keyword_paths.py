"""[keywords.parents]: film stock, format, camera and filter keywords written as full paths.

LightCraft files a plain keyword at the top level of its keyword list; Lightroom matched it
to an existing keyword. A path in XMP-lr:HierarchicalSubject lands in the same place in both.
"""

import shutil
import sys
from pathlib import Path

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import filmstamp as fs  # noqa: E402

CAMERA = {"make": "VEB Pentacon Dresden", "model": "Pentacon Six TL", "film_format": "6x6",
          "body_serial": "100001"}
IKONTA = {"make": "Zeiss Ikon", "model": "Ikonta 521/2", "keyword": "Zeiss Ikon Ikonta 521/2",
          "film_format": "6x9"}
STOCK = {"name": "Kodak Gold 200"}


def _profile(parents: dict | None = None, **keywords) -> dict:
    kw = {"emit_film_stock": True, "emit_film_format": False, "emit_camera": False, "emit_filter": True,
          "extra": [], **keywords}
    if parents is not None:
        kw["parents"] = parents
    return {
        "keywords": kw,
        "film_stocks": {"kodak gold": STOCK},
        "filters": {"red": {"name": "red filter"}},
        "where": {"root": "~WHERE"},
        "identity": {"artist": "Jane Doe"},
    }


def _record(tmp_path: Path | None = None, where=("USA", "Washington", "Redmond")) -> fs.FrameRecord:
    scan = []
    if tmp_path is not None:
        scan = [tmp_path / "Pentacon Six TL R65 001.tif"]
        Image.new("RGB", (8, 8), color=(10, 20, 30)).save(scan[0])
    return fs.FrameRecord(
        frame_number=1, scan_paths=scan, snap_path=None,
        date_time_original="2026:12:01 10:00:00", offset_time_original="-08:00",
        subsec_time_original="000", lens_key="biometar-80",
        lens={"make": "Zeiss Ikon", "model": "Biometar 80mm f/2.8 Zebra", "focal_length_mm": 80},
        fnumber=8.0, exposure_time="1/125", iso=200,
        gps=fs.gps_tags((47.6740, -122.1215)), caption=None, flags=[],
        where=list(where) if where else None,
    )


PARENTS = {"film_stock": "~FILM|~Filmstock", "filter": " ~PHOTOGRAPHY | ~Filter |"}


def test_without_parents_nothing_changes():
    profile = _profile(emit_film_format=True, emit_camera=True)
    assert fs.build_keywords(profile, IKONTA, STOCK, "red filter") == [
        "Kodak Gold 200", "6x9", "Zeiss Ikon Ikonta 521/2", "red filter",
    ]


def test_parents_turn_keywords_into_paths():
    profile = _profile(PARENTS)
    assert fs.build_keywords(profile, CAMERA, STOCK, "red filter") == [
        "~FILM|~Filmstock|Kodak Gold 200", "~PHOTOGRAPHY|~Filter|red filter",
    ]


def test_a_parent_that_is_not_text_is_refused():
    with pytest.raises(fs.FilmstampError, match="film_stock must be text"):
        fs.build_keywords(_profile({"film_stock": 3}), CAMERA, STOCK, "")
    with pytest.raises(fs.FilmstampError, match="must be a table"):
        fs.build_keywords(_profile("~FILM"), CAMERA, STOCK, "")
    problems = fs.validate_profile({**_profile({"stock": "~FILM"}), "safety_root": "/x",
                                    "time": {"timezone": "America/Los_Angeles"}})
    assert any("'stock' is not one of" in p for p in problems)


def test_subject_gets_names_and_hierarchy_gets_paths():
    keywords = ["~FILM|~Filmstock|Kodak Gold 200", "red filter"]
    record = _record()
    assert fs.frame_keywords(record, keywords) == ["Kodak Gold 200", "red filter", "Redmond"]
    assert fs.frame_hierarchy(record, keywords, "~WHERE") == [
        "~FILM|~Filmstock|Kodak Gold 200", "~WHERE|USA|Washington|Redmond",
    ]
    assert fs.frame_hierarchy(_record(where=None), ["red filter"], "~WHERE") == []


def test_merge_does_not_repeat_a_path_lightroom_already_wrote():
    tags = {"XMP-dc:Subject": ["Kodak Gold 200", "Redmond"],
            "XMP-lr:HierarchicalSubject": ["~FILM|~Filmstock|Kodak Gold 200", "~WHERE|USA|Washington|Redmond"]}
    existing = {"Subject": ["Kodak Gold 200", "Seattle"], "Keywords": [],
                "HierarchicalSubject": ["~FILM|~Filmstock|Kodak Gold 200", "~WHERE|USA|Washington|Seattle"]}
    merged = fs.merge_keyword_tags(tags, existing, "~WHERE")
    assert merged["XMP-lr:HierarchicalSubject"] == [
        "~FILM|~Filmstock|Kodak Gold 200", "~WHERE|USA|Washington|Redmond",
    ]


def test_a_forced_restamp_treats_the_parent_levels_as_its_own():
    profile = _profile(PARENTS)
    keywords = fs.build_keywords(profile, CAMERA, STOCK, "red filter")
    vocab = fs.keyword_vocabulary(profile, keywords)
    existing = {"Subject": ["Kodak Gold 200", "red filter"], "Keywords": [],
                "HierarchicalSubject": ["~FILM|~Filmstock|Kodak Gold 200", "~PHOTOGRAPHY|~Filter|red filter"]}
    tags = fs.build_frame_tags(_record(), CAMERA, {}, keywords, "~WHERE")
    _, unknown = fs.clean_keyword_tags(tags, existing, vocab, "~WHERE")
    assert unknown == []


def test_fill_adds_a_missing_path_but_never_a_second_place():
    keywords = ["~FILM|~Filmstock|Kodak Gold 200"]
    actual = {"Subject": ["Kodak Gold 200", "Seattle"], "HierarchicalSubject": ["~WHERE|USA|Washington|Seattle"]}
    add, _, _ = fs.fill_plan(_record(), CAMERA, {}, keywords, "~WHERE", actual, [])
    assert add["XMP-lr:HierarchicalSubject"] == ["~FILM|~Filmstock|Kodak Gold 200"]

    actual["HierarchicalSubject"].append("~FILM|~Filmstock|Kodak Gold 200")
    add, _, _ = fs.fill_plan(_record(), CAMERA, {}, keywords, "~WHERE", actual, [])
    assert "XMP-lr:HierarchicalSubject" not in add


def test_audit_finds_the_names_in_subject():
    keywords = ["~FILM|~Filmstock|Kodak Gold 200", "red filter"]
    statuses = fs.audit_statuses(_record(), CAMERA, {}, keywords, {"Subject": ["Kodak Gold 200", "red filter"]})
    assert statuses["keywords"] == "ok"


@pytest.mark.skipif(shutil.which("exiftool") is None, reason="needs ExifTool")
def test_write_stamps_paths_verifies_and_restamps_cleanly(tmp_path):
    profile = _profile(PARENTS)
    keywords = fs.build_keywords(profile, CAMERA, STOCK, "red filter")
    record = _record(tmp_path)

    result = fs.perform_write([record], CAMERA, profile, keywords, force=False)
    assert result.written_verified == record.scan_paths and not result.written_failed

    result = fs.perform_write([record], CAMERA, profile, keywords, force=True)
    assert result.written_verified == record.scan_paths and not result.written_failed

    tags = fs.read_tags_for_verification(record.scan_paths)[record.scan_paths[0].name]
    assert tags["Subject"] == ["Kodak Gold 200", "red filter", "Redmond"]
    assert tags["HierarchicalSubject"] == [
        "~FILM|~Filmstock|Kodak Gold 200", "~PHOTOGRAPHY|~Filter|red filter", "~WHERE|USA|Washington|Redmond",
    ]
