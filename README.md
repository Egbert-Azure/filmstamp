# filmstamp

You log your film shots on your phone with afilm or [Exif Notes](https://github.com/tommi1hirvonen/ExifNotes): aperture, shutter speed, time, place, lens. Your scans know none of it. filmstamp puts it into the scan files, so Lightroom sees it on import. It also makes a contact sheet for your binder.

It runs on a Mac, as an app or in the Terminal.

![A check before writing: files found, result shown, nothing written yet](docs/screenshot-check.png)

## Get it

You need macOS 14 or newer and two free tools:

```bash
brew install python exiftool
```

**Download:** take `Filmstamp-mac.zip` from the [latest release](https://github.com/Egbert-Azure/filmstamp/releases/latest), unzip it and double-click `setup.command`. macOS blocks it the first time: go to System Settings → Privacy & Security and press **Open Anyway**.

**Or build it yourself** (needs the Xcode Command Line Tools):

```bash
git clone https://github.com/Egbert-Azure/filmstamp.git && cd filmstamp
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./app/build.sh
```

## First start

The app asks for your scans folder, the folder where the exports arrive, and your name. That is all.

![First start](docs/screenshot-setup.png)

When a roll names a camera or lens it has not seen, it asks and remembers. Everything can be changed later under Settings.

![Settings](docs/screenshot-settings.png)

## Your film log

Both apps are read. filmstamp tells from the file which one it came from. Under Settings, **Film log: afilm / Exif Notes** sets the app's wording. If a roll has an export from each app, it also decides which one is used.

Give the roll a name that starts with its number, like `R64 Kodak Gold`. The film comes from that name. If the name has none, Exif Notes' film stock field is used. If the two disagree, the name wins and you get a warning.

For `R64`, filmstamp looks for `R64.zip` or `R64 Kodak Gold.zip`. Two exports from the same app for one roll stop the run, and both are listed.

## How you use it

Put the roll number in your file names and folder, like this:

```
Photos/Pentacon/R49-1234/Pentacon R49 001.tif
```

The frame can be written `R49 001`, `R49-1` or `R49 (1)`.

Then type `R49` in the app. It first shows what it would do. **Write** only lights up once that check has passed.

| Tab | What it does |
| --- | --- |
| **Positives** | Moves converted colour scans into the roll folder |
| **Stamp** | Writes the log into new scans and verifies every file |
| **Contact sheet** | Makes a PDF of the roll, 35mm up to 6x9 |
| **Fill** | Adds what is missing to rolls already in Lightroom |
| **Settings** | Your folders, cameras, lenses, films and filters |

![Review: each scan next to the phone snap](docs/screenshot-review.png)

![Contact sheet](docs/screenshot-sheet.png)

## Older rolls

Once a roll is in your Lightroom catalog, use **Fill**, not Stamp. Fill adds what is missing and never overwrites a value. The only thing it removes is a keyword you have listed as retired, such as an old film name. It also tells you when a date in a file differs from your log. If a file has its copyright in another language, Fill leaves the copyright as it is, in scans and in finished files.

**Finished files.** A file whose name ends in `-final` (or `-final-2`, `-final-3`) is a finished export of a frame, such as `Pentacon R49 007-final.tif`. All tabs except Fill leave these files alone. In Fill, tick **Final files only, use Exif Notes values** to replace the camera data in them with what Exif Notes logged: date and time, camera, lens, aperture, shutter speed, ISO and place. It also adds the film stock and filter as keywords, your name where the file has no artist, and the year if only that is missing from the copyright. It shows old and new values first. Titles, captions, labels and the keywords already there stay, scans are not touched, and a value the log does not have stays as it is. One exception: when the log names another lens or place, leftover details of the old one, such as its serial number or altitude, are removed. Writing to a TIFF also removes the Content Credentials Lightroom can add on export; Fill tells you how many files that affects. In the Terminal: `filmstamp fill R49 --finals`.

![Fill](docs/screenshot-fill.png)

No log for a roll? Pick camera and film yourself. Date, exposure and place stay empty, because nobody knows them.

![Fill without a log](docs/screenshot-fill-manual.png)

## Good to know

- filmstamp only writes inside your scans folder.
- Back up your scans first, and pause cloud sync while writing.
- A typo in the log, such as `1/12t`, stops the run. The app asks for the right value and keeps the original export.
- Bulb, or a missing shutter speed or aperture, is asked for in the same way.
- A shutter speed of `4"` means four seconds.
- A filter named in a frame's note becomes a keyword for that frame. So does a filter recorded in Exif Notes, if it is in your filter list.
- `{year}` in the copyright setting, as in `© {year} Jane Doe`, becomes the year each frame was taken. With a fixed year, the check warns when a frame is from another year.
- If a tab says it cannot read Downloads, allow it under System Settings → Privacy & Security → Files & Folders.

## Terminal

```bash
ln -s "$PWD/filmstamp" /usr/local/bin/filmstamp   # once, may need sudo

filmstamp R49                 # check only
filmstamp R49 --write         # write and verify
filmstamp sheet R49           # contact sheet
filmstamp audit R49           # what do the files carry?
filmstamp fill R49            # what would be added?
filmstamp positives R49       # what would be moved?
filmstamp check-profile       # check your settings
```

`fill` and `positives` also need `--write` to change anything. `filmstamp --help` lists the rest.

## Settings file

Your settings live in `~/.config/filmstamp/roll-profile.toml`, outside this folder. [roll-profile.example.toml](roll-profile.example.toml) shows every option, including where keywords go in your Lightroom keyword tree:

```toml
[keywords.parents]
film_stock = "~FILM|~Filmstock"
filter     = "~PHOTOGRAPHY|~Filter"
```

## Working on the code

```bash
.venv/bin/python -m pytest -q
git config core.hooksPath .githooks
```

The second line turns on a check that refuses to push your private words. List them in `~/.config/filmstamp/private-words.txt`. What the tool does in detail: [docs/how-it-works.md](docs/how-it-works.md).

## Getting a zip out of Exif Notes

The reference photos come along only in a zip of the whole roll. That export is not in a released Exif Notes yet: it is proposed there and waiting for review ([pull request #85](https://github.com/tommi1hirvonen/ExifNotes/pull/85)). filmstamp already reads it, so it is ready when a new version includes it. Until then, the [roll-zip-export branch of a fork](https://github.com/Egbert-Azure/ExifNotes/tree/roll-zip-export) has the export **JSON + photos (zip)**, if you build the app yourself.

A plain Exif Notes JSON export, without photos, works in the Terminal:

```bash
filmstamp "R64 Kodak Gold.json" "Photos/Pentacon/R64-1234"
```

## License

MIT, see [LICENSE](LICENSE).
