#!/usr/bin/env python3
"""filmstamp — pre-import metadata stamper for film log exports (afilm, Exif Notes).

docs/how-it-works.md describes what it does.
"""

from __future__ import annotations

import argparse
import base64
import fnmatch
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile
import zlib
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from fractions import Fraction
from pathlib import Path
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader
import tomlkit
from timezonefinder import TimezoneFinder

NAS_BLOCK_MARKER = "/Photography/RAW Files/"
AFILM = "afilm"
EXIF_NOTES = "exifnotes"
DEFAULT_EXTENSIONS = (".tif", ".tiff")
EXIT_ARCHIVE_FAILED = 3  # stamping verified; only the archive copy of the export failed
TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"


class FilmstampError(Exception):
    """A hard-stop condition: the tool refuses to guess."""


class UnknownLensError(FilmstampError):
    """A recorded lens name that the profile does not have."""


def _require(d: dict, key: str, context: str) -> object:
    """Same hard-stop discipline as every other malformed-field case: never a bare KeyError."""
    try:
        return d[key]
    except KeyError:
        raise FilmstampError(f"Malformed export: missing required field {key!r} {context}.") from None


# ---------------------------------------------------------------------------
# Normalisation: spacing and case in gear names carry no meaning
# ---------------------------------------------------------------------------

def normalize_gear(raw: str) -> str:
    return re.sub(r"\s+", " ", raw.strip()).casefold()


# ---------------------------------------------------------------------------
# Profile
# ---------------------------------------------------------------------------

def load_profile(path: Path) -> dict:
    if not path.exists():
        raise FilmstampError(
            f"No settings file at {path}. Copy roll-profile.example.toml there and edit it, "
            "or save it from the app's Settings tab."
        )
    with path.open("rb") as fh:
        return tomllib.load(fh)


def resolve_camera(raw_name: str, profile: dict) -> tuple[str, dict]:
    key = normalize_gear(raw_name)
    for cam_key, cam in profile.get("cameras", {}).items():
        if normalize_gear(cam_key) == key:
            return cam_key, cam
    raise FilmstampError(
        f"Unresolved camera {raw_name!r} (normalised {key!r}). "
        f'Add [cameras."{key}"] to the profile.'
    )


def resolve_lens(raw_name: str, camera: dict, profile: dict) -> tuple[str, dict, bool]:
    """Returns (lens_key, lens_dict, used_fallback)."""
    lenses = profile.get("lenses", {})
    normalized = normalize_gear(raw_name)

    if normalized == "":
        lookup_key = camera.get("default_lens")
        if not lookup_key or lookup_key not in lenses:
            raise FilmstampError(
                "Empty lensName and camera has no valid default_lens in profile."
            )
        # A fixed-lens body (Ikonta) always logs an empty lensName: the default is
        # the lens, not a fallback, so it must not raise LENS-FALLBACK.
        used_fallback = not camera.get("fixed_lens", False)
    else:
        used_fallback = False
        lookup_key = next(
            (k for k in lenses if normalize_gear(k) == normalized), None
        )
        if lookup_key is None:
            raise UnknownLensError(
                f"Unresolved lens {raw_name!r} (normalised {normalized!r}). "
                f'Add [lenses."{normalized}"] to the profile — never guessed.'
            )

    entry = lenses[lookup_key]
    seen = {lookup_key}
    while "alias_of" in entry:
        target = entry["alias_of"]
        if target in seen or target not in lenses:
            raise FilmstampError(
                f"Broken lens alias chain starting at {lookup_key!r} -> {target!r}."
            )
        seen.add(target)
        lookup_key = target
        entry = lenses[target]

    return lookup_key, entry, used_fallback


def concrete_lenses(profile: dict) -> dict[str, dict]:
    """Lens entries that are real lenses (not aliases), key -> entry."""
    return {k: v for k, v in profile.get("lenses", {}).items() if "alias_of" not in v}


def parse_lens_specs(
    specs: list[str], sources: list, camera: dict, profile: dict
) -> dict[int, str]:
    """--lens values -> {frame number: lens key}. Only frames whose logged lens name is
    empty can be given a lens; naming a frame that already has one is an error."""
    if not specs:
        return {}
    blank = sorted(s.number for s in sources if normalize_gear(s.lens_name) == "")
    chosen: dict[int, str] = {}
    for spec in specs:
        frames_part, sep, key = spec.rpartition("=")
        key = key.strip()
        try:
            resolved_key, _, _ = resolve_lens(key, camera, profile)
        except FilmstampError:
            raise FilmstampError(
                f"--lens {key!r} is not a lens in the profile. Known: "
                f"{', '.join(concrete_lenses(profile))}."
            ) from None
        if not sep:
            numbers = blank
        else:
            try:
                numbers = [int(n) for n in frames_part.split(",") if n.strip()]
            except ValueError:
                raise FilmstampError(f"--lens {spec!r}: frames must be numbers like 5,6,9.") from None
            wrong = [n for n in numbers if n not in blank]
            if wrong:
                raise FilmstampError(
                    f"--lens {spec!r}: frame(s) {wrong} already have a lens in the film log "
                    "(or are not logged); only frames with no recorded lens can be given one."
                )
        for n in numbers:
            chosen[n] = resolved_key
    return chosen


def resolve_film_stock(roll_name: str, profile: dict) -> tuple[dict | None, bool]:
    """Longest case-insensitive alias match against the roll name. Returns (stock, warned)."""
    haystack = normalize_gear(roll_name)
    candidates = sorted(
        profile.get("film_stocks", {}).items(), key=lambda kv: len(kv[0]), reverse=True
    )
    for alias, stock in candidates:
        if alias.casefold() in haystack:
            return stock, False
    return None, True


def parse_roll_number(name: str) -> str | None:
    match = re.match(r"^R(\d+)", name.strip())
    return match.group(1) if match else None


# ---------------------------------------------------------------------------
# Field parsing
# ---------------------------------------------------------------------------

def parse_aperture(raw: str) -> float:
    if not raw.startswith("f/"):
        raise FilmstampError(f"Malformed aperture {raw!r}: expected 'f/<number>'.")
    try:
        return float(raw[2:])
    except ValueError as exc:
        raise FilmstampError(f"Malformed aperture {raw!r}: expected 'f/<number>'.") from exc


_FRACTION_RE = re.compile(r"^\d+/\d+$")
_BARE_INT_RE = re.compile(r"^\d+$")
_SECONDS_RE = re.compile(r"^(\d+(?:\.\d+)?)[\"\u201c\u201d\u2033]$")  # 4" or 0.5"; typed quotes may be curly


def parse_shutter(raw: str) -> str:
    if _FRACTION_RE.match(raw):
        return raw
    seconds = _SECONDS_RE.match(raw)
    if seconds and float(seconds.group(1)) > 0:
        return seconds.group(1)
    if "." in raw:
        try:
            float(raw)
            return raw
        except ValueError:
            pass
    if _BARE_INT_RE.match(raw):
        # Could be seconds or the lower half of a fraction, so it is not guessed.
        raise FilmstampError(
            f"Malformed shutterSpeed {raw!r}: bare integer, may be a seconds value — "
            "write 4\" for seconds or 1/4 for a fraction."
        )
    raise FilmstampError(
        f"Malformed shutterSpeed {raw!r}: expected 'N/M', a decimal seconds value or seconds like 4\"."
    )


_STOPS_RE = re.compile(r"^([+-]?)(?:(\d+)(?: (\d+/[1-9]\d*))?|(\d+/[1-9]\d*))$")


def parse_iso(iso: int, pull_push: str) -> int:
    """The film speed pushed or pulled by "1", "-2", "+1 1/3" or "-2/3" stops, calculated
    exactly rather than taken from the usual series: 400 pushed 1 1/3 is 1008."""
    match = _STOPS_RE.match(pull_push)
    if not match:
        raise FilmstampError(f"Malformed pullPush {pull_push!r}: expected stops like '1', '-2' or '+1 1/3'.")
    sign, whole, part, fraction = match.groups()
    stops = Fraction(whole or 0) + Fraction(part or fraction or 0)
    return round(iso * 2 ** float(-stops if sign == "-" else stops))


def gps_tags(location: tuple[float, float] | None) -> dict | None:
    if location is None:
        return None
    lat, lon = location
    return {
        "lat": lat,
        "lat_ref": "N" if lat >= 0 else "S",
        "lon": lon,
        "lon_ref": "E" if lon >= 0 else "W",
    }


# ---------------------------------------------------------------------------
# Frame source data
# ---------------------------------------------------------------------------

@dataclass
class FrameSource:
    number: int
    lens_name: str
    aperture: str
    shutter_speed: str
    date_local: datetime
    note: str
    location: tuple[float, float] | None
    filters: tuple[str, ...] = ()  # [filters] names, from the note or else the lens field
    filter_from_note: bool = False  # the note or the recorded filter list settles it, even as "none"
    zone_name: str = ""  # the time zone recorded with the frame
    remarks: tuple[str, ...] = ()  # warnings about what the log says of this frame


def filter_in_lens_field(raw: str, profile: dict) -> str:
    """The [filters] name the logged lens field holds, in the profile's spelling, or ""."""
    key = normalize_gear(raw)
    names = (f.get("name", "") for f in profile.get("filters", {}).values())
    return next((n for n in names if n and normalize_gear(n) == key), "")


def filters_in_note(note: str, profile: dict) -> tuple[tuple[str, ...], bool]:
    """(filters the note names, whether the note settles the question). "no filter",
    "without filter" and "without yellow filter" settle it as none."""
    text = normalize_gear(note)
    named: list[str] = []
    settled = re.search(r"\b(?:no|without) filters?\b", text) is not None
    for entry in profile.get("filters", {}).values():
        name = entry.get("name", "")
        if not name:
            continue
        pattern = re.escape(normalize_gear(name)) + r"(?!\w)"
        if re.search(r"\b(?:no|without) (?:a |the )?" + pattern, text):
            settled = True
        elif re.search(r"(?<!\w)" + pattern, text):
            named.append(name)
    return tuple(named), settled or bool(named)


def recorded_filters(number: str, frame: dict, profile: dict) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(filters from the frame's filter list, warnings). A filter counts when its model, or
    make and model, is a name or a key in [filters]. Accessories only give a warning."""
    named: list[str] = []
    remarks: list[str] = []
    for item in frame.get("filters", []):
        if item["type"] != "Filter":
            kind = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", item["type"]).lower()
            remarks.append(
                f"Frame {number}: {kind} {item['full_name']!r} was on the lens and is not written; "
                "aperture and focal length are those of the lens alone."
            )
            continue
        spellings = {normalize_gear(item["full_name"]), normalize_gear(item["model"])} - {""}
        match = next(
            (f["name"] for key, f in profile.get("filters", {}).items()
             if f.get("name") and spellings & {normalize_gear(key), normalize_gear(f["name"])}), None,
        )
        if match is None:
            remarks.append(
                f"Frame {number}: the recorded filter {item['full_name']!r} is not in [filters]; "
                "no filter read from it."
            )
        elif match not in named:
            named.append(match)
    return tuple(named), tuple(remarks)


_CORRECTABLE = {"shutter": ("shutterSpeed", "shutter speed", parse_shutter),
                "aperture": ("aperture", "aperture", parse_aperture)}


def unreadable_values(roll: dict) -> list[str]:
    """One line per typed value in the log that cannot be read, in frame order."""
    lines: list[str] = []
    for key, f in sorted(roll.get("frames", {}).items(), key=lambda item: int(item[0])):
        for field_name, label, parse in (_CORRECTABLE["aperture"], _CORRECTABLE["shutter"]):
            raw = _require(f, field_name, f"on frame {key}")
            try:
                parse(raw)
            except FilmstampError:
                lines.append(f"Frame {key}: {label} {raw!r} is not readable.")
    return lines


def correct_export(export_path: Path, changes: list[str]) -> list[str]:
    """Apply "<frame>:shutter=1/125" / "<frame>:aperture=f/8" changes to an export. All are
    checked before anything is written; the first original is kept as "<name>.orig". The
    export keeps its own format: Exif Notes has apertures without "f/" and marks seconds."""
    zipped = export_path.suffix.lower() == ".zip"
    export_format, member, roll = read_export(export_path)
    native = export_format == EXIF_NOTES
    if native:
        adapt_exif_notes(roll)  # stops when a frame number is not unique
        frames = {str(f["count"]): f for f in roll["frames"]}
    else:
        frames = roll["frames"]

    done: list[str] = []
    for change in changes:
        match = re.match(r"^(\d+):(shutter|aperture)=(.+)$", change.strip())
        if not match:
            raise FilmstampError(f"Cannot read the change {change!r}: use <frame>:shutter=1/125 or <frame>:aperture=f/8.")
        frame, kind, value = match.group(1), match.group(2), match.group(3).strip()
        if frame not in frames:
            raise FilmstampError(f"The export has no frame {frame}.")
        field_name, label, parse = _CORRECTABLE[kind]
        if kind == "aperture" and not value.startswith("f/"):
            value = f"f/{value}"
        parsed = parse(value)
        if native:
            field_name = kind
            value = value.removeprefix("f/") if kind == "aperture" else parsed if "/" in parsed else f'{parsed}"'
        done.append(f"Frame {frame}: {label} {frames[frame].get(field_name)!r} -> {value!r}")
        frames[frame][field_name] = value

    data = json.dumps(roll, indent=4 if native else 2, ensure_ascii=False).encode("utf-8")
    backup = export_path.with_name(export_path.name + ".orig")
    if not backup.exists():
        shutil.copy2(export_path, backup)
    tmp = _temp_sibling(export_path)
    if zipped:
        with zipfile.ZipFile(export_path) as src, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as dst:
            for info in src.infolist():
                dst.writestr(info, data if info.filename == member else src.read(info))
    else:
        tmp.write_bytes(data)
    os.replace(tmp, export_path)
    return done


def load_frames(roll: dict, profile: dict | None = None) -> list[FrameSource]:
    """With a profile, each frame's filter is read from its note, else from a lens field
    naming a filter. Such a lens field is never a lens."""
    unreadable = unreadable_values(roll)
    if unreadable:
        raise FilmstampError(
            "\n".join(unreadable) + "\nCorrect them in the export: filmstamp correct R## "
            "<frame>:shutter=1/125 <frame>:aperture=f/5.6\nSeconds are written with a quote: 4\" or 0.5\"."
        )
    sources = []
    for key, f in roll.get("frames", {}).items():
        loc = f.get("location")
        location = (loc["latitude"], loc["longitude"]) if loc else None
        raw_date = _require(f, "date", f"on frame {key}")
        try:
            date_local = datetime.fromisoformat(raw_date)
        except ValueError as exc:
            raise FilmstampError(f"Malformed date {raw_date!r} on frame {key}.") from exc
        lens_name = f.get("lensName", "")
        if profile and "lensGear" in f:
            lens_name = match_gear("lens", f["lensGear"], profile.get("lenses", {}), "lens_serial")
        lens_filter = filter_in_lens_field(lens_name, profile) if profile else ""
        noted, from_note = filters_in_note(f.get("note", ""), profile) if profile else ((), False)
        listed, remarks = recorded_filters(key, f, profile) if profile else ((), ())
        if listed:
            noted, from_note = listed, True
        zone_name = f.get("timeZoneId", "")
        if zone_name and not is_zone(zone_name):
            remarks += (f"Frame {key}: the recorded time zone {zone_name!r} is not known; not used.",)
            zone_name = ""
        sources.append(
            FrameSource(
                number=int(key),
                lens_name="" if lens_filter else lens_name,
                filters=noted if from_note else ((lens_filter,) if lens_filter else ()),
                filter_from_note=from_note,
                aperture=_require(f, "aperture", f"on frame {key}"),
                shutter_speed=_require(f, "shutterSpeed", f"on frame {key}"),
                date_local=date_local,
                note=f.get("note", ""),
                location=location,
                zone_name=zone_name,
                remarks=remarks,
            )
        )
    sources.sort(key=lambda fr: fr.number)
    return sources


# ---------------------------------------------------------------------------
# Timezone resolution
# ---------------------------------------------------------------------------

METHOD_LABELS = {
    "tz-override": "--tz override",
    "recorded": "recorded in the log",
    "derived": "derived from GPS",
    "profile-default": "profile default",
}


@dataclass
class DayZone:
    zone: ZoneInfo
    zone_name: str
    derived: bool
    mismatch: bool
    method: str  # one of METHOD_LABELS


def is_zone(name: str) -> bool:
    try:
        ZoneInfo(name)
    except Exception:  # unknown, malformed, or a folder of the zone database
        return False
    return True


_timezone_finder: TimezoneFinder | None = None


def _tf() -> TimezoneFinder:
    global _timezone_finder
    if _timezone_finder is None:
        _timezone_finder = TimezoneFinder()
    return _timezone_finder


def resolve_day_zones(
    frames: list[FrameSource], profile: dict, tz_override: str | None
) -> tuple[dict[date, DayZone], list[str]]:
    warnings: list[str] = []
    fallback_name = profile["time"]["timezone"]

    if tz_override:
        zone = ZoneInfo(tz_override)
        result = DayZone(
            zone=zone, zone_name=tz_override, derived=False, mismatch=False, method="tz-override"
        )
        return {fr.date_local.date(): result for fr in frames}, warnings

    derive_enabled = profile["time"].get("derive_timezone_from_gps", True)

    by_day: dict[date, list[FrameSource]] = {}
    for fr in frames:
        by_day.setdefault(fr.date_local.date(), []).append(fr)

    results: dict[date, DayZone] = {}
    for day, day_frames in sorted(by_day.items()):
        recorded = [f.zone_name for f in sorted(day_frames, key=lambda f: f.date_local) if f.zone_name]
        if recorded:
            if len(set(recorded)) > 1:
                warnings.append(
                    f"{day.isoformat()}: frames recorded in several time zones "
                    f"({', '.join(sorted(set(recorded)))}); each frame keeps its own."
                )
            results[day] = DayZone(
                zone=ZoneInfo(recorded[0]), zone_name=recorded[0], derived=False,
                mismatch=recorded[0] != fallback_name, method="recorded",
            )
            continue
        zone_name = fallback_name
        derived = False
        if derive_enabled:
            for fr in sorted(day_frames, key=lambda f: f.date_local):
                if fr.location is not None:
                    found = _tf().timezone_at(lat=fr.location[0], lng=fr.location[1])
                    if found:
                        zone_name = found
                        derived = True
                    break
        mismatch = derived and zone_name != fallback_name
        if mismatch:
            warnings.append(
                f"{day.isoformat()}: timezone derived as {zone_name} "
                f"(profile default is {fallback_name})"
            )
        method = "derived" if derived else "profile-default"
        results[day] = DayZone(
            zone=ZoneInfo(zone_name), zone_name=zone_name, derived=derived, mismatch=mismatch, method=method
        )
    return results, warnings


def format_capture_time(dt_local: datetime, zone: ZoneInfo) -> tuple[str, str, str]:
    aware = dt_local.replace(tzinfo=zone)
    offset_minutes = int(aware.utcoffset().total_seconds() // 60)
    sign = "+" if offset_minutes >= 0 else "-"
    offset_minutes = abs(offset_minutes)
    offset_str = f"{sign}{offset_minutes // 60:02d}:{offset_minutes % 60:02d}"
    stamp = dt_local.strftime("%Y:%m:%d %H:%M:%S")
    subsec = f"{dt_local.microsecond // 1000:03d}"
    return stamp, offset_str, subsec


# ---------------------------------------------------------------------------
# Frame <-> file mapping
# ---------------------------------------------------------------------------

_FRAME_NUM_RE = re.compile(r"(\d+)(?!.*\d)")


# A finished file exported from Lightroom: "<scan name>-final", and "-final-2", "-final-3"
# for further versions of the same frame. Only Fill's final-files mode works on these.
_FINAL_RE = re.compile(r"-final(?:-\d+)?$", re.IGNORECASE)


def is_final(path: Path) -> bool:
    return bool(_FINAL_RE.search(path.stem))


def scan_stem(filename: str) -> str:
    """The name without extension and without the final-file ending."""
    return _FINAL_RE.sub("", Path(filename).stem)


def parse_frame_number(filename: str) -> int | None:
    match = _FRAME_NUM_RE.search(scan_stem(filename))
    return int(match.group(1)) if match else None


def load_map_file(path: Path) -> dict[str, int]:
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    return {k: int(v) for k, v in data.items()}


def build_mapping(
    scan_dir: Path,
    frame_numbers: list[int],
    offset: int,
    map_path: Path | None,
    extensions: tuple[str, ...],
    include_glob: str | None = None,
) -> tuple[dict[int, list[Path]], list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    all_files = sorted(
        p for p in scan_dir.iterdir()
        if p.is_file() and p.suffix.lower() in extensions and not is_final(p)
    )
    if include_glob:
        included = [p for p in all_files if fnmatch.fnmatch(p.name, include_glob)]
        if included:
            files = included
        else:
            files = all_files
            if all_files:
                warnings.append(
                    f"--include {include_glob!r} matched no files; falling back to all "
                    f"{len(all_files)} file(s) matching --ext."
                )
    else:
        files = all_files
    overrides = load_map_file(map_path) if map_path else {}

    # A file named in --map explains away the gap at its *natural* (un-overridden)
    # frame number — e.g. overriding "…004-positive.tif" to frame 5 explains why
    # frame 4 has no file of its own. A --map used for something unrelated must not
    # suppress a genuine gap elsewhere in the roll.
    explained_gaps: set[int] = set()
    for filename, dest_frame in overrides.items():
        natural = parse_frame_number(filename)
        if natural is not None and natural + offset != dest_frame:
            explained_gaps.add(natural + offset)

    # A frame maps to every file whose parsed frame number matches, not to one — the
    # source scan and the converted positive are the same exposure and both get
    # identical metadata. Multiple files per frame is normal, not an error.
    mapping: dict[int, list[Path]] = {}
    for f in files:
        if f.name in overrides:
            frame_no = overrides[f.name]
        else:
            parsed = parse_frame_number(f.name)
            if parsed is None:
                errors.append(f"Could not parse a frame number from filename {f.name!r}.")
                continue
            frame_no = parsed + offset
        mapping.setdefault(frame_no, []).append(f)

    # Counts compare frames to frames, never files to frames.
    frame_set = set(frame_numbers)
    mapped_set = set(mapping)
    max_frame = max(frame_set) if frame_set else 0

    missing = sorted(frame_set - mapped_set - explained_gaps)

    # Trailing-excess case: files map to frames 1..n but the roll only
    # logs 1..m (m < n) — an under-logged roll, not a data error, PROVIDED every
    # logged frame 1..m already has a file. If any logged frame is still missing
    # (mid-roll gap or otherwise), an unexplained excess above m is left as a hard
    # error rather than guessing which problem to report.
    unknown = sorted(mapped_set - frame_set)
    # Files with no log entry are accepted anywhere in the roll — end or middle — as
    # long as every logged frame has a file. Then the numbering is demonstrably in
    # step and the extras are frames that simply were not entered in the app. If a
    # logged frame is ALSO missing, the numbering is suspect and it stays a hard error.
    unlogged_files: list[int] = []
    if unknown and not missing:
        unlogged_files = unknown
        unknown = []

    if unknown:
        errors.append(
            f"File(s) map to frame number(s) not present in the roll: {unknown}. "
            "Resolve with --offset or --map."
        )

    if unlogged_files:
        warnings.append(
            f"Not logged: frame(s) {unlogged_files} — date + camera data copied from neighbours."
        )
    if missing:
        sorted_frames = sorted(frame_set)
        is_trailing_shortfall = missing == sorted_frames[-len(missing):]
        if is_trailing_shortfall:
            warnings.append(
                f"Partially scanned roll: frame(s) {missing} have no file yet. "
                "Stamping the frames that are present."
            )
        else:
            errors.append(
                f"Frame(s) {missing} have no matching file, and the gap is not a "
                "trailing shortfall (a scan may be missing from the middle of the "
                "roll). Resolve with --offset or --map."
            )

    return mapping, errors, warnings


# ---------------------------------------------------------------------------
# Frame records
# ---------------------------------------------------------------------------

@dataclass
class FrameRecord:
    frame_number: int
    scan_paths: list[Path]
    snap_path: Path | None
    date_time_original: str
    offset_time_original: str
    subsec_time_original: str
    lens_key: str
    lens: dict
    fnumber: float | None
    exposure_time: str
    iso: int | None
    gps: dict | None
    caption: str | None
    flags: list[str]
    # A scan the film log has no entry for: date and camera data (lens, aperture,
    # shutter, ISO) are copied from the neighbouring logged frame; no GPS, no caption.
    inferred: bool = False
    # Place hierarchy from GPS, e.g. ["USA", "Arizona", "Sedona"]; None = no GPS or no match.
    where: list[str] | None = None
    unknown_lens: str = ""  # fill only: a lens name the profile does not have
    filter_keywords: list[str] = field(default_factory=list)  # this frame's own, as written
    filter_from_note: bool = False  # then these replace any roll-wide filter
    filter_vocab: tuple[str, ...] = ()  # every [filters] name


def lookup_where(records: list["FrameRecord"], profile: dict) -> list[str]:
    """Fill record.where from GPS using the offline GeoNames table, translated to the
    catalog's spelling through [where] in the profile. Returns notices for names the
    catalog doesn't know yet. Without a [where] table in the profile nothing is done."""
    cfg = profile.get("where")
    if not cfg:
        return []
    todo = [r for r in records if r.gps is not None]
    if not todo:
        return []
    import reverse_geocoder  # imported late: loads a ~30 MB table
    hits = reverse_geocoder.search([(r.gps["lat"], r.gps["lon"]) for r in todo], mode=1)
    countries = cfg.get("countries", {})
    rename = cfg.get("rename", {})
    known = set(cfg.get("known", []))
    notices: list[str] = []
    seen: set[str] = set()
    for r, hit in zip(todo, hits):
        country = countries.get(hit["cc"])
        if country is None:
            note = f"Country code {hit['cc']!r} is not in [where.countries]; no place keyword."
            if note not in seen:
                seen.add(note)
                notices.append(note)
            continue
        path = [country]
        for part in (hit["admin1"], hit["name"]):
            part = rename.get(part, part)
            if part:
                path.append(part)
        r.where = path
        new = [p for p in path[1:] if known and p not in known]
        for name in new:
            note = f"Place {name!r} is not in [where] known list; it will be a new keyword."
            if note not in seen:
                seen.add(note)
                notices.append(note)
    return notices


def keyword_leaf(keyword: str) -> str:
    """The keyword's own name: the last level of a `Parent|Child|Name` path."""
    return keyword.rsplit("|", 1)[-1]


def keyword_paths(keywords: list[str]) -> list[str]:
    """The keywords given as full paths through [keywords.parents]."""
    return [k for k in keywords if "|" in k]


def with_frame_filter(record: "FrameRecord", keywords: list[str]) -> list[str]:
    """The roll's keywords plus this frame's filter. A filter settled by the frame's note
    replaces the roll-wide one."""
    if record.filter_from_note:
        keywords = [k for k in keywords if keyword_leaf(k) not in record.filter_vocab]
    return keywords + [k for k in record.filter_keywords if k not in keywords]


def filter_label(record: "FrameRecord", keywords: list[str]) -> str:
    """The filter(s) a frame ends up with, for the dry-run listings."""
    names = [keyword_leaf(k) for k in with_frame_filter(record, keywords)]
    return ", ".join(n for n in names if n in record.filter_vocab) or "none"


def frame_keywords(record: "FrameRecord", keywords: list[str]) -> list[str]:
    """XMP-dc:Subject and IPTC:Keywords: every keyword by its own name (a path gives its
    last level), then the place name."""
    return [keyword_leaf(k) for k in with_frame_filter(record, keywords)] + ([record.where[-1]] if record.where else [])


def where_hierarchy(record: "FrameRecord", profile_root: str) -> list[str]:
    return [f"{profile_root}|" + "|".join(record.where)] if record.where else []


def frame_hierarchy(record: "FrameRecord", keywords: list[str], where_root: str) -> list[str]:
    """XMP-lr:HierarchicalSubject: the keyword paths, then the place path. Lightroom and
    LightCraft both file a keyword under its path; LightCraft puts a keyword that comes
    without one at the top level of its keyword list."""
    return keyword_paths(with_frame_filter(record, keywords)) + where_hierarchy(record, where_root)


def build_frame_records(
    roll: dict,
    profile: dict,
    camera: dict,
    mapping: dict[int, list[Path]],
    snaps_dir: Path | None,
    tz_override: str | None,
    lens_choices: dict[int, str] | None = None,
    fill: bool = False,
) -> tuple[list[FrameRecord], list[str], dict[date, DayZone]]:
    warnings: list[str] = []
    lens_choices = lens_choices or {}

    def lens_for(src: FrameSource) -> tuple[str, dict, bool]:
        """The logged lens name when there is one; else the lens picked with --lens; else
        the camera's default_lens, provisionally (flagged, and a write refuses it).
        For fill, a fixed-lens camera always gets its default_lens, and an unknown lens
        name gives an empty lens instead of stopping."""
        if fill and camera.get("fixed_lens"):
            return resolve_lens("", camera, profile)
        if normalize_gear(src.lens_name) == "" and src.number in lens_choices:
            key, lens, _ = resolve_lens(lens_choices[src.number], camera, profile)
            return key, lens, False
        try:
            return resolve_lens(src.lens_name, camera, profile)
        except UnknownLensError:
            if not fill:
                raise
            return "", {}, False
    sources = load_frames(roll, profile)

    filter_vocab = tuple(f["name"] for f in profile.get("filters", {}).values() if f.get("name"))
    emit_filter = profile.get("keywords", {}).get("emit_filter", True)

    for src in sources:
        warnings.extend(src.remarks)
        if not src.filter_from_note and re.search(r"\bfilters?\b", normalize_gear(src.note)):
            warnings.append(
                f"Frame {src.number}: the note {src.note.strip()!r} mentions a filter that is "
                "not in [filters]; no filter read from it."
            )

    expected_frames = camera.get("expected_frames")
    if expected_frames is not None and len(sources) != expected_frames:
        warnings.append(
            f"Roll logs {len(sources)} frame(s), expected {expected_frames} for "
            f"{camera.get('model', 'this camera')}. Confirm manually."
        )

    day_zones, tz_warnings = resolve_day_zones(sources, profile, tz_override)
    warnings.extend(tz_warnings)

    def zone_for(src: FrameSource) -> ZoneInfo:
        day_zone = day_zones[src.date_local.date()]
        return ZoneInfo(src.zone_name) if src.zone_name and day_zone.method == "recorded" else day_zone.zone

    threshold = profile["time"].get("burst_threshold_seconds", 15)
    if is_exif_notes(roll) and not roll["iso"]:
        raise FilmstampError(
            "The export has no ISO, neither on the roll nor on its film stock. Set the roll's ISO in "
            "Exif Notes and export it again."
        )
    iso = parse_iso(_require(roll, "iso", "on the roll"), _require(roll, "pullPush", "on the roll"))

    records: list[FrameRecord] = []
    burst_count = 0
    prev: FrameSource | None = None
    for src in sources:
        flags: list[str] = []

        is_burst = prev is not None and abs((src.date_local - prev.date_local).total_seconds()) < threshold
        if is_burst:
            flags.append("BURST")
        prev = src

        scan_paths = sorted(mapping.get(src.number, []))
        if not scan_paths:
            warnings.append(f"Frame {src.number}: no scan file mapped; skipped.")
            continue

        # Only count frames that actually appear (and are flagged) in the output —
        # a frame skipped here for lack of a scan never becomes a visible BURST row.
        if is_burst:
            burst_count += 1

        lens_key, lens, used_fallback = lens_for(src)
        unknown_lens = "" if lens_key else src.lens_name.strip()
        if used_fallback:
            flags.append("LENS-FALLBACK")
            warnings.append(
                f"Frame {src.number}: no lens recorded; shown as default_lens ({lens_key}) "
                "until you pick one (--lens)."
            )
        elif src.number in lens_choices and normalize_gear(src.lens_name) == "":
            flags.append("LENS-CHOSEN")

        fnumber = parse_aperture(src.aperture)
        exposure_time = parse_shutter(src.shutter_speed)

        day_zone = day_zones[src.date_local.date()]
        stamp, offset_str, subsec = format_capture_time(src.date_local, zone_for(src))
        if day_zone.mismatch and day_zone.derived:
            flags.append("TZ-DERIVED")

        gps = gps_tags(src.location)
        if gps is None:
            flags.append("NO-GPS")

        caption = src.note.strip() or None

        snap_path = None
        if snaps_dir is not None:
            candidate = snaps_dir / f"{src.number}.jpg"
            if candidate.exists():
                snap_path = candidate

        records.append(
            FrameRecord(
                frame_number=src.number,
                scan_paths=scan_paths,
                snap_path=snap_path,
                date_time_original=stamp,
                offset_time_original=offset_str,
                subsec_time_original=subsec,
                lens_key=lens_key,
                lens=lens,
                fnumber=fnumber,
                exposure_time=exposure_time,
                iso=iso,
                gps=gps,
                caption=caption,
                flags=flags,
                unknown_lens=unknown_lens,
                filter_keywords=[placed_keyword(profile, "filter", n) for n in src.filters] if emit_filter else [],
                filter_from_note=src.filter_from_note,
                filter_vocab=filter_vocab,
            )
        )

    if burst_count:
        warnings.append(f"{burst_count} frame(s) flagged BURST (gap under {threshold}s).")

    # Scans with no log entry get a date and the camera data of a neighbouring logged
    # frame. Between two logged frames the date is interpolated by frame position; before
    # the first or after the last it is the nearest logged frame's date. Camera data
    # (lens, aperture, shutter) always comes from the earlier neighbour, else the later.
    # Scans are numbered in shooting order, so position is the best evidence there is.
    # No GPS or caption is copied. Flagged, never mistaken for a log entry.
    logged_numbers = {s.number for s in sources}
    for number in sorted(set(mapping) - logged_numbers):
        before = [s for s in sources if s.number < number]
        after = [s for s in sources if s.number > number]
        prev_src = before[-1] if before else None
        next_src = after[0] if after else None
        if prev_src is None and next_src is None:
            warnings.append(f"Frame {number}: not logged and no logged frame to take a date from; skipped.")
            continue
        if prev_src is not None and next_src is not None:
            span = next_src.number - prev_src.number
            frac = (number - prev_src.number) / span
            dt = prev_src.date_local + (next_src.date_local - prev_src.date_local) * frac
            dt = dt.replace(microsecond=0)
            flag = f"DATE-INTERPOLATED-{prev_src.number}-{next_src.number}"
        else:
            dt = (prev_src or next_src).date_local
            flag = f"DATE-FROM-{(prev_src or next_src).number}"
        zone_src = prev_src or next_src
        lens_key, lens, _ = lens_for(zone_src)
        unknown_lens = "" if lens_key else zone_src.lens_name.strip()
        stamp, offset_str, subsec = format_capture_time(dt, zone_for(zone_src))
        records.append(
            FrameRecord(
                frame_number=number,
                scan_paths=sorted(mapping[number]),
                snap_path=None,
                date_time_original=stamp,
                offset_time_original=offset_str,
                subsec_time_original=subsec,
                lens_key=lens_key,
                lens=lens,
                fnumber=parse_aperture(zone_src.aperture),
                exposure_time=parse_shutter(zone_src.shutter_speed),
                iso=iso,
                gps=None,
                caption=None,
                flags=["UNLOGGED", flag],
                inferred=True,
                filter_vocab=filter_vocab,
            )
        )

    records.sort(key=lambda r: r.frame_number)
    warnings.extend(lookup_where(records, profile))
    return records, warnings, day_zones


def records_fingerprint(records: list[FrameRecord]) -> str:
    """A short hash of everything the run would stamp. Saved in R##.html so a later check
    can tell the record no longer matches what the tool would write today."""
    payload = [
        [
            r.frame_number, [p.name for p in r.scan_paths], r.date_time_original,
            r.offset_time_original, r.lens_key, r.lens.get("model"), r.lens.get("lens_serial"),
            r.fnumber, r.exposure_time, r.iso, r.gps, r.caption,
            *r.filter_keywords,
        ]
        for r in records
    ]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:16]


