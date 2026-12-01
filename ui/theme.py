"""Shared light (default) / dark theme for the Tkinter UI."""
from __future__ import annotations

import os
import sys
import tkinter as tk
from tkinter import ttk

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ICON_PATH = os.path.join(PROJECT_DIR, "assets", "icon.ico")

PALETTES = {
    # Default: crisp Windows 11-style light UI (File Converter look)
    "light": {
        "BG": "#f3f4f7", "SURFACE": "#ffffff", "SURFACE2": "#e9ebf0", "SURFACE3": "#dde0e7",
        "BORDER": "#d8dbe2", "FG": "#1b1c22", "MUTED": "#5d6170", "DIM": "#8b8f9d",
        "ACCENT": "#6a4cf5", "ACCENT_HOVER": "#7c62ff", "ACCENT_PRESS": "#5638e0",
        "CYAN": "#0a7fc2", "SUCCESS": "#13925d", "WARNING": "#b86e00", "ERROR": "#d92d3f",
        "SELECT": "#e6e0ff", "DARK": False,
        "BUTTON": "#ffffff", "BUTTON_HOVER": "#eef0f4", "BUTTON_BORDER": "#cdd1d9", "FIELD": "#ffffff",
    },
    "dark": {
        "BG": "#15161c", "SURFACE": "#1d1f27", "SURFACE2": "#262935", "SURFACE3": "#313545",
        "BORDER": "#2b2e3a", "FG": "#e9eaf0", "MUTED": "#8c90a4", "DIM": "#5f6378",
        "ACCENT": "#7c5cff", "ACCENT_HOVER": "#9278ff", "ACCENT_PRESS": "#6847f0",
        "CYAN": "#22b8f0", "SUCCESS": "#3ddc97", "WARNING": "#f5b14c", "ERROR": "#ff5d6c",
        "SELECT": "#313545", "DARK": True,
        "BUTTON": "#262935", "BUTTON_HOVER": "#313545", "BUTTON_BORDER": "#2b2e3a", "FIELD": "#262935",
    },
}
CURRENT = "light"
BG = SURFACE = SURFACE2 = SURFACE3 = BORDER = FG = MUTED = DIM = ""
ACCENT = ACCENT_HOVER = ACCENT_PRESS = CYAN = SUCCESS = WARNING = ERROR = SELECT = ""
BUTTON = BUTTON_HOVER = BUTTON_BORDER = FIELD = ""
DARK = False


def set_palette(name: str | None) -> str:
    """Switch the module-level colours (read them as ``theme.X`` at use time)."""
    global CURRENT
    CURRENT = name if name in PALETTES else "light"
    globals().update(PALETTES[CURRENT])
    return CURRENT


set_palette("light")

FONT = "Segoe UI"
SYMBOL_FONT = "Segoe UI Symbol"


def set_dpi_awareness() -> None:
    """Crisp rendering on high-DPI displays. Must run before creating Tk.

    System-DPI aware (not per-monitor): Tk does not handle WM_DPICHANGED, so
    per-monitor awareness would leave windows mis-sized on a second monitor
    with a different scale. Tk derives ``tk scaling`` from the system DPI and
    all sizes below are scaled through :func:`px` / font metrics.
    """
    if os.name != "nt":
        return
    try:
        import ctypes

        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)  # PROCESS_SYSTEM_DPI_AWARE
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def work_area(widget) -> tuple[int, int, int, int]:
    """(x, y, width, height) of the usable desktop (excludes the taskbar)."""
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            r = wintypes.RECT()
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(r), 0):  # SPI_GETWORKAREA
                return r.left, r.top, r.right - r.left, r.bottom - r.top
        except Exception:
            pass
    return 0, 0, widget.winfo_screenwidth(), widget.winfo_screenheight()


def font_obj(widget, spec=None):
    from tkinter import font as tkfont

    return tkfont.Font(root=widget, font=spec or (FONT, 10))


