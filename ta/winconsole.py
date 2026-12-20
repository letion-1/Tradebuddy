"""Windows console fix: turn off Quick Edit mode for this window.

With Quick Edit on, a single click inside the console starts a text selection (the title changes to
"Select ...") and Windows pauses the program until you press Esc. The dashboard then stops loading.
"""
from __future__ import annotations

import sys


def disable_quick_edit() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        k = ctypes.windll.kernel32
        h = k.GetStdHandle(-10)                      # STD_INPUT_HANDLE
        mode = ctypes.c_uint32()
        if not k.GetConsoleMode(h, ctypes.byref(mode)):
            return False
        ENABLE_QUICK_EDIT, ENABLE_EXTENDED_FLAGS = 0x0040, 0x0080
        return bool(k.SetConsoleMode(h, (mode.value & ~ENABLE_QUICK_EDIT) | ENABLE_EXTENDED_FLAGS))
    except Exception:  # noqa: BLE001  (no console, e.g. run as a service)
        return False
