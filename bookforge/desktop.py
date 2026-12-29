"""Native desktop window wrapper for BookForge using pywebview (Edge WebView2)."""
import ctypes
import os
import sys
from pathlib import Path

from . import convert

APP_USER_MODEL_ID = "BookForge.Desktop.1"
DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 820
MIN_WIDTH = 720
MIN_HEIGHT = 500
MAX_PIXELS = 30000
BACKGROUND_COLOR = "#111113"
STORAGE_DIR = convert.ROOT / ".webview"


def _log(message, *, stderr=False):
    stream = sys.stderr if stderr else sys.stdout
    if stream is None:
        return
    try:
        print(message, file=stream, flush=True)
    except (OSError, ValueError):
        pass


def set_app_id():
    """Register BookForge's Windows AppUserModelID for taskbar icon and grouping."""
    if os.name != "nt":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except (AttributeError, OSError):
        pass


def _to_int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return int(round(value))
        except (ValueError, OverflowError):
            return None
    return None


def _enable_dpi_awareness():
    """pywebview does this too, but the saved bounds have to be checked before it starts."""
    if os.name == "nt":
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except (AttributeError, OSError):
            pass


def _dpi_scale():
    """Physical pixels per logical pixel. pywebview sizes windows in logical pixels."""
    if os.name == "nt":
        try:
            return (ctypes.windll.user32.GetDpiForSystem() or 96) / 96
        except (AttributeError, OSError):
            pass
    return 1.0


def _work_area(x, y, width, height):
    """Logical (left, top, right, bottom) of the usable area of the monitor nearest to a window."""
    if os.name != "nt":
        return None
    from ctypes import wintypes

    class MonitorInfo(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

    try:
        user32 = ctypes.WinDLL("user32")
        user32.MonitorFromRect.argtypes = [ctypes.POINTER(wintypes.RECT), wintypes.DWORD]
        user32.MonitorFromRect.restype = wintypes.HMONITOR
        user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MonitorInfo)]
        scale = _dpi_scale()
        rect = wintypes.RECT(*(int(v * scale) for v in (x, y, x + width, y + height)))
        info = MonitorInfo(cbSize=ctypes.sizeof(MonitorInfo))
        nearest = 2
        if not user32.GetMonitorInfoW(user32.MonitorFromRect(ctypes.byref(rect), nearest), ctypes.byref(info)):
            return None
        work = info.rcWork
        return tuple(int(v / scale) for v in (work.left, work.top, work.right, work.bottom))
    except (AttributeError, OSError, ctypes.ArgumentError):
        return None


def _fit_to_screen(width, height, x, y, area):
    """Shrink and move a window so all of it is inside area."""
    left, top, right, bottom = area
    width = max(MIN_WIDTH, min(width, right - left))
    height = max(MIN_HEIGHT, min(height, bottom - top))
    if x is not None and y is not None:
        x = max(left, min(x, right - width))
        y = max(top, min(y, bottom - height))
    return width, height, x, y


def _load_bounds(get_setting):
    width, height, x, y = DEFAULT_WIDTH, DEFAULT_HEIGHT, None, None
    if get_setting is not None:
        try:
            raw_w, raw_h, raw_x, raw_y = (
                _to_int(get_setting(key, None))
                for key in ("window_width", "window_height", "window_x", "window_y"))
        except Exception:
            raw_w = raw_h = raw_x = raw_y = None
        if raw_w is not None and MIN_WIDTH <= raw_w <= MAX_PIXELS:
            width = raw_w
        if raw_h is not None and MIN_HEIGHT <= raw_h <= MAX_PIXELS:
            height = raw_h
        if raw_x is not None and raw_y is not None and max(abs(raw_x), abs(raw_y)) <= MAX_PIXELS:
            x, y = raw_x, raw_y
    # The monitor it was last on may be gone, smaller, or scaled differently now.
    area = _work_area(x or 0, y or 0, width, height)
    return _fit_to_screen(width, height, x, y, area) if area else (width, height, x, y)


def _read_window_bounds(window):
    """Logical (width, height, x, y) the window has, or returns to, when not maximized."""
    try:
        native = window.native
        normal = native.WindowState.ToString() == "Normal"
        bounds = native.Bounds if normal else native.RestoreBounds
        scale = _dpi_scale()  # WinForms reports physical pixels
        return tuple(_to_int(v / scale) for v in (bounds.Width, bounds.Height, bounds.X, bounds.Y))
    except Exception:
        return None, None, None, None


def run_window(url, icon_path=None, on_close=None, get_setting=None, set_setting=None) -> bool:
    """Open BookForge in a native pywebview window.

    Returns True if pywebview ran the window lifecycle, or False if pywebview is
    unavailable or failed to initialize so the caller can fall back to a browser.
    """
    try:
        import webview
    except Exception as error:
        _log(f"pywebview unavailable, falling back to browser window: {error}", stderr=True)
        return False

    webview.settings["ALLOW_DOWNLOADS"] = True  # off by default, which silently blocks every download
    _enable_dpi_awareness()
    width, height, x, y = _load_bounds(get_setting)

    try:
        STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass

    try:
        window = webview.create_window(
            "BookForge",
            url,
            width=width,
            height=height,
            x=x,
            y=y,
            min_size=(MIN_WIDTH, MIN_HEIGHT),
            background_color=BACKGROUND_COLOR,
            text_select=True,
            confirm_close=False,
        )
    except Exception as error:
        _log(f"Could not create native window: {error}", stderr=True)
        return False

    if window is None:
        return False

    shown = False
    bounds_saved = False

    def _on_shown():
        nonlocal shown
        shown = True

    def _save_bounds():
        nonlocal bounds_saved
        if bounds_saved or set_setting is None:
            return
        w, h, pos_x, pos_y = _read_window_bounds(window)
        if w is None or h is None or w < MIN_WIDTH or h < MIN_HEIGHT:
            return
        try:
            set_setting("window_width", w)
            set_setting("window_height", h)
            if pos_x is not None and pos_y is not None:
                set_setting("window_x", pos_x)
                set_setting("window_y", pos_y)
            bounds_saved = True
        except Exception:
            pass

    try:
        window.events.shown += _on_shown
    except Exception:
        pass
    try:
        window.events.closing += _save_bounds
    except Exception:
        pass
    try:
        window.events.closed += _save_bounds
    except Exception:
        pass

    start_kwargs = {
        "gui": "edgechromium" if os.name == "nt" else None,
        "private_mode": False,
        "storage_path": str(STORAGE_DIR),
    }
    if icon_path is not None:
        candidate = Path(icon_path)
        if candidate.is_file():
            start_kwargs["icon"] = str(candidate)

    failed_init = False
    try:
        webview.start(**start_kwargs)
    except Exception as error:
        _log(f"Native window error: {error}", stderr=True)
        if not shown:
            failed_init = True
    finally:
        if not failed_init and on_close is not None:
            try:
                on_close()
            except Exception:
                pass

    return not failed_init
