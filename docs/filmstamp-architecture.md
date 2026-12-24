# filmstamp - Architecture Study & Implementation Spec

**Author:** filmstamp contributors
**Status:** Phase 1 implemented and in use. R48, R49, R50 stamped and verified.
**Date:** September 2026
**Audience:** implementing developer (or coding agent)

A pre-import metadata stamper. Reads a roll export from afilm or Exif Notes, writes per-frame EXIF/XMP
onto scanned TIFFs on disk, before those files are imported into Lightroom Classic.

---

## 1. Purpose

The analog workflow currently loses the per-frame layer. Negative Lab Pro metadata
presets handle camera, lens, film stock and ISO at **roll** level, applied once and
synced. What never reaches the catalog is the data that varies **frame to frame** -
capture time, aperture, shutter speed, GPS position, field notes, and lens when more
than one lens was used on a roll.

That data already exists, in the film log app on the phone (afilm or Exif Notes). It just never crosses to the Mac.

**This tool is not automating something already being done manually. It is delivering
something currently being lost.** That reframing sets the priority order:

| Priority | Field | Why |
|---|---|---|
| 1 | `DateTimeOriginal` | Real Capture Time. Fixes sort order, enables smart collections. |
| 2 | Caption + GPS | Notebook content and the Map module. Currently manual or skipped. |
| 3 | Exposure + gear | Useful for evaluating a lens (e.g. the MIR 38B). Not the reason to build. |
| 4 | Keywords | Automates Pass 1 of the Keyword Cookbook so it never gets skipped. |

---

## 2. Decisions

| # | Decision | Rationale |
|---|---|---|
| D1 | **The film log app is the system of record.** afilm or Exif Notes (§4.4). | afilm has a data model (rolls, frames, cameras, lenses) and a JSON export. The alternative considered - Analog Photography Assistant - has a free-text note buffer and a share sheet, and a parser against hand-typed prose breaks the first time a note is typed differently in the field. |
| D2 | **Metering is out of scope.** | Metering is done in separate Android software and produces nothing that enters this pipeline. The tool neither knows nor cares which app is used. |
| D3 | **Stamp files on disk, before Lightroom import.** | NLP's custom fields live in the Lightroom catalog as plug-in metadata and cannot be written from outside. Writing to the catalog SQLite directly is unsupported. Lightroom reads EXIF/XMP from a file at import time. |
| D4 | **Python 3 + ExifTool, CLI only.** | ExifTool is the wheel. No Lightroom plug-in (Lua), no app bundle, no notarization, no catalog access. ~400–600 lines, one file. |
| D5 | **B&W / DBW Linear Scans is the pilot branch.** | DBW exports a fresh positive TIFF and leaves the original untouched - a natural stamping target. NLP is out of the B&W loop, so no preset competes for the same EXIF fields. Colour is untouched in Phase 1. |
| D6 | **No custom Android app - deferred, not rejected.** | Rebuilding afilm's data model, gear database and film-stock list is weeks of work on an unfamiliar platform, plus a Play Console account, signing keys, and a permanent maintenance obligation. afilm has had no update since 2023, so its gaps are frozen and the case for a replacement will grow. Revisit once a month of real use has produced a concrete requirements list. |
| D7 | **No private XMP namespace.** | Lightroom displays only tags it already understands. An invented `XMP-custom:FilmStock` is invisible and therefore worthless. |

---

## 3. Pipeline

```
Epson V800 - linear scan, all auto-corrections off
        │
        ├── B&W    → DBW Linear Scans → positive TIFF ──┐
        │                                               │
        └── Colour → linear TIFF ───────────────────────┤
                                                        ▼
                                   ┌────────────────────────────────┐
    roll export (zip)       ──────►│          filmstamp             │
    roll-profile.toml       ──────►│  dry-run → R##.html → write    │
                                   └────────────────────────────────┘
                                                        │
                                                        ▼
                                   Lightroom Classic: File → Import (Add)
                                                        │
                                   Colour only → NLP convert + camera preset
                                                        ▼
                                   Cull · keyword pass 2 · develop · export
```

**Hard sequencing rules**

1. `filmstamp` runs on the Synology Drive local sync root -
   `~/Library/CloudStorage/SynologyDrive-Photos/<Camera>/R##-LabNr/` - **before**
   import. See §11 rule 2; the root is a profile value, not a constant.
2. It stamps **every TIFF belonging to a frame** - the source scan and, where it exists,
   the DBW conversion. Colour rolls have no converted file; NLP converts in Lightroom. The
   tool does not need to know which branch a roll took.
3. It never runs on a roll already in the Lightroom catalog. After import the catalog owns
   the metadata; *Metadata → Read Metadata from Files* is the only way to pick up file
   changes, and it replaces catalog-side values with whatever the file holds - destructive
   whenever the catalog holds something the file does not.
   **Out of scope for Phase 1, not permanently.** Retrofitting finished rolls is covered by
   the audit mode in `filmstamp-phase2.md`, which makes it safe by pushing catalog-side
   metadata into the files first (Save Metadata to Files), then writing only tags that are
   absent, then reading back. Those are different semantics from `--write` and must never
   be available in the same invocation.

---

## 4. Source format - afilm export (VERIFIED)

Transport: afilm → Quick Share → **NearDrop** on the Mac → `~/Downloads/`.

The export is a `.zip` named after the roll (`R55_GP3.zip`) containing:

```
R55_GP3.zip
├── data.json          ← the roll
├── 1.jpg              ← optional phone reference snap for frame 1
├── 2.jpg
├── …
└── 9.jpg              ← sparse: only frames that had a snap attached
```

### 4.1 `data.json` schema

```jsonc
{
  "name": "R55 GP3",                 // free text; roll number + stock token by convention
  "iso": 100,                        // int - box speed
  "pullPush": "0",                   // STRING, stops
  "cameraName": "Pentacon ",         // free text, unnormalised (note trailing space)
  "note": "",                        // roll-level free text
  "date": "2026-08-11T09:23:49.198", // roll created; NOT the first frame
  "frames": {
    "1": {                           // dict keyed by STRING frame number, 1-based
      "lensName": "",                // free text, may be empty
      "aperture": "f/11",            // string, "f/" prefix
      "shutterSpeed": "1/250",       // string
      "date": "2026-08-11T13:07:43.232",  // local time, NO timezone offset
      "exposureValue": 0.0,          // unpopulated in practice - ignore
      "note": "",                    // per-frame free text
      "location": {                  // may be null
        "latitude": 48.2,
        "longitude": -122.7
      }
    }
  }
}
```

### 4.2 What is NOT in the schema

These must come from `roll-profile.toml`, from a note convention, or be omitted:

| Missing | Source |
|---|---|
| **Film stock** | Only encoded in `name` - `"R55 GP3"`, `"R36 Ilford FP4 "`. May be **multi-word** and may carry a trailing space. Resolve by longest case-insensitive alias match against `[film_stocks]`, not by token split. |
| **Filter, teleconverter** | Neither has a field. Roll-level default in profile or `--filter`, plus independent closed-vocabulary matching on the note - see §5.3a. |
| **Film format** (6x6) | Camera entry in profile. |
| Focal length | Embedded in `lensName` text. Resolve via `[lenses]` alias table - do not regex it. |
| Scan method / equipment / holder | Profile. |
| Developed at / developer | Profile. |
| Artist / copyright | Profile. |

> **Note:** afilm has no field for a filter or a teleconverter. Either reaches Lightroom
> only via a roll-level default, `--filter`, or the closed-vocabulary note matching in
> §5.3a - where the two are matched as separate vocabularies, since a converter is not a
> filter.

### 4.3 Export archive - the phone is not a backup

The film log is the system of record (D1), and the only copy of a roll's per-frame data is on
one Android phone. A lost, damaged or replaced
phone takes every roll with it. The export zip is small and complete - `data.json` plus the
reference snaps - so keeping it costs almost nothing.

- **Where:** beside the roll's scans, in `<safety_root>/<Camera>/R##-LabNr/`, named
  `R##.afilm.zip` or `R##.exifnotes.zip`, after the format of the export. That tree is already synced to the NAS and backed up offsite, so the
  archive inherits the existing backup chain; nothing new to maintain. It sits next to
  `R##.html`, the record of what was stamped from it.
- **When:** after a verified `--write` (§11 rule 12), as an explicit step, not a side effect
  of a dry run. The copy is verified by comparing hashes, and an existing archive is never
  overwritten - a differing re-export is kept alongside as `R##.<format>.<timestamp>.zip`.
  This is a new write behaviour: it adds a zip to the roll folder, the first file the tool
  creates there other than `R##.html`, and rule 6 (never touch the contact sheet) is
  unaffected.
- **Behaviour as built:** runs only when `--write` finished with every file verified and the
  export is a `.zip` (a bare `.json` has no snaps and is not archived). The copy goes
  through a temp file and a SHA-256 comparison before it is renamed into place. An archive
  with identical content, under any `R##.<format>*.zip` name, is recognised and not duplicated.
- **Backlog: not worked.** The older rolls already on the phone are deliberately left out;
  the archive applies to rolls stamped from now on. `~/Downloads` is a landing zone, not an
  archive - it currently holds only R45–R61, and R50 has already gone.
- **Why not just keep them in Downloads:** it is not backed up, and it is the first folder
  to be cleaned out.

### 4.4 Exif Notes export

**Detection is by content, not by file name.** A `data.json` with a `frames` object is afilm.
A single top-level `.json` with a `frames` list is Exif Notes. Anything else stops the run.
Either format is read whatever the `film_log` setting says.

The zip holds `<roll name>.json` and pictures under their own names. Each frame's
`pictureFilename` is matched to its `count` in a temporary folder, as `<count>.jpg`. The roll is
then converted to the shape of an afilm `data.json`, so stamping, audit, fill, contact sheet and
review share one path. Sections 4.1, 4.2 and 5 describe afilm only.

| Exif Notes | Used as |
|---|---|
| `frames[].count` | frame number; one used twice stops the run |
| `camera`, `frames[].lens` (make, model, serial) | profile key first, then model; make is not compared; the serial number only decides between entries of one model. A camera with a built-in lens has no frame lens |
| `name`, `filmStock` | film stock from the roll name, else from the recorded stock; if they differ, the name wins with a warning |
| `iso`, else `filmStock.iso` | box speed; neither stops the run |
| `pushPull` | stops, fractions allowed (`+1 1/3`), calculated exactly |
| `aperture` | number without `f/` |
| `shutter` | `1/125`, or seconds as `4"` |
| `timeZoneId` | see §5.4 |
| `filters` | a filter found in `[filters]` settles the frame's filter; an unknown one, or an accessory, only gives a warning |
| `artist`, `copyright`, focal length | ignored; the profile is their source |

A missing aperture or shutter speed, and bulb, are unreadable values: they are asked for and
written into the export with `filmstamp correct`, in Exif Notes' own notation. The first original
is kept as `<name>.orig`.

**Which export.** A roll number finds `R##.zip` and `R##[ _.]*.zip` in `downloads_dir`. With
exports of both apps for one roll, `film_log` (`afilm`, the default, or `exifnotes`) decides.
Several exports of the chosen format stop the run and are listed. Stamp and `correct` read
`downloads_dir`. Audit and fill fall back to the copy kept beside the scans (§4.3) when Downloads
has none. The contact sheet looks at the kept copy first. With a kept copy of each format,
`film_log` decides.

A bare `.json` is read when given by path. It has no pictures and is not archived.

---

## 5. Data hygiene - findings across four real rolls

Corpus: **R55 GP3**, **R36 / R49 / R54 Ilford FP4**. Deliberately spanning a rushed
roadside roll and a fully planned session. Every finding below is from real data.

### 5.0 Corpus profile

The lens values below are **as they were in the original exports**, before the afilm rename
described in §5.5. They are kept verbatim because the test fixtures are those exports. A
re-export of the same rolls now yields `Biometar 2.8/80` and `Biometar 2.8/120   mm`.

| Roll | Frames | Snaps | Snap coverage | Lens values | Null GPS | Burst-logged | Notes |
|---|---|---|---|---|---|---|---|
| R55 GP3 | 13 | 8 | 1–7, 9 | `''`, `'Carl Zeiss '`, `'Mir-38B f3.5 65mm'` | 8, 11 | 2 | - |
| R36 FP4 | 13 | 9 | 1–3, 5–9, 13 | `'Carl Zeiss '` | 4, 6, 7, 11 | 4 | - |
| R49 FP4 | 13 | 6 | 1, 5, 8, 11–13 | `'Carl Zeiss '`, `'Carl Zeiss'` | 2, 3 | **7** | `"2x Teleconverter "` |
| R54 FP4 | 13 | 6 | 1–4, 9, 13 | `'Carl Zeiss '`, `'Mir-38B f3.5 65mm'` | 5, 6, 7 | **8** | - |

**The number of scanned files is authoritative.** The profile does carry an optional
`expected_frames` per camera (13 for the Pentacon Six TL, 8 for the Ikonta 521/2). It is a
**warning only**: a roll whose log length differs gets "Roll logs N frame(s), expected M", and
the review page marks the mismatch; nothing is refused or re-mapped because of it. Frame counts
vary legitimately (10 to 13 on 120 with the Pentacon Six, 22 to 25 on 220), so the figure is a
prompt to look, not a check. What decides the mapping is the relationship between the afilm
log and the scans on disk, which §6.2 rule 5 covers.

**Snap coverage is 46–69% and non-contiguous.** The reference snaps are a strong aid to
frame↔file verification but never a complete one. The contact-sheet PDF stays in the loop.