def build_keywords(
    profile: dict, camera: dict, stock: dict | None, filter_name: str
) -> list[str]:
    kw_cfg = profile.get("keywords", {})
    keywords: list[str] = []
    if kw_cfg.get("emit_film_stock", True) and stock:
        keywords.append(placed_keyword(profile, "film_stock", stock["name"]))
    if kw_cfg.get("emit_film_format", True) and camera.get("film_format"):
        keywords.append(placed_keyword(profile, "film_format", camera["film_format"]))
    if kw_cfg.get("emit_camera", True) and (camera.get("keyword") or camera.get("model")):
        keywords.append(placed_keyword(profile, "camera", camera.get("keyword") or camera["model"]))
    if kw_cfg.get("emit_filter", True) and filter_name:
        keywords.append(placed_keyword(profile, "filter", filter_name))
    keywords.extend(kw_cfg.get("extra", []))
    return keywords


KEYWORD_PARENT_KINDS = ("film_stock", "film_format", "camera", "filter")


def keyword_parent(profile: dict, kind: str) -> str:
    """The parent path [keywords.parents] gives a kind of keyword, e.g. "~FILM|~Filmstock";
    empty when none is set. Levels are trimmed, empty levels dropped."""
    parents = profile.get("keywords", {}).get("parents", {})
    if not isinstance(parents, dict):
        raise FilmstampError('[keywords.parents] must be a table, e.g. film_stock = "~FILM|~Filmstock".')
    parent = parents.get(kind, "")
    if not isinstance(parent, str):
        raise FilmstampError(f'[keywords.parents] {kind} must be text, e.g. "~FILM|~Filmstock".')
    return "|".join(level.strip() for level in parent.split("|") if level.strip())


def placed_keyword(profile: dict, kind: str, name: str) -> str:
    """The keyword as written: a full path when [keywords.parents] names a parent for its
    kind, so it lands in the same place in the keyword tree as on older rolls."""
    parent = keyword_parent(profile, kind)
    return f"{parent}|{name}" if parent else name


# ---------------------------------------------------------------------------
# Roll-shorthand resolution ("R49" -> export zip + scan folder)
# ---------------------------------------------------------------------------

ROLL_SHORTHAND_RE = re.compile(r"^R\d+$", re.IGNORECASE)


def open_in_viewer(path: Path) -> None:
    """Show a finished file (review page, contact sheet) in its default macOS app."""
    subprocess.run(["open", str(path)], check=False)


def default_profile_path() -> Path:
    """A roll-profile.toml in the current folder or beside the tool when there is one (both
    are ignored by git), otherwise the user's own in ~/.config/filmstamp."""
    for local in (Path("roll-profile.toml"), Path(__file__).resolve().parent / "roll-profile.toml"):
        if local.exists():
            return local
    return Path.home() / ".config" / "filmstamp" / "roll-profile.toml"


def require_readable(downloads_dir: Path) -> None:
    """A folder macOS does not let us list globs as empty, which would read as "no export"."""
    try:
        with os.scandir(downloads_dir):
            pass
    except FileNotFoundError:
        pass
    except PermissionError as exc:
        raise FilmstampError(
            f"macOS does not allow reading {downloads_dir}. Allow it under System Settings -> "
            "Privacy & Security -> Files & Folders -> Filmstamp, then try again."
        ) from exc


def export_candidates(shorthand: str, downloads_dir: Path) -> list[Path]:
    """Every zip named for the roll: "R49.zip", "R49 Kodak Gold.zip", "R49_retry.zip"."""
    # The separator class matters: "R4[ _.]*" must not match "R49 ...".
    return sorted({*downloads_dir.glob(f"{shorthand}.zip"), *downloads_dir.glob(f"{shorthand}[ _.]*.zip")})


def film_log(profile: dict) -> str:
    """The film log app in use, from the settings: AFILM unless film_log says otherwise."""
    return profile.get("film_log") or AFILM


def preferred_export(candidates: list[Path], preferred: str) -> Path | None:
    """The one export of the preferred format, when every other candidate is an export of
    the other format; else None."""
    by_format: dict[str, list[Path]] = {}
    for path in candidates:
        try:
            by_format.setdefault(read_export(path)[0], []).append(path)
        except (FilmstampError, OSError):
            return None
    chosen = by_format.get(preferred, [])
    return chosen[0] if len(chosen) == 1 else None


def resolve_export_shorthand(shorthand: str, downloads_dir: Path, preferred: str = AFILM) -> Path:
    """The roll's export in Downloads. The film log setting decides between two formats;
    several exports of the format it asks for stop with their names."""
    require_readable(downloads_dir)
    candidates = export_candidates(shorthand, downloads_dir)
    if len(candidates) > 1:
        chosen = preferred_export(candidates, preferred)
        if chosen:
            print(f"NOTE: {shorthand} has exports of both film logs; {chosen.name} is used, "
                  "as the film log setting says.", file=sys.stderr)
            return chosen
    if len(candidates) != 1:
        raise FilmstampError(
            f"Roll shorthand {shorthand!r}: expected exactly one export zip named "
            f"'{shorthand}.zip' or '{shorthand} <text>.zip' in {downloads_dir}, found {len(candidates)}: "
            f"{[p.name for p in candidates]}"
        )
    return candidates[0]


def resolve_scan_folder_shorthand(shorthand: str, safety_root: Path) -> Path:
    # The lab-number suffix after "R49-" is not predictable, hence the wildcard;
    # searched across every camera subfolder under the safety root.
    pattern = f"*/{shorthand}-*"
    candidates = sorted(p for p in safety_root.glob(pattern) if p.is_dir())
    if len(candidates) != 1:
        raise FilmstampError(
            f"Roll shorthand {shorthand!r}: expected exactly one scan folder matching "
            f"{pattern!r} under {safety_root}, found {len(candidates)}: "
            f"{[str(p) for p in candidates]}"
        )
    return candidates[0]


# ---------------------------------------------------------------------------
# Export loading. The rest of the tool works on the shape of an afilm data.json; an
# Exif Notes export is converted to it here.
# ---------------------------------------------------------------------------

NOT_RECORDED = "not recorded"  # stands in for a missing aperture or shutter speed, and is not readable


def read_export(export_path: Path) -> tuple[str, str, dict]:
    """(format, name of the JSON inside the zip, its contents), told from the contents: a
    data.json with a frames object is afilm, a single top-level .json with a frames list is
    Exif Notes. For a bare .json file the name is empty."""
    try:
        if export_path.suffix.lower() == ".zip":
            with zipfile.ZipFile(export_path) as zf:
                names = [n for n in zf.namelist() if n.lower().endswith(".json") and "/" not in n]
                member = "data.json" if "data.json" in names else names[0] if len(names) == 1 else ""
                raw = json.loads(zf.read(member).decode("utf-8")) if member else None
        else:
            names, member = [], ""
            raw = json.loads(export_path.read_text(encoding="utf-8"))
    except (zipfile.BadZipFile, ValueError):
        raw = None
    frames = raw.get("frames") if isinstance(raw, dict) else None
    if isinstance(frames, dict) and member in ("", "data.json"):
        return AFILM, member, raw
    if isinstance(frames, list) and len(names) <= 1 and all(isinstance(f, dict) for f in frames):
        return EXIF_NOTES, member, raw
    raise FilmstampError(
        f"{export_path.name} is not a roll export filmstamp can read. An afilm export has a data.json, "
        "an Exif Notes export has one .json with a list of frames."
    )


def is_exif_notes(roll: dict) -> bool:
    return roll.get("sourceFormat") == EXIF_NOTES


def _text(entry: dict, key: str) -> str:
    return str(entry.get(key) or "").strip()


def _gear(entry: dict | None) -> dict[str, str]:
    entry = entry or {}
    return {"make": _text(entry, "make"), "model": _text(entry, "model"), "serial": _text(entry, "serialNumber")}


def adapt_exif_notes(raw: dict) -> dict:
    """An Exif Notes roll in the shape of an afilm data.json. The gear stays make, model and
    serial number (cameraGear, lensGear) until the profile is at hand. Artist, copyright and
    focal length are left out: the profile is their source."""
    numbers = Counter(_require(f, "count", "on a frame") for f in raw["frames"])
    wrong = [n for n in numbers if not isinstance(n, int)]
    if wrong:
        raise FilmstampError(f"Malformed export: frame number {wrong[0]!r} is not a whole number.")
    twice = sorted(n for n, times in numbers.items() if times > 1)
    if twice:
        raise FilmstampError(
            " ".join(f"Frame {n} is in the export twice." for n in twice)
            + " Give every frame its own number in Exif Notes and export the roll again."
        )
    film, camera = raw.get("filmStock") or {}, raw.get("camera") or {}
    fixed_lens = bool(camera.get("lens"))
    frames: dict[str, dict] = {}
    for f in sorted(raw["frames"], key=lambda f: f["count"]):
        lens = _gear(None if fixed_lens else f.get("lens"))
        aperture = _text(f, "aperture")
        frame = {
            "lensName": lens["model"] or lens["make"],
            "lensGear": lens,
            "aperture": f"f/{aperture}" if aperture else NOT_RECORDED,
            "shutterSpeed": _text(f, "shutter") or NOT_RECORDED,
            "note": f.get("note") or "",
            "location": f.get("location"),
            "timeZoneId": _text(f, "timeZoneId"),
            "filters": [
                {"model": _text(item, "model"), "type": _text(item, "type") or "Filter",
                 "full_name": f"{_text(item, 'make')} {_text(item, 'model')}".strip()}
                for item in f.get("filters") or []
            ],
        }
        if "date" in f:
            frame["date"] = f["date"]
        frames[str(f["count"])] = frame
    gear = _gear(camera)
    return {
        "sourceFormat": EXIF_NOTES,
        "name": raw.get("name") or "",
        "iso": raw.get("iso") or film.get("iso") or 0,
        "pullPush": _text(raw, "pushPull") or "0",
        "cameraName": gear["model"] or gear["make"],
        "cameraGear": gear,
        "filmStockName": f"{_text(film, 'make')} {_text(film, 'model')}".strip(),
        "frames": frames,
    }


def match_gear(kind: str, gear: dict[str, str], entries: dict, serial_field: str) -> str:
    """The profile key for a camera or lens given as make, model and serial number: by key
    first, then by model. The make is not compared, and the serial number only decides
    between entries of the same model. Without a match, the name to report."""
    name = gear["model"] or gear["make"]
    if not name:
        return ""
    for spelling in (f"{gear['make']} {gear['model']}", name):
        for key in entries:
            if normalize_gear(key) == normalize_gear(spelling):
                return key
    same = [k for k, v in entries.items()
            if "alias_of" not in v and normalize_gear(v.get("model", "")) == normalize_gear(name)]
    if len(same) > 1:
        exact = [k for k in same if gear["serial"] and str(entries[k].get(serial_field, "")).strip() == gear["serial"]]
        if len(exact) != 1:
            raise FilmstampError(
                f"The {kind} {name!r} (serial {gear['serial'] or 'not recorded'}) fits several entries in the "
                f"profile: {', '.join(same)}. Give the right one the serial number the log has."
            )
        same = exact
    return same[0] if same else name


def roll_camera(roll: dict, profile: dict) -> tuple[str, dict]:
    if not is_exif_notes(roll):
        return resolve_camera(_require(roll, "cameraName", "on the roll"), profile)
    name = match_gear("camera", roll["cameraGear"], profile.get("cameras", {}), "body_serial")
    if not name:
        raise FilmstampError(
            "The export names no camera. Set the roll's camera in Exif Notes and export it again."
        )
    return resolve_camera(name, profile)


def roll_film_stock(roll: dict, profile: dict) -> tuple[dict | None, list[str]]:
    """(film stock, warnings): from the roll name, else from the recorded film stock."""
    roll_name = _require(roll, "name", "on the roll")
    field_text = roll.get("filmStockName", "")
    named, _ = resolve_film_stock(roll_name, profile)
    recorded = resolve_film_stock(field_text, profile)[0] if field_text else None
    if named and field_text and (recorded or {}).get("name") != named["name"]:
        return named, [
            f"The roll name {roll_name!r} means {named['name']!r}, but the recorded film stock is "
            f"{field_text!r}. The roll name is used."
        ]
    if named or recorded:
        return named or recorded, []
    source = f"roll name {roll_name!r}" + (f" or film stock {field_text!r}" if field_text else "")
    return None, [f"Film stock not resolved from {source}; keyword omitted."]


def load_export(export_path: Path) -> tuple[dict, Path | None, tempfile.TemporaryDirectory | None]:
    """(roll, folder with the pictures as <frame>.jpg, temp folder to clean up)."""
    export_format, _, raw = read_export(export_path)
    zipped = export_path.suffix.lower() == ".zip"
    if export_format == AFILM and not zipped:
        return raw, export_path.parent, None
    roll = raw if export_format == AFILM else adapt_exif_notes(raw)
    tmpdir = tempfile.TemporaryDirectory(prefix="filmstamp-")
    if not zipped:
        return roll, Path(tmpdir.name), tmpdir
    with zipfile.ZipFile(export_path) as zf:
        if export_format == AFILM:
            zf.extractall(tmpdir.name)
        else:
            entries = set(zf.namelist())
            for f in raw["frames"]:
                if f.get("pictureFilename") in entries:
                    (Path(tmpdir.name) / f"{f['count']}.jpg").write_bytes(zf.read(f["pictureFilename"]))
    return roll, Path(tmpdir.name), tmpdir


# ---------------------------------------------------------------------------
# Safety
# ---------------------------------------------------------------------------

def validate_scan_path(scan_folder: Path, safety_root: Path) -> None:
    if ".." in scan_folder.parts:
        raise FilmstampError(f"Refusing a path containing '..': {scan_folder}")
    # Local-RAW-Files is symlinked and Synology-backed: compare resolved (canonical,
    # symlink-following) paths, never raw strings — a string check can be defeated
    # in either direction by the CloudStorage indirection.
    resolved = scan_folder.resolve()
    if NAS_BLOCK_MARKER in str(resolved):
        raise FilmstampError(f"Refusing to run under a NAS RAW-files path: {resolved}")
    safe_root = safety_root.resolve()
    if resolved != safe_root and safe_root not in resolved.parents:
        raise FilmstampError(f"Refusing to run outside {safe_root}: {resolved}")


# ---------------------------------------------------------------------------
# Output — stdout table + R##.html
# ---------------------------------------------------------------------------

