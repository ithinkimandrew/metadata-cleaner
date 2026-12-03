"""Windows Explorer right-click menu integration (per-user, no admin/UAC).

Registers under ``HKEY_CURRENT_USER\\Software\\Classes``:

* ``*\\shell\\MetadataClearer``                -> "Clear Metadata" (files, any count)
* ``Directory\\shell\\MetadataClearer``        -> "Clear Metadata (Folder)"
* ``DesktopBackground\\Shell\\MetadataClearer`` -> "Metadata Clearer Settings..."

Usage:  python context_menu.py install | uninstall | status
"""
from __future__ import annotations

import os
import sys

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
APP_PATH = os.path.join(PROJECT_DIR, "app.py")
ICON_PATH = os.path.join(PROJECT_DIR, "assets", "icon.ico")
VERB = "MetadataClearer"

FILE_KEY = rf"Software\Classes\*\shell\{VERB}"
DIR_KEY = rf"Software\Classes\Directory\shell\{VERB}"
DESKTOP_KEY = rf"Software\Classes\DesktopBackground\Shell\{VERB}"
ALL_KEYS = (FILE_KEY, DIR_KEY, DESKTOP_KEY)


def _pythonw() -> str:
    """Prefer the project venv's windowless interpreter."""
    candidates = [
        os.path.join(PROJECT_DIR, ".venv", "Scripts", "pythonw.exe"),
        os.path.join(os.path.dirname(sys.executable), "pythonw.exe"),
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return sys.executable


def _q(s: str) -> str:
    return f'"{s}"'


def build_commands() -> dict[str, str]:
    py = _pythonw()
    return {
        FILE_KEY: f'{_q(py)} {_q(APP_PATH)} "%1"',
        DIR_KEY: f'{_q(py)} {_q(APP_PATH)} "%1"',
        DESKTOP_KEY: f'{_q(py)} {_q(APP_PATH)} --settings',
    }


def _ensure_icon() -> str:
    """Regenerate ``assets/icon.ico`` if it is missing (best effort: a missing
    icon only makes the menu entry icon-less, it must not block install)."""
    if os.path.isfile(ICON_PATH) and os.path.getsize(ICON_PATH) > 0:
        return ICON_PATH
    try:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "make_icon", os.path.join(PROJECT_DIR, "assets", "make_icon.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.ensure_icon(ICON_PATH)
    except (OSError, ImportError, AttributeError):
        return ICON_PATH


def _notify_shell() -> None:
    try:
        import ctypes

        SHCNE_ASSOCCHANGED = 0x08000000
        ctypes.windll.shell32.SHChangeNotify(SHCNE_ASSOCCHANGED, 0, None, None)
    except Exception:
        pass


def _delete_tree(root, path: str) -> None:
    import winreg

    try:
        with winreg.OpenKey(root, path, 0, winreg.KEY_READ | winreg.KEY_WRITE) as k:
            while True:
                try:
                    child = winreg.EnumKey(k, 0)
                except OSError:
                    break
                _delete_tree(root, path + "\\" + child)
        winreg.DeleteKey(root, path)
    except FileNotFoundError:
        pass


def install_context_menu() -> None:
    """Create/overwrite the per-user context menu entries."""
    if os.name != "nt":
        raise OSError("The context menu is only available on Windows.")
    import winreg

    icon = _ensure_icon()
    cmds = build_commands()
    entries = {
        FILE_KEY: ("Clear Metadata", {"MultiSelectModel": "Player"}),
        DIR_KEY: ("Clear Metadata (Folder)", {"MultiSelectModel": "Player"}),
        DESKTOP_KEY: ("Metadata Clearer Settings...", {}),
    }
    HK = winreg.HKEY_CURRENT_USER
    for key, (label, extra) in entries.items():
        _delete_tree(HK, key)  # start clean (removes stale values from old versions)
        with winreg.CreateKeyEx(HK, key, 0, winreg.KEY_WRITE) as k:
            winreg.SetValueEx(k, None, 0, winreg.REG_SZ, label)
            winreg.SetValueEx(k, "MUIVerb", 0, winreg.REG_SZ, label)
            winreg.SetValueEx(k, "Icon", 0, winreg.REG_SZ, icon)
            for name, val in extra.items():
                winreg.SetValueEx(k, name, 0, winreg.REG_SZ, val)
        with winreg.CreateKeyEx(HK, key + r"\command", 0, winreg.KEY_WRITE) as k:
            winreg.SetValueEx(k, None, 0, winreg.REG_SZ, cmds[key])
    _notify_shell()


def uninstall_context_menu() -> None:
    """Remove every entry this tool created (no orphaned keys)."""
    if os.name != "nt":
        return
    import winreg

    for key in ALL_KEYS:
        _delete_tree(winreg.HKEY_CURRENT_USER, key)
    _notify_shell()


def _read_command(key: str) -> str | None:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key + r"\command") as k:
            val, _ = winreg.QueryValueEx(k, None)
            return val
    except OSError:
        return None


def is_context_menu_installed() -> bool:
    if os.name != "nt":
        return False
    return _read_command(FILE_KEY) is not None and _read_command(DIR_KEY) is not None


def is_context_menu_current() -> bool:
    """Installed AND pointing at this copy of the app/interpreter."""
    if not is_context_menu_installed():
        return False
    cmds = build_commands()
    return all(_read_command(k) == cmds[k] for k in (FILE_KEY, DIR_KEY))


def _main(argv: list[str]) -> int:
    action = argv[0] if argv else "status"
    if action == "install":
        install_context_menu()
        print("Right-click menu installed for the current user.")
    elif action == "uninstall":
        uninstall_context_menu()
        print("Right-click menu removed.")
    elif action == "status":
        print("installed" if is_context_menu_installed() else "not installed")
        for k in ALL_KEYS:
            print(f"  HKCU\\{k}\\command = {_read_command(k)}")
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
