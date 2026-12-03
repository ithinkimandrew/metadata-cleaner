"""Metadata Clearer — entry point.

  app.py [files/folders...]        clean in the progress window (single instance:
                                   Explorer multi-select launches are merged)
  app.py                           interactive window (Add Files… / Settings)
  app.py --cli <files/folders...>  headless batch clean, exit code 0 ok / 1 error
  app.py --settings                open Settings
  app.py --install-context-menu    register the Explorer right-click menu (per-user)
  app.py --uninstall-context-menu  remove it
"""
from __future__ import annotations

import os
import sys


def _fix_std_streams() -> None:
    # pythonw.exe sets sys.stdout/stderr to None: any print() would crash.
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        if stream is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
        else:
            try:
                stream.reconfigure(errors="replace")
            except Exception:
                pass


_fix_std_streams()

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

FLAGS = {"--cli", "--settings", "--install-context-menu", "--uninstall-context-menu", "--help", "-h", "/?"}


def parse_args(argv: list[str]) -> tuple[set[str], list[str]]:
    from pathutil import clean_arg

    flags: set[str] = set()
    paths: list[str] = []
    literal = False
    for a in argv:
        if not literal and a == "--":
            literal = True
        elif not literal and a.lower() in FLAGS:
            flags.add(a.lower())
        elif not literal and a.startswith("--"):
            raise ValueError(f"Unknown option: {a}")
        else:
            p = clean_arg(a)
            if p:
                paths.append(p)
    return flags, paths


# --------------------------------------------------------------------- CLI
def run_cli(paths: list[str]) -> int:
    import threading
    import time

    import config
    from pathutil import expand_paths

    files, missing = expand_paths(paths)
    for m in missing:
        print(f"[ERROR  ] {m} — not found")
    if not files:
        if not missing:
            print("No files to clean.")
        return 1 if missing or not paths else 0

    from cleaner import clean_files

    options = config.make_clean_options(config.load_config())
    cancel = threading.Event()
    box: dict = {}

    def work():
        try:
            box["results"] = clean_files(files, options, cancel_event=cancel)
        except BaseException as exc:  # surface in main thread
            box["exc"] = exc

    t0 = time.perf_counter()
    th = threading.Thread(target=work, daemon=True)
    th.start()
    try:
        while th.is_alive():
            th.join(0.1)
    except KeyboardInterrupt:
        print("Cancelling…")
        cancel.set()
        th.join()
    elapsed = time.perf_counter() - t0
    if "exc" in box:
        print(f"Fatal error: {box['exc']!r}")
        return 1

    results = box.get("results") or []
    counts = {"cleaned": 0, "skipped": 0, "error": len(missing)}
    for r in results:
        status = r.status if r.status in counts else "error"
        counts[status] += 1
        if status == "error":
            detail = r.error or getattr(r, "message", None) or "unknown error"
        elif status == "skipped":
            detail = getattr(r, "message", None) or r.error or "nothing to clean"
        else:
            detail = ", ".join(map(str, r.removed_items)) or "no metadata found"
        print(f"[{status.upper():<7}] {r.path} ({r.file_type}) — {detail}")
    print(f"\n{counts['cleaned']} cleaned, {counts['skipped']} skipped, {counts['error']} error(s) "
          f"in {elapsed:.2f}s")
    return 1 if counts["error"] else 0


# --------------------------------------------------------------------- GUI
def _report_tk_errors(root) -> None:
    import traceback

    def handler(exc, val, tb):
        text = "".join(traceback.format_exception(exc, val, tb))
        sys.stderr.write(text)
        from ui import theme

        theme.show_error("Metadata Clearer", f"Unexpected error:\n\n{val!r}", root)

    root.report_callback_exception = handler


def run_gui(paths: list[str], server, interactive: bool) -> int:
    from ui import theme

    theme.set_dpi_awareness()
    theme.set_app_id()
    import tkinter as tk

    from ui.progress_window import ProgressWindow

    root = tk.Tk(className="MetadataClearer")
    _report_tk_errors(root)
    win = ProgressWindow(root, paths, interactive=interactive, server=server)
    try:
        root.mainloop()
    finally:
        server.close()  # stop accepting paths before the worker shuts down
        win.worker.close()
        win.worker.join(timeout=30)  # never abandon an in-flight atomic write
    return 0


def run_settings() -> int:
    from ui import theme

    theme.set_dpi_awareness()
    theme.set_app_id()
    from ui.settings_window import SettingsWindow

    SettingsWindow().run()
    return 0


def _fatal_box(message: str) -> None:
    sys.stderr.write(message + "\n")
    if sys.executable.lower().endswith("pythonw.exe"):
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, message, "Metadata Clearer", 0x10)
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        flags, paths = parse_args(argv)
    except ValueError as exc:
        print(f"{exc}\n\n{__doc__}")
        return 2

    if flags & {"--help", "-h", "/?"}:
        print(__doc__)
        return 0
    if "--install-context-menu" in flags:
        import context_menu

        context_menu.install_context_menu()
        print("Right-click menu installed (HKCU, no admin needed).")
        for cmd in context_menu.build_commands().values():
            print("  " + cmd)
        return 0
    if "--uninstall-context-menu" in flags:
        import context_menu

        context_menu.uninstall_context_menu()
        print("Right-click menu removed.")
        return 0
    if "--cli" in flags:
        return run_cli(paths)
    if "--settings" in flags:
        return run_settings()

    # GUI: single-instance aggregation (sibling launches forward and exit fast)
    import single_instance

    msg = {"cmd": "open", "paths": paths} if paths else {"cmd": "show"}
    server, forwarded = single_instance.acquire_or_forward(msg)
    if forwarded:
        return 0
    try:
        return run_gui(paths, server, interactive=not paths)
    finally:
        server.close()


if __name__ == "__main__":
    try:
        code = main()
    except Exception as exc:  # last resort under pythonw: show something
        import traceback

        _fatal_box(f"Metadata Clearer failed to start:\n\n{exc!r}\n\n{traceback.format_exc()}")
        code = 1
    sys.exit(code)