def print_reconciliation_table(
    roll: dict, roll_number: str | None, camera: dict, records: list[FrameRecord], warnings: list[str],
    keywords: list[str],
) -> None:
    title = roll.get("name", "").strip()
    header = f"{title} (roll {roll_number or '?'}) — {camera.get('model', '?')} — {len(records)} frame(s)"
    print(header)
    print("-" * len(header))
    row_fmt = "{:>4}  {:<32}  {:<24}  {:<24}  {:>5}  {:>7}  {:<20}  {:<14}  {:<20}  {:<20}"
    print(row_fmt.format("Fr#", "File", "Capture Time", "Lens", "f/", "Shutter", "GPS", "Filter", "Note", "Flags"))
    for r in records:
        gps = f"{r.gps['lat']:.4f},{r.gps['lon']:.4f}" if r.gps else "-"
        print(
            row_fmt.format(
                r.frame_number,
                ", ".join(p.name for p in r.scan_paths),
                f"{r.date_time_original} {r.offset_time_original}",
                r.lens.get("model", "-"),
                _fmt_num(r.fnumber) if r.fnumber is not None else "-",
                r.exposure_time or "-",
                gps,
                filter_label(r, keywords),
                r.caption or "-",
                ",".join(r.flags) or "-",
            )
        )
    print()
    if warnings:
        print(f"{len(warnings)} warning(s):")
        for w in warnings:
            print(f"  - {w}")
    else:
        print("0 warnings.")


def _b64_image(path: Path) -> str:
    return base64.b64encode(path.read_bytes()).decode("ascii")


def generate_scan_thumbnail(scan_path: Path, out_dir: Path, max_dim: int = 240) -> Path | None:
    """Downsized JPEG via sips — already on macOS, so no imaging dependency is added."""
    out_path = out_dir / f"{scan_path.stem}.jpg"
    try:
        subprocess.run(
            ["sips", "-Z", str(max_dim), "-s", "format", "jpeg", str(scan_path), "--out", str(out_path)],
            check=True, capture_output=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        return None
    return out_path if out_path.exists() else None


IN_LIGHTROOM_MESSAGE = (
    "This roll is in Lightroom. Make corrections there, or use Fill to add what is missing."
)


def find_lightroom_files(folder: Path, finals: bool = False) -> list[Path]:
    """Files carrying Lightroom-written XMP. Cloud placeholders are downloaded first.

    Markers: a Lightroom software agent in the XMP edit history or CreatorTool, or any
    XMP-crs (Camera Raw settings) tag. XMP-lr tags are NOT a marker: filmstamp writes
    XMP-lr:HierarchicalSubject itself. The limit: no marker is not proof that the roll
    was never imported (Lightroom writes XMP only when told to or when auto-write is
    on)."""
    candidates = folder_images(folder, finals)
    materialize(candidates)
    marked: list[Path] = []
    for i in range(0, len(candidates), 200):
        chunk = candidates[i:i + 200]
        proc = subprocess.run(
            ["exiftool", "-G1", "-json", "-XMP-xmpMM:HistorySoftwareAgent",
             "-XMP-xmp:CreatorTool", "-XMP-crs:All", *[str(p) for p in chunk]],
            capture_output=True, text=True,
        )
        for rec in json.loads(proc.stdout or "[]"):
            hit = any(k.startswith("XMP-crs:") for k in rec) or any(
                "lightroom" in str(rec.get(k, "")).lower()
                for k in ("XMP-xmpMM:HistorySoftwareAgent", "XMP-xmp:CreatorTool")
            )
            if hit:
                marked.append(Path(rec["SourceFile"]))
    return marked


def folder_images(folder: Path, finals: bool = False) -> list[Path]:
    return [p for p in sorted(folder.iterdir())
            if p.is_file() and p.suffix.lower() in SHEET_EXTENSIONS and (finals or not is_final(p))]


def lightroom_notice(marked: list[Path]) -> str:
    names = ", ".join(p.name for p in marked[:5]) + (" ..." if len(marked) > 5 else "")
    return f"{IN_LIGHTROOM_MESSAGE} ({len(marked)} file(s) carry Lightroom XMP: {names})"


def build_write_status(write_result: "WriteResult | None") -> dict | None:
    """None means the run never attempted a write (a real dry run). Otherwise the
    review page must show what actually landed on disk, not what was intended."""
    if write_result is None:
        return None
    failed = bool(write_result.written_failed or write_result.not_written)
    return {
        "mode": "failed" if failed else "written",
        "written_verified": len(write_result.written_verified),
        "written_failed": len(write_result.written_failed),
        "not_written": len(write_result.not_written),
        "skipped_existing": len(write_result.skipped_existing),
        "exiftool_error": write_result.exiftool_error,
    }


def _flag_chip(flag: str) -> dict:
    """Review-page label for a flag. The date-inference flags carry frame numbers, so
    they get a readable label and one shared colour class."""
    if flag == "UNLOGGED":
        return {"css": "UNLOGGED", "label": "NOT LOGGED"}
    m = re.fullmatch(r"DATE-INTERPOLATED-(\d+)-(\d+)", flag)
    if m:
        return {"css": "UNLOGGED", "label": f"DATE CALCULATED ({m.group(1)}–{m.group(2)}), CAMERA COPIED FROM {m.group(1)}"}
    m = re.fullmatch(r"DATE-FROM-(\d+)", flag)
    if m:
        return {"css": "UNLOGGED", "label": f"DATE + CAMERA COPIED FROM {m.group(1)}"}
    return {"css": flag, "label": flag}


def render_review_html(
    scan_folder: Path,
    export_path: Path,
    roll: dict,
    roll_number: str | None,
    camera: dict,
    stock: dict | None,
    keywords: list[str],
    records: list[FrameRecord],
    warnings: list[str],
    filter_name: str,
    developed_at: str,
    expected_frames: int | None,
    actual_frame_count: int,
    day_zone_rows: list[dict],
    lens_fallback_rows: list[dict],
    unscanned_frames: list[int],
    unlogged_frames: list[int],
    write_status: dict | None,
    lightroom_marked: list[str] | None = None,
) -> Path | None:
    env = Environment(loader=FileSystemLoader(str(TEMPLATE_DIR)), autoescape=True)
    template = env.get_template("roll.html.j2")

    rows = []
    with tempfile.TemporaryDirectory(prefix="filmstamp-thumbs-") as thumb_dir_name:
        thumb_dir = Path(thumb_dir_name)
        for r in records:
            snap_uri = f"data:image/jpeg;base64,{_b64_image(r.snap_path)}" if r.snap_path else None

            scans = []
            for scan_path in r.scan_paths:
                scan_thumb = generate_scan_thumbnail(scan_path, thumb_dir)
                if scan_thumb is not None:
                    scan_uri = f"data:image/jpeg;base64,{_b64_image(scan_thumb)}"
                else:
                    scan_uri = None
                    print(
                        f"WARNING: Frame {r.frame_number}: sips could not thumbnail "
                        f"{scan_path.name}; showing a placeholder.",
                        file=sys.stderr,
                    )
                scans.append({"name": scan_path.name, "uri": scan_uri})

            rows.append(
                {
                    "frame_number": r.frame_number,
                    "scans": scans,
                    "snap_uri": snap_uri,
                    "capture_time": f"{r.date_time_original} {r.offset_time_original}",
                    "lens": r.lens.get("model", ""),
                    "filter": filter_label(r, keywords),
                    "aperture": f"f/{_fmt_num(r.fnumber)}" if r.fnumber is not None else "",
                    "shutter": r.exposure_time or "",
                    "iso": r.iso if r.iso is not None else "",
                    "gps": f"{r.gps['lat']:.6f}, {r.gps['lon']:.6f}" if r.gps else None,
                    "caption": r.caption,
                    "flags": r.flags,
                    "flag_chips": [_flag_chip(f) for f in r.flags],
                }
            )

    record_state = "dry-run" if write_status is None else write_status["mode"]
    html = template.render(
        resolved_export=str(export_path.resolve()),
        resolved_scan_folder=str(scan_folder.resolve()),
        roll_name=roll.get("name", "").strip(),
        roll_number=roll_number,
        camera=camera,
        stock=stock,
        keywords=keywords,
        filter_name=filter_name,
        developed_at=developed_at,
        frame_count=len(records),
        expected_frames=expected_frames,
        actual_frame_count=actual_frame_count,
        frame_count_mismatch=expected_frames is not None and actual_frame_count != expected_frames,
        day_zone_rows=day_zone_rows,
        lens_fallback_rows=lens_fallback_rows,
        unscanned_frames=unscanned_frames,
        unlogged_frames=unlogged_frames,
        warnings=warnings,
        generated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        rows=rows,
        write_status=write_status,
        lightroom_marked=lightroom_marked or [],
        lightroom_message=IN_LIGHTROOM_MESSAGE,
        record_state=record_state,
        fingerprint=records_fingerprint(records),
    )

    out_path = scan_folder / review_filename(roll_number, scan_folder)
    return write_review(out_path, html, record_state)


def _temp_sibling(path: Path) -> Path:
    """A unique temp file beside `path` — two filmstamp runs on one roll never share one."""
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}-", suffix=".tmp")
    os.close(fd)
    # mkstemp creates 0600; the file replaces R##.html/.pdf/.zip, which have always been
    # created with the umask's mode, so give it that back.
    umask = os.umask(0)
    os.umask(umask)
    os.chmod(name, 0o666 & ~umask)
    return Path(name)


def review_filename(roll_number: str | None, scan_folder: Path) -> str:
    """R##.html, named for the roll and sitting beside R##.pdf. Without a parseable
    roll number it falls back to the roll's own scan folder name (one folder per roll),
    never to a constant shared between rolls."""
    if roll_number:
        return f"R{roll_number}.html"
    stem = re.sub(r"[^\w.-]+", "_", scan_folder.name).strip("._")
    return f"{stem or 'roll'}.html"


_RECORD_STATE_RE = re.compile(r'<meta name="filmstamp-record" content="([\w-]+)"')
_RECORD_FINGERPRINT_RE = re.compile(r'<meta name="filmstamp-fingerprint" content="(\w+)"')


def write_review(out_path: Path, html: str, new_state: str) -> Path | None:
    """R##.html is the roll's permanent data record, never a scratch file. Only a
    previous dry-run record is replaced freely. A record of a real write — or any file
    this tool didn't author — is never clobbered by a dry run (returns None), and is
    moved aside, never deleted, when a later write replaces it. The new page is fully
    written to a temp file first, so a failed write cannot leave the roll without a
    record."""
    existing_state = None
    if out_path.exists():
        match = _RECORD_STATE_RE.search(out_path.read_text(encoding="utf-8", errors="replace"))
        existing_state = match.group(1) if match else "unknown"
        if existing_state != "dry-run" and new_state == "dry-run":
            return None

    tmp_path = _temp_sibling(out_path)
    try:
        tmp_path.write_text(html, encoding="utf-8")
        if existing_state not in (None, "dry-run"):
            stamp = datetime.fromtimestamp(out_path.stat().st_mtime).strftime("%Y%m%d-%H%M%S")
            archived = out_path.with_name(f"{out_path.stem}.{stamp}{out_path.suffix}")
            n = 0
            while archived.exists():
                n += 1
                archived = out_path.with_name(f"{out_path.stem}.{stamp}-{n}{out_path.suffix}")
            out_path.rename(archived)
            print(f"NOTE: previous {out_path.name} kept as {archived.name}.", file=sys.stderr)
        tmp_path.replace(out_path)
    finally:
        tmp_path.unlink(missing_ok=True)
    return out_path


# ---------------------------------------------------------------------------
# Export archive — the phone is not a backup
# ---------------------------------------------------------------------------

def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _kept_version(path: Path) -> tuple[str, int]:
    """Sorts kept exports by age: the unstamped name is the first copy, then come
    .<timestamp> and, within one second, .<timestamp>-<n>."""
    match = re.search(r"\.(\d{8}-\d{6})(?:-(\d+))?\.zip$", path.name)
    return (match.group(1), int(match.group(2) or 0)) if match else ("", 0)


def archived_export(folder: Path, folder_roll: str, preferred: str = AFILM) -> Path | None:
    """The newest export kept beside the scans, R##.afilm[.<timestamp>].zip or
    R##.exifnotes[.<timestamp>].zip; with both formats, the preferred one."""
    for export_format in sorted((AFILM, EXIF_NOTES), key=lambda f: f != preferred):
        found = list(folder.glob(f"R{folder_roll}.{export_format}*.zip"))
        if found:
            return max(found, key=_kept_version)
    return None


def archive_export(
    export_path: Path, scan_folder: Path, roll_number: str | None, export_format: str = AFILM
) -> tuple[Path, str]:
    """Copy the export zip beside the scans as R##.afilm.zip or R##.exifnotes.zip and verify
    the copy by hash. Never overwrites: an identical archive is left alone, and a differing
    re-export is kept alongside as R##.<format>.<timestamp>.zip. Returns (path, status)
    with status one of 'archived', 'already-archived'."""
    stem = f"R{roll_number}" if roll_number else re.sub(r"[^\w.-]+", "_", scan_folder.name).strip("._") or "roll"
    stem = f"{stem}.{export_format}"
    source_hash = _sha256(export_path)

    existing = sorted(scan_folder.glob(f"{stem}*.zip"))
    for candidate in existing:
        if _sha256(candidate) == source_hash:
            return candidate, "already-archived"

    target = scan_folder / f"{stem}.zip"
    if target.exists():
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target = scan_folder / f"{stem}.{stamp}.zip"
        n = 0
        while target.exists():
            n += 1
            target = scan_folder / f"{stem}.{stamp}-{n}.zip"

    tmp = _temp_sibling(target)
    try:
        shutil.copyfile(export_path, tmp)
        if _sha256(tmp) != source_hash:
            raise FilmstampError(f"Archive copy of {export_path.name} failed hash verification.")
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)
    return target, "archived"


# ---------------------------------------------------------------------------
# Writing — the argfile, the idempotency guard, and verification.
# XMP-dc:Title is never added to a tag set anywhere below.
# ---------------------------------------------------------------------------

def _fmt_num(x: float) -> str:
    return f"{x:g}"


def _fmt_gps(x: float) -> str:
    # afilm reports 7 decimal places (sub-meter); ":g" truncates to 6 significant
    # digits and silently degrades GPS precision, so coordinates get their own formatter.
    return f"{x:.7f}"


YEAR_PLACEHOLDER = "{year}"


def copyright_notice(identity: dict, date_time_original: str) -> str:
    """The copyright setting with {year} replaced by the year of the frame's local date.
    Without a date the placeholder goes, along with the brackets, commas and spaces around it."""
    text = str(identity.get("copyright") or "")
    if YEAR_PLACEHOLDER not in text:
        return text
    if date_time_original:
        return text.replace(YEAR_PLACEHOLDER, date_time_original[:4])
    text = re.sub(r"[\s,;–—-]*(?:\(\s*\{year\}\s*\)|\{year\})[\s,;–—-]*", " ", text)
    return re.sub(r"\s+(?=[.,;:)])", "", text).strip()


def copyright_year_warnings(records: list[FrameRecord], identity: dict) -> list[str]:
    """One warning per year in which frames were taken that a fixed year in the copyright
    setting does not cover. A range such as 2020-2026 covers the years between."""
    text = str(identity.get("copyright") or "")
    fixed = [int(y) for y in re.findall(r"(?<!\d)(?:19|20)\d\d(?!\d)", text)]
    if not fixed or YEAR_PLACEHOLDER in text:
        return []
    frames: dict[int, list[int]] = {}
    for r in records:
        year = int(r.date_time_original[:4])
        if not min(fixed) <= year <= max(fixed):
            frames.setdefault(year, []).append(r.frame_number)
    says = "-".join(map(str, dict.fromkeys(fixed)))
    return [
        f"The copyright setting says {says}, but frame(s) {', '.join(map(str, numbers))} are from {year}. "
        f"Write {YEAR_PLACEHOLDER} in the setting to use the year of each frame."
        for year, numbers in sorted(frames.items())
    ]


def build_frame_tags(
    record: FrameRecord, camera: dict, identity: dict, keywords: list[str],
    where_root: str = "~WHERE",
) -> dict[str, object]:
    """Every tag filmstamp stamps is included on every run — as an empty string
    when the source field is absent — so a field cleared in a re-export clears the
    tag on the file too. XMP-dc:Title is never added, under any circumstance."""
    if record.gps is not None:
        lat, lat_ref = _fmt_gps(record.gps["lat"]), record.gps["lat_ref"]
        lon, lon_ref = _fmt_gps(record.gps["lon"]), record.gps["lon_ref"]
    else:
        lat = lat_ref = lon = lon_ref = ""

    focal_length_mm = record.lens.get("focal_length_mm")
    caption = record.caption or ""
    notice = copyright_notice(identity, record.date_time_original)

    return {
        "EXIF:DateTimeOriginal": record.date_time_original,
        "EXIF:CreateDate": record.date_time_original,
        "EXIF:OffsetTimeOriginal": record.offset_time_original,
        "EXIF:SubSecTimeOriginal": record.subsec_time_original,
        "EXIF:Make": camera["make"],
        "EXIF:Model": camera["model"],
        "EXIF:SerialNumber": camera.get("body_serial") or "",
        "EXIF:LensMake": record.lens.get("make") or "",
        "EXIF:LensModel": record.lens.get("model") or "",
        "XMP-aux:Lens": record.lens.get("model") or "",
        "EXIF:LensSerialNumber": record.lens.get("lens_serial") or "",
        "EXIF:FocalLength": _fmt_num(focal_length_mm) if focal_length_mm is not None else "",
        "EXIF:FNumber": _fmt_num(record.fnumber) if record.fnumber is not None else "",
        "EXIF:ExposureTime": record.exposure_time,
        "EXIF:ISO": str(record.iso) if record.iso is not None else "",
        "EXIF:GPSLatitude": lat,
        "EXIF:GPSLatitudeRef": lat_ref,
        "EXIF:GPSLongitude": lon,
        "EXIF:GPSLongitudeRef": lon_ref,
        "IPTC:Caption-Abstract": caption,
        "XMP-dc:Description": caption,
        "XMP-dc:Subject": frame_keywords(record, keywords),
        "XMP-lr:HierarchicalSubject": frame_hierarchy(record, keywords, where_root),
        # Lightroom prefers IPTC keywords and its own flat copy when they disagree with
        # XMP, so a stale list there hides new keywords: mirror one, clear the other.
        "IPTC:Keywords": frame_keywords(record, keywords),
        "XMP-lr:WeightedFlatSubject": "",
        "EXIF:Artist": identity.get("artist") or "",
        "XMP-dc:Creator": identity.get("artist") or "",
        "EXIF:Copyright": notice,
        "XMP-dc:Rights": notice,
        # Lightroom's "Copyright Status"; Marked=True shows as "Copyrighted".
        "XMP-xmpRights:Marked": "True" if notice else "",
    }


def write_argfile(
    path: Path, frame_tags: list[tuple[Path, dict[str, object]]], values_dir: Path
) -> None:
    """Free-text values (captions, notes — anything not controlled by this tool) go
    through ExifTool's documented -TAG<=DATFILE convention, never inlined as
    "-TAG=value" text. An argfile is one argument per line with no shell quoting, so
    an inlined value containing a newline (or, split onto its own line, one that
    happens to start with '-') would be misparsed as a separate argument."""
    lines: list[str] = []
    value_index = 0

    def value_file(value: str) -> Path:
        nonlocal value_index
        value_index += 1
        vpath = values_dir / f"value-{value_index}.txt"
        vpath.write_text(value, encoding="utf-8")
        return vpath

    for scan_path, tags in frame_tags:
        list_tags = [tag for tag, value in tags.items() if isinstance(value, list)]
        if list_tags:
            # Clear in its own -execute block first: under --force a repeated tag like
            # XMP-dc:Subject already carries a prior run's values, and clearing plus
            # appending in the *same* block is a no-op — ExifTool only respects the
            # clear when it's applied and committed before the additions.
            for tag in list_tags:
                lines.append(f"-{tag}=")
            lines.append(str(scan_path))
            lines.append("-execute")
        for tag, value in tags.items():
            if isinstance(value, list):
                for v in value:
                    lines.append(f"-{tag}+<={value_file(str(v))}")
            elif value == "":
                # An explicit clear: "-TAG=" with nothing after deletes the tag.
                lines.append(f"-{tag}=")
            else:
                lines.append(f"-{tag}<={value_file(str(value))}")
        lines.append(str(scan_path))
        lines.append("-execute")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


_SF_DATALESS = 0x40000000  # macOS: file is a dataless (not-yet-materialized) object


def is_cloud_placeholder(path: Path) -> bool:
    """A file Synology Drive (or iCloud/OneDrive/Dropbox, same mechanism) hasn't
    downloaded locally yet: on-demand sync leaves a placeholder that reports its full
    remote size but has no real data on disk."""
    st = path.stat()
    if getattr(st, "st_flags", 0) & _SF_DATALESS:
        return True
    if st.st_size > 0 and st.st_blocks == 0:
        return True
    return False


def materialize(paths: list[Path]) -> None:
    """Downloads cloud placeholders by reading each one in full, which makes Synology Drive
    fetch it. Stops if any is still not local afterwards. The app shows the two printed
    lines as its progress text."""
    pending = sorted({p for p in paths if is_cloud_placeholder(p)})
    if not pending:
        return
    print(f"Downloading {len(pending)} file(s) from the NAS…", flush=True)
    failed = []
    for p in pending:
        try:
            with p.open("rb") as fh:
                while fh.read(1 << 20):
                    pass
        except OSError as exc:
            failed.append(f"{p.name} ({exc.strerror or exc})")
            continue
        if is_cloud_placeholder(p):
            failed.append(p.name)
    if failed:
        raise FilmstampError(
            "Could not download these cloud placeholder(s). Check that the NAS is reachable and "
            "Synology Drive is running (not paused), then run again:\n  " + "\n  ".join(failed)
        )
    print("Download complete.", flush=True)


def find_already_stamped(paths: list[Path]) -> set[str]:
    """One combined query, not one subprocess per file."""
    if not paths:
        return set()
    proc = subprocess.run(
        ["exiftool", "-json", "-DateTimeOriginal", *[str(p) for p in paths]],
        capture_output=True, text=True, check=True,
    )
    records = json.loads(proc.stdout)
    return {Path(r["SourceFile"]).name for r in records if r.get("DateTimeOriginal")}


_VERIFY_READ_ARGS = [
    "-DateTimeOriginal", "-CreateDate", "-OffsetTimeOriginal", "-SubSecTimeOriginal",
    "-Make", "-Model", "-EXIF:SerialNumber", "-LensMake", "-LensModel", "-XMP-aux:Lens",
    "-EXIF:LensSerialNumber",
    "-FocalLength", "-FNumber", "-ExposureTime", "-ISO",
    "-Composite:GPSLatitude", "-Composite:GPSLongitude", "-GPSLatitudeRef", "-GPSLongitudeRef",
    "-IPTC:Caption-Abstract", "-XMP-dc:Description", "-XMP-dc:Subject",
    "-XMP-lr:HierarchicalSubject",
    "-Artist", "-XMP-dc:Creator", "-Copyright", "-XMP-dc:Rights", "-XMP-dc:Rights-*", "-IPTC:CopyrightNotice",
    "-XMP-dc:Title",
    "-IPTC:Keywords", "-XMP-xmpRights:Marked", "-XMP-lr:WeightedFlatSubject",
]


def read_tags_for_verification(paths: list[Path]) -> dict[str, dict]:
    proc = subprocess.run(
        ["exiftool", "-charset", "iptc=UTF8", "-json", "-n", *_VERIFY_READ_ARGS, *[str(p) for p in paths]],
        capture_output=True, text=True, check=True,
    )
    records = json.loads(proc.stdout)
    return {Path(r["SourceFile"]).name: r for r in records}


def _shutter_seconds(raw: str) -> float:
    if "/" in raw:
        num, den = raw.split("/")
        return float(num) / float(den)
    return float(raw)


def verify_frame_tags(
    record: FrameRecord, camera: dict, identity: dict, keywords: list[str], actual: dict,
    where_root: str = "~WHERE",
) -> list[str]:
    """Diff the file's real, re-read tags against intent. A write that isn't verified didn't happen."""
    mismatches: list[str] = []

    def check_str(key: str, expected: object) -> None:
        got = actual.get(key)
        if got is None or str(got) != str(expected):
            mismatches.append(f"{key}: expected {expected!r}, got {got!r}")

    def check_float(key: str, expected: float, tol: float = 1e-4) -> None:
        got = actual.get(key)
        try:
            ok = got is not None and abs(float(got) - float(expected)) <= tol
        except (TypeError, ValueError):
            ok = False
        if not ok:
            mismatches.append(f"{key}: expected {expected!r}, got {got!r}")

    def check_absent(key: str) -> None:
        got = actual.get(key)
        if got not in (None, ""):
            mismatches.append(f"{key}: expected cleared (absent), got {got!r}")

    check_str("DateTimeOriginal", record.date_time_original)
    check_str("CreateDate", record.date_time_original)
    check_str("OffsetTimeOriginal", record.offset_time_original)
    check_str("SubSecTimeOriginal", record.subsec_time_original)
    check_str("Make", camera["make"])
    check_str("Model", camera["model"])

    if camera.get("body_serial"):
        check_str("SerialNumber", camera["body_serial"])
    else:
        check_absent("SerialNumber")
    _verify_logged_fields(record, actual, check_str, check_float, check_absent, mismatches)

    expected_subject = frame_keywords(record, keywords)
    got_subject = actual.get("Subject")
    if isinstance(got_subject, str):
        got_subject = [got_subject]
    if expected_subject:
        if got_subject is None or not set(expected_subject) <= set(got_subject):
            mismatches.append(f"Subject: expected {expected_subject!r}, got {got_subject!r}")

    expected_h = where_hierarchy(record, where_root)
    got_h = actual.get("HierarchicalSubject")
    if isinstance(got_h, str):
        got_h = [got_h]
    got_where = [h for h in got_h or [] if h.startswith(f"{where_root}|")]
    if got_where != expected_h:
        mismatches.append(f"HierarchicalSubject: expected {expected_h!r}, got {got_h!r}")
    missing_paths = [k for k in keyword_paths(keywords) if k not in (got_h or [])]
    if missing_paths:
        mismatches.append(f"HierarchicalSubject: expected to contain {missing_paths!r}, got {got_h!r}")

    if identity.get("artist"):
        check_str("Artist", identity["artist"])
        check_str("Creator", identity["artist"])
    else:
        check_absent("Artist")
        check_absent("Creator")
    notice = copyright_notice(identity, record.date_time_original)
    if notice:
        check_str("Copyright", notice)
        check_str("Rights", notice)
    else:
        check_absent("Copyright")
        check_absent("Rights")

    # Marked: Lightroom's "Copyrighted" status, set exactly when a copyright is configured.
    marked = actual.get("Marked")
    is_marked = str(marked).lower() == "true"
    if notice:
        if not is_marked:
            mismatches.append(f"Marked: expected True, got {marked!r}")
    elif marked not in (None, ""):
        mismatches.append(f"Marked: expected absent, got {marked!r}")

    # IPTC:Keywords mirrors the XMP keywords; Lightroom prefers a stale copy of either.
    got_iptc = actual.get("Keywords")
    if isinstance(got_iptc, str):
        got_iptc = [got_iptc]
    if expected_subject and (got_iptc is None or not set(expected_subject) <= set(got_iptc)):
        mismatches.append(f"IPTC Keywords: expected to contain {expected_subject!r}, got {got_iptc!r}")

    if actual.get("WeightedFlatSubject") not in (None, "", []):
        mismatches.append(
            f"WeightedFlatSubject: expected absent, got {actual['WeightedFlatSubject']!r}")

    if "Title" in actual:
        mismatches.append(f"Title: must never be written, but found {actual['Title']!r}")

    return mismatches