def elide(text: str, fnt, width: int, middle: bool = False) -> str:
    """Shorten ``text`` with an ellipsis so it renders within ``width`` px."""
    if width <= 0 or fnt.measure(text) <= width:
        return text
    ell = "\u2026"
    lo, hi = 0, len(text)
    best = ell
    while lo <= hi:  # binary search on kept characters
        mid = (lo + hi) // 2
        if middle:
            head = text[: (mid + 1) // 2]
            tail = text[len(text) - mid // 2:] if mid // 2 else ""
            cand = head + ell + tail
        else:
            cand = text[:mid].rstrip() + ell
        if fnt.measure(cand) <= width:
            best, lo = cand, mid + 1
        else:
            hi = mid - 1
    return best


def bind_wrap(label, container=None, minus: int = 0, minimum: int = 120) -> None:
    """Keep ``label``'s wraplength equal to its container's width so text
    re-wraps on resize / DPI changes instead of being clipped."""
    container = container or label.master

    def on_configure(event):
        wl = max(minimum, event.width - minus)
        if str(label.cget("wraplength")) != str(wl):
            label.configure(wraplength=wl)

    container.bind("<Configure>", on_configure, add="+")


def set_app_id() -> None:
    """Own taskbar identity/icon instead of python.exe's."""
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("MetadataClearer.App")
    except Exception:
        pass


def ui_scale(widget) -> float:
    try:
        return max(1.0, float(widget.winfo_fpixels("1i")) / 96.0)
    except Exception:
        return 1.0


def px(widget, value: float) -> int:
    return int(round(value * ui_scale(widget)))


def _dark_titlebar(win) -> None:
    if os.name != "nt":
        return
    try:
        import ctypes

        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
        val = ctypes.c_int(1 if DARK else 0)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (new, old)
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val), ctypes.sizeof(val)) == 0:
                break
    except Exception:
        pass


def style_window(win) -> None:
    """Background, icon and dark title bar for a Tk/Toplevel."""
    win.configure(bg=BG)
    if os.path.isfile(ICON_PATH):
        try:
            win.iconbitmap(default=ICON_PATH) if isinstance(win, tk.Tk) else win.iconbitmap(ICON_PATH)
        except tk.TclError:
            pass
    _dark_titlebar(win)


def center(win, width: int, height: int, parent=None) -> None:
    """Place the window centred (on parent or work area), clamped on-screen."""
    win.update_idletasks()
    ax, ay, aw, ah = work_area(win)
    width, height = min(width, aw), min(height, ah)
    if parent is not None and parent.winfo_viewable():
        x = parent.winfo_rootx() + (parent.winfo_width() - width) // 2
        y = parent.winfo_rooty() + (parent.winfo_height() - height) // 2
    else:
        x = ax + (aw - width) // 2
        y = ay + (ah - height) // 3
    # keep the title bar reachable: never off the work area
    x = max(ax, min(x, ax + aw - width))
    y = max(ay, min(y, ay + ah - height - px(win, 32)))
    win.geometry(f"{width}x{height}+{x}+{y}")


