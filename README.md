# filmstamp

Writes the per-frame data from an afilm roll export into your scanned film TIFFs, and makes a contact sheet for the binder.

![Stamp: afilm export and scan folder resolved, dry run passed, keywords as full paths](docs/screenshot-check.png)

![Review: each scan next to its phone snap, with flags](docs/screenshot-review.png)

![Contact sheet](docs/screenshot-sheet.png)

![Positives: converted files ready to move into the roll folder](docs/screenshot-positives.png)

![Fill: dry run listing the tags an older roll is missing](docs/screenshot-fill.png)

![Fill without a log: camera and film chosen by hand](docs/screenshot-fill-manual.png)

## Why

afilm records aperture, shutter speed, time, GPS, lens and notes for every frame on the phone. The scans carry none of it. Lightroom only shows what is inside the files, so the data has to be matched to the scans and written into them before import. Doing that by hand is slow and easy to get wrong.

## What it does

- Reads the afilm export zip and maps frames to scan files by the `R49 001` number in the filename.
- Writes capture time, time zone, aperture, shutter, ISO, GPS, caption, lens, camera, serials, film stock and keywords as EXIF/XMP/IPTC with ExifTool.
- Derives the time zone per day from the GPS position.
- Looks up country, state and place from the GPS position offline and writes them as a `~WHERE|USA|Washington|Place` hierarchical keyword (City, State and Country are left to Lightroom, which fills them from the GPS). Spellings are set in the `[where]` section of `roll-profile.toml`.
- Runs a dry run first: a table plus an HTML page showing each scan next to the phone snap, so a shifted frame numbering is visible before anything is written.
- Reads every tag back after writing and fails if anything differs.
- Archives the afilm zip next to the scans.
- Makes a contact sheet PDF per roll.
- Reports which tags a roll already carries (`audit`), without writing.
- Fills tags into rolls that were stamped earlier (`fill`): it only adds what is absent, never overwrites or clears.
- Moves colour positives converted into a subfolder up into the roll folder (`positives`), named after their master scan.
- Writes film stock, filter and camera keywords as full keyword paths, so Lightroom puts them in your existing keyword tree instead of at the top level.

## Requirements