def _verify_logged_fields(record, actual, check_str, check_float, check_absent, mismatches) -> None:
    if record.lens.get("lens_serial"):
        check_str("LensSerialNumber", record.lens["lens_serial"])
    else:
        check_absent("LensSerialNumber")

    if record.lens.get("make"):
        check_str("LensMake", record.lens["make"])
    else:
        check_absent("LensMake")
    if record.lens.get("model"):
        check_str("LensModel", record.lens["model"])
        check_str("Lens", record.lens["model"])
    else:
        check_absent("LensModel")
        check_absent("Lens")
    if record.lens.get("focal_length_mm") is not None:
        check_float("FocalLength", record.lens["focal_length_mm"])
    else:
        check_absent("FocalLength")

    check_float("FNumber", record.fnumber)
    check_float("ExposureTime", _shutter_seconds(record.exposure_time))
    check_float("ISO", record.iso)

    if record.gps is not None:
        check_float("GPSLatitude", record.gps["lat"])
        check_float("GPSLongitude", record.gps["lon"])
        check_str("GPSLatitudeRef", record.gps["lat_ref"])
        check_str("GPSLongitudeRef", record.gps["lon_ref"])
    else:
        check_absent("GPSLatitude")
        check_absent("GPSLongitude")
        check_absent("GPSLatitudeRef")
        check_absent("GPSLongitudeRef")

    if record.caption:
        check_str("Caption-Abstract", record.caption)
        check_str("Description", record.caption)
    else:
        check_absent("Caption-Abstract")
        check_absent("Description")


@dataclass
class WriteResult:
    written_verified: list[Path]
    written_failed: dict[Path, list[str]]
    not_written: list[Path]
    skipped_existing: list[Path]
    exiftool_error: str | None


def read_existing_keywords(paths: list[Path]) -> dict[str, dict[str, list[str]]]:
    """Keywords already in the files (Lightroom may have added its own, and its
    hierarchy such as ~FILM|~Filmstock|...); a forced re-stamp must keep them."""
    proc = subprocess.run(
        ["exiftool", "-charset", "iptc=UTF8", "-json", "-XMP-dc:Subject",
         "-XMP-lr:HierarchicalSubject", "-IPTC:Keywords", *[str(p) for p in paths]],
        capture_output=True, text=True, check=True,
    )
    def as_list(v: object) -> list[str]:
        return [] if v is None else ([str(v)] if not isinstance(v, list) else [str(x) for x in v])
    return {
        Path(r["SourceFile"]).name: {
            "Subject": as_list(r.get("Subject")),
            "HierarchicalSubject": as_list(r.get("HierarchicalSubject")),
            "Keywords": as_list(r.get("Keywords")),
        }
        for r in json.loads(proc.stdout)
    }


def merge_keyword_tags(
    tags: dict[str, object], existing: dict[str, list[str]], where_root: str
) -> dict[str, object]:
    """Existing keywords stay; filmstamp's are added if missing. Only ~WHERE hierarchy
    entries are replaced (they are ours); every other hierarchy entry is Lightroom's."""
    merged = dict(tags)
    subject = list(existing["Subject"]) + [
        k for k in existing["Keywords"] if k not in existing["Subject"]
    ]
    subject += [k for k in tags["XMP-dc:Subject"] if k not in subject]
    merged["XMP-dc:Subject"] = subject
    merged["IPTC:Keywords"] = list(subject)
    kept = [h for h in existing["HierarchicalSubject"] if not h.startswith(f"{where_root}|")]
    merged["XMP-lr:HierarchicalSubject"] = kept + [
        h for h in tags["XMP-lr:HierarchicalSubject"] if h not in kept
    ]
    return merged


def resolve_filter(name: str, profile: dict) -> str:
    """--filter / [roll_defaults] filter: only a name from [filters], spelled exactly as in
    the Lightroom catalog. Empty means no filter. Anything else is a hard stop, never a guess."""
    if not name:
        return ""
    allowed = sorted(f["name"] for f in profile.get("filters", {}).values() if f.get("name"))
    if name not in allowed:
        raise FilmstampError(
            f"Unknown filter {name!r}. Allowed (spelled as in the Lightroom catalog): "
            f"{', '.join(repr(a) for a in allowed) or 'none — add a [filters] table to the profile'}."
        )
    return name


def keyword_vocabulary(profile: dict, keywords: list[str]) -> set[str]:
    """Every plain keyword filmstamp could have written: this run's keywords, every stock,
    camera keyword, film format and extra keyword in the profile, the [where] names (known
    places, renames in both spellings, countries), the roll-default filter, and the retired
    names. Anything else in a file was put there by something else."""
    vocab = set(keywords)
    vocab.update(keyword_leaf(k) for k in keywords)
    for kind in KEYWORD_PARENT_KINDS:
        vocab.update(level for level in keyword_parent(profile, kind).split("|") if level)
    vocab.update(s["name"] for s in profile.get("film_stocks", {}).values() if s.get("name"))
    for cam in profile.get("cameras", {}).values():
        vocab.update(v for v in (cam.get("keyword"), cam.get("model"), cam.get("film_format")) if v)
    kw_cfg = profile.get("keywords", {})
    vocab.update(kw_cfg.get("extra", []))
    vocab.update(kw_cfg.get("retired", []))
    where = profile.get("where", {})
    vocab.update(where.get("known", []))
    vocab.update(where.get("countries", {}).values())
    for old, new in where.get("rename", {}).items():
        vocab.update((old, new))
    vocab.update(f["name"] for f in profile.get("filters", {}).values() if f.get("name"))
    if profile.get("roll_defaults", {}).get("filter"):
        vocab.add(profile["roll_defaults"]["filter"])
    return vocab


def clean_keyword_tags(
    tags: dict[str, object], existing: dict[str, list[str]], vocab: set[str], where_root: str
) -> tuple[dict[str, object], list[str]]:
    """Pre-import --force: filmstamp's keywords replace whatever filmstamp wrote before
    (retired stock names, an old place name after a rename). Returns (tags, unknown):
    `unknown` are keywords in the file that filmstamp could not have written — the caller
    must refuse rather than delete them."""
    hier_places = {
        h.split("|")[-1] for h in existing["HierarchicalSubject"] if h.startswith(f"{where_root}|")
    }
    owned = vocab | hier_places
    unknown: list[str] = []
    for k in [*existing["Subject"], *existing["Keywords"]]:
        if k not in owned and k not in unknown:
            unknown.append(k)
    for h in existing["HierarchicalSubject"]:
        if h.startswith(f"{where_root}|"):
            continue
        for part in h.split("|"):
            if part not in owned and part not in unknown:
                unknown.append(part)
    cleaned = dict(tags)
    cleaned["XMP-dc:Subject"] = list(tags["XMP-dc:Subject"])
    cleaned["IPTC:Keywords"] = list(tags["XMP-dc:Subject"])
    cleaned["XMP-lr:HierarchicalSubject"] = list(tags["XMP-lr:HierarchicalSubject"])
    return cleaned, unknown


def perform_write(
    records: list[FrameRecord], camera: dict, profile: dict, keywords: list[str], force: bool
) -> WriteResult:
    identity = profile.get("identity", {})
    where_root = profile.get("where", {}).get("root", "~WHERE")

    # A frame's files (source scan + converted positive) all get identical metadata.
    file_frame_pairs = [(path, r) for r in records for path in r.scan_paths]
    all_paths = [path for path, _ in file_frame_pairs]

    materialize(all_paths)

    already = set() if force else find_already_stamped(all_paths)
    to_write = [(path, r) for path, r in file_frame_pairs if path.name not in already]
    skipped = [path for path, _ in file_frame_pairs if path.name in already]

    if not to_write:
        return WriteResult(
            written_verified=[], written_failed={}, not_written=[],
            skipped_existing=skipped, exiftool_error=None,
        )

    existing = read_existing_keywords([path for path, _ in to_write])
    empty = {"Subject": [], "HierarchicalSubject": [], "Keywords": []}
    vocab = keyword_vocabulary(profile, keywords)
    path_tags = {}
    foreign: dict[str, list[str]] = {}
    for path, r in to_write:
        tags = build_frame_tags(r, camera, identity, keywords, where_root)
        have = existing.get(path.name, empty)
        if force:
            # Pre-import re-stamp (the Lightroom guard has already passed): rewrite
            # filmstamp's keywords cleanly, but never delete one it could not have written.
            path_tags[path], unknown = clean_keyword_tags(tags, have, vocab, where_root)
            if unknown:
                foreign[path.name] = unknown
        else:
            path_tags[path] = merge_keyword_tags(tags, have, where_root)
    if foreign:
        lines = [f"  {name}: {', '.join(repr(k) for k in kws)}" for name, kws in sorted(foreign.items())[:10]]
        raise FilmstampError(
            "Nothing written: these files hold keyword(s) filmstamp could not have written. "
            "Remove them from the file, or add the name to [keywords] extra (kept) or retired "
            "(removed) in the profile:\n" + "\n".join(lines)
            + (f"\n  ... and {len(foreign) - 10} more file(s)" if len(foreign) > 10 else "")
        )

    with tempfile.TemporaryDirectory(prefix="filmstamp-write-") as tmp:
        tmp_path = Path(tmp)
        argfile = tmp_path / "args.txt"
        write_argfile(
            argfile, [(path, path_tags[path]) for path, r in to_write], tmp_path
        )
        # -overwrite_original_in_place: edit each scan where it is, leave no *_original backup.
        proc = subprocess.run(
            ["exiftool", "-charset", "iptc=UTF8", "-@", str(argfile),
             # -common_args: the argfile is many -execute blocks, and a plain option
             # would only reach the first one.
             "-common_args", "-overwrite_original_in_place"],
            capture_output=True, text=True,
        )
        # Don't raise on a non-zero exit: ExifTool's -execute blocks before a failing
        # one are still committed to disk, so a raw abort here would leave those
        # files stamped but never checked. The invariant is that nothing is left
        # unverified, not that nothing is left unwritten — verify every candidate
        # file below regardless of the process exit code, and let the per-file
        # classification (and the caller's exit code) carry the failure.
        exiftool_error = (proc.stdout + proc.stderr).strip() if proc.returncode != 0 else None

    actual = read_tags_for_verification([path for path, _ in to_write])

    written_verified: list[Path] = []
    written_failed: dict[Path, list[str]] = {}
    not_written: list[Path] = []

    for path, r in to_write:
        file_actual = actual.get(path.name, {})
        touched = str(file_actual.get("DateTimeOriginal")) == str(r.date_time_original)
        if not touched:
            not_written.append(path)
            continue
        problems = verify_frame_tags(r, camera, identity, keywords, file_actual, where_root)
        if problems:
            written_failed[path] = problems
        else:
            written_verified.append(path)

    return WriteResult(
        written_verified=written_verified,
        written_failed=written_failed,
        not_written=not_written,
        skipped_existing=skipped,
        exiftool_error=exiftool_error,
    )


# ---------------------------------------------------------------------------
# Contact sheet — reads only; the one file it creates is R##.pdf.
# The PDF is written with the standard library: JPEG thumbnails from sips are embedded
# as DCT streams and the text uses PDF's built-in Helvetica, so no dependency is added.
# ---------------------------------------------------------------------------

# "R7 001", "R7-8", "R7 (1)", or "R7-01 (5)", where 01 is a fixed filler and 5 the frame.
SHEET_FRAME_RE = re.compile(
    r"R(\d+)(?:[\s_-]+01\s*\((\d{1,3})\)"
    r"|[\s_-]+(\d{3}(?!\d)|\d{1,2}(?![\dA-Za-z]))"
    r"|[\s_-]*\((\d{1,3})\))"
)
SHEET_FOLDER_RE = re.compile(r"^R(\d+)(?:-(.+))?$")
SHEET_EXTENSIONS = (".tif", ".tiff", ".jpg", ".jpeg")
STRIPS_PER_PAGE = 8  # a 23-frame roll is eight strips and must fit one page
NORMAL_ROWS = 5  # up to this many strips the cells keep their usual size; more shrink to fit

# Frames the lab cuts per strip, by film format.
FRAMES_PER_STRIP = {"35mm": 6, "6x4.5": 3, "6x6": 3, "6x7": 2, "6x9": 2}

TIER_POSITIVE, TIER_JPG, TIER_TIF = 0, 1, 2


def parse_frame_ref(filename: str) -> tuple[str, int]:
    """(roll number, frame number) from a finished-file name; the frame number may sit
    anywhere in the name, after a title. Zero or several distinct matches is a hard
    error naming the file."""
    matches = {(int(r), int(a or b or c)) for r, a, b, c in SHEET_FRAME_RE.findall(scan_stem(filename))}
    if len(matches) != 1:
        raise FilmstampError(
            f"Cannot read a single 'R<roll> <frame>' reference from {filename!r} "
            f"({len(matches)} found)."
        )
    roll, frame = matches.pop()
    return str(roll), frame