def apply_theme(root) -> ttk.Style:
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    s = ui_scale(root)
    base = (FONT, 10)
    # NOTE: never option_add("*Font", ...): ttk widgets read their ``-font``
    # option from the option database, which would override every style font
    # (Title/Dim/Section…), making measured text differ from rendered text.
    try:
        from tkinter import font as tkfont

        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont", "TkCaptionFont"):
            tkfont.nametofont(name, root=root).configure(family=FONT, size=10)
    except Exception:
        pass
    root.option_add("*Background", BG)
    root.option_add("*Foreground", FG)

    style.configure(
        ".",
        background=BG, foreground=FG, fieldbackground=SURFACE, bordercolor=BORDER,
        darkcolor=BG, lightcolor=BG, troughcolor=SURFACE, focuscolor=ACCENT,
        selectbackground=ACCENT, selectforeground="#ffffff", insertcolor=FG, font=base,
    )
    style.configure("TFrame", background=BG)
    style.configure("Card.TFrame", background=SURFACE)
    style.configure("Bar.TFrame", background=SURFACE)
    style.configure("TLabel", background=BG, foreground=FG)
    style.configure("Title.TLabel", font=(FONT, 15, "bold"), foreground=FG)
    style.configure("Sub.TLabel", font=(FONT, 10), foreground=MUTED)
    style.configure("Muted.TLabel", foreground=MUTED)
    style.configure("Dim.TLabel", foreground=DIM, font=(FONT, 9))
    style.configure("Section.TLabel", font=(FONT, 11, "bold"), foreground=FG)
    style.configure("Card.TLabel", background=SURFACE, foreground=FG)
    style.configure("CardMuted.TLabel", background=SURFACE, foreground=MUTED)
    style.configure("Bar.TLabel", background=SURFACE, foreground=MUTED)
    style.configure("Ok.TLabel", background=SURFACE, foreground=SUCCESS, font=(FONT, 10, "bold"))
    style.configure("Warn.TLabel", background=SURFACE, foreground=WARNING, font=(FONT, 10, "bold"))
    style.configure("Link.TLabel", background=SURFACE, foreground=CYAN)
    style.configure("Countdown.TLabel", background=SURFACE, foreground=MUTED)

    pad = (int(14 * s), int(6 * s))
    style.configure("TButton", background=BUTTON, foreground=FG, bordercolor=BUTTON_BORDER,
                    lightcolor=BUTTON, darkcolor=BUTTON, padding=pad, relief="flat", focusthickness=0)
    style.map("TButton",
              background=[("disabled", BG), ("pressed", SURFACE3), ("active", BUTTON_HOVER)],
              foreground=[("disabled", DIM)],
              lightcolor=[("pressed", SURFACE3), ("active", BUTTON_HOVER)],
              darkcolor=[("pressed", SURFACE3), ("active", BUTTON_HOVER)])
    style.configure("Accent.TButton", background=ACCENT, foreground="#ffffff", bordercolor=ACCENT,
                    lightcolor=ACCENT, darkcolor=ACCENT)
    style.map("Accent.TButton",
              background=[("disabled", SURFACE2), ("pressed", ACCENT_PRESS), ("active", ACCENT_HOVER)],
              lightcolor=[("active", ACCENT_HOVER)], darkcolor=[("active", ACCENT_HOVER)],
              bordercolor=[("active", ACCENT_HOVER)])
    style.configure("Danger.TButton", foreground=ERROR)
    style.configure("Icon.TButton", font=(SYMBOL_FONT, 13), padding=(int(8 * s), int(2 * s)),
                    background=BG, bordercolor=BG, lightcolor=BG, darkcolor=BG, foreground=MUTED)
    style.map("Icon.TButton", background=[("active", SURFACE2)], foreground=[("active", FG)],
              lightcolor=[("active", SURFACE2)], darkcolor=[("active", SURFACE2)],
              bordercolor=[("active", SURFACE2)])

    style.configure("TCheckbutton", background=BG, foreground=FG, indicatorbackground=FIELD,
                    indicatorforeground="#ffffff", indicatorrelief="flat", focuscolor=BG,
                    upperbordercolor=BUTTON_BORDER, lowerbordercolor=BUTTON_BORDER,
                    indicatormargin=(0, 0, int(8 * s), 0))
    style.map("TCheckbutton",
              background=[("active", BG)],
              indicatorbackground=[("selected", ACCENT), ("active", SURFACE3)])

    style.configure("TSpinbox", fieldbackground=FIELD, background=BUTTON, foreground=FG,
                    arrowcolor=FG, bordercolor=BUTTON_BORDER, lightcolor=FIELD, darkcolor=FIELD,
                    padding=(int(6 * s), int(2 * s)))
    style.map("TSpinbox", fieldbackground=[("readonly", FIELD), ("disabled", BG)], foreground=[("disabled", DIM)])

    style.configure("Horizontal.TProgressbar", troughcolor=SURFACE2, background=ACCENT,
                    bordercolor=SURFACE2, lightcolor=ACCENT, darkcolor=ACCENT, thickness=int(6 * s))
    style.configure("Done.Horizontal.TProgressbar", background=SUCCESS, lightcolor=SUCCESS, darkcolor=SUCCESS)
    style.configure("Err.Horizontal.TProgressbar", background=WARNING, lightcolor=WARNING, darkcolor=WARNING)

    style.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
    try:
        line = font_obj(root, (FONT, 10)).metrics("linespace")
    except Exception:
        line = int(17 * s)
    style.configure("Treeview", background=SURFACE, fieldbackground=SURFACE, foreground=FG,
                    rowheight=int(line + 10 * s), borderwidth=0, font=(FONT, 10))
    style.map("Treeview", background=[("selected", SELECT)], foreground=[("selected", FG)])
    style.configure("Treeview.Heading", background=SURFACE2, foreground=MUTED, relief="flat",
                    bordercolor=SURFACE2, lightcolor=SURFACE2, darkcolor=SURFACE2,
                    font=(FONT, 9, "bold"), padding=(int(6 * s), int(4 * s)))
    style.map("Treeview.Heading", background=[("active", SURFACE3)])

    style.configure("Vertical.TScrollbar", troughcolor=SURFACE, background=SURFACE3, bordercolor=SURFACE,
                    lightcolor=SURFACE3, darkcolor=SURFACE3, arrowcolor=MUTED, gripcount=0)
    style.map("Vertical.TScrollbar", background=[("active", DIM)])
    style.configure("TSeparator", background=BORDER)
    style.configure("TRadiobutton", background=BG, foreground=FG, indicatorbackground=FIELD,
                    upperbordercolor=BUTTON_BORDER, lowerbordercolor=BUTTON_BORDER,
                    indicatorforeground="#ffffff", focuscolor=BG, indicatormargin=(0, 0, int(8 * s), 0))
    style.map("TRadiobutton", background=[("active", BG)],
              indicatorbackground=[("selected", ACCENT), ("active", SURFACE3)])
    style.configure("Border.TFrame", background=BORDER)
    return style


def show_error(title: str, message: str, parent=None) -> None:
    from tkinter import messagebox

    try:
        messagebox.showerror(title, message, parent=parent)
    except Exception:
        try:
            sys.stderr.write(f"{title}: {message}\n")
        except Exception:
            pass
