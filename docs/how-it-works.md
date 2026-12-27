# How it works

![The roll export from the film log (afilm or Exif Notes) and the TIFF scans go into filmstamp, which writes the film data into the scans and makes a contact sheet. The scans are then imported into Lightroom.](how-it-works.svg)

filmstamp reads the roll export, matches each logged frame to its scan files and writes the data into them with ExifTool. Camera and lens details, your name and the keyword tree come from your [settings file](../roll-profile.example.toml). It never opens the Lightroom catalog.

## The two exports

The file's contents tell which app it came from, not its name. Both are read from a zip or a bare `.json`.

| | afilm | Exif Notes |
| --- | --- | --- |
| Data | `data.json`, frames keyed by number | one `.json`, frames as a list |
| Film | from the roll name | from the roll name, else the recorded film stock |
| ISO | on the roll | on the roll, else on the film stock |
| Camera and lens | names | make, model, serial number |
| Time zone | not recorded | recorded per frame, if set |
| Filters | named in the note or the lens field | also in a filter list |

For roll `R64`, the export is `R64.zip` or `R64 Kodak Gold.zip` in the download folder. If there is one from each app, the **Film log** setting decides. Two from the same app stop the run.

A camera or lens that is not in your settings stops the run. So does a value that cannot be read, such as `1/12t`. `filmstamp correct` fixes it in the export and keeps the original as `.orig`.

## Matching scans to frames

The scans for `R64` are in one folder, `<scans folder>/<camera>/R64-<lab number>`. The last number in a file name is its frame number. All files with the same number, such as the scan and its `-positive.tif`, get the same data.

| Case | What happens |
| --- | --- |
| The last logged frames have no file yet | Warning. The files that are there are stamped |
| A logged frame is missing in the middle | Stop |
| A file has no logged frame, and every logged frame has a file | It is stamped as unlogged |
| A file has no logged frame, and a logged frame is missing | Stop |

`--offset` and `--map` set the numbering by hand.

An unlogged scan gets camera, lens, aperture, shutter speed and ISO from the logged frame before it, or else the one after. Its time is calculated from the frames on both sides, or copied from the nearest one at either end of the roll. It gets no place and no caption.

If a frame has no lens and the camera's lens can be changed, you pick one before writing.

## Time zones

The log's time is written as it is. The zone only sets the UTC offset, with daylight saving for that date. It is chosen in this order:

1. `--tz` on the command line.
2. The zone recorded with the frames.
3. The zone at the first GPS position of that day.
4. The zone in your settings.

You get a warning if the zone found from GPS differs from the one in your settings.

## What is written

| Data | Tags |
| --- | --- |
| Time | `DateTimeOriginal`, `CreateDate`, `OffsetTimeOriginal`, `SubSecTimeOriginal` |
| Camera | `Make`, `Model`, `SerialNumber` |
| Lens | `LensMake`, `LensModel`, `XMP-aux:Lens`, `LensSerialNumber`, `FocalLength` |
| Exposure | `FNumber`, `ExposureTime`, `ISO` with push or pull |
| Place | GPS latitude and longitude |
| Note | `IPTC:Caption-Abstract`, `XMP-dc:Description` |
| Keywords | `XMP-dc:Subject`, `IPTC:Keywords`, `XMP-lr:HierarchicalSubject` |
| You | `Artist`, `XMP-dc:Creator`, `Copyright`, `XMP-dc:Rights`, `XMP-xmpRights:Marked` |

Keywords are the film stock, film format, camera, filter, your extra words and, with a `[where]` table in your settings, the place. Keywords already in a file stay.

`{year}` in the copyright setting becomes the year of the frame's local date, so a December frame scanned in January keeps December's year. A frame without a date gets the notice without a year. A fixed year is written as it is, and Stamp's check warns when a frame is from another year.

The title, `XMP-dc:Title`, is never written.

## Safety

**Writing new scans**

- Nothing is written to a scan without `--write`. In the app, **Write** needs a passed check of the same inputs.
- Only files inside your scans folder are written.
- If any image in the roll folder carries Lightroom's metadata, the whole roll is refused. A roll without it may still be in your catalog.
- A file that already has a capture time is skipped, unless you use `--force`.
- `--force` replaces what is there, and clears a tag the log has no value for. It refuses if a file has a keyword filmstamp could not have written.
- Every written file is read back and compared.
- No backup copies of the scans are made. Back them up first, and pause cloud sync.

**Records**

- A check writes `R64.html` into the roll folder, to compare scans with phone snaps.
- A check never replaces the page of a real write. A later write keeps the old page under a new name.
- After a verified write, the export zip is copied beside the scans as `R64.afilm.zip` or `R64.exifnotes.zip`. It is never overwritten.

**Rolls already in Lightroom**

- Use **Fill**. It adds missing tags and keywords, and never overwrites or clears a value.
- It adds a copyright only if the file has none, neither in EXIF, XMP nor IPTC.
- The only thing it removes is a keyword you have listed as retired.
- It needs a title or Lightroom's metadata in the folder. In Lightroom, run **Save Metadata to Files** first.

## Finished files

Names ending in `-final` or `-final-<number>` are finished exports and belong to the frame named before that ending. Positives, Stamp, the contact sheet and audit ignore them.

Fill with **Final files only, use Exif Notes values** (`fill --finals`) works on these files only:

- It takes an Exif Notes export, not an afilm one.
- It replaces date and time, camera, lens, focal length, aperture, shutter speed, ISO and GPS, including the copies of these values in XMP and IPTC.
- It adds the film stock and filter keywords, from the same sources and settings as Stamp: the plain name and its path from `[keywords.parents]`. A keyword the file already has under another path gets no second path.
- It adds your name as artist, but only if the file has no artist, creator or by-line.
- With `{year}` in the copyright setting, it adds the year to a copyright that is otherwise exactly the text in your settings: `© Jane Doe` becomes `© 2025 Jane Doe` in every copy the file has. It creates no copy. If any copy has another year or text, all of them stay and the report says so.
- It never writes titles, captions, labels or ratings, and never removes a keyword. It adds no place keywords, so those keep the old place.
- A lens name that is not in your settings is reported, and the lens in the file stays. The report shows the command that adds it.
- When the log names another lens, details of the old one that the log does not have are removed: lens range, lens ID, maker, serial number, focal length, 35 mm focal length and maximum aperture. When it has another position, the old altitude is removed. The check before writing lists each removal with the old value.
- Any other value the log does not have, and every frame without a log entry, stays as it is.
- After writing, it checks that the new values are in, the removed ones are gone and nothing else in the file changed.
- Content Credentials (C2PA) that Lightroom added on export are lost when a TIFF is written, because ExifTool drops them. The check and the result say from how many files. In a JPEG they stay, but no longer match the changed file.