### 5.1 Parser requirements

| # | Finding | Evidence | Required behaviour |
|---|---|---|---|
| H1 | `lensName` empty string | R55 frame 1 | Shown provisionally as `default_lens` with `LENS-FALLBACK`; **a write refuses** until the lens is picked (`--lens`, or the dropdown in the app). A picked lens is flagged `LENS-CHOSEN`. Fixed-lens bodies are exempt. |
| H2 | Free-text lens names, unvalidated | all four rolls | Any `lensName` not present in `[lenses]` is a **hard stop** naming the exact string. Never guess. |
| H3 | **Whitespace variance in gear names** | R49, frames 1–6 vs 7–13 | Normalise before lookup: `strip()` → collapse internal whitespace → `casefold()`. **Caution:** on R49 the trailing space was the *only* thing distinguishing two genuinely different lenses (see H13), and normalising destroyed it. Normalisation is still correct - invisible whitespace must never carry meaning - but the fix belongs in afilm, by giving each lens a distinct name. |
| H4 | `cameraName` trailing whitespace | all four | Same normalisation. |
| H5 | Roll `name` trailing whitespace, multi-word stock | `"R36 Ilford FP4 "` | Longest case-insensitive alias match, not token split. |
| H6 | `location: null` | every roll, 2–4 frames each | Skip GPS tags. Do not crash, do not write zeros. |
| H7 | `exposureValue: 0.0` everywhere | 52/52 frames | Unpopulated. **Never mapped to any tag.** |
| H8 | `pullPush` is a string | all | `shot_at_iso = iso * 2 ** int(pullPush)`. |
| H9 | Roll spans multiple days | R36 over 3 days, R49 over 2 | Normal. Never assume a single shoot date. |
| H10 | **Note contains gear, not description** | R49 frame 1: `"2x Teleconverter "` | See §5.3. Write verbatim to Caption. **Never parse prose into exposure or focal-length tags.** |
| H11 | **Burst logging** - frames 2–3 s apart | R49 (7 frames), R54 (8 frames) | See §5.2. |
| H12 | **Roll crosses a timezone** | R49: Point Pelee & Niagara, Ontario - Eastern, not Pacific | See §5.4. A single global profile timezone is wrong. |
| H13 | **`lensName` carries only the lens *make*** | R36/R49/R54/R55 | afilm exports the make field; the model shown in the app (`Biometar 2.8/80`) never leaves the app. Both Biometars therefore read `"Carl Zeiss"`, distinguished only by an accidental trailing space. Resolved by typing a unique name per lens into afilm's make field - and the rename applies **retroactively** on re-export. See §5.5. |

**Design consequence:** free-text gear names mean the tool must *refuse to guess*. An
unresolved camera or lens alias is a dry-run failure with an actionable message naming the
exact string to add to the profile. One-time cost per new lens; zero risk of silently
stamping the wrong lens onto a negative.

### 5.2 Burst logging - what the timestamps actually mean

R49 frames 2–5 land at 08:05:35, 08:05:36, 08:05:39, 08:05:42. R54 frames 5–9 span nine
seconds. These are not four exposures in seven seconds on a Pentacon Six - they are
catch-up entries tapped in after the fact.

Three consequences, all of which need to be visible rather than corrected:

1. **`DateTimeOriginal` is the *logging* time, not the exposure time.** Ordering stays
   correct and monotonic - which is all Lightroom needs for Capture Time and smart
   collections - but the seconds are not exposure truth. Priority 1 in §1 still stands.
2. **Aperture and shutter on burst frames are inherited defaults.** afilm carries the
   previous frame's settings forward by design, so an inherited value is indistinguishable
   from a deliberate one. R49 frames 2–5 all read f/8 · 1/250 across visibly different
   scenes.
3. **GPS on burst frames is where the entry was typed**, not necessarily where the frame
   was exposed.

**Requirement:** the review page flags any frame whose gap to the previous frame is under
a configurable threshold (`burst_threshold_seconds`, default 15) with a `BURST` marker,
and the run summary reports the count. The tool writes the data as given. It does not
interpolate, adjust, or drop it.

### 5.3 Notes are freeform and sometimes describe gear

`"2x Teleconverter "` on R49 frame 1 names gear that changes both the effective focal
length and the effective aperture, and a note may name more than one such item (see §5.3a).
It would be a serious error to act on any of it automatically.

**Rules:**

- The note is written verbatim to Caption, trailing whitespace stripped. Nothing else.
- `EXIF:FocalLength` and `EXIF:FNumber` always carry the **nominal** values - the lens's
  focal length from the profile, and the aperture as logged.
- Structured extras, if ever wanted, go through an explicit opt-in note convention
  (`#tc:2x`) parsed only when the prefix is present. Plain prose is never interpreted.

### 5.3a Gear in notes - closed-vocabulary matching

> **Specified, not built.** The note matching below and the `[converters]` table do not exist in the code. Built (Oct 2026): a `[filters]` table of catalog-spelled names (`yellow filter`, `red filter`, `CPL filter`, from the Keyword Cookbook §3.2, ~PHOTOGRAPHY > ~Filter), and the roll-level `--filter` / `[roll_defaults] filter`, which accept only those exact names — an unknown name is a hard stop. Also built (Dec 2026): a `lensName` that matches a `[filters]` name (case and spacing ignored) is that frame's filter, not a lens: it is written as the frame's filter keyword and the lens counts as not recorded. The note is read first: a `[filters]` name in it is the frame's filter; "no filter" or "without filter" means none, whatever `lensName` or `--filter` says; a note saying nothing about filters leaves it to `lensName`. The dry runs list the filter per frame. The aliases and the "Yellow Filter"-style names in the examples below are superseded by the catalog spelling.

afilm has no field for a filter or a teleconverter, so both reach the export only inside a
note. Two independent kinds of gear, sometimes in the same note:

| Note | Frame | Contains |
|---|---|---|
| `"cpl"` | R50 frame 6 | a polarizer |
| `"2x Teleconverter "` | R49 frame 1 | a converter, no filter |
| `"2x Teleconverter yellow filter"` | R48 frame 6 | **both** - a 2× converter on the mount *and* a yellow filter on the front |

**A teleconverter is not a filter.** It sits between lens and body and multiplies focal
length; a filter sits in front of the lens and does not. They are separate vocabularies,
matched independently, and a single note may match both.

Each set is small and closed, so this is vocabulary matching against a known list, not prose
parsing, and it needs no change to field habits:

```toml
[filters]
cpl    = { name = "Circular Polarizer", aliases = ["cpl", "polarizer", "pol"] }
yellow = { name = "Yellow Filter",      aliases = ["yellow", "y2", "gelb"] }
red    = { name = "Red Filter",         aliases = ["red", "r25", "rot"] }

[converters]
tc2x = { name = "2x Teleconverter", aliases = ["2x teleconverter", "2x tc", "teleconverter"] }
```

