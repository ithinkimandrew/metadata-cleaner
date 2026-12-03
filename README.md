# Metadata Clearer

![Platform](https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-0078D6?logo=windows)
![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)

Removes hidden metadata, editing history and AI/generator traces from your files, right from the Windows Explorer right-click menu. Select some files, choose **Clear Metadata**, and a small progress window (in the style of [File Converter](https://github.com/Tichau/FileConverter)) cleans them all at once.

## Features

- Right-click menu for single files, multi-selections (no 15-item limit) and folders (recursive)
- Cleans files in parallel, all shown in one progress window
- Removes AI traces: Copilot/web-add-in parts, `customXml`, C2PA provenance, AI prompts stored in images, generator tags
- Removes editing history: authors, revision IDs (`rsid`, `xr:uid`), save history, local paths, app build info, ZIP timestamps
- Safe writes: each file is cleaned into a temp copy, validated, then swapped in atomically. If cleaning fails, the original is left untouched
- Strips `Zone.Identifier` and other NTFS alternate data streams
- Installs for your user only (`HKEY_CURRENT_USER`), so no admin rights are needed
- Light theme by default, with an optional dark theme

## Install

Requires Windows 10/11 and Python 3.10+ with Tkinter (the python.org installer includes it).

```bat
git clone https://github.com/ithinkimandrew/metadata-cleaner.git
cd metadata-cleaner
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
```

Then double-click `Install_Context_Menu.bat`. On Windows 11 the entries are under **Show more options** (<kbd>Shift</kbd>+<kbd>F10</kbd>).

To update, run `git pull` and reinstall the requirements. The menu points at this folder, so you don't need to install it again.

## Usage

- **Files:** select one or more files, right-click and choose **Clear Metadata**. If you add more files while the window is open, they join the same window.
- **Folders:** right-click a folder and choose **Clear Metadata (Folder)**. Its contents are cleaned recursively.
- **Main window:** run `Metadata_Clearer.bat` to pick files with **Add Files…** or **Add Folder…**.
- **Settings:** use the gear button in the window, run `Metadata_Clearer.bat --settings`, or right-click the desktop and choose **Metadata Clearer Settings…**. Settings are saved to `config.json` (git-ignored).
- **Auto-close:** if every file succeeds, the window closes after a short countdown. Click the "Closing in 3s… (click to keep open)" message to keep it open. The window always stays open after an error or a cancel.
- **Rows:** select a row to see the full path and details. Double-click it to show the file in Explorer.

| Setting | Default |
|---|---|
| Deep clean AI / generator traces | On |
| Remove Zone.Identifier and alternate data streams | On |
| Reset file timestamps to 2000-01-01 | Off |
| Keep a backup copy (`<file>.bak`) | Off |
| Close automatically after N seconds | On, 3 s |
| Parallel workers | 0 (auto) |
| Appearance | Light |

### Command line

| Command | Action |
|---|---|
| `app.py <files/folders…>` | Clean in the progress window |
| `app.py` | Open the main window |
| `app.py --cli <files/folders…>` | Clean without a window. Exit code is `0` on success, `1` if any file failed |
| `app.py --settings` | Open Settings |
| `app.py --install-context-menu` / `--uninstall-context-menu` | Add or remove the right-click menu |

Run these with `.venv\Scripts\python.exe`.

## What gets removed

| Type | Extensions | Removed |
|---|---|---|
| Word / PowerPoint | `docx` `docm` `dotx` `dotm` `pptx` `pptm` `ppsx` `ppsm` `potx` `potm` `vsdx` | Core/app/custom properties, thumbnails, `customXml`, web extensions (Copilot/add-ins), people/authors, rsids, revision and change-tracking info, printer settings, sensitivity-label metadata, embedded-image metadata, ZIP timestamps |
| Excel | `xlsx` `xlsm` `xltx` `xltm` `xlam` | All of the above, plus hidden XML: `calcChain`, revision logs, `xl/persons` (when not needed for threaded comments), `xr:uid`, `fileVersion`/`calcId`/`fileRecoveryPr`, `absPath`, custom properties, an unused `xl/metadata.xml`, XML comments and generator tags. Formulas, formatting and macros are kept |
| OpenDocument | `odt` `ods` `odp` `odg` `ott` `ots` `otp` | `meta.xml`, thumbnails, embedded-image metadata |
| Legacy Office | `doc` `xls` `ppt` `dot` `xlt` `pot` `pps` | Summary-information property streams |
| PDF | `pdf` | `/Info`, XMP, `/PieceInfo`, `/LastModified`, document `/ID`, C2PA attachments, annotation authors/dates |
| Images | `jpg` `jpeg` `png` `apng` `webp` `gif` `tif` `tiff` `bmp` | EXIF, XMP, IPTC, C2PA/JUMBF, text chunks (including AI prompts), comments. ICC profiles are kept |
| Audio / video | `mp3` `flac` `ogg` `opus` `m4a` `aac` `wav` `aiff` `wma` `mp4` `m4v` `mov` `wmv` `3gp` and more | Tags and embedded metadata |
| Markup | `xml` `svg` `html` `xhtml` `xaml` `rss` `atom` `plist` `gpx` `kml` | Document properties, XMP/RDF, comments, editor/generator/AI tags |
| Archives | `zip` | Entry timestamps, OS fingerprints, extra fields, comments |
| Any file | `*` | NTFS alternate data streams such as `Zone.Identifier` |

Some files are skipped and left untouched:

- encrypted or digitally signed files, such as signed PDFs
- damaged or truncated files
- ZIPs with unsupported compression or duplicate entry names

## Uninstall

Run `Uninstall_Context_Menu.bat`, which removes every registry key the installer created, then delete the folder.

## Contributing and license

Bug reports and pull requests are welcome on the [issue tracker](https://github.com/ithinkimandrew/metadata-cleaner/issues). If a file fails to clean, include its type and the error shown in the window, but don't attach files that contain personal data. The repository doesn't include a license file yet.
