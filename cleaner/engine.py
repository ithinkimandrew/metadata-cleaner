"""Public engine: dispatch, batch processing, directory expansion."""

from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable, Iterable

from .base import (
    IS_WINDOWS,
    CleanOptions,
    CleanResult,
    SkipFile,
    ValidationError,
    _win_long_path,
    get_attributes,
    get_file_times,
    list_alternate_streams,
    make_writable,
    neutral_file_times,
    restore_attributes,
    set_file_times,
    strip_alternate_streams,
)
from .media_and_other import clean_audio, clean_image, clean_markup, clean_zip
from .office import ODF_EXTS, OLE_EXTS, OOXML_EXTS, clean_office
from .pdf import clean_pdf

Handler = Callable[[str, CleanOptions], list]

_HANDLERS: dict[str, tuple[str, Handler]] = {}


def _register(exts: Iterable[str], kind: str, handler: Handler) -> None:
    for e in exts:
        _HANDLERS[e] = (kind, handler)


_register(OOXML_EXTS, "office", clean_office)
_register(ODF_EXTS, "opendocument", clean_office)
_register(OLE_EXTS - {".msg", ".vsd", ".pub"}, "office-legacy", clean_office)
_register([".pdf"], "pdf", clean_pdf)
_register([".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".apng", ".webp", ".tif", ".tiff", ".gif", ".bmp"],
          "image", clean_image)
_register([".mp3", ".flac", ".ogg", ".oga", ".opus", ".m4a", ".m4b", ".mp4", ".m4v", ".mov", ".wav", ".wma",
           ".aac", ".aiff", ".aif", ".ape", ".wv", ".asf", ".wmv", ".3gp"], "media", clean_audio)
_register([".svg", ".html", ".htm", ".xhtml", ".xml", ".xaml", ".rss", ".atom", ".plist", ".gpx", ".kml"],
          "markup", clean_markup)
_register([".zip"], "archive", clean_zip)

#: Extensions with dedicated content cleaners. Any other file is still
#: accepted (NTFS streams and timestamps are handled).
SUPPORTED_EXTENSIONS: frozenset[str] = frozenset(_HANDLERS)

_TEMP_SUFFIX = ".mdclean.tmp"


def file_type_for(path: str) -> str:
    return _HANDLERS.get(os.path.splitext(path)[1].lower(), ("other", None))[0]


def _friendly_error(exc: BaseException) -> str:
    if isinstance(exc, PermissionError):
        return "Access denied or file is open in another program"
    if isinstance(exc, FileNotFoundError):
        return "File not found"
    if isinstance(exc, ValidationError):
        return f"Validation failed, original left untouched: {exc}"
    if isinstance(exc, MemoryError):
        return "File too large to process in memory"
    msg = str(exc) or type(exc).__name__
    return f"{type(exc).__name__}: {msg}"


def _work_path(path: str) -> str:
    """Use an extended-length path on Windows when MAX_PATH could be hit."""
    if IS_WINDOWS and len(path) >= 240 and not path.startswith("\\\\?\\"):
        return _win_long_path(path)
    return path


def _display_path(path: str) -> str:
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def _ads_label(name: str) -> str:
    label = "Download origin mark (Zone.Identifier)" if name.lower() == "zone.identifier" else name
    return f"NTFS alternate data stream: {label}"


def clean_file(path: str, options: CleanOptions | None = None) -> CleanResult:
    """Clean a single file. Never raises; failures are reported in the result."""
    options = options or CleanOptions()
    t0 = time.perf_counter()
    path = _display_path(os.path.abspath(os.fspath(path)))
    kind = file_type_for(path)
    result = CleanResult(path=path, status="skipped", file_type=kind, removed_items=[])
    work = _work_path(path)

    if not os.path.isfile(work):
        result.status = "error"
        result.error = "Not a file" if os.path.exists(work) else "File not found"
        result.elapsed_ms = (time.perf_counter() - t0) * 1000
        return result

    times = get_file_times(work)
    attrs = get_attributes(work)
    content_error: BaseException | None = None
    saved_streams: dict[str, bytes] = {}
    try:
        make_writable(work, attrs)
        # ADS first: a content rewrite (os.replace) would silently drop them.
        if options.strip_ads:
            try:
                result.removed_items.extend(_ads_label(n) for n in strip_alternate_streams(work))
            except Exception:  # noqa: BLE001
                pass
        else:
            try:
                for name in list_alternate_streams(work):
                    with open(work + ":" + name, "rb") as fh:
                        saved_streams[name] = fh.read(64 * 1024 * 1024)
            except OSError:
                pass
        handler = _HANDLERS.get(os.path.splitext(path)[1].lower())
        if handler is not None:
            try:
                result.removed_items.extend(handler[1](work, options) or [])
            except SkipFile as exc:
                result.message = str(exc)
            except Exception as exc:  # noqa: BLE001
                content_error = exc
        else:
            result.message = "No embedded-metadata cleaner for this type; NTFS streams/timestamps handled"

        if saved_streams:  # strip_ads=False: put back streams lost by a rewrite
            present = set(list_alternate_streams(work))
            for name, blob in saved_streams.items():
                if name not in present:
                    try:
                        with open(work + ":" + name, "wb") as fh:
                            fh.write(blob)
                    except OSError:
                        pass

        if options.reset_timestamps:
            if set_file_times(work, neutral_file_times()):
                result.removed_items.append("File system timestamps reset to 2000-01-01")
        elif times is not None:
            set_file_times(work, times)
    finally:
        try:
            restore_attributes(work, attrs)
        except Exception:  # noqa: BLE001
            pass

    if content_error is not None:
        result.status = "error"
        result.error = _friendly_error(content_error)
    elif result.removed_items:
        result.status = "cleaned"
    else:
        result.status = "skipped"
        if result.message is None:
            result.message = "No metadata found"
    result.elapsed_ms = (time.perf_counter() - t0) * 1000
    return result


def collect_files(paths: Iterable[str]) -> list[str]:
    """Expand directories recursively, de-duplicate, keep input order."""
    out: list[str] = []
    seen: set[str] = set()

    def add(p: str) -> None:
        p = _display_path(os.path.abspath(p))
        key = os.path.normcase(p)
        if key in seen:
            return
        seen.add(key)
        out.append(p)

    for p in paths:
        p = os.fspath(p).strip().strip('"')
        if not p:
            continue
        if len(p) == 2 and p[1] == ":":
            p += "\\"
        wp = _work_path(_display_path(os.path.abspath(p)))
        if os.path.isdir(wp):
            if IS_WINDOWS:
                wp = _win_long_path(wp)  # so os.walk can descend past MAX_PATH
            for root, dirs, files in os.walk(wp):
                dirs[:] = sorted(d for d in dirs if not os.path.islink(os.path.join(root, d)))
                for f in sorted(files):
                    if f.endswith(_TEMP_SUFFIX):
                        continue
                    add(os.path.join(root, f))
        else:
            add(p)
    return out


def clean_files(
    paths: Iterable[str],
    options: CleanOptions | None = None,
    on_progress: Callable[[int, int, CleanResult], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> list[CleanResult]:
    """Clean many files in parallel. Results are returned in input order.

    ``on_progress(done, total, result)`` is invoked from worker threads.
    """
    options = options or CleanOptions()
    files = collect_files(paths)
    total = len(files)
    results: list[CleanResult | None] = [None] * total
    if not total:
        return []
    workers = options.max_workers or min(32, (os.cpu_count() or 4) + 4)
    workers = max(1, min(workers, total))
    lock = threading.Lock()
    done = 0

    def run(i: int, p: str) -> CleanResult:
        if cancel_event is not None and cancel_event.is_set():
            return CleanResult(p, "skipped", file_type_for(p), [], message="Cancelled")
        return clean_file(p, options)

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="mdclean") as pool:
        futures = {pool.submit(run, i, p): i for i, p in enumerate(files)}
        for fut in as_completed(futures):
            i = futures[fut]
            try:
                res = fut.result()
            except Exception as exc:  # noqa: BLE001 - should never happen
                res = CleanResult(files[i], "error", file_type_for(files[i]), [], error=_friendly_error(exc))
            results[i] = res
            with lock:
                done += 1
                n = done
            if on_progress is not None:
                try:
                    on_progress(n, total, res)
                except Exception:  # noqa: BLE001
                    pass
    return [r for r in results if r is not None]