Rules, identical for both tables:

- A case-insensitive word-boundary match emits `XMP-dc:Subject` = the canonical name, so
  both become searchable keywords in Lightroom. A note matching both emits both.
- The note still goes to Caption **verbatim and unaltered**. Matching adds keywords; it
  never rewrites the note.
- **No exposure or focal-length adjustment, ever.** Converters and filters cost light, and
  a converter multiplies focal length - but `FNumber`, `ExposureTime` and `FocalLength`
  keep the nominal values as logged and as configured. The tool records what happened; it
  does not reinterpret it. An "effective" figure written into EXIF would be a number no
  piece of equipment ever reported, and the tool performs no exposure arithmetic anywhere.
- Roll-level filters stay available through `[roll_defaults] filter` and `--filter NAME`,
  which win for the whole roll. Note matching is the per-frame case.
- An unrecognised word is simply not matched - no warning, no guess. New gear means one
  more line in the table.

### 5.4 Timezone - the one genuine architecture change

R49 was shot at 41.97 / −82.55 (Point Pelee, Ontario) and 43.08 / −79.08 (Niagara),
both **Eastern Time**. The `date` field is naked local phone time with no offset, so a
fixed `timezone = "America/Los_Angeles"` would stamp every frame on that roll **three
hours wrong**.

**Resolution strategy, in order:**

1. `--tz` on the command line wins outright.
2. Otherwise, a zone recorded with the frames (Exif Notes `timeZoneId`) is used. If one day has
   several, each frame keeps its own, with a warning.
3. Otherwise, derive the zone **per calendar day** from the first frame of that day that
   has GPS, using `timezonefinder` (offline, no network).
4. Otherwise fall back to `timezone` in the profile.
5. Compute the UTC offset with `zoneinfo` against each frame's own date so DST is correct,
   and write `EXIF:OffsetTimeOriginal`.
6. **Warn** whenever the derived zone differs from the profile default, naming the roll,
   the day and the zone. Never switch silently.

Per-day rather than per-frame resolution keeps road trips correct without thrashing on
frames that have no GPS.

### 5.5 Lens identity - resolved

afilm's `lensName` carries only the lens **make** field. The model shown in the app's Edit
Lens screen (`Biometar 2.8/80`) is never exported. Both Biometars therefore appeared as
`"Carl Zeiss"`, distinguishable only by an accidental trailing space on one of the two
entries - invisible, and destroyed by the H3 normalisation rule.

**Resolved in the app, not in code.** Each lens now carries a unique name in afilm's make
field: `Biometar 2.8/80` and `Biometar 2.8/120   mm`. The rename applied **retroactively**
to already-logged rolls on re-export, so no frame-range override mechanism is needed and
none was built.

Consequences worth keeping in mind:

- The exported string is a **lookup key only**. Make, model, focal length and serial all
  come from `[lenses]` in the profile. Lightroom shows `Zeiss Ikon` /
  `Biometar 80mm f/2.8 Zebra`, never the afilm text.
- Any new lens needs one alias line before its first roll can be stamped. An unmapped
  string is a hard stop naming the exact text to add.
- When a lens is renamed in afilm, re-export affected rolls and re-stamp with `--force` - **pre-import only**. A roll Lightroom has already written is refused (§11 rule 2); correct it in Lightroom.
- afilm has received no update since 2023, so this behaviour is frozen. There is no point
  waiting for the model field to be exported.

---

## 6. The frame ↔ file mapping problem

This is the only part of the design that can cause real damage. Notes get skipped when
there's no time to enter them; frames get fogged; the lab cuts irregularly; a scan gets
redone. Frame *n* in the JSON is **not** reliably file *n* on disk. A tool that assumes
it will stamp the wrong caption and the wrong GPS onto the wrong negative - worse than no
metadata, because it will be trusted.

### 6.1 The reference snaps solve most of it

The zip carries phone snaps named `<frame>.jpg` for frames that had one attached. Their own
EXIF `DateTime` sits within seconds of the JSON frame `date`, so they are a genuine
cross-check.

Coverage across the corpus is **46–69% and non-contiguous** (R49: frames 1, 5, 8, 11, 12,
13). So snaps materially reduce the mapping risk but never eliminate it. For uncovered
frames the backstop is the negative strip itself - note that `R##.pdf` is generated *after*
titling (see `filmstamp-phase2.md` §B.3a) and so does not exist at stamp time.

**Requirement: `--review` emits a self-contained `R##.html`** - named for the roll, beside
the `R##.pdf` contact sheet - one row per pairing:

| Scan thumbnail | Phone reference thumbnail | Frame # | Date/time + tz | Lens | f / shutter | GPS | Note | Flags |

**Both thumbnails are embedded as base64, side by side.** A `file://` link is not
acceptable - it means opening a window per frame, which means the check stops happening
after two rolls, which removes the only guard against stamping frame 7's data onto frame
8's negative.

Scan thumbnails are generated with **`sips`**, already present on macOS, so no imaging
dependency is added:

```bash
sips -Z 240 -s format jpeg <scan.tif> --out <tmp>/<frame>.jpg
```

Flags column carries `BURST`, `NO-GPS`, `LENS-FALLBACK`, `LENS-CHOSEN`, `TZ-DERIVED`. Where no snap
exists, that cell shows a placeholder.

The review **header** carries run-level provenance that does not belong in the rows: roll
name, resolved film stock, camera, frame count, the timezone resolved
for each calendar day and how (derived / profile / `--tz`), and any lens fallback applied.

### 6.2 Mapping rules

1. A frame maps to **every file whose parsed frame number matches** - not to one file.
   `Pentacon Six TL R50 001.tif` (the source scan) and
   `Pentacon Six TL R50 001-positive.tif` (the DBW conversion) are the same exposure and
   receive **identical metadata**. Multiple files per frame is the normal case, not an
   error.
   This has to be branch-agnostic: B&W through DBW produces a `-positive` file, colour
   through NLP does not, because NLP converts inside Lightroom. A filename filter that
   defaults to `*-positive.tif` would silently skip every colour roll.
   `--include GLOB` remains available as an optional manual filter, with **no default**.
2. Frame ordering: sort `*.tif` by the frame number parsed from the filename, pair against
   sorted JSON frame keys. Counts compare **frames to frames**, never files to frames.
3. `--offset N` shifts the whole pairing.
4. `--map map.toml` gives explicit per-frame overrides for irregular rolls:
   ```toml
   "Pentacon Six R55 004-positive.tif" = 5    # frame 4 never scanned
   ```