- macOS
- Python 3.11 or later
- [ExifTool](https://exiftool.org) (`brew install exiftool`)
- Xcode Command Line Tools, only to build the app

## Install

```bash
git clone <this repo> && cd filmstamp
python3 -m venv .venv      # Python 3.11 or newer
.venv/bin/pip install -r requirements.txt
mkdir -p ~/bin && ln -s "$PWD/filmstamp" ~/bin/filmstamp   # ~/bin must be on your PATH
```

![First run: four answers create the settings file](docs/screenshot-setup.png)

The first time you open the app it asks for your scans folder, the folder the afilm exports arrive in, and your name, and creates your settings file. When a log names a camera or lens it does not know, it shows a small form and adds it.

On the command line:

```bash
filmstamp setup --photos ~/Pictures/Film --downloads ~/Downloads --artist "Jane Doe"
filmstamp add-camera "Pentacon" --make "VEB Pentacon Dresden" --model "Pentacon Six TL" --film-format 6x6
```

`roll-profile.example.toml` shows every option.

It lives outside the repository, so it is never committed. Below, `roll-profile.toml` means this file. If you change the code and push, enable the private-word check with `git config core.hooksPath .githooks` and list the words never to publish in `~/.config/filmstamp/private-words.txt`.

## Use

```bash
filmstamp R49                   # dry run: table + R49.html, writes nothing to the scans
filmstamp R49 --write           # stamp, verify, archive the export
filmstamp sheet R49             # contact sheet R49.pdf
filmstamp audit R49             # what do the files already carry?
filmstamp fill R49              # dry run: which tags would be added to an already stamped roll
filmstamp fill R49 --write      # add the missing tags (additive only)
filmstamp positives R56         # dry run: converted files that would move into the roll folder
filmstamp positives R56 --write # move them as "<master name>-positive.tif"
filmstamp R49 --filter "red filter"   # record a filter for the whole roll
```

`R49` is looked up as the export zip in `downloads_dir` and the roll folder under `safety_root`. Full paths work too. Other options are listed by `filmstamp --help`.

A filter logged in a frame's afilm note, or in its lens field, becomes that frame's keyword and needs no `--filter`. A note "without filter" means none.

### Positives

A colour converter such as Filmomat SmartConvert saves its results in a subfolder of the roll folder. Stamping and the contact sheet only look at the roll folder itself, so `filmstamp positives` moves each converted file up and names it after its master scan, `<master name>-positive.tif`.

- Per frame the newest file wins. Older ones are reported and stay where they are.
- A frame that already has a `-positive.tif` is skipped. `--force` replaces it and leaves the old one in the subfolder.
- The subfolders `export` and `raw` are ignored.
- A problem, such as a frame with two master scans, prints a warning, exits with 1 and moves nothing.
- It is a dry run unless `--write` is given.

### Keywords in your tree

`[keywords]` in `roll-profile.toml` switches film stock, film format, camera and filter keywords on or off. A `[keywords.parents]` table gives each one a parent path:

```toml
[keywords]
emit_film_format = false

[keywords.parents]
film_stock = "~FILM|~Filmstock"
filter     = "~PHOTOGRAPHY|~Filter"
```

The keyword is then written as `~FILM|~Filmstock|Kodak Gold 200` in `XMP-lr:HierarchicalSubject`. `XMP-dc:Subject` and `IPTC:Keywords` keep the plain name. Filter names come from the `[filters]` table, spelled as in your catalog. A name that is not in the table stops the run. `filmstamp check-profile` validates all of it.

### Filling older rolls

`fill` adds what a finished roll's files lack. It only adds absent tags, only adds keywords, has no `--force`, and checks the evidence before it writes.

Scan filenames must contain the roll and the frame, for example `R49 001`, `R49-1` or `R49 (1)`.

A lens name that is not in the profile is a warning here: the other tags are still added. A camera with `fixed_lens = true` always gets its `default_lens`.

"Nothing missing" means every tag fill could give already has a value. It does not mean the value is right: a capture date that differs from the log is reported, never changed.

A typo in the log, such as a shutter speed of `1/12t`, stops the run. The app asks for the right value; on the command line use `filmstamp correct R49 1:shutter=1/125`. It is saved in the export, and the original is kept as `.orig`.

A file whose frame is not in the log gets the camera, film stock and your identity, and a lens only from a fixed-lens camera.

A roll with no afilm export can be filled from what you know:

```bash
filmstamp fill R13 --camera pentacon --film "ilford fp4"
```

Add `--lens biometar-80` if the lens is known; a fixed-lens camera has its own. It adds camera, lens, film stock and your identity, and never a date, exposure or place. It refuses when an export exists. The app shows the same choices on the Fill tab.

Do not run `--write` on a roll that is already in the Lightroom catalog.

## Safety

- The tool only writes below `safety_root`, compared by resolved path.
- Cloud placeholder files are downloaded first. A write is refused while any frame has no lens, or a download failed.
- `R49.html` is the roll's data record. A dry run never replaces the record of a real write.
- Pause cloud sync (Synology Drive, iCloud, Dropbox) before `--write`.

## Mac app

A SwiftUI front end for the same tool, with five tabs: Positives, Stamp, Contact sheet, Fill and Settings. The window opens on Stamp.

- **Stamp:** type a roll number or drop the zip. The check runs automatically, and Write only enables after a check passed for exactly those inputs.
- **Positives:** for colour rolls, shown before Stamp. Type a roll number or drop the roll folder and the dry run starts by itself. Move enables only after a dry run passed for exactly that folder and that "Replace existing -positive.tif" setting. Changing either disables it until the next check.
- **Contact sheet:** makes the PDF for a roll.
- **Fill:** adds missing tags to older rolls. The dry run starts by itself and Write waits for it.
- **Settings:** forms for your folders and name, cameras, lenses, film stocks and filters. **Advanced** edits and validates `roll-profile.toml` itself.

![Settings: a camera in its form](docs/screenshot-settings.png)

```bash
./app/build.sh    # builds and installs /Applications/Filmstamp.app
```

The app has no stamping logic. It runs the `filmstamp` launcher in this folder.

## Tests

```bash
.venv/bin/python -m pytest -q
```

The fixtures in `tests/fixtures` are small synthetic afilm exports with placeholder images. The tests read `tests/fixtures/roll-profile.toml`, a fixed profile, so changing your own `roll-profile.toml` never changes a test result.

## Status and next step

filmstamp currently reads roll exports from **afilm**. afilm has had no update since 2023 and may become a dead end, for example when it no longer installs on a new phone.

The path to investigate next is **[Exif Notes](https://github.com/tommi1hirvonen/ExifNotes)**, an open-source and actively maintained field log. Its data model already covers what afilm lacks: lens make and model, filters, film stock with process, and fixed-lens cameras.

It does not yet fit this workflow:

- A roll export contains no reference photos. They can only be exported for all rolls at once ([requested: #79](https://github.com/tommi1hirvonen/ExifNotes/issues/79)).
- Timestamps are stored to the minute, so burst logging can't be detected.
- Deleting a roll silently removes its reference photos.
- Teleconverter and per-frame time zone support are still pending upstream ([PR #73](https://github.com/tommi1hirvonen/ExifNotes/pull/73)).

Planned approach: add a second input parser alongside the afilm one. Stamping, verification, the review page and the contact sheet stay unchanged, and rolls logged in afilm remain supported.

## License

MIT, see [LICENSE](LICENSE).
