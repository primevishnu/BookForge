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


def _load_bounds(get_setting):
    width = DEFAULT_WIDTH
    height = DEFAULT_HEIGHT
    x = None
    y = None
    if get_setting is None:
        return width, height, x, y

    try:
        raw_w = _to_int(get_setting("window_width", DEFAULT_WIDTH))
        raw_h = _to_int(get_setting("window_height", DEFAULT_HEIGHT))
        raw_x = _to_int(get_setting("window_x", None))
        raw_y = _to_int(get_setting("window_y", None))
    except Exception:
        return width, height, x, y

    if raw_w is not None and raw_w >= MIN_WIDTH:
        width = raw_w
    if raw_h is not None and raw_h >= MIN_HEIGHT:
        height = raw_h
    if raw_x is not None and raw_y is not None and raw_x > -10000 and raw_y > -10000:
        x, y = raw_x, raw_y
    return width, height, x, y


def _read_window_bounds(window):
    native = getattr(window, "native", None)
    if native is not None:
        try:
            state = native.WindowState.ToString()
            if state in ("Maximized", "Minimized"):
                bounds = native.RestoreBounds
                return (
                    _to_int(bounds.Width),
                    _to_int(bounds.Height),
                    _to_int(bounds.X),
                    _to_int(bounds.Y),
                )
        except Exception:
            pass
    try:
        return (
            _to_int(window.width),
            _to_int(window.height),
            _to_int(window.x),
            _to_int(window.y),
        )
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
            if pos_x is not None and pos_y is not None and pos_x > -10000 and pos_y > -10000:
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