5. **Count mismatch handling depends on its shape:**
   - A **contiguous trailing shortfall** - files map to frames 1..n and the only unmatched
     frames are n+1..last - is a partially scanned roll. This is normal and common: scan
     seven frames today, the rest next week. Report it as a warning, stamp the files that
     are present, and note the unscanned frames in the review header. Frames without a
     file are simply skipped.
   - **Anything else** - a logged frame with no file that is not a trailing shortfall,
     alone or together with unlogged files - is a genuine misalignment and remains a hard error.
     Resolve with `--offset` or `--map`.
   - **Unlogged frames** - files that map to frame numbers the roll does not log, at the
     end or in the middle, while every logged frame has a file. Scans are numbered in
     shooting order, so the numbering is trusted. Warn, stamp the logged frames fully, and
     give each unlogged file a date + offset (interpolated by frame number between the
     neighbouring logged frames; nearest logged frame's date at either end) and the camera
     data (lens, aperture, shutter, ISO) of the earlier neighbour, else the later. Flagged
     `UNLOGGED` / `DATE-INTERPOLATED-a-b` / `DATE-FROM-n`. No GPS or caption is copied.
   - `--partial` is not needed; the shape of the mismatch decides.
6. The scans on disk are the fact; only the log-to-scan relationship in rule 5 decides the
   mapping. The per-camera `expected_frames` in the profile only adds a warning when the log's
   frame count differs (see §5.0); it never refuses or re-maps.

---

## 7. `roll-profile.toml`

One file for the whole kit, versioned in the repo. Camera and lens entries transcribed
from Section 8 of the Lightroom Workflow Cookbook, corrected where the cookbook is wrong
(see `filmstamp-phase2.md` Part D2), so there is a single source of truth for these values.

```toml
schema_version = 1
film_log = "afilm"                       # or "exifnotes": §4.4

[paths]
safety_root   = "~/Library/CloudStorage/SynologyDrive-Photos"
downloads_dir = "~/Downloads"            # where the roll exports land

[time]
timezone                = "America/Los_Angeles"  # fallback only
derive_timezone_from_gps = true                  # per calendar day; warns on mismatch
burst_threshold_seconds = 15                     # below this, flag BURST in review

[identity]
artist    = "Jane Doe"
copyright = "© 2026 Jane Doe"

[cameras."pentacon"]                     # key = normalised afilm cameraName
make         = "VEB Pentacon Dresden"
model        = "Pentacon Six TL"
film_format  = "6x6"
film_holder  = "Lomography 120 Film Mask"
body_serial  = "100001"
default_lens = "biometar-80"

[cameras."zeiss ikon ikonta"]            # verified across R8 and R34 - no trailing space
make         = "Zeiss Ikon"
model        = "Ikonta 521/2"
keyword      = "Zeiss Ikon Ikonta 521/2"      # optional: camera keyword, Lightroom's spelling; falls back to model
film_format  = "6x9"
film_holder  = "Lomography 120 Film Mask"
body_serial  = "IK0001"
default_lens = "tessar-105"
fixed_lens   = true                      # suppresses LENS-FALLBACK; lensName is always ""

[lenses."mir-38b f3.5 65mm"]             # key = normalised afilm lensName
alias_of = "mir-38b"

[lenses."biometar 2.8/80"]               # post-rename afilm value
alias_of = "biometar-80"

[lenses."biometar 2.8/120 mm"]           # post-rename; three spaces before "mm" in afilm
alias_of = "biometar-120"

[lenses.biometar-80]
make            = "Zeiss Ikon"
model           = "Biometar 80mm f/2.8 Zebra"
focal_length_mm = 80
lens_serial     = "300001"

[lenses.biometar-120]
make            = "Zeiss Ikon"
model           = "Biometar 120mm f/2.8 Zebra"
focal_length_mm = 120
lens_serial     = "300002"

[lenses.tessar-105]
make            = "Zeiss Ikon"
model           = "Tessar 105mm f/4.5"
focal_length_mm = 105
lens_serial     = "200001"

[lenses.mir-38b]
make            = "Arsenal"
model           = "MIR 38B 65mm f/3.5"
focal_length_mm = 65

# keys are matched case-insensitively against the roll `name`, longest alias first
[film_stocks."ilford fp4"]
name = "Ilford FP4 Plus"            # spelled as in Lightroom's ~FILM > ~Filmstock
type = "bw"

[film_stocks."ilford hp5"]
name = "Ilford HP5 Plus"
type = "bw"

[film_stocks."ilford xp2"]
name = "Ilford XP2 Super 400"
type = "bw"

[film_stocks.gp3]
name = "Shanghai GP3 100"
type = "bw"

[film_stocks."kodak gold"]
name = "Kodak Gold 200"
type = "colour"

[roll_defaults]                          # overridable per run via CLI
scan_method    = "Home Scan"
scan_equipment = "Epson V800"
developed_at   = ""
developer      = ""
filter         = ""                      # roll-level; wins over note matching

[filters]                                # catalog spelling; --filter accepts only these (aliases: not built, §5.3a)
yellow = { name = "yellow filter" }
red    = { name = "red filter" }
cpl    = { name = "CPL filter" }

[converters]                             # matched independently of [filters]
tc2x = { name = "2x Teleconverter", aliases = ["2x teleconverter", "2x tc", "teleconverter"] }

[keywords]
# roll-wide keywords emitted as XMP-dc:Subject - Keyword Cookbook Pass 1
emit_film_stock  = true
emit_film_format = true
emit_camera      = false                 # camera lives in ~CAMERA in Lightroom (one home per fact); never lens or ISO keywords
emit_filter      = true
extra = []                               # e.g. ["Winter", "Exterior"]
retired = ["Ilford FP4 Plus 125"]        # names filmstamp used to write; removed by a pre-import --force
```

---

## 8. Field mapping contract

| Source | Target tag(s) | Lightroom surface |
|---|---|---|
| `frames.N.date` + profile tz | `EXIF:DateTimeOriginal`, `EXIF:CreateDate`, `EXIF:OffsetTimeOriginal`, `EXIF:SubSecTimeOriginal` | Capture Time |
| camera → profile | `EXIF:Make`, `EXIF:Model` | Metadata panel |
| lens → profile | `EXIF:LensMake`, `EXIF:LensModel`, `XMP-aux:Lens` | Lens *(verify - see §13)* |
| lens → profile | `EXIF:FocalLength` | Focal Length |
| camera → profile | `EXIF:SerialNumber` (the Exif body serial, tag 0xA431 - ExifTool's name for it is `SerialNumber`, not `BodySerialNumber`) | Metadata panel; absent from the file when unset |
| lens → profile | `EXIF:LensSerialNumber` | Metadata panel; absent from the file when unset |
| `aperture` | `EXIF:FNumber` | Metadata panel |
| `shutterSpeed` | `EXIF:ExposureTime` | Metadata panel |
| `iso` + `pullPush` | `EXIF:ISO` | ISO |
| `location` | `EXIF:GPSLatitude` + `GPSLatitudeRef`, `EXIF:GPSLongitude` + `GPSLongitudeRef` | Map module |
| `frames.N.note` *(if non-empty)* | `IPTC:Caption-Abstract`, `XMP-dc:Description` | Caption |
| profile `[keywords]`, plus `[filters]` and `[converters]` matched in the note | `XMP-dc:Subject` (repeated) | Keyword List |
| profile `[identity]` | `EXIF:Artist`, `XMP-dc:Creator`, `EXIF:Copyright`, `XMP-dc:Rights` | Metadata panel |
| - | **`XMP-dc:Title` is NEVER written** | Title is earned, set by hand |

**Deliberately omitted**

- `exposureValue` - unpopulated in the source.
- `FocalLengthIn35mmFormat` - the 6×6 equivalence factor would mislead more than it helps.
- Roll/frame identifier - already carried by the filename and folder. No duplication.

### 8.1 Parsing rules

| Field | Rule | On failure |
|---|---|---|
| `aperture` | strip leading `f/` (added for Exif Notes, §4.4), parse float | hard stop, report the literal string |
| `shutterSpeed` | accept `1/250` (fraction), a decimal seconds value (`2.5`) or seconds with a quote (`4"`, `0.5"`); pass through to ExifTool, which handles rationals. A bare integer is rejected - it is ambiguous between `250` seconds and a truncated `1/250`. The error says how to write either | hard stop |
| `date` | `datetime.fromisoformat`, attach the zone resolved by §5.4, format `%Y:%m:%d %H:%M:%S`; offset computed per frame date so DST is correct | hard stop |
| **gear name normalisation** | `strip()` → collapse internal whitespace → `casefold()` **before** any `[cameras]` / `[lenses]` lookup. Required by H3. | - |
| GPS ref | `N` if lat ≥ 0 else `S`; `E` if lon ≥ 0 else `W` | - |
| film stock | case-insensitive match of `[film_stocks]` aliases against `name`, **longest alias wins** (`"ilford fp4"` before any `"fp4"`) | warn, omit stock keyword |
| roll number | regex `^R(\d+)` on `name` | warn only; used for the review header |
| note | `strip()`, write verbatim. Structured `#tag:value` prefixes only if explicitly enabled. | - |

---

## 9. CLI

```
filmstamp <R## | roll.zip | roll.json> [scan-folder] [options]

  R## shorthand      resolves both arguments: globs `<downloads_dir>/R##.zip` and `R##[ _.]*.zip`
                     and `<safety_root>/*/R##-*`. Zero or multiple matches on either
                     side is an error listing every candidate - never a guess
                     (exports of both apps: §4.4).
                     An explicit path always wins over resolution.

  --profile PATH     roll-profile.toml          (default: ./roll-profile.toml)
  --offset N         shift frame↔file pairing
  --map PATH         explicit per-file frame overrides
  --tz ZONE          IANA zone override, wins over GPS derivation and profile
  --filter NAME      roll-level filter override; only a name from [filters], spelled as in
                     the Lightroom catalog (yellow filter, red filter, CPL filter)
  --developed-at S   roll-level override
  --review           write R##.html and open it      (default: on)
  --no-review        suppress it; rejected together with --write
  --write            actually write tags             (default: OFF)
  --force            re-stamp files that already carry DateTimeOriginal
  --ext .tif         file extension filter           (default: .tif, .tiff)
  --include GLOB     optional filename filter within the folder. No default - every file
                     matching --ext is stamped, including both source and converted.
```

Dry run is the default and always prints the reconciliation table to stdout as well as
HTML. `--write` is the only path that touches a file - apart from the separate
`filmstamp fill R## [--write]` for rolls already in Lightroom (phase 2, Part C.8), which is
additive only and rejects `--force`.

---

## 10. ExifTool invocation

`brew install exiftool`. Drive it via one argfile per run - not one subprocess per frame.

```
-charset
iptc=UTF8
-@
args.txt
```

The write uses `-overwrite_original_in_place`: no `_original` backups are created (changed
Oct 2026 - the pilot phase is over; the offsite backup is the safety net).

Per-frame block in the argfile:

```
-EXIF:DateTimeOriginal=2026:08:11 13:07:43
-EXIF:CreateDate=2026:08:11 13:07:43
-EXIF:OffsetTimeOriginal=-07:00
-EXIF:Make=VEB Pentacon Dresden
-EXIF:Model=Pentacon Six TL
-EXIF:SerialNumber=100001
-EXIF:LensMake=Arsenal
-EXIF:LensModel=MIR 38B 65mm f/3.5
-XMP-aux:Lens=MIR 38B 65mm f/3.5
                                          # EXIF:LensSerialNumber omitted: the MIR has no serial
-EXIF:FocalLength=65
-EXIF:FNumber=11
-EXIF:ExposureTime=1/250
-EXIF:ISO=100
-EXIF:GPSLatitude=48.2
-EXIF:GPSLatitudeRef=N
-EXIF:GPSLongitude=-122.7
-EXIF:GPSLongitudeRef=W
-XMP-dc:Subject+=Shanghai GP3 100
-XMP-dc:Subject+=6x6
-XMP-dc:Subject+=Pentacon Six TL
-EXIF:Artist=Jane Doe
-EXIF:Copyright=© 2026 Jane Doe            # year from the frame's own date, not hardcoded
/path/to/Pentacon Six R55 001-positive.tif
-execute
```

Use `-json` on a verification pass to read the tags back and diff against intent.

**Open item - copyright year.** The spec above takes the year from the frame's own date. The
code and `roll-profile.toml` instead use a fixed `copyright = "© 2026 Jane Doe"`. A decision is
needed before 1 Jan 2027 (per-frame year, or update the profile); until then every roll
stamped in 2027 would carry 2026.

---

## 11. Safety rules - non-negotiable

1. Never opens or reads the Lightroom catalog.
2. Runs only under the Synology Drive local sync root for RAW files, which on this machine
   is `~/Library/CloudStorage/SynologyDrive-Photos/` - **not** `~/Pictures/`.
   Make the root a profile value (`safety_root`), not a constant. In `--write` mode, refuse
   anything already imported; the Phase 2 audit mode handles those under its own rules.
   **Enforced (Oct 2026):** `--write`, with or without `--force`, refuses the whole roll if
   any `.tif`/`.tiff`/`.jpg`/`.jpeg` in the roll folder carries Lightroom-written XMP - a
   Lightroom software agent in `XMP-xmpMM` history or `XMP-xmp:CreatorTool`, or any
   `XMP-crs` tag. `XMP-lr` tags are not a marker (filmstamp writes `XMP-lr:HierarchicalSubject`
   itself). One marked file refuses the roll; there is no override flag. The dry run shows the
   same refusal in the table and in `R##.html`, and the app's Write button stays disabled.
   Message: "This roll is in Lightroom. Make corrections there. The back catalogue is handled
   only by the audit/fill sequence." **Limit:** no marker is not proof the roll was
   never imported. Cloud placeholders are downloaded before the check.
   **The safety-root check must compare `Path.resolve()` output, not path strings.** That
   tree is symlinked and Synology-backed: string comparison can be defeated in both
   directions. Include a `..`-traversal guard.
3. **Pause Synology Drive before the first `--write` run.** `Photos/` is two-way
   synced to the NAS, which backs up to an offsite backup. A bad write
   replicates off-machine within seconds and offsite shortly after. There are no local
   `_original` backups any more, so the offsite backup is the only safety net.
4. Dry run by default. `--write` must be explicit.
5. ~~Keep ExifTool's `_original` backups during the pilot~~ - dropped Oct 2026; the tool
   writes with `-overwrite_original_in_place` and leaves no backup files.
6. Filter to `.tif`/`.tiff`. Never touch `R##.pdf` - the contact sheet stays untouched.
7. Idempotency guard: a file that already has `DateTimeOriginal` is skipped unless `--force`.
   `--force` is pre-import only (rule 2). It rewrites filmstamp's keywords cleanly: the file's
   `XMP-dc:Subject`, `IPTC:Keywords` and the `~WHERE` hierarchy are replaced by this run's
   values, so a retired stock name or an old place name disappears. A keyword filmstamp could
   not have written (not a stock, camera, format, filter or `[where]` name in the profile, and
   not on `[keywords] retired`) refuses the whole roll and names it; nothing is deleted. A
   first stamp without `--force` still only adds.
8. Count mismatch: a contiguous trailing shortfall or excess is a warning; any other shape
   is an error. See §6.2 rule 5.
9. Unresolved camera or lens alias = error, not a guess.
10. A Synology Drive cloud placeholder is downloaded (by reading it in full) before it is
    used. A file still not local afterwards is an error, before any write, naming the files.
11. The run's HTML output is named **`R##.html`** for the roll, not `review.html`. It sits
    beside the `R##.pdf` contact sheet in the roll folder and is the roll's permanent data
    record, not a scratch file: it must never claim "dry run" after a real write, and must
    not be silently overwritten. The page carries its state (`dry-run`, `written` or
    `failed`) in a `filmstamp-record` meta tag. A dry run replaces only a previous dry-run
    page; it never overwrites a record of a real write, and says so on stdout. A later write
    moves the old record aside as `R##.<timestamp>.html` - only after the new page has been
    written in full, so a failed write cannot leave the roll without a record. A roll with no
    parseable number is named for its scan folder, never a shared constant. Consequently it is **not** in `.gitignore` as a build
    artifact - it belongs to the archive, not the repo.
12. **`--write` always verifies.** A non-zero ExifTool exit does not skip verification:
    verify every candidate file anyway and report three groups - written and verified,
    written but failed verification, not written. The invariant is that nothing is left
    unverified, not that nothing is left unwritten.

---

## 12. Acceptance tests

**Unit**

- `f/5.6` → `5.6`; `f/11` → `11`; `f/x` → error.
- `1/250` passes through; `250` → error.
- `2026-08-11T13:07:43.232` + `America/Los_Angeles` → `2026:08:11 13:07:43`, offset `-07:00`.
- A January date in the same zone → offset `-08:00` (DST regression test).
- `location: null` → no GPS tags emitted, no exception.
- `lensName: ""` → provisional `default_lens`, warning recorded; `--write` refuses until `--lens` picks one.
- An unmapped `lensName` → hard stop naming the exact string.
- `"Biometar 2.8/120   mm"` (three internal spaces) and `"Biometar 2.8/120 mm"` resolve to
  the same alias - H3 whitespace-collapse regression.
- `"Biometar 2.8/80"` and `"Biometar 2.8/120   mm"` resolve to **different** lenses, with
  different `FocalLength` and `LensSerialNumber`.
- Ikonta roll: `cameraName` "Zeiss Ikon Ikonta", empty `lensName` on every frame, resolves
  to `tessar-105` via `default_lens` with **no** LENS-FALLBACK flag (`fixed_lens = true`).
- Serials: `body_serial` and `lens_serial` emit `EXIF:SerialNumber` and
  `EXIF:LensSerialNumber`; both tags are absent from the file when the profile has no value.
  "Absent" is achieved by writing an explicit clear, like every other tag in §8, so a
  `--force` re-stamp never leaves a stale value behind. Verification reads both back with
  the `EXIF:` group qualifier.
- `"R36 Ilford FP4 "` → `Ilford FP4 Plus`; `"R55 GP3"` → `Shanghai GP3 100`.
- `pullPush: "1"`, `iso: 100` → `EXIF:ISO=200`.
- Frames 2 s apart → both flagged `BURST`; neither timestamp altered.
> The filter/teleconverter tests below (through the `--filter` bullet) are **specified, not built** (see §5.3a).

- Note `"2x Teleconverter "` → keyword `2x Teleconverter`; Caption verbatim;
  `FocalLength` and `FNumber` **unchanged** from nominal.
- Note `"cpl"` → keyword `Circular Polarizer`; note text unaltered; no exposure change.
- Note `"2x Teleconverter yellow filter"` → **two** keywords, `2x Teleconverter` and
  `Yellow Filter`, from the separate `[converters]` and `[filters]` tables. Caption
  verbatim; `FNumber`, `ExposureTime` and `FocalLength` all unchanged.
- Note `"reddish light"` → **no** filter keyword (word-boundary match, not substring).
- `--filter "Red Filter"` applies roll-wide and wins over note matching; it does not
  suppress a `[converters]` match in the same note.
- GPS at 43.08 / −79.08 with profile tz Pacific → derives `America/Toronto`, emits a
  mismatch warning, writes `-04:00`.

**Integration - the four-roll corpus**

Run dry against all four fixtures before writing to anything.

1. **R55 GP3** - baseline. 13 rows; snaps on 1–7, 9; GPS blank on 8, 11; frame 1 lens
   falls back with a warning.
2. **R36 FP4** - uniform lens, 3-day roll, 4 null-GPS frames. Verify all three days resolve
   to `America/Phoenix` (Arizona - **no DST**, a second timezone regression case).
3. **R49 FP4** - the hard one. Post-rename export: frames 1–6 resolve to the Biometar 120,
   frames 7–13 to the 80, with the correct focal length and serial on each. 7 frames flagged
   `BURST`; timezone derives to Eastern with a mismatch warning; the teleconverter note
   reaches Caption without touching any exposure tag.
4. **R54 FP4** - mid-roll lens change. Two different lenses on one roll, each stamped
   correctly. This is the case NLP presets cannot express at all.
5. **R48 FP4** - under-logged roll: 13 scans, 10 logged frames. Warns, stamps 1–10, skips
   11–13. Four calendar days derive four different zones (Chicago, Detroit, Toronto,
   Toronto).
6. **R8 or R34** - Ikonta: `cameraName` "Zeiss Ikon Ikonta", empty `lensName` throughout,
   fixed-lens path, no LENS-FALLBACK flag.

Then, on one pilot roll only:

7. `--write`, then `exiftool -json` back and diff against intent - zero deltas.
8. Import into a **scratch** Lightroom catalog. Verify: Capture Time correct and sorted;
   Map pins land where expected; keywords present in the Keyword List; Title empty.
9. Only then run against the real catalog.

---

## 13. Open items to verify during implementation

| # | Question | Why it matters | Status |
|---|---|---|---|
| O1 | Does Lightroom Classic display `EXIF:LensModel` / `XMP-aux:Lens` on a **TIFF**? | If not, fold the lens into a keyword instead. | **Answered (Oct 2026): yes** - Lightroom Classic shows the stamped lens on TIFFs. No keyword fallback needed. |
| O2 | Does DBW Linear Scans preserve or strip EXIF on export? | If it strips, a `-positive.tif` produced *after* stamping loses its tags and needs a re-stamp. §6.2 rule 1 stamps both files, so the safe order is: convert in DBW first, then stamp. | **Partly answered (Oct 2026).** The pre-stamp `_original` backups of R49 show the linear source scan carries no Make, Model or capture time to begin with, and neither does the DBW positive - so nothing visible was stripped, and nothing proves DBW would keep tags on a stamped source. Moot in practice because the workflow is already convert first, then stamp. Re-check only if that order ever changes. |
| O3 | Is the `<frame>.jpg` naming in the zip always the frame key? | Mapping aid correctness. | **Yes, confirmed across all four rolls** |
| O4 | Does afilm's roll `name` convention hold across the archive? | Film-stock resolution depends on it. Fallback is `--film-stock` on the CLI. | Yes: 4/4 rolls follow `R## <stock>` |
| O5 | Accept `timezonefinder` as a dependency? | ~50 MB of boundary data, but offline and exact. Alternative is `--tz` per run, which puts the burden on the operator and will eventually be forgotten. **Recommendation: take the dependency**, with `--tz` as the override. | **Resolved - taken** |
| O6 | **What does afilm emit for a 1 s / 2 s / 30 s exposure?** | All corpus frames are 1/125 or 1/250, so the long-exposure string format is unknown. A bare `"1"` is currently rejected, which will hard-stop on the first long exposure. **Resolve by logging three throwaway frames in afilm at 1 s, 2 s and the slowest setting, then exporting.** Five minutes; removes a guess. | **Closed - not applicable (Oct 2026).** No long exposures are shot; the slowest shutter in 202 logged frames is 1/25. Nothing to test. The parser still refuses a bare integer rather than guess; seconds are typed as `4"`. |
| O7 | Exact afilm `cameraName` string for the Ikonta | Camera profile key. | **Resolved - `"Zeiss Ikon Ikonta"`**, verified on R8 and R34, no trailing space |
| O8 | Do the Biometar 80 and 120 have **distinct** entries in afilm's lens list? | Two entries exist, but afilm exports only the *make* field, so both read `"Carl Zeiss"`. | **Resolved** - unique names typed into the make field; rename applies retroactively on re-export. See §5.5. |
| O9 | Biometar 120 lens serial number | Completes the profile. Tag omitted until known. | **Resolved (Oct 2026): `300002`**, now in `roll-profile.toml`. Rolls stamped before this carry no serial on their Biometar 120 frames. |
| O10 | Are titles present in `XMP-dc:Title` on finished rolls, or only in the filename? | Decides how risky the Phase 2 back-catalogue retrofit is. | **Answered (Oct 2026): only in the filename.** Titled JPGs from R25 and R44 carry no `XMP-dc:Title` and no IPTC ObjectName (R44 carries a keyword hierarchy in `XMP-dc:Subject`, R25 only EXIF). Titles live in filenames and the catalog, so the audit's Save-Metadata-to-Files step is mandatory, and `--title-from-filename` (phase 2, C.5a) is a real win rather than a formality. |

---

## 14. Phasing

| Phase | Scope | State |
|---|---|---|
| **0 - spike** | Resolve O1–O2 by hand on two frames. | **Skipped as a spike.** O1 is answered and O2 partly answered in practice (see §13); nothing remains to settle unless the convert-then-stamp order changes. |
| **1 - core** | JSON + profile parse, mapping, R##.html, dry run, `--write` with mandatory verification. | **Done.** R48, R49, R50 stamped and verified. |
| **1b - hardening** | `R##.html` rename and overwrite protection; cloud-placeholder pre-flight; serials and the Ikonta profile. | **Done.** The earlier code-review findings are not in the repo and remain unaddressed. |
| **1c - repo** | Scrub fixture coordinates, `.gitignore`, attribution off, `git init`. | **Done.** Fixtures coarsened to 1 decimal, snaps replaced by placeholders. |
| **1d - export archive** | §4.3: copy the verified export beside the scans as `R##.afilm.zip`; older-roll backlog deliberately not worked. | **Done.** |
| **2 - contact sheet** | See `filmstamp-phase2.md` Part B. Replaces manual layout work - the sheets are currently laid out and titled by hand. | Specified |
| **3 - native macOS app** | See `filmstamp-phase2.md` Part F. SwiftUI wrapper on the same pattern as `trsextract` and `SDLTRS-Wrapper`: drag-and-drop, profile editor, structural write gate. Supersedes the earlier Automator suggestion. | 1–2 days |
| **4 - back-catalogue audit** | See `filmstamp-phase2.md` Part C. Highest risk, lowest urgency; safer behind the Phase 3 UI. | Audit built; `fill` built (C.8) but never run on a real roll - first run is a one-roll pilot |
| **5 - not now** | Custom Android app. See D6. | Deferred |

---

## 15. Repository layout

```
filmstamp/
├── filmstamp.py            # single-file CLI
├── roll-profile.toml       # cameras, lenses, film stocks, filters, paths
├── tests/
│   ├── fixtures/           # verified real exports - do not regenerate
│   │   ├── R55_GP3/        # baseline; empty lens, sparse snaps
│   │   ├── R36_Ilford_FP4/ # 3-day roll, Arizona (no DST), uniform lens
│   │   ├── R49_Ilford_FP4/ # whitespace variants, bursts, Eastern tz, gear note
│   │   └── R54_Ilford_FP4/ # mid-roll lens change at frame 11
│   └── test_parsing.py
├── templates/roll.html.j2  # renders R##.html
└── README.md
```

Dependencies: Python 3.11+ (`tomllib`, `zoneinfo` in stdlib), `jinja2` for the HTML page,
`timezonefinder` (see O5), and ExifTool on `PATH` (13.55 via Homebrew). `sips` for
thumbnails is part of macOS. Nothing else.

**Not committed:** `.venv/`, `*_original`, `__pycache__/`.
`R##.html` and `R##.pdf` are archive files that live in roll folders and never in the repo.
