"""File Converter-style progress window (light theme by default)."""
from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import time
import traceback
import tkinter as tk
from tkinter import filedialog, ttk

import config
from pathutil import expand_paths, path_key
from ui import theme

STATUS_TEXT = {
    "queued": "◌  Queued",
    "cleaning": "◔  Cleaning…",
    "cleaned": "✔  Cleaned",
    "skipped": "–  Skipped",
    "error": "✖  Error",
    "cancelled": "■  Cancelled",
    "missing": "✖  Not found",
}
FINAL = {"cleaned", "skipped", "error", "cancelled", "missing"}


def _describe(result) -> str:
    items = [str(i) for i in (getattr(result, "removed_items", None) or [])]
    message = getattr(result, "message", None)
    if result.status == "error":
        return str(getattr(result, "error", None) or message or "Unknown error")
    if result.status == "skipped":
        return str(message or getattr(result, "error", None) or "Nothing to clean")
    text = ", ".join(items) if items else "No metadata found"
    if message:
        text += f"  ({message})"
    return text


def _result_state(result) -> str:
    status = getattr(result, "status", "error")
    if status == "skipped" and str(getattr(result, "message", "") or "").strip().lower() == "cancelled":
        return "cancelled"
    return status if status in STATUS_TEXT else "error"


class BatchWorker:
    """Background thread that debounces incoming paths into batches and runs
    ``cleaner.clean_files``. Communicates with the UI only via ``emit``
    (a thread-safe queue put); never touches Tk."""

    DEBOUNCE = 0.2
    MAX_WAIT = 1.5

    def __init__(self, emit):
        self._emit = emit
        self._cond = threading.Condition()
        self._pending: list[str] = []
        self._last_add = 0.0
        self._busy = False
        self._closed = False
        self.cancel_event = threading.Event()
        self._thread = threading.Thread(target=self._run, name="clean-worker", daemon=True)
        self._thread.start()

    def add(self, paths) -> None:
        with self._cond:
            self._pending.extend(paths)
            self._last_add = time.monotonic()
            self._cond.notify_all()

    def is_busy(self) -> bool:
        with self._cond:
            return self._busy or bool(self._pending)

    def cancel(self) -> None:
        with self._cond:
            self._pending.clear()
            if self._busy:
                self.cancel_event.set()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._pending.clear()
            self.cancel_event.set()
            self._cond.notify_all()

    def join(self, timeout=None) -> None:
        self._thread.join(timeout)

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._pending and not self._closed:
                    self._cond.wait()
                if self._closed:
                    return
                self._busy = True
                first = time.monotonic()
                while not self._closed:
                    now = time.monotonic()
                    quiet = now - self._last_add
                    if quiet >= self.DEBOUNCE or now - first >= self.MAX_WAIT:
                        break
                    self._cond.wait(self.DEBOUNCE - quiet)
                raw, self._pending = self._pending, []
            files: list[str] = []
            try:
                files, missing = expand_paths(raw)
                for m in missing:
                    self._emit(("missing", m))
                for f in files:
                    self._emit(("queued", f))
                if files and not self.cancel_event.is_set():
                    self._clean(files)
                elif files:
                    self._emit(("batch_done", files, [], 0.0))
            except Exception:
                self._emit(("fatal", files, traceback.format_exc()))
            finally:
                with self._cond:
                    self._busy = False
                    if self.cancel_event.is_set():
                        self._pending.clear()
                        self.cancel_event.clear()
                self._emit(("idle",))

    def _clean(self, files: list[str]) -> None:
        from cleaner import clean_files  # lazy: keeps window startup instant

        options = config.make_clean_options(config.load_config())
        emit = self._emit

        def on_progress(*args):
            # Accept both (done, total, result) and (path, stage, result).
            try:
                if len(args) >= 3 and isinstance(args[0], str):
                    path, stage, result = args[0], args[1], args[2]
                    if stage == "started":
                        emit(("started", path))
                    elif result is not None:
                        emit(("result", result))
                elif args and args[-1] is not None and hasattr(args[-1], "status"):
                    emit(("result", args[-1]))
            except Exception:  # a UI-feedback hiccup must never abort the batch
                pass

        self._emit(("batch_start", files))
        t0 = time.perf_counter()
        results = clean_files(files, options, on_progress=on_progress, cancel_event=self.cancel_event)
        self._emit(("batch_done", files, list(results or []), time.perf_counter() - t0))


