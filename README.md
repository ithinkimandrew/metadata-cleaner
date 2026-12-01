<div align="center">

# 🧹 Metadata Clearer

**Strip hidden metadata, editing timelines and AI/generator traces from your files — straight from the Windows right-click menu.**

![Platform](https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-0078D6?logo=windows)
![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)
![UI](https://img.shields.io/badge/UI-Tkinter-informational)
![Admin](https://img.shields.io/badge/admin%20rights-not%20required-success)
[![Last commit](https://img.shields.io/github/last-commit/ithinkimandrew/metadata-cleaner)](https://github.com/ithinkimandrew/metadata-cleaner/commits/main)
[![Issues](https://img.shields.io/github/issues/ithinkimandrew/metadata-cleaner)](https://github.com/ithinkimandrew/metadata-cleaner/issues)

</div>

---

Select files in Explorer, right-click, choose **Clear Metadata**, and a small progress window cleans them all at once — inspired by [File Converter](https://github.com/Tichau/FileConverter).

## Contents

- [Features](#-features)
- [Installation](#-installation)
- [Usage](#-usage)
- [Settings](#%EF%B8%8F-settings)
- [Supported formats](#-supported-formats)
- [Command line](#-command-line)
- [How it works](#-how-it-works)
- [Project structure](#-project-structure)
- [Updating](#-updating)
- [Uninstall](#-uninstall)
- [Contributing](#-contributing)

## ✨ Features

- **Right-click integration**: works on files, multiple selections, and folders (recursive)
- **Batch & parallel**: any number of files, cleaned concurrently in one window
- **Deep AI-trace removal**: Copilot / web-extension parts, `customXml` stores, C2PA provenance, AI prompts in image chunks, generator tags
- **Editing-timeline removal**: authors, revision IDs (`rsid`, `xr:uid`), save history, local file paths, app build fingerprints, ZIP timestamps
- **Safe by design**: writes to a temp copy, validates it, then atomically replaces the original, so a failed clean never damages a file
- **Removes `Zone.Identifier`** and other NTFS alternate data streams
- **Light theme by default**, optional Dark theme, DPI-aware layout

## 📦 Installation

> [!NOTE]
> Requires **Windows 10/11** and **Python 3.10+ with Tkinter** (the python.org installer includes it).

```bat
git clone https://github.com/ithinkimandrew/metadata-cleaner.git
cd metadata-cleaner
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
```

Then double-click **`Install_Context_Menu.bat`** (or run `.venv\Scripts\python.exe app.py --install-context-menu`).

> [!TIP]
> The menu is installed for your account only (`HKEY_CURRENT_USER`), so there is **no admin/UAC prompt**.
> On Windows 11 it appears under **Show more options** (or press <kbd>Shift</kbd>+<kbd>F10</kbd>).

## 🚀 Usage

1. Select any number of files or folders in Explorer.
2. Right-click and choose **Clear Metadata** (or **Clear Metadata (Folder)**).
3. Watch the progress window. Each row shows its status and what was wiped, e.g. `core/app props, 18 rsids, XMP, ADS`.

**Progress window tips**

| Action | Result |
|---|---|
| Select a row | Shows the full path and details |
| Double-click a row | Reveals the file in Explorer |
| **Cancel** | Stops after in-flight files finish (nothing is left half-written) |
| Click **"Closing in 3s…"** | Keeps the window open |
| Right-click more files while open | They are added to the same window |

When every file succeeds, the window closes after a short countdown. It always stays open if any file failed.

You can also run **`Metadata_Clearer.bat`** to open the main window, with **Add Files… / Add Folder…** and Settings (⚙).

## ⚙️ Settings

Open from ⚙ in the window, with `Metadata_Clearer.bat --settings`, or by right-clicking the desktop and choosing **Metadata Clearer Settings…**.
Settings are saved locally to `config.json`, which is git-ignored.

| Setting | Default | Description |
|---|:---:|---|
| Deep clean AI / generator traces | ✅ | AI prompts, C2PA, Copilot markers, rsid timelines, XML comments |
| Remove Zone.Identifier & alternate data streams | ✅ | Removes the "downloaded from the internet" mark and hidden NTFS streams |
| Reset file timestamps | ❌ | Off keeps the original dates. On sets them to 2000-01-01 |
| Keep a backup copy | ❌ | Saves the untouched original as `<file>.bak` |
| Close automatically after *N* seconds | ✅ 3 s | Only when every file succeeded |
| Parallel workers | 0 (auto) | How many files are cleaned at once |
| Appearance | Light | Light or Dark |

## 📄 Supported formats

| Category | Extensions | What is removed |
|---|---|---|
| **Office (OOXML)** | `docx` `xlsx` `pptx` `docm` `xlsm` `pptm` `dotx` `xltx` `potx` `dotm` `xltm` `potm` `xlam` | core/app/custom properties, thumbnails, `customXml`, web extensions (Copilot/add-ins), printer settings, `calcChain`, revision logs, people/authors, rsids, `xr:uid`, `fileVersion`, `absPath`, comments metadata, embedded-image EXIF/C2PA, ZIP timestamps & OS fingerprints. Formatting, formulas and macros are kept. |
| **OpenDocument** | `odt` `ods` `odp` | `meta.xml`, thumbnails, embedded-image metadata |
| **Legacy Office** | `doc` `xls` `ppt` | Summary-information property streams |
| **PDF** | `pdf` | `/Info`, XMP, `/PieceInfo`, `/LastModified`, document `/ID`, C2PA attachments, annotation authors/dates |
| **Images** | `jpg` `png` `webp` `gif` `tif` `bmp` | EXIF, XMP, IPTC, C2PA/JUMBF, text chunks (incl. AI prompts), comments. ICC profiles are kept. |
| **Audio / video** | `mp3` `flac` `ogg` `opus` `m4a` `mp4` `mov` `wav` `wma` | Tags and embedded metadata |
| **Markup** | `xml` (incl. Excel 2003 SpreadsheetML) `svg` `html` `xaml` `rss` `atom` `plist` `gpx` `kml` | Document properties, XMP/RDF, comments, editor/generator/AI tags |
| **Archives** | `zip` | Entry timestamps, OS fingerprints, extra fields, comments |
| **Any file** | `*` | NTFS alternate data streams such as `Zone.Identifier` |

> [!IMPORTANT]
> Encrypted/password-protected and digitally signed files (e.g. signed PDFs) are **skipped**, because changing them would break the encryption or signature.

## 💻 Command line

```bat
.venv\Scripts\python.exe app.py --cli "C:\path\file.docx" "C:\path\folder"
```

| Command | Action |
|---|---|
| `app.py <files/folders…>` | Clean in the progress window. Simultaneous launches share one window |
| `app.py` | Open the main window |
| `app.py --cli <files/folders…>` | Clean without a window and print a summary. Exit code `0` = success, `1` = a file failed |
| `app.py --settings` | Open Settings |
| `app.py --install-context-menu` | Add the right-click menu |
| `app.py --uninstall-context-menu` | Remove the right-click menu |

## 🔧 How it works

<details>
<summary><b>Safe atomic writes</b></summary>

Every file is written to a temporary copy in the same folder, then checked: the archive and its XML must parse, a PDF must keep its page count, an image must reopen.
Only after that does `os.replace` swap the copy in. The temp file is always deleted, even on error.

</details>

<details>
<summary><b>Multi-select → one window</b></summary>

Explorer starts one `pythonw app.py "<file>"` process per selected file. Because the menu uses `MultiSelectModel=Player`, the usual 15-item limit does not apply.

- The first process listens on a loopback socket (`127.0.0.1:47831`)
- Every later process sends its path there and exits immediately
- Paths are debounced (about 200 ms) into one batch; new paths are accepted while it runs
- No lock or temp files are used

</details>

## 🗂 Project structure

```text
├── app.py                    # Entry point (GUI / CLI / install switches)
├── cleaner/                  # Cleaning engine
│   ├── engine.py             #   dispatch, parallel batching, ADS, timestamps
│   ├── base.py               #   options/results, atomic replace helpers
│   ├── office.py             #   OOXML / ODF / legacy OLE2
│   ├── pdf.py                #   PDF
│   └── media_and_other.py    #   images, audio/video, markup, ZIP
├── ui/                       # Tkinter progress + settings windows, theme
├── context_menu.py           # HKCU right-click menu (install/uninstall/status)
├── single_instance.py        # Loopback IPC so multi-select uses one window
├── config.py / pathutil.py   # Settings & path helpers
├── assets/                   # Icon (+ generator script)
└── *.bat                     # Install / uninstall / launch shortcuts
```

## 🔄 Updating

```bat
cd metadata-cleaner
git pull
.venv\Scripts\pip install -r requirements.txt
```

The right-click menu points at this folder, so there's no need to reinstall it after updating. Your `config.json` settings are git-ignored and are kept.

## 🗑 Uninstall

Run **`Uninstall_Context_Menu.bat`** (or `app.py --uninstall-context-menu`). Every registry key the installer created is removed. Then delete the folder.

## 🤝 Contributing

Bug reports and pull requests are welcome on the [issue tracker](https://github.com/ithinkimandrew/metadata-cleaner/issues).
If a file fails to clean, please include its type and the error shown in the progress window. **Don't attach files that contain personal data.**
