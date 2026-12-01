"""Settings dialog (light theme by default, optional dark).

Layout rules (no clipped text at any DPI / theme):
* every multi-word description is a wrapping label whose wraplength follows
  its container width (``theme.bind_wrap``);
* the initial size is computed from the real requested size of the content,
  clamped to the monitor work area; if the content is taller than the work
  area it scrolls (mouse wheel supported).
"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

import config
from ui import theme


class SettingsWindow:
    """Settings dialog. With ``parent=None`` it creates its own Tk root
    (``app.py --settings``); call :meth:`run` to enter the mainloop."""

    BASE_WIDTH = 540  # logical px at 100 %

    def __init__(self, parent=None, on_saved=None):
        self.standalone = parent is None
        self.parent = parent
        self.on_saved = on_saved
        if self.standalone:
            self.win = tk.Tk(className="MetadataClearer")
            theme.set_palette(config.load_config()["theme"])
            theme.apply_theme(self.win)
        else:
            self.win = tk.Toplevel(parent)
            self.win.transient(parent)
        self.win.withdraw()
        self.win.title("Metadata Clearer — Settings")
        theme.style_window(self.win)

        cfg = config.load_config()
        self.vars = {
            "strip_ads": tk.BooleanVar(value=cfg["strip_ads"]),
            "deep_clean_ai": tk.BooleanVar(value=cfg["deep_clean_ai"]),
            "reset_timestamps": tk.BooleanVar(value=cfg["reset_timestamps"]),
            "create_backup": tk.BooleanVar(value=cfg["create_backup"]),
            "auto_close": tk.BooleanVar(value=cfg["auto_close"]),
            "auto_close_delay_sec": tk.IntVar(value=cfg["auto_close_delay_sec"]),
            "max_workers": tk.IntVar(value=cfg["max_workers"]),
            "theme": tk.StringVar(value=cfg["theme"]),
        }
        self._installed_current = False
        self._build()
        self._refresh_menu_status()

        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.win.bind("<Escape>", lambda e: self.close())
        self.win.bind("<Return>", lambda e: self.save())
        self._size_window()
        self.win.deiconify()
        self.win.lift()
        self.win.focus_force()
        if not self.standalone:
            try:
                self.win.grab_set()
            except tk.TclError:
                pass

    # ------------------------------------------------------------------ UI
    def _build(self) -> None:
        P = lambda v: theme.px(self.win, v)  # noqa: E731
        self.P = P
        init_wrap = P(self.BASE_WIDTH - 44)

        # Footer first so it is never squeezed off-screen.
        footer = ttk.Frame(self.win, padding=(P(22), P(12), P(22), P(16)))
        footer.pack(side="bottom", fill="x")
        ttk.Button(footer, text="Save & Close", style="Accent.TButton", command=self.save).pack(side="right")
        ttk.Button(footer, text="Cancel", command=self.close).pack(side="right", padx=(0, P(8)))
        ttk.Frame(self.win, style="Border.TFrame", height=1).pack(side="bottom", fill="x")

        # Scrollable body (scrollbar appears only when needed).
        body = ttk.Frame(self.win)
        body.pack(side="top", fill="both", expand=True)
        self.canvas = tk.Canvas(body, highlightthickness=0, bd=0, bg=theme.BG)
        self.vsb = ttk.Scrollbar(body, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.vsb.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        outer = ttk.Frame(self.canvas, padding=(P(22), P(18), P(22), P(6)))
        self.outer = outer
        self._outer_id = self.canvas.create_window(0, 0, window=outer, anchor="nw")
        outer.bind("<Configure>", lambda e: self._update_scroll())
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.win.bind("<MouseWheel>", self._on_wheel, add="+")

        def wrap_label(parent, text, style, **kw):
            return ttk.Label(parent, text=text, style=style, wraplength=init_wrap, justify="left", **kw)

        ttk.Label(outer, text="Settings", style="Title.TLabel").pack(anchor="w")
        sub = wrap_label(outer, "Applied to every file you clean from the right-click menu or this app.",
                         "Sub.TLabel")
        sub.pack(anchor="w", fill="x", pady=(P(2), P(14)))
        theme.bind_wrap(sub, outer, minus=P(44))

        # Context menu card: text column + button column (button never overlaps text)
        card = ttk.Frame(outer, style="Card.TFrame", padding=(P(14), P(12)))
        card.pack(fill="x")
        card.columnconfigure(0, weight=1)
        ttk.Label(card, text="Windows right-click menu", style="Card.TLabel",
                  font=(theme.FONT, 10, "bold")).grid(row=0, column=0, sticky="w")
        self.menu_status = wrap_label(card, "", "Ok.TLabel")
        self.menu_status.grid(row=1, column=0, sticky="we", pady=(P(2), 0))
        self.menu_hint = wrap_label(
            card, "Per-user, no admin needed. On Windows 11 it appears under “Show more options”.",
            "CardMuted.TLabel", font=(theme.FONT, 9))
        self.menu_hint.grid(row=2, column=0, sticky="we", pady=(P(4), 0))
        self.menu_btn = ttk.Button(card, text="Uninstall Right-Click Menu", command=self._toggle_menu)
        self.menu_btn.grid(row=0, column=1, rowspan=3, sticky="e", padx=(P(14), 0))

        def card_wrap(event):
            wl = max(P(120), event.width - self.menu_btn.winfo_reqwidth() - P(14 * 2 + 14))
            for lbl in (self.menu_status, self.menu_hint):
                lbl.configure(wraplength=wl)
        card.bind("<Configure>", card_wrap, add="+")

        # Cleaning options
        ttk.Label(outer, text="Cleaning", style="Section.TLabel").pack(anchor="w", pady=(P(18), P(4)))
        opts = [
            ("deep_clean_ai", "Deep clean AI / generator traces",
             "Prompts, C2PA, Copilot markers, editing timelines (rsids), XML comments."),
            ("strip_ads", "Remove Zone.Identifier & alternate data streams",
             "Drops “downloaded from the internet” marks and hidden NTFS streams."),
            ("reset_timestamps", "Reset file timestamps to 2000-01-01",
             "Off = keep original dates so cleaning leaves no new edit time."),
            ("create_backup", "Keep a backup copy of each original",
             "Saves the untouched file next to the cleaned one (.bak)."),
        ]
        indent = P(28)
        for key, label, hint in opts:
            ttk.Checkbutton(outer, text=label, variable=self.vars[key]).pack(anchor="w", pady=(P(6), 0))
            h = wrap_label(outer, hint, "Dim.TLabel")
            h.pack(anchor="w", fill="x", padx=(indent, 0))
            theme.bind_wrap(h, outer, minus=P(44) + indent)

        # Window options (grid: description column wraps, controls never clip)
        ttk.Label(outer, text="Window", style="Section.TLabel").pack(anchor="w", pady=(P(18), P(4)))
        grid = ttk.Frame(outer)
        grid.pack(fill="x")
        grid.columnconfigure(2, weight=1)

        ttk.Checkbutton(grid, text="Close automatically after", variable=self.vars["auto_close"],
                        command=self._sync_enabled).grid(row=0, column=0, sticky="w", pady=(P(4), P(4)))
        self.delay_spin = ttk.Spinbox(grid, from_=1, to=60, width=4,
                                      textvariable=self.vars["auto_close_delay_sec"])
        self.delay_spin.grid(row=0, column=1, sticky="w", padx=(P(6), P(8)))
        d = wrap_label(grid, "seconds (only when every file succeeded)", "Muted.TLabel")
        d.grid(row=0, column=2, sticky="we")

        ttk.Label(grid, text="Parallel workers").grid(row=1, column=0, sticky="w", pady=(P(4), P(4)))
        ttk.Spinbox(grid, from_=0, to=64, width=4, textvariable=self.vars["max_workers"]).grid(
            row=1, column=1, sticky="w", padx=(P(6), P(8)))
        w2 = wrap_label(grid, "0 = automatic", "Muted.TLabel")
        w2.grid(row=1, column=2, sticky="we")

        ttk.Label(grid, text="Appearance").grid(row=2, column=0, sticky="w", pady=(P(4), P(4)))
        radios = ttk.Frame(grid)
        radios.grid(row=2, column=1, columnspan=2, sticky="w", padx=(P(6), 0))
        for val, label in (("light", "Light"), ("dark", "Dark")):
            ttk.Radiobutton(radios, text=label, value=val, variable=self.vars["theme"]).pack(
                side="left", padx=(0, P(14)))

        def grid_wrap(event):
            used = sum(grid.grid_bbox(c, 0)[2] for c in (0, 1))
            for lbl in (d, w2):
                lbl.configure(wraplength=max(P(80), event.width - used - P(4)))
        grid.bind("<Configure>", grid_wrap, add="+")
        self._sync_enabled()

    # -------------------------------------------------------------- sizing
    def _size_window(self) -> None:
        P = self.P
        _, _, aw, ah = theme.work_area(self.win)
        self.win.update_idletasks()
        width = min(max(P(self.BASE_WIDTH), self.outer.winfo_reqwidth()), aw - P(40))
        # Apply the width first so every wrapping label settles, then measure height.
        self.win.geometry(f"{width}x{P(300)}")
        self.win.update_idletasks()
        self.canvas.itemconfigure(self._outer_id, width=width)
        self.win.update_idletasks()
        chrome = self.win.winfo_reqheight() - self.canvas.winfo_reqheight()
        height = min(self.outer.winfo_reqheight() + max(chrome, 0) + P(2), ah - P(60))
        self.win.minsize(min(width, P(420)), min(height, P(320)))
        theme.center(self.win, width, height, None if self.standalone else self.parent)

    def _on_canvas_configure(self, event) -> None:
        self.canvas.itemconfigure(self._outer_id, width=event.width)
        self._update_scroll()

    def _update_scroll(self) -> None:
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        need = self.outer.winfo_reqheight() > self.canvas.winfo_height() + 1
        if need and not self.vsb.winfo_ismapped():
            self.vsb.pack(side="right", fill="y", before=self.canvas)
        elif not need and self.vsb.winfo_ismapped():
            self.vsb.pack_forget()
            self.canvas.yview_moveto(0)

    def _on_wheel(self, event) -> None:
        if self.vsb.winfo_ismapped():
            self.canvas.yview_scroll(int(-event.delta / 120) or (-1 if event.delta > 0 else 1), "units")

    def _sync_enabled(self) -> None:
        self.delay_spin.state(["!disabled"] if self.vars["auto_close"].get() else ["disabled"])

    # ------------------------------------------------------- context menu
    def _refresh_menu_status(self) -> None:
        try:
            import context_menu

            installed = context_menu.is_context_menu_installed()
            current = installed and context_menu.is_context_menu_current()
        except Exception:
            installed = current = False
        if installed and current:
            self.menu_status.configure(text="●  Installed", style="Ok.TLabel")
            self.menu_btn.configure(text="Uninstall Right-Click Menu", style="TButton")
        elif installed:
            self.menu_status.configure(text="●  Installed, but points to another copy", style="Warn.TLabel")
            self.menu_btn.configure(text="Repair Right-Click Menu", style="Accent.TButton")
        else:
            self.menu_status.configure(text="●  Not installed", style="Warn.TLabel")
            self.menu_btn.configure(text="Install Right-Click Menu", style="Accent.TButton")
        self._installed_current = installed and current

    def _toggle_menu(self) -> None:
        try:
            import context_menu

            if self._installed_current:
                context_menu.uninstall_context_menu()
            else:
                context_menu.install_context_menu()
        except Exception as exc:
            theme.show_error("Right-click menu", f"Could not update the right-click menu:\n{exc}", self.win)
        self._refresh_menu_status()

    # -------------------------------------------------------------- actions
    def _collect(self) -> dict:
        cfg = config.load_config()
        for key, var in self.vars.items():
            try:
                cfg[key] = var.get()
            except (tk.TclError, ValueError):
                pass  # keep previous value for unparsable spinbox text
        return cfg

    def save(self) -> None:
        cfg = self._collect()
        try:
            config.save_config(cfg)
        except OSError as exc:
            theme.show_error("Settings", f"Could not save settings:\n{exc}", self.win)
            return
        saved = config.load_config()
        self.close()
        if self.on_saved:
            try:
                self.on_saved(saved)
            except Exception:
                pass

    def close(self) -> None:
        try:
            self.win.grab_release()
        except tk.TclError:
            pass
        try:
            self.win.destroy()
        except tk.TclError:
            pass

    def run(self) -> None:
        self.win.mainloop()