class ProgressWindow:
    """Main window: header, progress bar, per-file list, detail line and a
    bottom bar. All worker results arrive through ``self.events`` and are
    applied on the Tk thread by :meth:`_pump`."""

    def __init__(self, root: tk.Tk, initial_paths=None, interactive: bool = False, server=None):
        self.root = root
        self.interactive = interactive
        self.cfg = config.load_config()
        theme.set_palette(self.cfg["theme"])
        theme.apply_theme(root)

        self.events: queue.Queue = queue.Queue()
        self.worker = BatchWorker(self.events.put)
        self.rows: dict[str, str] = {}       # key -> tree iid
        self.iid_key: dict[str, str] = {}    # tree iid -> key
        self.state: dict[str, str] = {}      # key -> state
        self.info: dict[str, tuple] = {}     # key -> (path, detail)
        self.counts = {k: 0 for k in STATUS_TEXT}
        self.batch_order: list[str] = []     # keys of the running batch (for "Cleaning…" hints)
        self.elapsed = 0.0
        self.closing = False
        self.close_deadline = 0.0
        self.countdown_job = None
        self.countdown_left = 0
        self.autoclose_blocked = False
        self.shown_progress = 0.0
        self.dirty = True
        self.fatal_shown = False
        self.full_values: dict[str, tuple] = {}  # key -> (status, name, type, detail) unelided
        self._refit_job = None
        self._fit_widths = None
        self.par_hint = max(1, int(self.cfg["max_workers"]) or min(8, os.cpu_count() or 4))

        root.withdraw()
        root.title("Metadata Clearer")
        theme.style_window(root)
        self._build()
        mw, mh = self._min_size()
        root.minsize(mw, mh)
        _x, _y, aw, ah = theme.work_area(root)
        width = min(max(theme.px(root, 820), mw, root.winfo_reqwidth()), aw)
        height = min(max(theme.px(root, 500), mh), ah)
        theme.center(root, width, height)
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.bind("<Escape>", lambda e: self._on_close())
        root.deiconify()
        self.bring_to_front()

        if server is not None:
            server.set_handler(lambda msg: self.events.put(("ipc", msg)))
        if initial_paths:
            self.add_paths(initial_paths)
        self._refresh()
        self.pump_job = root.after(30, self._pump)

    # ================================================================ build
    def _build(self) -> None:
        r = self.root
        P = lambda v: theme.px(r, v)  # noqa: E731
        self.cell_font = theme.font_obj(r, (theme.FONT, 10))
        self.small_font = theme.font_obj(r, (theme.FONT, 9))
        self.cell_pad = P(18)  # Treeview cell padding + breathing room

        # --- header: title/subtitle (wraps) | counter | gear ---------------
        self.header = ttk.Frame(r, padding=(P(20), P(14), P(12), P(8)))
        self.header.pack(fill="x")
        self.header.columnconfigure(0, weight=1)
        title_box = ttk.Frame(self.header)
        title_box.grid(row=0, column=0, sticky="we")
        ttk.Label(title_box, text="Metadata Clearer", style="Title.TLabel").pack(anchor="w")
        self.subtitle = ttk.Label(title_box, text="", style="Sub.TLabel", justify="left", wraplength=P(500))
        self.subtitle.pack(anchor="w", fill="x", pady=(P(1), 0))
        self.count_label = ttk.Label(self.header, text="", style="Muted.TLabel")
        self.count_label.grid(row=0, column=1, sticky="e", padx=(P(12), P(8)))
        self.gear = ttk.Button(self.header, text="⚙", style="Icon.TButton", command=self.open_settings,
                               takefocus=False)
        self.gear.grid(row=0, column=2, sticky="ne")

        def header_wrap(event):
            used = self.count_label.winfo_reqwidth() + self.gear.winfo_reqwidth() + P(20 + 12 + 20)
            wl = max(P(160), event.width - used)
            if str(self.subtitle.cget("wraplength")) != str(wl):
                self.subtitle.configure(wraplength=wl)
        self.header.bind("<Configure>", header_wrap, add="+")

        # --- progress ---------------------------------------------------
        pf = ttk.Frame(r, padding=(P(20), 0, P(20), P(10)))
        pf.pack(fill="x")
        self.progress = ttk.Progressbar(pf, orient="horizontal", mode="determinate", maximum=1000)
        self.progress.pack(fill="x")

        # --- bottom bar (packed before the list so it is never squeezed) --
        # [Add Files…][Add Folder…]  <message: link / countdown, elided>  [Cancel][Close]
        self.bottom = ttk.Frame(r, style="Bar.TFrame", padding=(P(16), P(10)))
        self.bottom.pack(side="bottom", fill="x")
        self.bottom.columnconfigure(2, weight=1)
        self.btn_add = ttk.Button(self.bottom, text="Add Files…", command=self.pick_files)
        self.btn_add_dir = ttk.Button(self.bottom, text="Add Folder…", command=self.pick_folder)
        self.bar_msg = ttk.Label(self.bottom, text="", style="Countdown.TLabel", anchor="w")
        self.bar_msg.bind("<Button-1>", self._on_bar_msg_click)
        self.bar_msg_full = ""
        self.bar_msg_kind = ""
        self.btn_cancel = ttk.Button(self.bottom, text="Cancel", command=self.cancel)
        self.btn_close = ttk.Button(self.bottom, text="Close", style="Accent.TButton", command=self._on_close)
        self.btn_add.grid(row=0, column=0, padx=(0, P(8)))
        self.btn_add_dir.grid(row=0, column=1, padx=(0, P(12)))
        self.bar_msg.grid(row=0, column=2, sticky="we", padx=(0, P(12)))
        self.btn_cancel.grid(row=0, column=3, padx=(0, P(8)))
        self.btn_close.grid(row=0, column=4)
        self.bar_msg.bind("<Configure>", lambda e: self._fit_bar_msg(), add="+")
        ttk.Frame(r, style="Border.TFrame", height=1).pack(side="bottom", fill="x")

        # --- detail line (single line, middle-elided to fit; full text on select)
        self.detail_full = ""
        self.detail = ttk.Label(r, text="", style="Dim.TLabel", anchor="w", padding=(P(20), P(4), P(20), P(6)))
        self.detail.pack(side="bottom", fill="x")
        self.detail.bind("<Configure>", lambda e: self._fit_detail(), add="+")

        # --- file list --------------------------------------------------
        lf = ttk.Frame(r, padding=(P(20), 0, P(20), 0))
        lf.pack(fill="both", expand=True)
        border = ttk.Frame(lf, style="Border.TFrame", padding=1)
        border.pack(fill="both", expand=True)
        inner = ttk.Frame(border, style="Card.TFrame")
        inner.pack(fill="both", expand=True)
        cols = ("status", "name", "type", "details")
        self.tree = ttk.Treeview(inner, columns=cols, show="headings", selectmode="browse")
        status_w = max(self.cell_font.measure(t) for t in STATUS_TEXT.values()) + self.cell_pad
        type_w = max(self.cell_font.measure("SPREADSHEET"), self.small_font.measure("TYPE")) + self.cell_pad
        for col, text, width, stretch in (
            ("status", "STATUS", status_w, False),
            ("name", "FILE", P(240), True),
            ("type", "TYPE", type_w, False),
            ("details", "WIPED", P(320), True),
        ):
            self.tree.heading(col, text=text, anchor="w")
            self.tree.column(col, width=width, minwidth=min(width, P(60)), stretch=stretch, anchor="w")
        vsb = ttk.Scrollbar(inner, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Double-1>", self._on_double_click)
        self.tree.bind("<Configure>", lambda e: self._schedule_refit(), add="+")
        self.tree.bind("<ButtonRelease-1>", lambda e: self._schedule_refit(), add="+")  # column drag
        self._apply_tag_colors()

        self.empty_hint = tk.Label(
            inner, justify="center", font=(theme.FONT, 10), bg=theme.SURFACE, fg=theme.MUTED,
            text="No files yet.\n\nClick “Add Files…”, or select files in Explorer,\n"
                 "right-click and choose “Clear Metadata”.",
        )
        self.empty_hint.place(relx=0.5, rely=0.5, anchor="center")
        inner.bind("<Configure>", lambda e: self.empty_hint.configure(wraplength=max(P(160), e.width - P(40))),
                   add="+")

    # ---------------------------------------------------- text fitting
    def _min_size(self) -> tuple[int, int]:
        self.root.update_idletasks()
        P = lambda v: theme.px(self.root, v)  # noqa: E731
        # widest possible bottom bar: all buttons visible + room for a short message
        widths = [b.winfo_reqwidth() for b in (self.btn_add, self.btn_add_dir, self.btn_cancel, self.btn_close)]
        min_w = sum(widths) + P(16 * 2 + 8 + 12 + 12 + 8) + P(140)
        min_w = max(min_w, P(560))
        min_h = P(360)
        return min_w, min_h

    def _fit_detail(self) -> None:
        width = self.detail.winfo_width() - theme.px(self.root, 40) - 4  # padding + label border
        text = theme.elide(self.detail_full, self.small_font, width, middle=True)
        if self.detail.cget("text") != text:
            self.detail.configure(text=text)

    def _set_detail(self, text: str) -> None:
        self.detail_full = text
        self._fit_detail()

    def _fit_bar_msg(self) -> None:
        width = self.bar_msg.winfo_width() - 4
        text = theme.elide(self.bar_msg_full, self.cell_font, width)
        if self.bar_msg.cget("text") != text:
            self.bar_msg.configure(text=text)

    def _set_bar_msg(self, text: str, kind: str = "") -> None:
        """kind: '' (plain), 'link' (opens Settings), 'countdown' (click to keep open)."""
        if text == self.bar_msg_full and kind == self.bar_msg_kind:
            return
        self.bar_msg_full, self.bar_msg_kind = text, kind
        self.bar_msg.configure(style="Link.TLabel" if kind == "link" else "Countdown.TLabel",
                               cursor="hand2" if kind in ("link", "countdown") else "")
        self._fit_bar_msg()

    def _on_bar_msg_click(self, _e=None) -> None:
        if self.bar_msg_kind == "link":
            self.open_settings()
        elif self.bar_msg_kind == "countdown":
            self._stop_countdown(blocked=True)

    def _schedule_refit(self) -> None:
        if self._refit_job is None:
            self._refit_job = self.root.after(120, self._refit_rows)

    def _refit_rows(self) -> None:
        self._refit_job = None
        widths = (self.tree.column("name", "width"), self.tree.column("details", "width"))
        if widths == self._fit_widths:
            return
        self._fit_widths = widths
        for k in self.rows:
            self._render_row(k)

    def _render_row(self, k: str) -> None:
        status, name, ftype, detail = self.full_values[k]
        name_w = self.tree.column("name", "width") - self.cell_pad
        det_w = self.tree.column("details", "width") - self.cell_pad
        values = (status, theme.elide(name, self.cell_font, name_w, middle=True), ftype,
                  theme.elide(detail, self.cell_font, det_w))
        self.tree.item(self.rows[k], values=values, tags=(self.state[k],))

    def _apply_tag_colors(self) -> None:
        t = self.tree
        t.tag_configure("queued", foreground=theme.DIM)
        t.tag_configure("cleaning", foreground=theme.ACCENT)
        t.tag_configure("cleaned", foreground=theme.FG)
        t.tag_configure("skipped", foreground=theme.MUTED)
        t.tag_configure("cancelled", foreground=theme.MUTED)
        t.tag_configure("error", foreground=theme.ERROR)
        t.tag_configure("missing", foreground=theme.ERROR)

    def _retheme(self) -> None:
        theme.set_palette(self.cfg["theme"])
        theme.apply_theme(self.root)
        theme.style_window(self.root)
        self._apply_tag_colors()
        self.empty_hint.configure(bg=theme.SURFACE, fg=theme.MUTED)
        kind, self.bar_msg_kind = self.bar_msg_kind, None
        self._set_bar_msg(self.bar_msg_full, kind)
        self._fit_widths = None
        self._schedule_refit()
        self.dirty = True

    # ============================================================ public API
    def add_paths(self, paths) -> None:
        paths = [p for p in paths if p]
        if not paths:
            return
        self._stop_countdown(blocked=False)
        self.worker.add(paths)
        self.dirty = True

    def bring_to_front(self) -> None:
        r = self.root
        try:
            if r.state() == "iconic":
                r.deiconify()
            r.lift()
            r.attributes("-topmost", True)
            r.after(250, lambda: r.attributes("-topmost", False))
            r.focus_force()
        except tk.TclError:
            pass

    def pick_files(self) -> None:
        self._stop_countdown(blocked=True)
        paths = filedialog.askopenfilenames(parent=self.root, title="Choose files to clean")
        if paths:
            self.add_paths(list(paths))

    def pick_folder(self) -> None:
        self._stop_countdown(blocked=True)
        path = filedialog.askdirectory(parent=self.root, title="Choose a folder to clean", mustexist=True)
        if path:
            self.add_paths([path])

    def open_settings(self) -> None:
        self._stop_countdown(blocked=True)
        from ui.settings_window import SettingsWindow

        def saved(cfg):
            old_theme = self.cfg.get("theme")
            self.cfg = cfg
            if cfg.get("theme") != old_theme:
                self._retheme()
            self.dirty = True

        dlg = SettingsWindow(self.root, on_saved=saved)
        dlg.win.bind("<Destroy>", lambda e: setattr(self, "dirty", True) if e.widget is dlg.win else None, add="+")

    def cancel(self) -> None:
        if self.worker.is_busy():
            self.autoclose_blocked = True  # the user wants to see what was cancelled
            self.worker.cancel()
            self.btn_cancel.state(["disabled"])
            self.dirty = True

    # ============================================================ event pump
    def _pump(self) -> None:
        try:
            for _ in range(2000):
                self._handle(self.events.get_nowait())
        except queue.Empty:
            pass
        except Exception:
            self._show_fatal(traceback.format_exc())
        if self.dirty:
            self._refresh()
        self._animate()
        if self.closing and (not self.worker.is_busy() or time.monotonic() > self.close_deadline):
            self._destroy()
            return
        self.pump_job = self.root.after(40, self._pump)

    def _handle(self, ev) -> None:
        kind = ev[0]
        self.dirty = True
        if kind == "ipc":
            msg = ev[1]
            if msg.get("cmd") == "open":
                self.add_paths([p for p in msg.get("paths", []) if isinstance(p, str)])
            self.bring_to_front()
        elif kind == "queued":
            self._set_row(ev[1], "queued", "")
        elif kind == "missing":
            self._set_row(ev[1], "missing", "File or folder not found")
        elif kind == "batch_start":
            self.batch_order = [path_key(p) for p in ev[1]]
            self._hint_cleaning()
        elif kind == "started":
            k = path_key(ev[1])
            if self.state.get(k) not in FINAL:
                self._set_row(ev[1], "cleaning", "")
        elif kind == "result":
            self._apply_result(ev[1])
            self._hint_cleaning()
        elif kind == "batch_done":
            files, results, elapsed = ev[1], ev[2], ev[3]
            for res in results:
                self._apply_result(res)
            for f in files:
                if self.state.get(path_key(f)) not in FINAL:
                    self._set_row(f, "cancelled", "Cancelled")
            self.batch_order = []
            self.elapsed += elapsed
        elif kind == "fatal":
            files, tb = ev[1], ev[2]
            last = tb.strip().splitlines()[-1] if tb.strip() else "Unexpected error"
            for f in files:
                if self.state.get(path_key(f)) not in FINAL:
                    self._set_row(f, "error", last)
            self._show_fatal(tb)
        elif kind == "idle":
            self._check_idle()

    def _hint_cleaning(self) -> None:
        """Without a 'started' callback, mark the next N unfinished files of
        the running batch as Cleaning… (N ≈ worker parallelism)."""
        if not self.batch_order or self.worker.cancel_event.is_set():
            return
        n = 0
        for k in self.batch_order:
            st = self.state.get(k)
            if st in FINAL:
                continue
            if st == "queued":
                path = self.info[k][0]
                self._set_row(path, "cleaning", "")
            n += 1
            if n >= self.par_hint:
                break

    def _apply_result(self, res) -> None:
        path = getattr(res, "path", None)
        if not path:
            return
        self._set_row(path, _result_state(res), _describe(res), getattr(res, "file_type", None))

    def _set_row(self, path: str, state: str, detail: str, file_type: str | None = None) -> None:
        k = path_key(path)
        name = os.path.basename(path) or path
        ftype = (file_type or os.path.splitext(name)[1].lstrip(".") or "—").upper()
        detail = " ".join(str(detail or "").split())  # one line: Treeview rows cannot wrap
        old = self.state.get(k)
        if old is not None:
            self.counts[old] -= 1
            iid = self.rows[k]
            if old in FINAL and state == "queued":
                # re-added after finishing: move to the end of the list
                self.tree.move(iid, "", "end")
        else:
            iid = self.tree.insert("", "end", values=("", "", "", ""), tags=(state,))
            self.rows[k] = iid
            self.iid_key[iid] = k
            if len(self.rows) == 1:
                self.empty_hint.place_forget()
        self.state[k] = state
        self.counts[state] += 1
        self.info[k] = (path, detail)
        self.full_values[k] = (STATUS_TEXT[state], name, ftype, detail)
        need = self.cell_font.measure(ftype) + self.cell_pad
        if need > self.tree.column("type", "width"):
            self.tree.column("type", width=min(need, theme.px(self.root, 200)))
            self._fit_widths = None
            self._schedule_refit()
        self._render_row(k)
        if state == "cleaning":
            self.tree.see(iid)

    # ============================================================== display
    def _totals(self):
        total = len(self.state)
        finished = sum(self.counts[s] for s in FINAL)
        return total, finished

    def _refresh(self) -> None:
        self.dirty = False
        total, finished = self._totals()
        busy = self.worker.is_busy()
        c = self.counts
        failed = c["error"] + c["missing"]
        if self.closing or (busy and self.worker.cancel_event.is_set()):
            sub = "Cancelling…"
        elif busy:
            sub = f"Cleaning {total} file{'s' if total != 1 else ''}…" if total else "Collecting files…"
        elif total == 0:
            sub = "Ready — add files, or right-click files in Explorer › Clear Metadata"
        else:
            parts = [f"{c['cleaned']} cleaned"]
            if c["skipped"]:
                parts.append(f"{c['skipped']} skipped")
            if c["cancelled"]:
                parts.append(f"{c['cancelled']} cancelled")
            if failed:
                parts.append(f"{failed} failed")
            sub = f"Done — {', '.join(parts)} in {self.elapsed:.2f}s"
        self.subtitle.configure(text=sub)
        self.count_label.configure(text=f"{finished} / {total}" if total else "")

        # buttons
        if busy:
            self.btn_add.grid_remove()
            self.btn_add_dir.grid_remove()
            self.btn_cancel.grid()
            if not self.worker.cancel_event.is_set() and not self.closing:
                self.btn_cancel.state(["!disabled"])
        else:
            self.btn_add.grid()
            self.btn_add_dir.grid()
            self.btn_cancel.grid_remove()

        if self.interactive and not busy:
            self._set_bar_msg(self._menu_status_text(), "link")
        elif self.countdown_job is None and self.bar_msg_kind == "link":
            self._set_bar_msg("")

        if failed and not busy:
            pstyle = "Err.Horizontal.TProgressbar"
        elif total and finished == total and not busy:
            pstyle = "Done.Horizontal.TProgressbar"
        else:
            pstyle = "Horizontal.TProgressbar"
        self.progress.configure(style=pstyle)
        if failed and not busy and not self.tree.selection():
            self._set_detail(f"{failed} file{'s' if failed != 1 else ''} could not be cleaned — "
                             "select a row for details, double-click to show it in Explorer.")

    @staticmethod
    def _menu_status_text() -> str:
        try:
            import context_menu

            installed = context_menu.is_context_menu_installed()
            current = installed and context_menu.is_context_menu_current()
        except OSError:
            installed = current = False
        if current:
            return "Right-click menu: installed ✓"
        if installed:
            return "Right-click menu: points to another copy — repair…"
        return "Right-click menu: not installed — set up…"

    def _animate(self) -> None:
        total, finished = self._totals()
        target = (finished / total * 1000.0) if total else 0.0
        delta = target - self.shown_progress
        if abs(delta) < 0.5:
            self.shown_progress = target
        else:
            self.shown_progress += delta * 0.25
        self.progress["value"] = self.shown_progress

    def _on_select(self, _e=None) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        k = self.iid_key.get(sel[0])
        if k is not None:
            path, detail = self.info[k]
            self._set_detail(f"{path}  —  {detail}" if detail else path)

    def _on_double_click(self, e) -> None:
        k = self.iid_key.get(self.tree.identify_row(e.y))
        if k is None:
            return
        path = self.info[k][0]
        if os.path.exists(path):
            try:
                subprocess.Popen(["explorer.exe", "/select,", os.path.normpath(path)])
            except OSError:
                pass

    # ======================================================= idle/auto-close
    def _check_idle(self) -> None:
        if self.worker.is_busy():
            return
        self.dirty = True
        total, finished = self._totals()
        failed = self.counts["error"] + self.counts["missing"]
        if (not self.interactive and not self.closing and total and finished == total and not failed
                and self.cfg.get("auto_close") and not self.autoclose_blocked):
            self._start_countdown(int(self.cfg.get("auto_close_delay_sec", 3)))

    def _start_countdown(self, seconds: int) -> None:
        self._stop_countdown(blocked=False)
        self.countdown_left = max(1, seconds)
        self._tick()

    def _tick(self) -> None:
        if self.countdown_left <= 0:
            self.countdown_job = None
            self._on_close()
            return
        self._set_bar_msg(f"Closing in {self.countdown_left}s…  (click to keep open)", "countdown")
        self.countdown_left -= 1
        self.countdown_job = self.root.after(1000, self._tick)

    def _stop_countdown(self, blocked: bool) -> None:
        if self.countdown_job is not None:
            try:
                self.root.after_cancel(self.countdown_job)
            except tk.TclError:
                pass
            self.countdown_job = None
            self._set_bar_msg("Auto-close cancelled" if blocked else "")
        if blocked:
            self.autoclose_blocked = True

    # ================================================================ close
    def _show_fatal(self, tb: str) -> None:
        try:
            sys.stderr.write(tb)
        except (OSError, ValueError):
            pass
        if not self.fatal_shown:
            self.fatal_shown = True
            last = tb.strip().splitlines()[-1] if tb.strip() else "Unexpected error"
            theme.show_error("Metadata Clearer", f"An unexpected error occurred:\n\n{last}", self.root)

    def _on_close(self) -> None:
        if self.closing:
            return
        self._stop_countdown(blocked=False)
        if self.worker.is_busy():
            # Let in-flight atomic writes finish so no temp files are left behind.
            self.closing = True
            self.close_deadline = time.monotonic() + 20.0
            self.worker.cancel()
            for b in (self.btn_close, self.btn_cancel, self.btn_add, self.btn_add_dir):
                b.state(["disabled"])
            self.dirty = True
            return
        self._destroy()

    def _destroy(self) -> None:
        self.worker.close()
        for job in (getattr(self, "pump_job", None), self.countdown_job, self._refit_job):
            if job is not None:
                try:
                    self.root.after_cancel(job)
                except tk.TclError:
                    pass
        try:
            self.root.destroy()
        except tk.TclError:
            pass