def sheet_strips(frame_count: int, per_strip: int) -> list[int]:
    """Strips of at most `per_strip`; the shortfall is spread one frame at a time over
    the first strips, so short strips come first (13 -> 2,2,3,3,3)."""
    if frame_count < 1:
        raise FilmstampError("Roll has no frames to lay out.")
    k = -(-frame_count // per_strip)
    shortfall = per_strip * k - frame_count
    return [per_strip - 1 if i < shortfall else per_strip for i in range(k)]


def sheet_pages(strips: list[int]) -> list[list[list[int | None]]]:
    """pages -> rows -> cells; a cell is a frame number or None where a strip is short.
    A page holds up to five strips, one strip per row; a roll of more strips is laid out as
    one reading-order grid of up to eight rows, and only a huge roll continues on the next page. Up to five strips the cell size is the
    same for every roll, so sheets look alike in the binder."""
    if len(strips) > NORMAL_ROWS:
        # A long roll would shrink every thumbnail to fit eight narrow-strip rows on a wide
        # page, wasting the width. Lay the frames out as one reading-order grid instead,
        # with the column count that gives the largest square cell.
        total = sum(strips)
        best = max(
            (c for c in range(3, 9) if -(-total // c) <= STRIPS_PER_PAGE),
            key=lambda c: min(540 / c - 16, 670 / max(NORMAL_ROWS, -(-total // c)) - 28),
            default=None,
        )
        if best is not None:
            grid = [list(range(i, min(i + best, total + 1))) for i in range(1, total + 1, best)]
            return [[r + [None] * (best - len(r)) for r in grid]]
    columns = max(strips)
    rows: list[list[int | None]] = []
    nxt = 1
    for size in strips:
        rows.append([nxt + i if i < size else None for i in range(columns)])
        nxt += size
    return [rows[i : i + STRIPS_PER_PAGE] for i in range(0, len(rows), STRIPS_PER_PAGE)]


@dataclass
class SheetFrame:
    number: int
    path: Path
    tier: int
    wrong_roll: str | None = None  # the roll number the file claims, when it is not this folder's
    no_exif: bool = False


def select_sheet_files(folder: Path, folder_roll: str) -> dict[int, SheetFrame]:
    """One image per frame: -positive.tif, else a titled .jpg in the folder root, else
    the plain .tif. Export/ and everything that is not an image are not looked at."""
    candidates: dict[int, list[tuple[int, Path, str]]] = {}
    for p in sorted(folder.iterdir()):
        if not p.is_file() or p.name.startswith(".") or p.suffix.lower() not in SHEET_EXTENSIONS or is_final(p):
            continue
        roll, frame = parse_frame_ref(p.name)
        if frame == 0:
            raise FilmstampError(f"Frame 0 in {p.name!r}.")
        if p.suffix.lower() in (".jpg", ".jpeg"):
            tier = TIER_JPG
        elif p.stem.lower().endswith("-positive"):
            tier = TIER_POSITIVE
        else:
            tier = TIER_TIF
        candidates.setdefault(frame, []).append((tier, p, roll))

    chosen: dict[int, SheetFrame] = {}
    for frame, options in candidates.items():
        best = min(t for t, _, _ in options)
        top = [(p, roll) for t, p, roll in options if t == best]
        if len(top) > 1:
            raise FilmstampError(
                f"Frame {frame} is ambiguous: {[p.name for p, _ in top]} are equally good "
                "sources for it."
            )
        wrong = next((roll for _, _, roll in options if roll != folder_roll), None)
        chosen[frame] = SheetFrame(frame, top[0][0], best, wrong_roll=wrong)
    return chosen


def sheet_metadata(paths: list[Path]) -> dict[str, dict]:
    proc = subprocess.run(
        ["exiftool", "-json", "-charset", "iptc=UTF8", "-Model", "-DateTimeOriginal", "-Subject",
         *[str(p) for p in paths]],
        capture_output=True, text=True, check=True,
    )
    return {Path(r["SourceFile"]).name: r for r in json.loads(proc.stdout)}


def _most_common(values: list[str]) -> str | None:
    return Counter(values).most_common(1)[0][0] if values else None


def build_sheet_title(
    camera: str, roll_id: str, stock: str | None, date_text: str, lab: str | None
) -> str:
    """Camera, roll, stock, date and lab number, in that order. A missing lab number prints
    'Lab —', never a placeholder."""
    return " · ".join([camera, roll_id, stock or "—", date_text, f"Lab {lab or '—'}"])


# Helvetica / Helvetica-Bold advance widths (1/1000 em) for ASCII 32..126, plus the few
# extra characters the title uses. Needed only to centre text; anything else counts 556.
_HELV = [278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278,
         556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556,
         1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556, 833, 722, 778,
         667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556,
         333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556,
         556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584]
_HELV_B = [278, 333, 474, 556, 556, 889, 722, 238, 333, 333, 389, 584, 278, 333, 278, 278,
           556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 333, 333, 584, 584, 584, 611,
           975, 722, 722, 722, 722, 667, 611, 778, 722, 278, 556, 722, 611, 833, 722, 778,
           667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 333, 278, 333, 584, 556,
           333, 556, 611, 556, 611, 556, 333, 611, 611, 278, 278, 556, 278, 889, 611, 611,
           611, 611, 389, 556, 333, 611, 556, 778, 556, 556, 500, 389, 280, 389, 584]
_EXTRA_WIDTHS = {"·": 278, "—": 1000, "–": 556, "≠": 584}


def text_width(text: str, size: float, bold: bool = False) -> float:
    table = _HELV_B if bold else _HELV
    total = sum(
        table[ord(c) - 32] if 32 <= ord(c) <= 126 else _EXTRA_WIDTHS.get(c, 556) for c in text
    )
    return total * size / 1000


def _pdf_text(text: str) -> bytes:
    raw = text.encode("cp1252", errors="replace")
    return raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")


def jpeg_size(data: bytes) -> tuple[int, int, int]:
    """(width, height, components) from the first SOF marker."""
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7 or marker == 0xFF:
            i += 1 if marker == 0xFF else 2
            continue
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            return (
                int.from_bytes(data[i + 7 : i + 9], "big"),
                int.from_bytes(data[i + 5 : i + 7], "big"),
                data[i + 9],
            )
        i += 2 + int.from_bytes(data[i + 2 : i + 4], "big")
    raise FilmstampError("Could not read the size of a thumbnail JPEG.")


class PdfBuilder:
    """Just enough PDF: pages of text, rectangles and JPEG images."""

    PAGE_W, PAGE_H = 612, 792  # US Letter, points

    def __init__(self, title: str):
        self.title = title
        self.objects: dict[int, bytes] = {}
        self.next_id = 5  # 1 catalog, 2 page tree, 3/4 fonts are fixed; the rest are allocated
        self.pages: list[int] = []
        self._ops: list[str] = []
        self._xobjects: dict[str, int] = {}

    def _alloc(self, body: bytes) -> int:
        oid = self.next_id
        self.next_id += 1
        self.objects[oid] = body
        return oid

    def new_page(self) -> None:
        self._flush()
        self._ops, self._xobjects = [], {}

    def text(self, x: float, y: float, text: str, size: float, bold: bool = False,
             red: bool = False, center: bool = False) -> None:
        if center:
            x -= text_width(text, size, bold) / 2
        colour = "0.8 0 0 rg" if red else "0 g"
        font = "F2" if bold else "F1"
        self._ops.append(
            f"BT {colour} /{font} {size:g} Tf {x:.2f} {y:.2f} Td ({_pdf_text(text).decode('latin-1')}) Tj ET"
        )

    def rect(self, x: float, y: float, w: float, h: float, red: bool = False, width: float = 0.5) -> None:
        colour = "0.8 0 0 RG" if red else "0.6 G"
        self._ops.append(f"{colour} {width:g} w {x:.2f} {y:.2f} {w:.2f} {h:.2f} re S")

    def image(self, jpeg: bytes, x: float, y: float, w: float, h: float) -> None:
        px_w, px_h, comps = jpeg_size(jpeg)
        if comps not in (1, 3):
            raise FilmstampError(f"Unsupported thumbnail colour space ({comps} components).")
        space = "/DeviceGray" if comps == 1 else "/DeviceRGB"
        head = (
            f"<< /Type /XObject /Subtype /Image /Width {px_w} /Height {px_h} "
            f"/ColorSpace {space} /BitsPerComponent 8 /Filter /DCTDecode /Length {len(jpeg)} >>\nstream\n"
        ).encode("latin-1")
        oid = self._alloc(head + jpeg + b"\nendstream")
        name = f"Im{len(self._xobjects) + 1}"
        self._xobjects[name] = oid
        self._ops.append(f"q {w:.2f} 0 0 {h:.2f} {x:.2f} {y:.2f} cm /{name} Do Q")

    def _flush(self) -> None:
        if not self._ops and not self._xobjects:
            return
        stream = zlib.compress("\n".join(self._ops).encode("latin-1"))
        content = self._alloc(
            f"<< /Length {len(stream)} /Filter /FlateDecode >>\nstream\n".encode() + stream + b"\nendstream"
        )
        xobj = " ".join(f"/{n} {i} 0 R" for n, i in self._xobjects.items())
        page = self._alloc(
            (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {self.PAGE_W} {self.PAGE_H}] "
                f"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> /XObject << {xobj} >> >> "
                f"/Contents {content} 0 R >>"
            ).encode()
        )
        self.pages.append(page)

    def to_bytes(self) -> bytes:
        self._flush()
        self._ops, self._xobjects = [], {}
        info = self._alloc(b"<< /Title (" + _pdf_text(self.title) + b") /Producer (filmstamp) >>")
        self.objects[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
        kids = " ".join(f"{p} 0 R" for p in self.pages)
        self.objects[2] = f"<< /Type /Pages /Kids [{kids}] /Count {len(self.pages)} >>".encode()
        self.objects[3] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"
        self.objects[4] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>"
        out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets: dict[int, int] = {}
        for oid in sorted(self.objects):
            offsets[oid] = len(out)
            out += f"{oid} 0 obj\n".encode() + self.objects[oid] + b"\nendobj\n"
        xref = len(out)
        size = max(self.objects) + 1
        out += f"xref\n0 {size}\n0000000000 65535 f \n".encode()
        for oid in range(1, size):
            out += f"{offsets[oid]:010d} 00000 n \n".encode()
        out += f"trailer\n<< /Size {size} /Root 1 0 R /Info {info} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
        return bytes(out)


def make_sheet_jpeg(src: Path, out_dir: Path, index: int, max_px: int = 800) -> bytes:
    out = out_dir / f"thumb-{index}.jpg"
    try:
        subprocess.run(
            ["sips", "-Z", str(max_px), "-s", "format", "jpeg", "-s", "formatOptions", "85",
             str(src), "--out", str(out)],
            check=True, capture_output=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError, OSError) as exc:
        raise FilmstampError(f"sips could not make a thumbnail of {src.name}.") from exc
    return out.read_bytes()


def render_contact_sheet(
    frames: dict[int, SheetFrame],
    pages: list[list[list[int | None]]],
    title: str,
    subtitle: str | None,
    captions: str,
) -> bytes:
    pdf = PdfBuilder(title)
    W, H, M = PdfBuilder.PAGE_W, PdfBuilder.PAGE_H, 36
    columns = len(pages[0][0])
    cell_w = (W - 2 * M) / columns
    header = 22 + (14 if subtitle else 0)
    grid_top = H - M - header - 8
    grid_bottom = 40
    cell_h = (grid_top - grid_bottom) / max(NORMAL_ROWS, max(len(rows) for rows in pages))
    size = 12.0
    while size > 7 and text_width(title, size, True) > W - 2 * M:
        size -= 0.5

    with tempfile.TemporaryDirectory(prefix="filmstamp-sheet-") as tmp:
        tmp_dir = Path(tmp)
        index = 0
        for page_no, rows in enumerate(pages, start=1):
            pdf.new_page()
            pdf.text(W / 2, H - M - 10, title, size, bold=True, center=True)
            if subtitle:
                pdf.text(W / 2, H - M - 26, subtitle, 10, center=True)
            if len(pages) > 1:
                pdf.text(W / 2, 22, f"Page {page_no} of {len(pages)}", 8, center=True)
            for r, row in enumerate(rows):
                for c, number in enumerate(row):
                    if number is None or number not in frames:
                        continue
                    fr = frames[number]
                    x0 = M + c * cell_w
                    y0 = grid_top - (r + 1) * cell_h
                    box_x, box_y = x0 + 8, y0 + 20
                    box_w, box_h = cell_w - 16, cell_h - 28
                    index += 1
                    jpeg = make_sheet_jpeg(fr.path, tmp_dir, index)
                    px_w, px_h, _ = jpeg_size(jpeg)
                    scale = min(box_w / px_w, box_h / px_h)
                    w, h = px_w * scale, px_h * scale
                    ix, iy = box_x + (box_w - w) / 2, box_y + (box_h - h) / 2
                    pdf.image(jpeg, ix, iy, w, h)
                    if fr.wrong_roll:
                        pdf.rect(ix - 2, iy - 2, w + 4, h + 4, red=True, width=1.5)
                    label = fr.path.name if captions == "filename" else f"{number}"
                    notes = []
                    if fr.wrong_roll:
                        notes.append(f"file says R{fr.wrong_roll}")
                    if fr.tier == TIER_TIF:
                        notes.append("unconverted")
                    if fr.no_exif:
                        notes.append("no EXIF")
                    if captions == "filename":
                        label_size = 6.0
                        while label_size > 4 and text_width(label, label_size) > cell_w - 8:
                            label_size -= 0.5
                        pdf.text(x0 + cell_w / 2, y0 + 10, label, label_size, center=True)
                        if notes:
                            pdf.text(x0 + cell_w / 2, y0 + 3, " · ".join(notes), 6, red=True, center=True)
                    else:
                        pdf.text(x0 + cell_w / 2, y0 + 7, label, 8, bold=True, center=True)
                        if notes:
                            pdf.text(x0 + cell_w / 2, y0 + 1, " · ".join(notes), 6.5, red=True, center=True)
    return pdf.to_bytes()


def find_roll_export(folder: Path, folder_roll: str, profile: dict) -> Path | None:
    """The export for a roll that was never stamped: the archived copy beside the
    scans first, then the landing zone. None when there is none; several in the
    landing zone stop with their names."""
    archived = archived_export(folder, folder_roll, film_log(profile))
    if archived:
        return archived
    downloads = profile.get("downloads_dir")
    if downloads and export_candidates(f"R{folder_roll}", Path(downloads).expanduser()):
        return resolve_export_shorthand(f"R{folder_roll}", Path(downloads).expanduser(), film_log(profile))
    return None


def has_roll_export(folder: Path | None, folder_roll: str, profile: dict) -> bool:
    """Whether any export for the roll is archived beside the scans or downloaded."""
    if folder is not None and archived_export(folder, folder_roll):
        return True
    downloads = profile.get("downloads_dir")
    if not downloads:
        return False
    require_readable(Path(downloads).expanduser())
    return bool(export_candidates(f"R{folder_roll}", Path(downloads).expanduser()))


def finished_roll_export(shorthand: str, folder: Path, downloads_dir: Path, preferred: str) -> Path:
    """The export for audit and fill: the one in Downloads, else the one kept beside the scans."""
    require_readable(downloads_dir)
    if not export_candidates(shorthand, downloads_dir):
        archived = archived_export(folder, shorthand[1:], preferred)
        if archived:
            return archived
    return resolve_export_shorthand(shorthand, downloads_dir, preferred)


def has_both_formats(shorthand: str, folder: Path | None, downloads_dir: Path, given: Path | None) -> bool:
    """Whether the roll has an afilm and an Exif Notes export among those in Downloads, those
    kept beside the scans and the one given by path."""
    paths = export_candidates(shorthand, downloads_dir) + ([given] if given else [])
    if folder is not None:
        paths += [p for f in (AFILM, EXIF_NOTES) if (p := archived_export(folder, shorthand[1:], f))]
    formats = set()
    for path in paths:
        try:
            formats.add(read_export(path)[0])
        except (FilmstampError, OSError):
            continue
    return len(formats) == 2


def read_export_roll(export_path: Path) -> dict:
    roll, _, tmpdir = load_export(export_path)
    if tmpdir is not None:
        tmpdir.cleanup()
    return roll


def parse_sheet_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="filmstamp sheet", description="Generate the R##.pdf contact sheet for a roll folder."
    )
    parser.add_argument(
        "folder", type=Path,
        help="roll shorthand like 'R49' (found under safety_root), or a roll folder path",
    )
    parser.add_argument("--profile", type=Path, default=default_profile_path())
    parser.add_argument("--date", default=None, help="date text for the title (default: year of the first frame)")
    parser.add_argument("--subtitle", default=None, help="optional free-text second line")
    parser.add_argument("--captions", choices=("frame", "filename"), default="frame")
    parser.add_argument("--strips", default=None, help="explicit strip cut, e.g. 2,2,3,3,3")
    parser.add_argument("--export", type=Path, default=None,
                        help="roll export to fill in what unstamped files lack "
                             "(default: the one kept in the folder, else the one in Downloads)")
    parser.add_argument("--force", action="store_true", help="overwrite an existing R##.pdf")
    parser.add_argument("--no-open", dest="open_pdf", action="store_false", default=True,
                        help="do not open the PDF when it is done")
    return parser.parse_args(argv)


def run_sheet(args: argparse.Namespace) -> int:
    profile = load_profile(args.profile)
    safety_root_raw = profile.get("safety_root")
    if not safety_root_raw:
        raise FilmstampError("Profile is missing required top-level 'safety_root'.")
    safety_root = Path(safety_root_raw).expanduser()
    folder = args.folder
    if ROLL_SHORTHAND_RE.match(str(folder)) and not folder.exists():
        folder = resolve_scan_folder_shorthand(str(folder).upper(), safety_root)
    validate_scan_path(folder, safety_root)
    if not folder.is_dir():
        raise FilmstampError(f"Not a folder: {folder}")

    match = SHEET_FOLDER_RE.match(folder.resolve().name)
    if not match:
        raise FilmstampError(
            f"Folder name {folder.resolve().name!r} does not look like 'R<roll>' or 'R<roll>-<lab number>'."
        )
    folder_roll, lab = str(int(match.group(1))), match.group(2)

    out_path = folder / f"R{folder_roll}.pdf"
    if out_path.exists() and not args.force:
        raise FilmstampError(
            f"{out_path.name} already exists, and was left untouched. "
            "Add --force to replace it with a fresh one."
        )

    frames = select_sheet_files(folder, folder_roll)
    if not frames:
        raise FilmstampError(f"No frames found in {folder}.")
    materialize([f.path for f in frames.values()])

    meta = sheet_metadata([f.path for f in frames.values()])
    for fr in frames.values():
        fr.no_exif = not meta.get(fr.path.name, {}).get("DateTimeOriginal")

    model = _most_common([m["Model"] for m in meta.values() if m.get("Model")])
    camera = None
    if model:
        camera = next(
            (c for c in profile.get("cameras", {}).values()
             if normalize_gear(c.get("model", "")) == normalize_gear(model)),
            None,
        )

    stock_names = {s["name"] for s in profile.get("film_stocks", {}).values()}
    subjects: list[str] = []
    for m in meta.values():
        subject = m.get("Subject") or []
        subjects.extend([subject] if isinstance(subject, str) else subject)
    stock = _most_common([s for s in subjects if s in stock_names])
    taken = sorted(m["DateTimeOriginal"] for m in meta.values() if m.get("DateTimeOriginal"))
    year = taken[0][:4] if taken else None

    # Stamped files are the primary source. For a roll that was never stamped, the
    # roll export supplies whatever the files lack: camera, film stock, year.
    filled: list[str] = []
    if camera is None or stock is None or year is None or args.export:
        export_path = args.export or find_roll_export(folder.resolve(), folder_roll, profile)
        if export_path is not None:
            roll = read_export_roll(export_path)
            roll_name = _require(roll, "name", "on the roll")
            export_roll = parse_roll_number(roll_name)
            if export_roll is None or str(int(export_roll)) != folder_roll:
                raise FilmstampError(
                    f"{export_path.name} is the export for roll {roll_name!r}, "
                    f"but this folder is R{folder_roll}. Refusing to mix rolls."
                )
            if camera is None:
                _, camera = roll_camera(roll, profile)
                filled.append("camera")
            if stock is None:
                found, stock_warnings = roll_film_stock(roll, profile)
                if found:
                    for warning in stock_warnings:
                        print(f"NOTE: {warning}")
                    stock = found["name"]
                    filled.append("film stock")
            if year is None:
                dates = sorted(f["date"] for f in roll.get("frames", {}).values() if f.get("date"))
                if dates:
                    year = dates[0][:4]
                    filled.append("year")
                    for fr in frames.values():
                        fr.no_exif = False  # the data exists, in the log; not an unmarked gap
            if filled:
                print(f"Filled in from {export_path.name}: {', '.join(filled)}.")

    top = max(frames)
    if args.strips:
        try:
            strips = [int(x) for x in args.strips.split(",")]
        except ValueError:
            raise FilmstampError(f"--strips must be comma-separated integers, got {args.strips!r}.") from None
        if min(strips) < 1 or sum(strips) < top:
            raise FilmstampError(f"--strips {args.strips} holds {sum(strips)} frame(s) but the folder has frame {top}.")
    else:
        if camera is None:
            raise FilmstampError(
                f"Camera model {model!r} is not in the profile, so the film format is unknown. "
                "Add the camera, give the cut with --strips, or provide the roll export with --export."
            )
        per_strip = FRAMES_PER_STRIP.get(str(camera.get("film_format", "")).lower())
        if per_strip is None:
            raise FilmstampError(f"Unsupported film_format {camera.get('film_format')!r} for the strip layout.")
        strips = sheet_strips(top, per_strip)
    pages = sheet_pages(strips)

    date_text = args.date or year or "—"
    title = build_sheet_title(
        (camera or {}).get("model") or model or "—", f"R{folder_roll}", stock, date_text, lab
    )

    gaps = [n for n in range(1, top + 1) if n not in frames]
    wrong = {n: f.wrong_roll for n, f in sorted(frames.items()) if f.wrong_roll}
    print(title)
    print(f"{len(frames)} frame(s), strips {','.join(map(str, strips))}, {len(pages)} page(s).")
    if gaps:
        print(f"Gap in frame numbering, empty cell(s) for: {gaps}")
    for n, roll in wrong.items():
        print(
            f"WARNING: frame {n} ({frames[n].path.name}) carries roll R{roll}, but this folder is R{folder_roll}.",
            file=sys.stderr,
        )
    for n in sorted(n for n, f in frames.items() if f.tier == TIER_TIF):
        print(f"NOTE: frame {n} uses the plain .tif (no -positive.tif or JPG): shown unconverted.")
    for n in sorted(n for n, f in frames.items() if f.no_exif):
        print(f"NOTE: frame {n} has no EXIF capture time: marked on the sheet.")

    data = render_contact_sheet(frames, pages, title, args.subtitle, args.captions)
    tmp = _temp_sibling(out_path)
    try:
        tmp.write_bytes(data)
        tmp.replace(out_path)
    finally:
        tmp.unlink(missing_ok=True)
    print(f"Wrote {out_path}")
    if args.open_pdf:
        open_in_viewer(out_path)
    return 0


# ---------------------------------------------------------------------------
# Positives — moves converted files from subfolders into the roll folder.
# SmartConvert exports its TIFFs into a subfolder of the export folder, and other
# converters or a dust remover may write their own. The roll folder keeps one
# "<master name>-positive.tif" per frame beside the master scan, which is what
# stamping, the contact sheet and the catalog import expect.
# ---------------------------------------------------------------------------

# Subfolders never searched for positives: old JPG exports, and SmartConvert's hot
# folder, which moves the source files it imported into "RAW".
POSITIVE_SKIP_FOLDERS = {"export", "raw"}
POSITIVE_SUFFIX = "-positive"


@dataclass
class PositiveMove:
    frame: int
    source: Path
    target: Path
    older: list[Path]
    replaces: bool = False


@dataclass
class PositivePlan:
    moves: list[PositiveMove]
    skipped: list[str]
    problems: list[str]


def _positive_candidates(folder: Path) -> list[Path]:
    found = []
    for p in sorted(folder.rglob("*")):
        rel = p.relative_to(folder)
        if len(rel.parts) < 2 or not p.is_file():
            continue  # files in the roll folder itself are masters or positives already
        if any(part.startswith(".") for part in rel.parts):
            continue
        if rel.parts[0].casefold() in POSITIVE_SKIP_FOLDERS:
            continue
        if p.suffix.lower() in DEFAULT_EXTENSIONS and not is_final(p):
            found.append(p)
    return found


def plan_positives(folder: Path, folder_roll: str, force: bool = False) -> PositivePlan:
    """Which subfolder file becomes which frame's -positive.tif. Per frame the newest
    file wins: a dust-cleaned file is written after the conversion it was made from."""
    masters: dict[int, Path] = {}
    existing: dict[int, Path] = {}
    problems: list[str] = []
    for p in sorted(folder.iterdir()):
        if not p.is_file() or p.name.startswith(".") or p.suffix.lower() not in DEFAULT_EXTENSIONS or is_final(p):
            continue
        try:
            roll, frame = parse_frame_ref(p.name)
        except FilmstampError:
            continue
        if roll != folder_roll:
            continue
        if p.stem.lower().endswith(POSITIVE_SUFFIX):
            existing[frame] = p
        elif frame in masters:
            problems.append(f"Frame {frame} has two master scans: {masters[frame].name}, {p.name}.")
        else:
            masters[frame] = p

    by_frame: dict[int, list[Path]] = {}
    for p in _positive_candidates(folder):
        rel = p.relative_to(folder)
        try:
            roll, frame = parse_frame_ref(p.name)
        except FilmstampError:
            problems.append(f"{rel}: no 'R<roll> <frame>' in the name.")
            continue
        if roll != folder_roll:
            problems.append(f"{rel}: the name says R{roll}, but this folder is R{folder_roll}.")
            continue
        by_frame.setdefault(frame, []).append(p)

    moves: list[PositiveMove] = []
    skipped: list[str] = []
    for frame in sorted(by_frame):
        files = sorted(by_frame[frame], key=lambda p: p.stat().st_mtime, reverse=True)
        newest = files[0]
        if len(files) > 1 and files[1].stat().st_mtime == newest.stat().st_mtime:
            names = [str(p.relative_to(folder)) for p in files]
            problems.append(f"Frame {frame}: no single newest file among {names}.")
            continue
        master = masters.get(frame)
        if master is None:
            problems.append(f"Frame {frame}: {newest.relative_to(folder)} has no master scan in the roll folder.")
            continue
        target = folder / f"{master.stem}{POSITIVE_SUFFIX}.tif"
        replaces = frame in existing
        if replaces and not force:
            skipped.append(f"Frame {frame}: {existing[frame].name} already exists; "
                           f"{newest.relative_to(folder)} left where it is (--force replaces it).")
            continue
        if replaces:
            target = existing[frame]
        moves.append(PositiveMove(frame, newest, target, files[1:], replaces))
    materialize([m.source for m in moves])
    return PositivePlan(moves, skipped, problems)


def apply_positives(folder: Path, plan: PositivePlan) -> list[str]:
    """Moves each chosen file into the roll folder. A replaced positive goes back to
    the subfolder its replacement came from, so nothing is deleted."""
    done = []
    for m in plan.moves:
        if m.replaces:
            parked = m.source.with_name(f"{m.target.stem}.replaced{m.target.suffix}")
            if parked.exists():
                raise FilmstampError(f"Frame {m.frame}: {parked.relative_to(folder)} already exists.")
            m.target.rename(parked)
        m.source.rename(m.target)
        done.append(f"Moved {m.source.relative_to(folder)} -> {m.target.name}")
    for sub in sorted({m.source.parent for m in plan.moves}, key=lambda p: len(p.parts), reverse=True):
        while sub != folder and sub.is_dir() and not any(sub.iterdir()):
            sub.rmdir()
            sub = sub.parent
    return done


def parse_positives_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="filmstamp positives",
        description="Move converted files from subfolders into the roll folder as "
                    "'<master name>-positive.tif'. Dry run unless --write.",
    )
    parser.add_argument(
        "folder", type=Path,
        help="roll shorthand like 'R56' (found under safety_root), or a roll folder path",
    )
    parser.add_argument("--profile", type=Path, default=default_profile_path())
    parser.add_argument("--write", action="store_true", help="move the files")
    parser.add_argument("--force", action="store_true",
                        help="replace an existing -positive.tif (it is kept in the subfolder)")
    return parser.parse_args(argv)


def run_positives(args: argparse.Namespace) -> int:
    profile = load_profile(args.profile)
    safety_root_raw = profile.get("safety_root")
    if not safety_root_raw:
        raise FilmstampError("Profile is missing required top-level 'safety_root'.")
    safety_root = Path(safety_root_raw).expanduser()
    folder = args.folder
    if ROLL_SHORTHAND_RE.match(str(folder)) and not folder.exists():
        folder = resolve_scan_folder_shorthand(str(folder).upper(), safety_root)
    validate_scan_path(folder, safety_root)
    if not folder.is_dir():
        raise FilmstampError(f"Not a folder: {folder}")
    match = SHEET_FOLDER_RE.match(folder.resolve().name)
    if not match:
        raise FilmstampError(
            f"Folder name {folder.resolve().name!r} does not look like 'R<roll>' or 'R<roll>-<lab number>'."
        )
    folder_roll = str(int(match.group(1)))

    plan = plan_positives(folder, folder_roll, force=args.force)
    for m in plan.moves:
        print(f"Frame {m.frame}: {m.source.relative_to(folder)} -> {m.target.name}"
              + (" (replaces the existing one)" if m.replaces else ""))
        for old in m.older:
            print(f"NOTE: frame {m.frame}: older {old.relative_to(folder)} is left where it is.")
    for line in plan.skipped:
        print(f"Skipped {line}")
    for line in plan.problems:
        print(f"WARNING: {line}", file=sys.stderr)
    if not plan.moves and not plan.problems:
        if plan.skipped:
            print(f"Nothing to move: {len(plan.skipped)} frame(s) already have a -positive.tif.")
        else:
            print(f"No positives in subfolders of {folder.name}; nothing to move.")
        return 0
    if plan.problems:
        raise FilmstampError(f"{len(plan.problems)} problem(s) above; nothing was moved.")
    if not args.write:
        print(f"Dry run: nothing moved. Add --write to move {len(plan.moves)} file(s).")
        return 0
    for line in apply_positives(folder, plan):
        print(line)
    print(f"Moved {len(plan.moves)} file(s) into {folder.name}.")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="filmstamp", description="Pre-import metadata stamper for film log exports (afilm, Exif Notes)."
    )
    parser.add_argument(
        "export", type=Path,
        help="roll export from afilm or Exif Notes (.zip or its .json), or a roll shorthand like 'R49'",
    )
    parser.add_argument(
        "scan_folder", type=Path, nargs="?", default=None,
        help="folder of scanned TIFFs; optional when export is a roll shorthand",
    )
    parser.add_argument("--profile", type=Path, default=default_profile_path())
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--map", type=Path, default=None, dest="map_path")
    parser.add_argument("--tz", default=None, dest="tz_override")
    parser.add_argument("--filter", default=None, dest="filter_name")
    parser.add_argument("--developed-at", default=None, dest="developed_at")
    parser.add_argument("--review", dest="review", action="store_true", default=True)
    parser.add_argument("--no-review", dest="review", action="store_false")
    parser.add_argument("--no-open", dest="open_review", action="store_false", default=True,
                        help="do not open R##.html when it is written")
    parser.add_argument("--write", action="store_true", default=False)
    parser.add_argument("--force", action="store_true", default=False)
    parser.add_argument(
        "--lens", action="append", default=None, dest="lens_specs", metavar="[FRAMES=]LENS",
        help="lens for frames the film log has no lens for: '--lens biometar-80' (all of "
             "them) or '--lens 5,6,9=biometar-80'; repeatable. A write refuses to run "
             "while any such frame has none.",
    )
    parser.add_argument("--ext", action="append", default=None)
    parser.add_argument("--include", default=None, help="optional filename glob; no default")
    return parser.parse_args(argv)


def run(args: argparse.Namespace) -> int:
    if args.write and not args.review:
        raise FilmstampError(
            "--write refuses to run without --review: a review must be generated for "
            "these same inputs in this same run first. Drop --no-review."
        )
    profile = load_profile(args.profile)
    safety_root_raw = profile.get("safety_root")
    if not safety_root_raw:
        raise FilmstampError("Profile is missing required top-level 'safety_root'.")
    safety_root = Path(safety_root_raw).expanduser()

    export_arg = str(args.export)
    if ROLL_SHORTHAND_RE.match(export_arg):
        export_arg = export_arg.upper()
        downloads_dir_raw = profile.get("downloads_dir")
        if not downloads_dir_raw:
            raise FilmstampError(
                "Profile is missing required top-level 'downloads_dir', needed to "
                f"resolve roll shorthand {export_arg!r}."
            )
        args.export = resolve_export_shorthand(export_arg, Path(downloads_dir_raw).expanduser(), film_log(profile))
        # An explicitly given scan folder always wins over shorthand resolution.
        if args.scan_folder is None:
            args.scan_folder = resolve_scan_folder_shorthand(export_arg, safety_root)
    elif args.scan_folder is None:
        raise FilmstampError(
            "scan_folder is required unless the export argument is a roll shorthand like 'R49'."
        )

    validate_scan_path(args.scan_folder, safety_root)

    roll, snaps_dir, tmpdir = load_export(args.export)
    try:
        _, camera = roll_camera(roll, profile)

        frame_numbers = [int(k) for k in roll.get("frames", {})]
        extensions = tuple(
            (e if e.startswith(".") else f".{e}").lower()
            for e in (args.ext or list(DEFAULT_EXTENSIONS))
        )
        mapping, mapping_errors, mapping_warnings = build_mapping(
            args.scan_folder, frame_numbers, args.offset, args.map_path, extensions, args.include
        )
        if mapping_errors:
            for err in mapping_errors:
                print(f"ERROR: {err}", file=sys.stderr)
            return 1

        roll_name = _require(roll, "name", "on the roll")
        stock, stock_warnings = roll_film_stock(roll, profile)
        roll_number = parse_roll_number(roll_name)

        roll_defaults = profile.get("roll_defaults", {})
        filter_name = resolve_filter(
            args.filter_name if args.filter_name is not None else roll_defaults.get("filter", ""), profile
        )
        developed_at = args.developed_at if args.developed_at is not None else roll_defaults.get("developed_at", "")

        lens_choices = parse_lens_specs(
            args.lens_specs or [], load_frames(roll, profile), camera, profile
        )
        records, warnings, day_zones = build_frame_records(
            roll, profile, camera, mapping, snaps_dir, args.tz_override, lens_choices
        )
        # Everything this run reads, in one download: the Lightroom check covers the whole
        # folder, and --ext may map files outside it.
        materialize(folder_images(args.scan_folder, finals=True) + [p for ps in mapping.values() for p in ps])
        warnings = mapping_warnings + warnings

        warnings.extend(stock_warnings)
        warnings.extend(copyright_year_warnings(records, profile.get("identity", {})))
        if roll_number is None:
            warnings.append(f"Roll number not found in name {roll_name!r} (expected 'R<digits> ...').")

        keywords = build_keywords(profile, camera, stock, filter_name)

        print_reconciliation_table(roll, roll_number, camera, records, warnings, keywords)

        lightroom_marked = find_lightroom_files(args.scan_folder, finals=True)
        if lightroom_marked:
            print("!" * 78)
            print(f"REFUSED: {lightroom_notice(lightroom_marked)}")
            print("!" * 78)

        # The write (if any) happens before the review is rendered — the review page
        # is the archival record and must report what actually landed on disk, never
        # a dry-run guess made before the write ran.
        if args.write:
            if lightroom_marked:
                raise FilmstampError(f"Nothing written: {lightroom_notice(lightroom_marked)}")
            unpicked = sorted(r.frame_number for r in records if "LENS-FALLBACK" in r.flags)
            if unpicked:
                raise FilmstampError(
                    f"Nothing written: no lens is recorded for frame(s) {unpicked} and none was "
                    "picked. Choose one with --lens (e.g. --lens biometar-80, or "
                    "--lens 5,6=biometar-80). See `filmstamp lenses` for the choices."
                )
        write_result = perform_write(records, camera, profile, keywords, args.force) if args.write else None

        if args.review:
            day_zone_rows = [
                {
                    "day": day.isoformat(),
                    "zone": dz.zone_name,
                    "method": METHOD_LABELS[dz.method],
                    "mismatch": dz.mismatch,
                }
                for day, dz in sorted(day_zones.items())
            ]
            lens_fallback_rows = [
                {"frame_number": r.frame_number, "lens": r.lens["model"]}
                for r in records
                if "LENS-FALLBACK" in r.flags
            ]
            unscanned_frames = sorted(set(frame_numbers) - set(mapping))
            unlogged_frames = sorted(set(mapping) - set(frame_numbers))
            out_path = render_review_html(
                args.scan_folder, args.export, roll, roll_number, camera, stock, keywords,
                records, warnings, filter_name, developed_at,
                expected_frames=camera.get("expected_frames"),
                actual_frame_count=len(roll.get("frames", {})),
                day_zone_rows=day_zone_rows,
                lens_fallback_rows=lens_fallback_rows,
                unscanned_frames=unscanned_frames,
                unlogged_frames=unlogged_frames,
                write_status=build_write_status(write_result),
                lightroom_marked=[p.name for p in lightroom_marked],
            )
            if out_path is not None:
                print(f"\nWrote {out_path}")
                if args.open_review:
                    open_in_viewer(out_path)
            else:
                existing = args.scan_folder / review_filename(roll_number, args.scan_folder)
                print(
                    f"\nNo review page produced: {existing.name} "
                    "already records a real write and a dry run never overwrites it."
                )
                saved = _RECORD_FINGERPRINT_RE.search(
                    existing.read_text(encoding="utf-8", errors="replace")
                )
                if saved and saved.group(1) != records_fingerprint(records):
                    print(
                        f"{existing.name} is OUT OF DATE: a fresh check would stamp different "
                        "values than it records (lens, time or camera data changed since the write). "
                        "Re-stamp the roll to bring the files and the record up to date."
                    )

        if write_result is not None:
            print()
            if write_result.skipped_existing:
                print(
                    f"Skipped {len(write_result.skipped_existing)} file(s) that already carry "
                    "DateTimeOriginal (use --force to re-stamp): "
                    f"{[p.name for p in write_result.skipped_existing]}"
                )

            failed = bool(write_result.written_failed or write_result.not_written)
            if failed:
                if write_result.not_written:
                    print(f"NOT WRITTEN ({len(write_result.not_written)} file(s)):", file=sys.stderr)
                    for path in write_result.not_written:
                        print(f"  {path.name}", file=sys.stderr)
                if write_result.written_failed:
                    print(
                        f"WRITTEN BUT FAILED VERIFICATION ({len(write_result.written_failed)} file(s)):",
                        file=sys.stderr,
                    )
                    for path, problems in sorted(write_result.written_failed.items()):
                        for problem in problems:
                            print(f"  {path.name}: {problem}", file=sys.stderr)
                if write_result.exiftool_error:
                    print(f"ExifTool reported an error:\n{write_result.exiftool_error}", file=sys.stderr)
                print(
                    f"Written and verified: {len(write_result.written_verified)} file(s).",
                    file=sys.stderr,
                )
                return 1

            print(
                f"Wrote and verified {len(write_result.written_verified)} file(s); "
                f"{len(write_result.skipped_existing)} already stamped, skipped."
            )

            # Only after a fully verified write, and only from a real export zip.
            if args.export.suffix.lower() == ".zip":
                try:
                    archive_path, status = archive_export(
                        args.export, args.scan_folder, roll_number, roll.get("sourceFormat", AFILM)
                    )
                except (FilmstampError, OSError) as exc:
                    # The write itself is done and verified; say so, with a distinct exit
                    # code, so nobody re-stamps correct files because of a failed copy.
                    print(
                        f"WARNING: all {len(write_result.written_verified)} file(s) were written and "
                        f"verified, but the export could not be archived: {exc}",
                        file=sys.stderr,
                    )
                    return EXIT_ARCHIVE_FAILED
                label = "Already archived" if status == "already-archived" else "Archived export"
                print(f"{label}: {archive_path.name}")
            else:
                print("Export is a bare .json file; nothing to archive (the zip carries the snaps).")

        return 0
    finally:
        if tmpdir is not None:
            tmpdir.cleanup()


# ---------------------------------------------------------------------------
# Back-catalogue audit — READ ONLY.
# Compares what the files already carry with what the roll export says should be there.
# Nothing here writes to a file; the only subprocess is `exiftool` in read mode.
# ---------------------------------------------------------------------------

AUDIT_GROUPS = [
    ("time", "Capture time"), ("camera", "Camera"), ("body", "Body serial"),
    ("lens", "Lens"), ("lensno", "Lens serial"), ("focal", "Focal length"),
    ("fnum", "Aperture"), ("shutter", "Shutter"), ("iso", "ISO"), ("gps", "GPS"),
    ("caption", "Caption"), ("keywords", "Keywords"), ("identity", "Artist/©"),
]
AUDIT_SYMBOL = {"ok": "✓", "absent": "·", "differs": "≠", "partial": "~", "n/a": "-"}


def _close(got: object, want: float, tol: float, rel: bool = False) -> bool:
    try:
        diff = abs(float(got) - float(want))
    except (TypeError, ValueError):
        return False
    return diff <= (tol * abs(want) if rel else tol)


def audit_statuses(
    record: FrameRecord, camera: dict, identity: dict, keywords: list[str], actual: dict
) -> dict[str, str]:
    """Per tag group: ok / absent / differs / partial / n/a. 'differs' is only ever
    reported — a value in the file may have been corrected on purpose in Lightroom, so
    the file wins."""

    def present(*names: str) -> bool:
        return any(actual.get(n) not in (None, "", []) for n in names)

    def single(names: tuple[str, ...], equal) -> str:
        if not present(*names):
            return "absent"
        return "ok" if equal() else "differs"

    s: dict[str, str] = {}
    s["time"] = single(
        ("DateTimeOriginal",),
        lambda: str(actual.get("DateTimeOriginal")) == record.date_time_original
        and (not actual.get("OffsetTimeOriginal") or str(actual["OffsetTimeOriginal"]) == record.offset_time_original),
    )
    s["camera"] = single(
        ("Make", "Model"),
        lambda: str(actual.get("Make")) == camera["make"] and str(actual.get("Model")) == camera["model"],
    )
    s["body"] = (
        single(("SerialNumber",), lambda: str(actual.get("SerialNumber")) == str(camera["body_serial"]))
        if camera.get("body_serial") else "n/a"
    )
    s["lens"] = single(
        ("LensModel",), lambda: str(actual.get("LensModel")) == (record.lens.get("model") or "")
    ) if record.lens.get("model") else "n/a"
    s["lensno"] = (
        single(("LensSerialNumber",), lambda: str(actual.get("LensSerialNumber")) == str(record.lens["lens_serial"]))
        if record.lens.get("lens_serial") else "n/a"
    )
    s["focal"] = (
        single(("FocalLength",), lambda: _close(actual.get("FocalLength"), record.lens["focal_length_mm"], 0.5))
        if record.lens.get("focal_length_mm") is not None else "n/a"
    )
    s["fnum"] = single(("FNumber",), lambda: _close(actual.get("FNumber"), record.fnumber, 0.05))
    s["shutter"] = single(
        ("ExposureTime",), lambda: _close(actual.get("ExposureTime"), _shutter_seconds(record.exposure_time), 0.02, rel=True)
    )
    s["iso"] = single(("ISO",), lambda: _close(actual.get("ISO"), record.iso, 0.5))
    if record.gps is None:
        s["gps"] = "n/a"
    else:
        s["gps"] = single(
            ("GPSLatitude", "GPSLongitude"),
            lambda: _close(actual.get("GPSLatitude"), record.gps["lat"], 1e-4)
            and _close(actual.get("GPSLongitude"), record.gps["lon"], 1e-4),
        )
    if not record.caption:
        s["caption"] = "n/a"
    else:
        s["caption"] = single(
            ("Caption-Abstract", "Description"),
            lambda: record.caption in (str(actual.get("Caption-Abstract")), str(actual.get("Description"))),
        )
    keywords = with_frame_filter(record, keywords)
    got = actual.get("Subject") or []
    got = [got] if isinstance(got, str) else list(got)
    if not keywords:
        s["keywords"] = "n/a"
    else:
        have = [k for k in keywords if keyword_leaf(k) in got]
        s["keywords"] = "ok" if len(have) == len(keywords) else ("partial" if have else "absent")
    notice = copyright_notice(identity, record.date_time_original)
    if not (identity.get("artist") or notice):
        s["identity"] = "n/a"
    else:
        s["identity"] = single(
            ("Artist", "Copyright"),
            lambda: (not identity.get("artist") or str(actual.get("Artist")) == identity["artist"])
            and (not notice or str(actual.get("Copyright")) == notice),
        )
    return s


def classify_frame(per_file: list[dict[str, str]]) -> str:
    """full: every applicable group ok or differs, in every file. none: no group present in
    any file. Otherwise partial."""
    cells = [st for statuses in per_file for st in statuses.values() if st != "n/a"]
    if not cells:
        return "none"
    if all(c in ("ok", "differs") for c in cells):
        return "full"
    if all(c == "absent" for c in cells):
        return "none"
    return "partial"


def run_audit(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="filmstamp audit",
        description="Report which stamped tags a finished roll's files already carry. Writes nothing.",
    )
    parser.add_argument("roll", help="roll shorthand like 'R49', or the roll export (.zip or its .json)")
    parser.add_argument("folder", type=Path, nargs="?", default=None)
    parser.add_argument("--profile", type=Path, default=default_profile_path())
    parser.add_argument("--details", action="store_true", help="list every differing or missing tag per file")
    args = parser.parse_args(argv)

    profile = load_profile(args.profile)
    safety_root_raw = profile.get("safety_root")
    if not safety_root_raw:
        raise FilmstampError("Profile is missing required top-level 'safety_root'.")
    safety_root = Path(safety_root_raw).expanduser()

    export_arg = str(args.roll)
    export_path, folder = Path(export_arg), args.folder
    if ROLL_SHORTHAND_RE.match(export_arg):
        shorthand = export_arg.upper()
        downloads = profile.get("downloads_dir")
        if not downloads:
            raise FilmstampError("Profile is missing required top-level 'downloads_dir'.")
        if folder is None:
            folder = resolve_scan_folder_shorthand(shorthand, safety_root)
        export_path = finished_roll_export(shorthand, folder, Path(downloads).expanduser(), film_log(profile))
    elif folder is None:
        raise FilmstampError("A folder is required unless the first argument is a roll shorthand like 'R49'.")
    validate_scan_path(folder, safety_root)

    folder_match = SHEET_FOLDER_RE.match(folder.resolve().name)
    if not folder_match:
        raise FilmstampError(f"Folder name {folder.resolve().name!r} does not look like 'R<roll>-<lab number>'.")
    folder_roll = str(int(folder_match.group(1)))

    roll, _, tmpdir = load_export(export_path)
    try:
        roll_name = _require(roll, "name", "on the roll")
        export_roll = parse_roll_number(roll_name)
        if export_roll is None or str(int(export_roll)) != folder_roll:
            raise FilmstampError(
                f"{export_path.name} is the export for {roll_name!r}, but this folder is R{folder_roll}. "
                "Refusing to compare different rolls."
            )
        _, camera = roll_camera(roll, profile)
        stock, stock_warnings = roll_film_stock(roll, profile)
        keywords = build_keywords(profile, camera, stock, profile.get("roll_defaults", {}).get("filter", ""))
        identity = profile.get("identity", {})

        # Files: the roll folder's own images; Export/ and anything that is not an image
        # (.acr, pdf, html, backups) are never looked at.
        by_frame: dict[int, list[Path]] = {}
        wrong_roll: list[tuple[Path, str]] = []
        for p in sorted(folder.iterdir()):
            if not p.is_file() or p.name.startswith(".") or p.suffix.lower() not in SHEET_EXTENSIONS or is_final(p):
                continue
            file_roll, frame = parse_frame_ref(p.name)
            if file_roll != folder_roll:
                wrong_roll.append((p, file_roll))
                continue
            by_frame.setdefault(frame, []).append(p)
        all_files = [p for paths in by_frame.values() for p in paths]
        if not all_files:
            raise FilmstampError(f"No image files for R{folder_roll} found in {folder}.")
        materialize(all_files)

        frame_numbers = {int(k) for k in roll.get("frames", {})}
        logged = {n: p for n, p in by_frame.items() if n in frame_numbers}
        not_logged = sorted(n for n in by_frame if n not in frame_numbers)
        no_files = sorted(frame_numbers - set(by_frame))

        records, _, _ = build_frame_records(roll, profile, camera, logged, None, None)
        actual = read_tags_for_verification(all_files)
    finally:
        if tmpdir is not None:
            tmpdir.cleanup()

    title = roll_name.strip()
    print(f"AUDIT (read-only) — {title} — {camera.get('model', '?')} — {folder.resolve().name}")
    print("Legend: " + "  ".join(f"{AUDIT_SYMBOL[k]} {k}" for k in ("ok", "absent", "differs", "partial", "n/a")))
    print()
    names = "  ".join(f"{i + 1}={label}" for i, (_, label) in enumerate(AUDIT_GROUPS))
    print(f"Columns: {names}")
    print()
    width = max(len(p.name) for p in all_files)
    totals = {"full": 0, "partial": 0, "none": 0}
    details: list[str] = []
    titles = 0
    for r in records:
        per_file = []
        for path in sorted(r.scan_paths):
            st = audit_statuses(r, camera, identity, keywords, actual.get(path.name, {}))
            per_file.append(st)
            marks = " ".join(AUDIT_SYMBOL[st[g]] for g, _ in AUDIT_GROUPS)
            print(f"{r.frame_number:>3}  {path.name:<{width}}  {marks}  filter: {filter_label(r, keywords)}")
            if actual.get(path.name, {}).get("Title"):
                titles += 1
            if args.details:
                for g, label in AUDIT_GROUPS:
                    if st[g] in ("absent", "differs", "partial"):
                        details.append(f"  {path.name}: {label} {st[g]}")
        totals[classify_frame(per_file)] += 1

    print()
    print(
        f"{len(records)} frame(s) matched to the film log: "
        f"{totals['full']} fully stamped, {totals['partial']} partially stamped, {totals['none']} unstamped."
    )
    if not_logged:
        print(f"{len(not_logged)} frame number(s) have files but no logged frame: {not_logged}")
    if no_files:
        print(f"{len(no_files)} logged frame(s) have no file in this folder: {no_files}")
    for p, file_roll in wrong_roll:
        print(f"WARNING: {p.name} carries roll R{file_roll}, but this folder is R{folder_roll}; ignored.", file=sys.stderr)
    for warning in stock_warnings if stock else []:
        print(f"NOTE: {warning}")
    print(f"{titles} of {len(all_files)} file(s) already carry an XMP Title.")
    if details:
        print("\nDetails (differs = reported only, never changed):")
        print("\n".join(details))
    print("\nNothing was written.")
    return 0


# ---------------------------------------------------------------------------
# Helpers for the macOS app (and for people): resolve a roll, check the profile
# ---------------------------------------------------------------------------

def validate_profile(profile: dict) -> list[str]:
    """Everything the tool would otherwise only discover mid-run, as a list of problems."""
    problems: list[str] = []
    if not profile.get("safety_root"):
        problems.append("Missing top-level 'safety_root'.")
    if film_log(profile) not in (AFILM, EXIF_NOTES):
        problems.append(f"film_log {profile['film_log']!r} is not one of {AFILM}, {EXIF_NOTES}.")
    tz = profile.get("time", {}).get("timezone")
    if not tz:
        problems.append("Missing [time] timezone.")
    else:
        try:
            ZoneInfo(tz)
        except Exception:
            problems.append(f"[time] timezone {tz!r} is not a valid IANA zone.")
    lenses = profile.get("lenses", {})
    for key, lens in lenses.items():
        if "alias_of" in lens:
            if lens["alias_of"] not in lenses:
                problems.append(f"[lenses.{key!r}] alias_of {lens['alias_of']!r} does not exist.")
        elif not lens.get("model"):
            problems.append(f"[lenses.{key!r}] has no model.")
    for key, cam in profile.get("cameras", {}).items():
        for field in ("make", "model"):
            if not cam.get(field):
                problems.append(f"[cameras.{key!r}] is missing {field}.")
        default_lens = cam.get("default_lens")
        if default_lens and default_lens not in lenses:
            problems.append(f"[cameras.{key!r}] default_lens {default_lens!r} is not in [lenses].")
        if cam.get("film_format") and str(cam["film_format"]).lower() not in FRAMES_PER_STRIP:
            problems.append(
                f"[cameras.{key!r}] film_format {cam['film_format']!r} has no contact-sheet layout "
                f"(known: {', '.join(FRAMES_PER_STRIP)})."
            )
    for key, stock in profile.get("film_stocks", {}).items():
        if not stock.get("name"):
            problems.append(f"[film_stocks.{key!r}] has no name.")
    notice = str(profile.get("identity", {}).get("copyright") or "")
    for placeholder in dict.fromkeys(re.findall(r"\{[^{}]*\}", notice)):
        if placeholder != YEAR_PLACEHOLDER:
            problems.append(
                f"[identity] copyright: {placeholder} is not known. {YEAR_PLACEHOLDER} stands for the year of the frame."
            )
    parents = profile.get("keywords", {}).get("parents", {})
    if not isinstance(parents, dict):
        problems.append("[keywords.parents] must be a table.")
    else:
        for kind, parent in parents.items():
            if kind not in KEYWORD_PARENT_KINDS:
                problems.append(
                    f"[keywords.parents] {kind!r} is not one of {', '.join(KEYWORD_PARENT_KINDS)}."
                )
            elif not isinstance(parent, str):
                problems.append(f"[keywords.parents] {kind} must be text.")
    return problems


# ---------------------------------------------------------------------------
# Back-catalogue fill — the ONE command that writes to
# files Lightroom owns. Additive only: it writes a tag only where the file has none,
# adds keywords, removes only keywords listed as retired, never clears a tag, and rejects --force.
# Dry run by default; --write is explicit. Whatever it writes is re-read and checked
# against a snapshot taken before, so "never overwrites, never clears" is proven per file.
# ---------------------------------------------------------------------------

_FILL_LIST_TAGS = ("XMP-dc:Subject", "IPTC:Keywords", "XMP-lr:HierarchicalSubject")
_FILL_LENS_TAGS = {"EXIF:LensMake", "EXIF:LensModel", "XMP-aux:Lens", "EXIF:LensSerialNumber", "EXIF:FocalLength"}
_FILL_GPS_TAGS = {"EXIF:GPSLatitude", "EXIF:GPSLatitudeRef", "EXIF:GPSLongitude", "EXIF:GPSLongitudeRef"}


def _as_list(v: object) -> list[str]:
    return [] if v in (None, "") else ([str(x) for x in v] if isinstance(v, list) else [str(v)])


def fill_plan(
    record: FrameRecord, camera: dict, identity: dict, keywords: list[str], where_root: str,
    actual: dict, retired: list[str],
) -> tuple[dict[str, object], dict[str, list[str]], list[str]]:
    """(tags to add, keywords to remove, notes) for one file. Only what the file lacks is
    added; empty values (which would clear) and the WeightedFlatSubject clear are never
    part of a fill. The only thing removed is a keyword listed as retired."""
    tags = build_frame_tags(record, camera, identity, keywords, where_root)

    def has(name: str) -> bool:
        return actual.get(name) not in (None, "", [])

    gps_present = has("GPSLatitude") or has("GPSLongitude")
    copyright_present = has("Copyright") or has("Rights") or has("CopyrightNotice")
    add: dict[str, object] = {}
    notes: list[str] = []
    languages = [name.removeprefix("Rights-") for name in actual if name.startswith("Rights-")]
    if languages and not copyright_present:
        copyright_present = True
        if tags["XMP-dc:Rights"]:
            notes.append(f"copyright left as it is: the file has it in another language "
                         f"({', '.join(languages)}); the settings give {tags['XMP-dc:Rights']!r}")
    for tag, value in tags.items():
        if tag in _FILL_LIST_TAGS or value in ("", []) or tag == "XMP-lr:WeightedFlatSubject":
            continue
        if "LENS-FALLBACK" in record.flags and tag in _FILL_LENS_TAGS:
            continue  # the lens is a guess for this frame: never written
        if tag in _FILL_GPS_TAGS:
            if gps_present:
                continue
        elif tag in ("EXIF:Copyright", "XMP-dc:Rights"):
            if copyright_present:
                continue
        elif has(tag.split(":")[-1]):
            continue
        add[tag] = value
    if "LENS-FALLBACK" in record.flags:
        notes.append("no lens recorded for this frame; lens tags not written")
    if record.unknown_lens:
        notes.append(f"WARNING: unknown lens {record.unknown_lens!r}; lens tags not written")
    have_subject = _as_list(actual.get("Subject"))
    have_iptc = _as_list(actual.get("Keywords"))
    missing = [k for k in tags["XMP-dc:Subject"] if k not in have_subject]
    if missing:
        add["XMP-dc:Subject"] = missing
    missing_iptc = [k for k in tags["IPTC:Keywords"] if k not in have_iptc]
    if missing_iptc:
        add["IPTC:Keywords"] = missing_iptc
    have_h = _as_list(actual.get("HierarchicalSubject"))
    has_place = any(h.startswith(f"{where_root}|") for h in have_h)
    missing_h = [
        h for h in tags["XMP-lr:HierarchicalSubject"]
        if h not in have_h and not (has_place and h.startswith(f"{where_root}|"))
    ]
    if missing_h:
        add["XMP-lr:HierarchicalSubject"] = missing_h
    gone = set(retired) - set(keywords)
    remove = {
        "XMP-dc:Subject": [k for k in have_subject if k in gone],
        "IPTC:Keywords": [k for k in have_iptc if k in gone],
        "XMP-lr:HierarchicalSubject": [h for h in have_h if h.split("|")[-1] in gone],
    }
    return add, {t: v for t, v in remove.items() if v}, notes


def write_fill_argfile(path: Path, items: list[tuple[Path, dict, dict]], values_dir: Path) -> None:
    """Scalars are written with `-wm cg` (create only: an existing tag is never overwritten,
    even if the file changed since it was read); list tags are appended with `+<=`.
    Retired keywords are taken out one by one with `-<=`. No tag is ever cleared."""
    lines: list[str] = []
    n = 0

    def value_file(value: object) -> Path:
        nonlocal n
        n += 1
        vpath = values_dir / f"value-{n}.txt"
        vpath.write_text(str(value), encoding="utf-8")
        return vpath

    for scan_path, add, remove in items:
        if remove:
            for t, vs in remove.items():
                lines += [f"-{t}-<={value_file(v)}" for v in vs]
            lines += [str(scan_path), "-execute"]
        scalars = {t: v for t, v in add.items() if not isinstance(v, list)}
        lists = {t: v for t, v in add.items() if isinstance(v, list)}
        if scalars:
            lines += ["-wm", "cg"]
            lines += [f"-{t}<={value_file(v)}" for t, v in scalars.items()]
            lines += [str(scan_path), "-execute"]
        if lists:
            for t, vs in lists.items():
                lines += [f"-{t}+<={value_file(v)}" for v in vs]
            lines += [str(scan_path), "-execute"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def verify_fill(add: dict[str, object], remove: dict[str, list[str]], before: dict, after: dict) -> list[str]:
    """Nothing the file had may be changed or lost except the retired keywords; everything
    added must be there."""
    removed = {t.split(":")[-1]: set(v) for t, v in remove.items()}
    problems: list[str] = []
    list_keys = {"Subject", "Keywords", "HierarchicalSubject"}
    for k, v in before.items():
        if k == "SourceFile" or v in (None, "", []):
            continue
        a = after.get(k)
        if k in list_keys:
            lost = set(_as_list(v)) - set(_as_list(a)) - removed.get(k, set())
            if lost:
                problems.append(f"{k}: lost {sorted(lost)}")
        elif str(a) != str(v):
            problems.append(f"{k}: changed from {v!r} to {a!r}")
    for name, values in removed.items():
        left = values & set(_as_list(after.get(name)))
        if left:
            problems.append(f"{name}: not removed {sorted(left)}")
    for tag, value in add.items():
        name = tag.split(":")[-1]
        got = after.get(name)
        if isinstance(value, list):
            missing = set(value) - set(_as_list(got))
            if missing:
                problems.append(f"{name}: not added {sorted(missing)}")
        elif got in (None, ""):
            problems.append(f"{name}: not added")
    return problems


def fill_files(
    folder: Path, folder_roll: str, finals_only: bool = False
) -> tuple[dict[int, list[Path]], list[Path]]:
    """The roll folder's images by frame number, downloaded if they were placeholders."""
    by_frame: dict[int, list[Path]] = {}
    for p in sorted(folder.iterdir()):
        if not p.is_file() or p.name.startswith(".") or p.suffix.lower() not in SHEET_EXTENSIONS:
            continue
        if finals_only and (not is_final(p) or p.is_symlink()):
            continue
        file_roll, frame = parse_frame_ref(p.name)
        if file_roll == folder_roll:
            by_frame.setdefault(frame, []).append(p)
    all_files = [p for paths in by_frame.values() for p in paths]
    if not all_files:
        kind = "final" if finals_only else "image"
        raise FilmstampError(f"No {kind} files for R{folder_roll} found in {folder}.")
    materialize(all_files)
    return by_frame, all_files


# ---------------------------------------------------------------------------
# Fill, final files only — replaces camera data with the Exif Notes values, adds the film
# stock and filter keywords, the artist where the file names none, and a year missing from
# a copyright that is otherwise the one in the settings.
# Titles, captions, labels and ratings are never written, and no keyword is removed.
# A value the log does not have is left as it is in the file, except details of a lens or
# position that the log replaces: those are removed.
# ---------------------------------------------------------------------------

_CAMERA_TAGS = (
    "EXIF:DateTimeOriginal", "EXIF:CreateDate", "EXIF:OffsetTimeOriginal", "EXIF:SubSecTimeOriginal",
    "EXIF:Make", "EXIF:Model", "EXIF:SerialNumber", "EXIF:LensMake", "EXIF:LensModel", "XMP-aux:Lens",
    "EXIF:LensSerialNumber", "EXIF:FocalLength", "EXIF:FNumber", "EXIF:ExposureTime", "EXIF:ISO",
    "EXIF:GPSLatitude", "EXIF:GPSLatitudeRef", "EXIF:GPSLongitude", "EXIF:GPSLongitudeRef",
)
_EXIF_GROUPS = {"IFD0", "ExifIFD", "GPS"}
# Written by ExifTool itself, or a position inside the file: may differ after any write.
_REWRITTEN_RE = re.compile(r"XMPToolkit|IPTCDigest|Offsets?$|ThumbnailImage|PreviewImage")
# Mandatory tags ExifTool adds when it creates an EXIF, GPS or IPTC block. Allowed to
# appear, not to change.
_CREATED_WITH_BLOCK = {
    "EXIF:ExifVersion", "EXIF:ComponentsConfiguration", "EXIF:ColorSpace", "EXIF:GPSVersionID",
    "EXIF:XResolution", "EXIF:YResolution", "EXIF:ResolutionUnit", "EXIF:YCbCrPositioning",
    "IPTC:ApplicationRecordVersion", "IPTC:EnvelopeRecordVersion",
}
# The groups ExifTool reads a Content Credentials (C2PA) block into.
_CREDENTIAL_GROUPS = {"JUMBF", "CBOR", "JSON", "Jpeg2000"}

_LENS_NAME_TAGS = ("EXIF:LensModel", "XMP-aux:Lens", "XMP-exifEX:LensModel")
_POSITION_TAGS = ("EXIF:GPSLatitude", "EXIF:GPSLatitudeRef", "EXIF:GPSLongitude", "EXIF:GPSLongitudeRef",
                  "XMP-exif:GPSLatitude", "XMP-exif:GPSLongitude")
# True only of the lens or position they were written with.
_LENS_DETAIL_TAGS = (
    "EXIF:LensMake", "XMP-exifEX:LensMake", "EXIF:LensInfo", "XMP-aux:LensInfo", "XMP-exifEX:LensInfo",
    "XMP-aux:LensID", "XMP-aux:LensDistortInfo",
    "EXIF:LensSerialNumber", "XMP-aux:LensSerialNumber", "XMP-exifEX:LensSerialNumber",
    "EXIF:FocalLength", "XMP-exif:FocalLength",
    "EXIF:FocalLengthIn35mmFormat", "XMP-exif:FocalLengthIn35mmFormat",
    "EXIF:MaxApertureValue", "XMP-exif:MaxApertureValue",
)
_POSITION_DETAIL_TAGS = ("EXIF:GPSAltitude", "EXIF:GPSAltitudeRef", "XMP-exif:GPSAltitude", "XMP-exif:GPSAltitudeRef")


def _read_grouped(paths: list[Path], numeric: bool) -> dict[str, dict[str, object]]:
    """{file name: {"Group:Tag": value}}, with the EXIF directories named "EXIF". Decimal
    numbers stay text: a serial such as "12E5" or "1.50" must not be rewritten."""
    proc = subprocess.run(
        ["exiftool", "-charset", "iptc=UTF8", "-json", "-G1", "-a", *(["-n"] if numeric else []),
         "--System:all", "--File:all", "--Composite:all", "--ExifTool:all", *[str(p) for p in paths]],
        capture_output=True, text=True, check=True,
    )
    result = {}
    for record in json.loads(proc.stdout, parse_float=str):
        tags = {}
        for key, value in record.items():
            if key == "SourceFile":
                continue
            group, _, name = key.partition(":")
            tags[f"EXIF:{name}" if group in _EXIF_GROUPS else key] = value
        result[Path(record["SourceFile"]).name] = tags
    return result


def _same_value(tag: str, old: object, new: str) -> bool:
    def number(v: object) -> float | None:
        try:
            top, _, bottom = str(v).partition("/")
            return float(top) / float(bottom or 1)
        except (ValueError, ZeroDivisionError):
            return None

    if old is None:
        return False
    if tag.endswith("SerialNumber"):
        return str(old).strip() == new.strip()
    a, b = number(old), number(new)
    if a is not None and b is not None:
        if "GPS" in tag:  # degrees: a relative tolerance would hide a hundred metres
            return math.isclose(a, b, rel_tol=0, abs_tol=1e-6)
        return math.isclose(a, b, rel_tol=1e-4)
    return str(old).strip() == new.strip()


def credential_tags(tags: dict[str, object]) -> set[str]:
    """The tags of the file's Content Credentials block; empty when it has none."""
    found = {t for t in tags if t.partition(":")[0] in _CREDENTIAL_GROUPS}
    return found if any(t.startswith("JUMBF:") for t in found) else set()


def replacement_tags(record: FrameRecord, camera: dict, present: dict) -> dict[str, str]:
    """The camera data the log has for this frame. A second copy of a value (XMP, IPTC) is
    included only when the file already carries it, so that no copy keeps the old one."""
    built = build_frame_tags(record, camera, {}, [])
    tags = {t: str(built[t]) for t in _CAMERA_TAGS if built[t] not in ("", None)}
    if "LENS-FALLBACK" in record.flags or record.unknown_lens:
        tags = {t: v for t, v in tags.items() if t not in _FILL_LENS_TAGS}
    # EXIF holds degrees without a sign; the reference tag says which half of the globe.
    for tag in ("EXIF:GPSLatitude", "EXIF:GPSLongitude"):
        if tag in tags:
            tags[tag] = tags[tag].lstrip("-")
    # The log has whole seconds: the same moment keeps the fraction the file has.
    if str(present.get("EXIF:DateTimeOriginal")) == tags.get("EXIF:DateTimeOriginal"):
        fraction = present.get("EXIF:SubSecTimeOriginal")
        if fraction is not None:
            tags["EXIF:SubSecTimeOriginal"] = str(fraction)

    stamp = tags.get("EXIF:DateTimeOriginal", "")
    offset = tags.get("EXIF:OffsetTimeOriginal", "")
    subsec = tags.get("EXIF:SubSecTimeOriginal", "")
    day, _, clock = stamp.partition(" ")
    full = stamp + (f".{subsec}" if subsec else "") + offset

    def signed(axis: str, negative: str) -> str:
        value = tags.get(f"EXIF:GPS{axis}", "")
        return f"-{value}" if value and tags.get(f"EXIF:GPS{axis}Ref") == negative else value

    copies = {
        "XMP-photoshop:DateCreated": full, "XMP-exif:DateTimeOriginal": full,
        "XMP-exif:DateTimeDigitized": full,
        "XMP-xmp:CreateDate": stamp,
        "IPTC:DateCreated": day, "IPTC:TimeCreated": clock + offset if clock else "",
        "IPTC:DigitalCreationDate": day, "IPTC:DigitalCreationTime": clock + offset if clock else "",
        "EXIF:OffsetTimeDigitized": offset, "EXIF:SubSecTimeDigitized": subsec,
        "XMP-tiff:Make": tags.get("EXIF:Make", ""), "XMP-tiff:Model": tags.get("EXIF:Model", ""),
        "XMP-aux:SerialNumber": tags.get("EXIF:SerialNumber", ""),
        "XMP-exifEX:SerialNumber": tags.get("EXIF:SerialNumber", ""),
        "XMP-exifEX:LensMake": tags.get("EXIF:LensMake", ""),
        "XMP-exifEX:LensModel": tags.get("EXIF:LensModel", ""),
        "XMP-exifEX:LensSerialNumber": tags.get("EXIF:LensSerialNumber", ""),
        "XMP-aux:LensSerialNumber": tags.get("EXIF:LensSerialNumber", ""),
        "EXIF:ApertureValue": tags.get("EXIF:FNumber", ""),
        "EXIF:ShutterSpeedValue": tags.get("EXIF:ExposureTime", ""),
        "XMP-exif:FNumber": tags.get("EXIF:FNumber", ""),
        "XMP-exif:ApertureValue": tags.get("EXIF:FNumber", ""),
        "XMP-exif:ExposureTime": tags.get("EXIF:ExposureTime", ""),
        "XMP-exif:ShutterSpeedValue": tags.get("EXIF:ExposureTime", ""),
        "XMP-exif:FocalLength": tags.get("EXIF:FocalLength", ""),
        **dict.fromkeys(
            ("XMP-exif:ISO", "XMP-exifEX:PhotographicSensitivity",
             "EXIF:ISOSpeed", "XMP-exifEX:ISOSpeed",
             "EXIF:RecommendedExposureIndex", "XMP-exifEX:RecommendedExposureIndex",
             "EXIF:StandardOutputSensitivity", "XMP-exifEX:StandardOutputSensitivity"),
            tags.get("EXIF:ISO", ""),
        ),
        "XMP-exif:GPSLatitude": signed("Latitude", "S"),
        "XMP-exif:GPSLongitude": signed("Longitude", "W"),
    }
    tags.update({t: v for t, v in copies.items() if v and t in present})
    return tags


def leftover_tags(tags: dict[str, str], present: dict) -> list[str]:
    """Details in the file of a lens or position that `tags` replaces with another one, and
    that `tags` has no value for. Empty when the log has no lens and no position."""
    def replaced(identity: tuple[str, ...]) -> bool:
        found = [t for t in identity if t in present]
        return not found or any(t in tags and not _same_value(t, present[t], tags[t]) for t in found)

    details: tuple[str, ...] = ()
    if "EXIF:LensModel" in tags and replaced(_LENS_NAME_TAGS):
        details += _LENS_DETAIL_TAGS
    if "EXIF:GPSLatitude" in tags and replaced(_POSITION_TAGS):
        details += _POSITION_DETAIL_TAGS
    return [t for t in details if t in present and t not in tags]


# Warnings about the log that matter for finished files too.
_FINALS_WARNINGS_RE = re.compile(
    r"not in \[filters\]|was on the lens|recorded time zone|in several time zones|timezone derived as"
)


def finals_keywords(profile: dict, camera: dict, stock: dict | None) -> list[str]:
    """The roll's film stock and default filter, as Stamp writes them; no other keywords."""
    only = {"emit_film_format": False, "emit_camera": False, "extra": []}
    filter_name = resolve_filter(profile.get("roll_defaults", {}).get("filter", ""), profile)
    return build_keywords(
        {**profile, "keywords": {**profile.get("keywords", {}), **only}}, camera, stock, filter_name
    )


def keyword_additions(keywords: list[str], present: dict) -> dict[str, list[str]]:
    """{list tag: entries to append} so that the file has every keyword, plain and under its
    path. A keyword the file has under any path gets no second one. A plain list the file
    lacks starts with the keywords of the other one: Lightroom reads one of the two."""
    names = [keyword_leaf(k) for k in keywords]
    subject, iptc = _as_list(present.get("XMP-dc:Subject")), _as_list(present.get("IPTC:Keywords"))
    wanted = {"XMP-dc:Subject": (subject, [] if subject else iptc), "IPTC:Keywords": (iptc, [] if iptc else subject)}
    flat = _as_list(present.get("XMP-lr:WeightedFlatSubject"))
    if flat:
        wanted["XMP-lr:WeightedFlatSubject"] = (flat, [])
    add = {
        tag: list(dict.fromkeys(other + [n for n in names if n not in have]))
        for tag, (have, other) in wanted.items() if set(names) - set(have)
    }
    placed = {keyword_leaf(h) for h in _as_list(present.get("XMP-lr:HierarchicalSubject"))}
    paths = [k for k in keyword_paths(keywords) if keyword_leaf(k) not in placed]
    if paths:
        add["XMP-lr:HierarchicalSubject"] = paths
    return add


def missing_artist(identity: dict, present: dict) -> dict[str, str]:
    """The artist tags to write; empty when the file names an artist anywhere."""
    artist = identity.get("artist")
    if not artist or any(str(present.get(t, "")).strip() for t in ("EXIF:Artist", "XMP-dc:Creator", "IPTC:By-line")):
        return {}
    return {"EXIF:Artist": artist, "XMP-dc:Creator": artist}


def missing_copyright_year(identity: dict, date_time_original: str, present: dict) -> tuple[dict[str, str], str]:
    """(copyright tags to write, why the copyright is left as it is). The file's copies get the
    year only when each of them is the setting's text, with or without it; no copy is created.
    With the notice in another language nothing is written: ExifTool would remove that entry."""
    notice = copyright_notice(identity, date_time_original)
    copies = {t: str(present[t]).strip() for t in ("EXIF:Copyright", "XMP-dc:Rights", "IPTC:CopyrightNotice")
              if str(present.get(t, "")).strip()}
    if not notice:
        return {}, ""
    other = next((v for v in copies.values() if v not in (notice, copyright_notice(identity, ""))), "")
    if other:
        return {}, f"{other!r}; the settings give {notice!r}"
    dated = {t: notice for t, v in copies.items() if v != notice}
    languages = [t.removeprefix("XMP-dc:Rights-") for t in present if t.startswith("XMP-dc:Rights-")]
    if dated and languages:
        return {}, f"the file also has it in another language ({', '.join(languages)}); the settings give {notice!r}"
    return dated, ""


def run_fill_finals(
    records: list[FrameRecord], camera: dict, identity: dict, keywords: list[str],
    all_files: list[Path], write: bool,
) -> int:
    """Shows old and new values per file; with `write`, writes them and checks that nothing
    else in the file changed. A new value of None removes the tag; a list is appended."""
    before = _read_grouped(all_files, numeric=True)
    shown = _read_grouped(all_files, numeric=False)
    items: list[tuple[Path, dict[str, str | list[str] | None]]] = []
    for r in records:
        for path in sorted(r.scan_paths):
            old = before[path.name]
            tags = replacement_tags(r, camera, old)
            changes = {t: v for t, v in tags.items() if not _same_value(t, old.get(t), v)}
            changes.update(dict.fromkeys(leftover_tags(tags, old)))
            changes.update(missing_artist(identity, old))
            dated, copyright_kept = missing_copyright_year(identity, r.date_time_original, old)
            changes.update(dated)
            changes.update(keyword_additions(with_frame_filter(r, keywords), old))
            if changes:
                items.append((path, changes))
            state = f"{len(changes)} value(s) would change" if changes else "already matches the log"
            print(f"{r.frame_number:>3}  {path.name}: {state}")
            for tag, value in changes.items():
                if isinstance(value, list):
                    print(f"       {tag}: add {', '.join(map(repr, value))}")
                    continue
                # GPS positions print in decimal degrees on both sides, so they compare by eye.
                source = old if tag in ("EXIF:GPSLatitude", "EXIF:GPSLongitude") else shown[path.name]
                print(f"       {tag}: {source.get(tag, '(none)')} → {'(removed)' if value is None else value}")
            kept = [label for label, tag in
                    (("lens", "EXIF:LensModel"), ("place", "EXIF:GPSLatitude"),
                     ("aperture", "EXIF:FNumber"), ("shutter", "EXIF:ExposureTime"))
                    if tag not in tags and tag in old and not (label == "lens" and r.unknown_lens)]
            if r.unknown_lens:
                print(f"       note: WARNING: unknown lens {r.unknown_lens!r}; lens tags not written")
            if copyright_kept:
                print(f"       copyright left as it is: {copyright_kept}")
            if kept:
                print(f"       kept as in the file, not in the log: {', '.join(kept)}")
    print(f"\n{len(items)} of {len(all_files)} final file(s) would change.")
    unknown_lenses = list(dict.fromkeys(r.unknown_lens for r in records if r.unknown_lens))
    for name in unknown_lenses:
        print(f'\nThe lens "{name}" is in the log but not in your settings. Add it with one of these:')
        print(f'  filmstamp add-lens "{name}" --same-as <settings key>   (another spelling of a lens you have)')
        print(f'  filmstamp add-lens "{name}" --model "<model>"          (a new lens)')
    if unknown_lenses:
        print("filmstamp lenses lists the settings keys.")
    if not items:
        print("\nThere is nothing to write.")
        return 0
    if not write:
        # ExifTool drops the block from a TIFF on any write; in a JPEG it stays.
        credentials = sum(p.suffix.lower() in (".tif", ".tiff") and bool(credential_tags(before[p.name]))
                          for p, _ in items)
        if credentials:
            print(f"Writing will remove the Content Credentials from {credentials} of them.")
        print("\nNothing was written. Re-run with --write to write these values.")
        return 0

    with tempfile.TemporaryDirectory(prefix="filmstamp-fill-") as tmp:
        lines = []
        for i, (path, changes) in enumerate(items):
            for j, (tag, value) in enumerate(changes.items()):
                if value is None:
                    lines.append(f"-{tag}=")
                    continue
                for k, entry in enumerate(value if isinstance(value, list) else [value]):
                    value_path = Path(tmp) / f"value-{i}-{j}-{k}.txt"
                    value_path.write_text(entry, encoding="utf-8")
                    lines.append(f"-{tag}{'+' if isinstance(value, list) else ''}<={value_path}")
            lines += [str(path), "-execute"]
        argfile = Path(tmp) / "args.txt"
        argfile.write_text("\n".join(lines) + "\n", encoding="utf-8")
        proc = subprocess.run(
            ["exiftool", "-charset", "iptc=UTF8", "-@", str(argfile), "-common_args", "-overwrite_original_in_place"],
            capture_output=True, text=True,
        )
    after = _read_grouped([p for p, _ in items], numeric=True)
    failed = False
    credentials = 0
    for path, changes in items:
        old, new = before[path.name], after[path.name]
        # Accepted only when the whole block is gone.
        dropped = credential_tags(old)
        if any(t.partition(":")[0] in _CREDENTIAL_GROUPS for t in new):
            dropped = set()
        credentials += bool(dropped)
        problems = [
            f"{t}: wrote {v}, the file has {new.get(t, 'nothing')}"
            for t, v in changes.items() if isinstance(v, str) and not _same_value(t, new.get(t), v)
        ]
        for t, v in changes.items():
            if isinstance(v, list):
                want, got = Counter(_as_list(old.get(t)) + v), Counter(_as_list(new.get(t)))
                if want != got:
                    problems.append(f"{t}: missing {sorted(want - got)}, not expected {sorted(got - want)}")
        problems += [f"{t}: not removed" for t, v in changes.items() if v is None and t in new]
        problems += [
            f"{t}: changed though it should not"
            for t in sorted(set(old) | set(new))
            if t not in changes and t not in dropped and old.get(t) != new.get(t) and not _REWRITTEN_RE.search(t)
            and not (t in _CREATED_WITH_BLOCK and t not in old)
        ]
        if problems:
            failed = True
            print(f"VERIFICATION FAILED {path.name}: {'; '.join(problems)}", file=sys.stderr)
    if proc.returncode != 0:
        failed = True
        print(f"ExifTool reported an error:\n{(proc.stdout + proc.stderr).strip()}", file=sys.stderr)
    note = f"Content Credentials were removed from {credentials} of them" if credentials else ""
    if failed:
        if note:
            print(f"\n{len(items)} final file(s) were to be changed; {note}.")
        return 1
    print(f"\nReplaced and verified in {len(items)} final file(s); {note + ', ' if note else ''}nothing else changed.")
    return 0


def resolve_manual_gear(
    camera_key: str, film_key: str, lens_key: str | None, profile: dict
) -> tuple[dict, dict, str, dict]:
    """(camera, film stock, lens key, lens) for a roll with no log. A fixed-lens camera has
    its own lens; otherwise the lens stays empty unless one is chosen."""
    _, camera = resolve_camera(camera_key, profile)
    stocks = profile.get("film_stocks", {})
    stock = next((v for k, v in stocks.items() if normalize_gear(k) == normalize_gear(film_key)), None)
    if stock is None:
        raise FilmstampError(f"Unknown film stock {film_key!r}. Known: {', '.join(stocks)}.")
    if lens_key is None and not camera.get("fixed_lens"):
        return camera, stock, "", {}
    key, lens, _ = resolve_lens(lens_key or "", camera, profile)
    return camera, stock, key, lens


def manual_records(by_frame: dict[int, list[Path]], lens_key: str, lens: dict) -> list[FrameRecord]:
    """Records that carry no date, exposure or place: nobody logged them."""
    return [
        FrameRecord(
            frame_number=number, scan_paths=paths, snap_path=None, date_time_original="",
            offset_time_original="", subsec_time_original="", lens_key=lens_key, lens=lens,
            fnumber=None, exposure_time="", iso=None, gps=None, caption=None, flags=[],
        )
        for number, paths in sorted(by_frame.items())
    ]


def run_fill(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="filmstamp fill",
        description="Add the stamped tags a finished roll's files lack. Never overwrites or clears a value; "
        "the only thing removed is a keyword listed as retired. Dry run unless --write.",
    )
    parser.add_argument("roll", help="roll shorthand like 'R49', or the roll export (.zip or its .json)")
    parser.add_argument("folder", type=Path, nargs="?", default=None)
    parser.add_argument("--profile", type=Path, default=default_profile_path())
    parser.add_argument("--write", action="store_true", help="really add the missing tags (default: report only)")
    parser.add_argument("--force", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--camera", help="for a roll with no roll export: camera name in the profile")
    parser.add_argument("--film", help="for a roll with no roll export: film stock name in the profile")
    parser.add_argument("--lens", help="for a roll with no roll export: the lens, if known")
    parser.add_argument("--finals", action="store_true",
                        help="work on the '-final' files only and replace their camera data with the "
                             "Exif Notes values; details of a replaced lens or place are removed; "
                             "film stock and filter keywords, a missing artist and a year missing "
                             "from the copyright are added; "
                             "scans are not touched")
    args = parser.parse_args(argv)
    if args.force:
        raise FilmstampError(
            "--force is rejected in fill mode: fill never overwrites or clears. "
            "Corrections to values already in the files are made in Lightroom."
        )

    profile = load_profile(args.profile)
    safety_root_raw = profile.get("safety_root")
    if not safety_root_raw:
        raise FilmstampError("Profile is missing required top-level 'safety_root'.")
    safety_root = Path(safety_root_raw).expanduser()
    manual = bool(args.camera or args.film or args.lens)
    if manual and not (args.camera and args.film):
        raise FilmstampError("Filling without a roll export needs both --camera and --film.")
    if manual and args.finals:
        raise FilmstampError("Final files are filled from an Exif Notes export, not by hand.")
    export_arg = str(args.roll)
    if manual and not ROLL_SHORTHAND_RE.match(export_arg):
        raise FilmstampError("With --camera and --film, give the roll as 'R13', not an export file.")
    export_path, folder = Path(export_arg), args.folder
    if ROLL_SHORTHAND_RE.match(export_arg):
        shorthand = export_arg.upper()
        downloads = profile.get("downloads_dir")
        if not downloads:
            raise FilmstampError("Profile is missing required top-level 'downloads_dir'.")
        if folder is None:
            folder = resolve_scan_folder_shorthand(shorthand, safety_root)
        if not manual:
            preferred = EXIF_NOTES if args.finals else film_log(profile)
            export_path = finished_roll_export(shorthand, folder, Path(downloads).expanduser(), preferred)
    elif folder is None:
        raise FilmstampError("A folder is required unless the first argument is a roll shorthand like 'R49'.")
    validate_scan_path(folder, safety_root)
    folder_match = SHEET_FOLDER_RE.match(folder.resolve().name)
    if not folder_match:
        raise FilmstampError(f"Folder name {folder.resolve().name!r} does not look like 'R<roll>-<lab number>'.")
    folder_roll = str(int(folder_match.group(1)))

    if manual:
        if has_roll_export(folder, folder_roll, profile):
            raise FilmstampError(
                f"R{folder_roll} has a roll export, so it is not filled by hand: run fill without "
                "--camera and --film."
            )
        camera, stock, lens_key, lens = resolve_manual_gear(args.camera, args.film, args.lens, profile)
    else:
        roll, _, tmpdir = load_export(export_path)
        try:
            if args.finals and not is_exif_notes(roll):
                raise FilmstampError(
                    f"{export_path.name} is not an Exif Notes export. Final files take Exif Notes values only."
                )
            roll_name = _require(roll, "name", "on the roll")
            export_roll = parse_roll_number(roll_name)
            if export_roll is None or str(int(export_roll)) != folder_roll:
                raise FilmstampError(
                    f"{export_path.name} is the export for {roll_name!r}, but this folder is R{folder_roll}. "
                    "Refusing to compare different rolls."
                )
            _, camera = roll_camera(roll, profile)
            stock, stock_warnings = roll_film_stock(roll, profile)
        except BaseException:
            if tmpdir is not None:
                tmpdir.cleanup()
            raise

    if args.finals:
        try:
            by_frame, all_files = fill_files(folder, folder_roll, finals_only=True)
            frame_numbers = {int(k) for k in roll.get("frames", {})}
            logged = {n: p for n, p in by_frame.items() if n in frame_numbers}
            records, warnings, _ = build_frame_records(roll, profile, camera, logged, None, None, fill=True)
            keywords = finals_keywords(profile, camera, stock)
        finally:
            if tmpdir is not None:
                tmpdir.cleanup()
        print(f"FILL FINAL FILES ({'WRITE' if args.write else 'dry run, nothing is written'}) — "
              f"{roll_name.strip()} — {folder.resolve().name}\n")
        unlogged = sorted(set(by_frame) - frame_numbers)
        if unlogged:
            print(f"NOTE: frame(s) {', '.join(map(str, unlogged))} not in the film log: left as they are.")
        for warning in stock_warnings + [w for w in warnings if _FINALS_WARNINGS_RE.search(w)]:
            print(f"NOTE: {warning}")
        return run_fill_finals(records, camera, profile.get("identity", {}), keywords, all_files, args.write)

    roll_defaults = profile.get("roll_defaults", {})
    filter_name = "" if manual else resolve_filter(roll_defaults.get("filter", ""), profile)
    keywords = build_keywords(profile, camera, stock, filter_name)
    identity = profile.get("identity", {})
    where_root = profile.get("where", {}).get("root", "~WHERE")
    retired = profile.get("keywords", {}).get("retired", [])

    if manual:
        by_frame, all_files = fill_files(folder, folder_roll)
        roll_name = f"R{folder_roll} {stock['name']}"
        records = manual_records(by_frame, lens_key, lens)
        lookup_notices = ["no roll export: date, exposure and place are left empty."]
        before = read_tags_for_verification(all_files)
    else:
        try:
            by_frame, all_files = fill_files(folder, folder_roll)
            frame_numbers = {int(k) for k in roll.get("frames", {})}
            logged = {n: p for n, p in by_frame.items() if n in frame_numbers}
            records, build_warnings, _ = build_frame_records(roll, profile, camera, logged, None, None, fill=True)
            lookup_notices = lookup_where(records, profile)
            lookup_notices += [w for w in build_warnings if "not in [filters]" in w or "was on the lens" in w]
            lookup_notices += stock_warnings if stock else []
            # A file the log has no frame for still belongs to this roll: it gets what holds
            # for every frame, and a lens only when the camera cannot take another one.
            unlogged = {n: p for n, p in by_frame.items() if n not in frame_numbers}
            if unlogged:
                lens_key, lens, _ = resolve_lens("", camera, profile) if camera.get("fixed_lens") else ("", {}, False)
                records = sorted(records + manual_records(unlogged, lens_key, lens), key=lambda r: r.frame_number)
                lookup_notices.append(
                    f"frame(s) {', '.join(map(str, sorted(unlogged)))} not in the film log: "
                    "date, exposure and place are left empty."
                )
            before = read_tags_for_verification(all_files)
        finally:
            if tmpdir is not None:
                tmpdir.cleanup()

    # Evidence that Save Metadata to Files has happened is required. A Title, or
    # Lightroom-written XMP, is the marker. Without it the roll is not in Lightroom
    # (use `filmstamp R## --write`) or step 1 was skipped; either way, stop.
    lr_marked = find_lightroom_files(folder, finals=True)
    has_title = any(before.get(p.name, {}).get("Title") for p in all_files)
    if not lr_marked and not has_title:
        raise FilmstampError(
            f"No file in {folder.name} carries Lightroom-written XMP or a Title, so there is no "
            "evidence that Save Metadata to Files was done (or that the roll is in Lightroom at all). "
            "If it is in Lightroom: select the roll -> Metadata -> Save Metadata to Files, then re-run. "
            "If it never was, use `filmstamp R## --write` instead."
        )

    items: list[tuple[Path, dict, dict]] = []
    print(f"FILL ({'WRITE' if args.write else 'dry run, nothing is written'}) — {roll_name.strip()} — "
          f"{camera.get('model', '?')} — {folder.resolve().name}")
    print(f"Evidence: {len(lr_marked)} file(s) with Lightroom XMP, "
          f"{sum(1 for p in all_files if before.get(p.name, {}).get('Title'))} with a Title.\n")
    for r in records:
        for path in sorted(r.scan_paths):
            add, remove, notes = fill_plan(r, camera, identity, keywords, where_root, before.get(path.name, {}), retired)
            if add or remove:
                items.append((path, add, remove))
            summary = ", ".join(sorted(t.split(":")[-1] for t in add)) or "nothing missing"
            old = sorted({k.split("|")[-1] for v in remove.values() for k in v})
            if old:
                summary += f"; REMOVE retired keyword {', '.join(map(repr, old))}"
            # Compared to the minute; a differing date is reported, never changed.
            in_file = str(before.get(path.name, {}).get("DateTimeOriginal") or "")[:16]
            logged_date = r.date_time_original[:16]
            if in_file and logged_date and in_file != logged_date:
                notes.append(f"date differs: file {in_file}, log {logged_date} (not changed)")
            print(f"{r.frame_number:>3}  {path.name}  [filter: {filter_label(r, keywords)}]: {summary}")
            for note in notes:
                print(f"       note: {note}")
    added_places = {
        level for _, add, _ in items for h in add.get("XMP-lr:HierarchicalSubject", [])
        if h.startswith(f"{where_root}|") for level in h.split("|")
    }
    for note in lookup_notices:
        place = re.match(r"Place '(.+)' is not in", note)
        if place is None or place.group(1) in added_places:
            print(f"NOTE: {note}")
    print(f"\n{len(items)} of {len(all_files)} file(s) would get additions.")
    if not items:
        print("\nNothing missing in these files, so there is nothing to write.")
        return 0
    if not args.write:
        print("\nNothing was written. Re-run with --write to add them.")
        return 0

    with tempfile.TemporaryDirectory(prefix="filmstamp-fill-") as tmp:
        argfile = Path(tmp) / "args.txt"
        write_fill_argfile(argfile, items, Path(tmp))
        proc = subprocess.run(
            ["exiftool", "-charset", "iptc=UTF8", "-@", str(argfile), "-common_args", "-overwrite_original_in_place"],
            capture_output=True, text=True,
        )
    after = read_tags_for_verification([p for p, _, _ in items])
    failed = False
    for path, add, remove in items:
        problems = verify_fill(add, remove, before.get(path.name, {}), after.get(path.name, {}))
        if problems:
            failed = True
            print(f"VERIFICATION FAILED {path.name}: {'; '.join(problems)}", file=sys.stderr)
    if proc.returncode != 0:
        failed = True
        print(f"ExifTool reported an error:\n{(proc.stdout + proc.stderr).strip()}", file=sys.stderr)
    if failed:
        return 1
    dropped = sum(1 for _, _, remove in items if remove)
    tail = f"retired keywords removed from {dropped}, nothing else removed" if dropped else "nothing removed"
    print(f"\nAdded and verified in {len(items)} file(s); no existing value was changed, {tail}.")
    return 0


def run_check_profile(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="filmstamp check-profile", description="Validate a roll-profile.toml.")
    parser.add_argument("path", type=Path, nargs="?", default=None)
    args = parser.parse_args(argv)
    path = args.path or default_profile_path()
    try:
        profile = load_profile(path)
    except tomllib.TOMLDecodeError as exc:
        print(f"TOML syntax error in {path.name}: {exc}", file=sys.stderr)
        return 1
    problems = validate_profile(profile)
    if problems:
        print(f"{len(problems)} problem(s) in {path.name}:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    print(
        f"Profile OK: {len(profile.get('cameras', {}))} camera(s), {len(profile.get('lenses', {}))} "
        f"lens entries, {len(profile.get('film_stocks', {}))} film stock(s)."
    )
    return 0


def run_lenses(argv: list[str]) -> int:
    """Print, as JSON, the lenses a frame with no recorded lens can be given."""
    parser = argparse.ArgumentParser(prog="filmstamp lenses", description="List the profile's lenses.")
    parser.add_argument("--profile", type=Path, default=default_profile_path())
    args = parser.parse_args(argv)
    profile = load_profile(args.profile)
    print(json.dumps([{"key": k, "model": v.get("model", k)} for k, v in concrete_lenses(profile).items()]))
    return 0


# ---------------------------------------------------------------------------
# First-run setup: create the settings file, then add gear as the logs name it.
# Additions are appended as text, so comments and existing entries stay as typed.
# ---------------------------------------------------------------------------

def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def system_timezone() -> str:
    target = os.path.realpath("/etc/localtime")
    return target.split("zoneinfo/", 1)[1] if "zoneinfo/" in target else "UTC"


def run_setup(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="filmstamp setup", description="Create your settings file.")
    parser.add_argument("--profile", type=Path, default=default_profile_path())
    parser.add_argument("--photos", required=True, help="the folder your scans live under")
    parser.add_argument("--downloads", required=True, help="where the roll exports arrive")
    parser.add_argument("--artist", required=True)
    parser.add_argument("--copyright", default="")
    args = parser.parse_args(argv)
    if args.profile.exists():
        raise FilmstampError(f"{args.profile} already exists; edit it in Settings.")
    text = (Path(__file__).resolve().parent / "templates" / "profile-starter.toml").read_text(encoding="utf-8")
    for name, value in (("SAFETY_ROOT", args.photos), ("DOWNLOADS", args.downloads),
                        ("TIMEZONE", system_timezone()), ("ARTIST", args.artist),
                        ("COPYRIGHT", args.copyright)):
        text = text.replace(f"@{name}@", _toml_string(value))
    tomllib.loads(text)
    args.profile.parent.mkdir(parents=True, exist_ok=True)
    args.profile.write_text(text, encoding="utf-8")
    print(f"Created {args.profile}")
    return 0


def _append_tables(path: Path, tables: list[tuple[str, str, dict[str, object]]]) -> None:
    """Append [group."key"] tables; the file is only replaced if the result is valid."""
    before = path.read_text(encoding="utf-8")
    text = before.rstrip("\n") + "\n"
    for group, key, values in tables:
        text += f"\n[{group}.{_toml_string(key)}]\n"
        for name, value in values.items():
            if value in (None, ""):
                continue
            if isinstance(value, bool):
                rendered = "true" if value else "false"
            elif isinstance(value, str):
                rendered = _toml_string(value)
            else:
                rendered = f"{value:g}"
            text += f"{name} = {rendered}\n"
    problems = set(validate_profile(tomllib.loads(text))) - set(validate_profile(tomllib.loads(before)))
    if problems:
        raise FilmstampError(" ".join(sorted(problems)))
    shutil.copy2(path, path.with_name(path.name + ".bak"))
    tmp = _temp_sibling(path)
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _lens_values(model: str, make: str, focal: float | None, serial: str) -> dict[str, object]:
    return {"make": make, "model": model, "focal_length_mm": focal, "lens_serial": serial}


def _existing(entries: dict, name: str) -> str | None:
    return next((k for k in entries if normalize_gear(k) == normalize_gear(name)), None)


def run_add_camera(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="filmstamp add-camera", description="Add a camera to your settings.")
    parser.add_argument("name", help="the camera name as the film log has it")
    parser.add_argument("--profile", type=Path, default=default_profile_path())
    parser.add_argument("--make", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--film-format", required=True, help=", ".join(FRAMES_PER_STRIP))
    parser.add_argument("--body-serial", default="")
    parser.add_argument("--fixed-lens", action="store_true", help="the lens cannot be changed")
    parser.add_argument("--lens-model", default="", help="its lens, or the one usually on it")
    parser.add_argument("--lens-make", default="")
    parser.add_argument("--focal-length", type=float, default=None)
    parser.add_argument("--lens-serial", default="")
    args = parser.parse_args(argv)
    profile = load_profile(args.profile)
    key = normalize_gear(args.name)
    if not key:
        raise FilmstampError("The camera name is empty.")
    if _existing(profile.get("cameras", {}), key):
        raise FilmstampError(f"Camera {args.name!r} is already in your settings.")
    if args.fixed_lens and not args.lens_model:
        raise FilmstampError("A fixed-lens camera needs its lens (--lens-model).")
    tables: list[tuple[str, str, dict[str, object]]] = []
    camera: dict[str, object] = {
        "make": args.make, "model": args.model, "film_format": args.film_format,
        "body_serial": args.body_serial,
    }
    if args.lens_model:
        lens_key = _existing(profile.get("lenses", {}), args.lens_model)
        if lens_key is None:
            lens_key = normalize_gear(args.lens_model)
            tables.append(("lenses", lens_key, _lens_values(
                args.lens_model, args.lens_make, args.focal_length, args.lens_serial)))
        camera["default_lens"] = lens_key
    if args.fixed_lens:
        camera["fixed_lens"] = True
    tables.append(("cameras", key, camera))
    _append_tables(args.profile, tables)
    print(f"Added camera {args.model} as {key!r}.")
    return 0


def run_add_lens(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="filmstamp add-lens", description="Add a lens to your settings.")
    parser.add_argument("name", help="the lens name as the film log has it")
    parser.add_argument("--profile", type=Path, default=default_profile_path())
    parser.add_argument("--same-as", default="", help="another spelling of a lens you already have")
    parser.add_argument("--model", default="")
    parser.add_argument("--make", default="")
    parser.add_argument("--focal-length", type=float, default=None)
    parser.add_argument("--lens-serial", default="")
    args = parser.parse_args(argv)
    lenses = load_profile(args.profile).get("lenses", {})
    key = normalize_gear(args.name)
    if not key:
        raise FilmstampError("The lens name is empty.")
    if _existing(lenses, key):
        raise FilmstampError(f"Lens {args.name!r} is already in your settings.")
    if args.same_as:
        target = _existing(lenses, args.same_as)
        if target is None:
            raise FilmstampError(f"There is no lens {args.same_as!r} to point to.")
        values: dict[str, object] = {"alias_of": target}
    elif args.model:
        values = _lens_values(args.model, args.make, args.focal_length, args.lens_serial)
    else:
        raise FilmstampError("Give the lens a --model, or say it is --same-as one you have.")
    _append_tables(args.profile, [("lenses", key, values)])
    print(f"Added lens {key!r}.")
    return 0


# ---------------------------------------------------------------------------
# Settings forms: read and change single entries. tomlkit keeps comments and layout.
# ---------------------------------------------------------------------------

_SETTINGS_TABLES = {"camera": "cameras", "lens": "lenses", "film": "film_stocks", "filter": "filters"}
_SETTINGS_FIELDS: dict[str, dict[str, type]] = {
    "camera": {"make": str, "model": str, "film_format": str, "body_serial": str, "default_lens": str,
               "fixed_lens": bool, "expected_frames": int, "keyword": str, "film_holder": str},
    "lens": {"make": str, "model": str, "focal_length_mm": float, "lens_serial": str, "alias_of": str},
    "film": {"name": str, "type": str},
    "filter": {"name": str},
}
# form field -> (table, or None for the top level, key)
_GENERAL_FIELDS = {
    "safety_root": (None, "safety_root"), "downloads_dir": (None, "downloads_dir"),
    "film_log": (None, "film_log"),
    "artist": ("identity", "artist"), "copyright": ("identity", "copyright"),
    "timezone": ("time", "timezone"),
}


def _as_text(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return f"{value:g}" if isinstance(value, float) else str(value)


def run_settings(argv: list[str]) -> int:
    """Print, as JSON, what the settings forms show. Every value is text."""
    parser = argparse.ArgumentParser(prog="filmstamp settings")
    parser.add_argument("--profile", type=Path, default=default_profile_path())
    args = parser.parse_args(argv)
    profile = load_profile(args.profile)
    general = {name: str((profile.get(table, {}) if table else profile).get(key, ""))
               for name, (table, key) in _GENERAL_FIELDS.items()}
    general["film_log"] = film_log(profile)
    result: dict = {"general": general}
    for section, table in _SETTINGS_TABLES.items():
        result[section] = [
            {"key": key, **{f: _as_text(entry[f]) for f in _SETTINGS_FIELDS[section] if f in entry}}
            for key, entry in profile.get(table, {}).items()
        ]
    print(json.dumps(result))
    return 0


def _typed(field_name: str, kind: type, raw: object) -> object:
    text = str(raw).strip()
    if kind is bool:
        return text.lower() == "true"
    if kind is str:
        return text
    try:
        number = float(text)
        if kind is int and number != int(number):
            raise ValueError
    except ValueError as exc:
        raise FilmstampError(f"{field_name.replace('_', ' ')} must be a number, not {text!r}.") from exc
    return int(number) if number == int(number) else number


def _save_settings(path: Path, before: str, document: object) -> None:
    """Replace the file only when the change brings no new problem; the old one is kept."""
    text = tomlkit.dumps(document)
    problems = set(validate_profile(tomllib.loads(text))) - set(validate_profile(tomllib.loads(before)))
    if problems:
        raise FilmstampError(" ".join(sorted(problems)))
    shutil.copy2(path, path.with_name(path.name + ".bak"))
    tmp = _temp_sibling(path)
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def settings_set(path: Path, section: str, key: str, values: dict) -> None:
    """Change or add one entry. An empty value removes the field."""
    load_profile(path)  # a clear message when there is no file
    before = path.read_text(encoding="utf-8")
    document = tomlkit.parse(before)
    known = _GENERAL_FIELDS if section == "general" else _SETTINGS_FIELDS[section]
    unknown = sorted(set(values) - set(known))
    if unknown:
        raise FilmstampError(f"Unknown setting(s): {', '.join(unknown)}.")
    if section == "general":
        for name, raw in values.items():
            table, field_name = _GENERAL_FIELDS[name]
            if table and table not in document:
                document[table] = tomlkit.table()
            (document[table] if table else document)[field_name] = str(raw).strip()
    else:
        name = _SETTINGS_TABLES[section]
        if name not in document:
            document[name] = tomlkit.table(True)
        entries = document[name]
        entry_key = key if key in entries else normalize_gear(key)
        if not entry_key:
            raise FilmstampError("Give the entry a name.")
        new = entry_key not in entries
        entry = tomlkit.inline_table() if new and section == "filter" else (tomlkit.table() if new else entries[entry_key])
        for field_name, raw in values.items():
            value = _typed(field_name, known[field_name], raw) if str(raw).strip() else ""
            if value == "" or (value is False and field_name not in entry):
                entry.pop(field_name, None)
            elif field_name not in entry or entry[field_name] != value:
                entry[field_name] = value
        if new:
            entries[entry_key] = entry
        if section in ("film", "filter") and not entry.get("name"):
            raise FilmstampError("A name is needed.")
    _save_settings(path, before, document)


def settings_remove(path: Path, section: str, key: str) -> None:
    profile = load_profile(path)
    table = _SETTINGS_TABLES[section]
    if key not in profile.get(table, {}):
        raise FilmstampError(f"There is no {section} {key!r}.")
    if section == "lens":
        users = [c.get("model", k) for k, c in profile.get("cameras", {}).items() if c.get("default_lens") == key]
        users += [k for k, v in profile.get("lenses", {}).items() if v.get("alias_of") == key]
        if users:
            raise FilmstampError(f"Lens {key!r} is still used by: {', '.join(users)}.")
    if section == "filter":
        name = profile["filters"][key].get("name")
        if name and profile.get("roll_defaults", {}).get("filter") == name:
            raise FilmstampError(f"{name!r} is the default filter in [roll_defaults].")
    before = path.read_text(encoding="utf-8")
    document = tomlkit.parse(before)
    del document[table][key]
    _save_settings(path, before, document)


def run_settings_set(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="filmstamp settings-set")
    parser.add_argument("section", choices=["general", *_SETTINGS_TABLES])
    parser.add_argument("key")
    parser.add_argument("values", help="a JSON object of field to text")
    parser.add_argument("--profile", type=Path, default=default_profile_path())
    args = parser.parse_args(argv)
    settings_set(args.profile, args.section, args.key, json.loads(args.values))
    print("Saved.")
    return 0


def run_settings_remove(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="filmstamp settings-remove")
    parser.add_argument("section", choices=list(_SETTINGS_TABLES))
    parser.add_argument("key")
    parser.add_argument("--profile", type=Path, default=default_profile_path())
    args = parser.parse_args(argv)
    settings_remove(args.profile, args.section, args.key)
    print("Removed.")
    return 0


def run_correct(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="filmstamp correct", description="Fix a typo in a roll export.")
    parser.add_argument("roll", help="roll shorthand like 'R49', or the roll export (.zip or its .json)")
    parser.add_argument("changes", nargs="+", metavar="FRAME:shutter|aperture=VALUE")
    parser.add_argument("--profile", type=Path, default=default_profile_path())
    args = parser.parse_args(argv)
    export_path = Path(args.roll)
    if ROLL_SHORTHAND_RE.match(args.roll):
        profile = load_profile(args.profile)
        downloads = profile.get("downloads_dir")
        if not downloads:
            raise FilmstampError("Profile is missing required top-level 'downloads_dir'.")
        export_path = resolve_export_shorthand(args.roll.upper(), Path(downloads).expanduser(), film_log(profile))
    for line in correct_export(export_path, args.changes):
        print(line)
    print(f"Saved in {export_path.name}; the original is kept as {export_path.name}.orig.")
    return 0


def run_gear(argv: list[str]) -> int:
    """Print, as JSON, the cameras and film stocks a roll with no export can be given."""
    parser = argparse.ArgumentParser(prog="filmstamp gear", description="List the profile's cameras and films.")
    parser.add_argument("--profile", type=Path, default=default_profile_path())
    args = parser.parse_args(argv)
    profile = load_profile(args.profile)
    print(json.dumps({
        "cameras": [{"key": k, "label": v.get("model", k), "fixed_lens": bool(v.get("fixed_lens"))}
                    for k, v in profile.get("cameras", {}).items()],
        "films": [{"key": k, "label": v.get("name", k)} for k, v in profile.get("film_stocks", {}).items()],
    }))
    return 0


def run_resolve(argv: list[str]) -> int:
    """Print, as JSON, which scan folder a roll shorthand resolves to and which export each
    command uses: "export" for stamping, "fill_export" and "sheet_export"."""
    parser = argparse.ArgumentParser(prog="filmstamp resolve", description="Resolve R## to its export and folder.")
    parser.add_argument("roll")
    parser.add_argument("--export", type=Path, default=None, help="an export given by path, counted in both_formats")
    parser.add_argument("--profile", type=Path, default=default_profile_path())
    args = parser.parse_args(argv)
    profile = load_profile(args.profile)
    shorthand = args.roll.upper()
    result: dict = {"roll": shorthand, "export": None, "fill_export": None, "sheet_export": None,
                    "both_formats": False, "scan_folder": None, "no_export": False, "errors": []}
    if not ROLL_SHORTHAND_RE.match(shorthand):
        result["errors"].append(f"{args.roll!r} is not a roll shorthand like 'R49'.")
    else:
        try:
            downloads = profile.get("downloads_dir")
            if not downloads:
                raise FilmstampError("Profile is missing 'downloads_dir'.")
            result["export"] = str(
                resolve_export_shorthand(shorthand, Path(downloads).expanduser(), film_log(profile)))
        except FilmstampError as exc:
            result["errors"].append(str(exc))
        try:
            root = profile.get("safety_root")
            if not root:
                raise FilmstampError("Profile is missing 'safety_root'.")
            result["scan_folder"] = str(resolve_scan_folder_shorthand(shorthand, Path(root).expanduser()))
        except FilmstampError as exc:
            result["errors"].append(str(exc))
        folder = Path(result["scan_folder"]) if result["scan_folder"] else None
        try:
            result["no_export"] = not has_roll_export(folder, shorthand[1:], profile)
        except FilmstampError as exc:
            result["errors"].append(str(exc))
        if profile.get("downloads_dir"):
            downloads_dir = Path(profile["downloads_dir"]).expanduser()
            result["both_formats"] = has_both_formats(shorthand, folder, downloads_dir, args.export)
            if folder is not None:
                for name, lookup in (
                    ("fill_export", lambda: finished_roll_export(shorthand, folder, downloads_dir, film_log(profile))),
                    ("sheet_export", lambda: find_roll_export(folder, shorthand[1:], profile)),
                ):
                    try:
                        found = lookup()
                    except FilmstampError:
                        continue  # none or several: the command itself says so
                    result[name] = str(found) if found else None
    print(json.dumps(result))
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    try:
        if argv and argv[0] == "sheet":
            return run_sheet(parse_sheet_args(argv[1:]))
        if argv and argv[0] == "positives":
            return run_positives(parse_positives_args(argv[1:]))
        if argv and argv[0] == "audit":
            return run_audit(argv[1:])
        if argv and argv[0] == "fill":
            return run_fill(argv[1:])
        if argv and argv[0] == "check-profile":
            return run_check_profile(argv[1:])
        if argv and argv[0] == "settings":
            return run_settings(argv[1:])
        if argv and argv[0] == "settings-set":
            return run_settings_set(argv[1:])
        if argv and argv[0] == "settings-remove":
            return run_settings_remove(argv[1:])
        if argv and argv[0] == "setup":
            return run_setup(argv[1:])
        if argv and argv[0] == "add-camera":
            return run_add_camera(argv[1:])
        if argv and argv[0] == "add-lens":
            return run_add_lens(argv[1:])
        if argv and argv[0] == "correct":
            return run_correct(argv[1:])
        if argv and argv[0] == "gear":
            return run_gear(argv[1:])
        if argv and argv[0] == "lenses":
            return run_lenses(argv[1:])
        if argv and argv[0] == "resolve":
            return run_resolve(argv[1:])
        return run(parse_args(argv))
    except FilmstampError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
