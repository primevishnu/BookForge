"""python -m bookforge                      open the app
python -m bookforge convert IN... -o DIR   batch convert files or folders to PDF"""
import argparse
import errno
import http.client
import os
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path

from . import convert, desktop, server

try:
    from . import db
except Exception:
    db = None

ICON_PATH = Path(__file__).resolve().parent / "assets" / "bookforge.ico"


def _write(message, *, stderr=False, flush=False):
    stream = sys.stderr if stderr else sys.stdout
    if stream is None:
        return
    try:
        print(message, file=stream, flush=flush)
    except (OSError, ValueError):
        pass


def _get_setting(key, default=None):
    if db is None:
        return default
    try:
        return db.get_setting(key, default)
    except Exception:
        return default


def _set_setting(key, value):
    if db is None:
        return
    try:
        db.set_setting(key, value)
    except Exception:
        pass


def open_window(url):
    """Use Edge or Chrome without browser chrome so it looks like a desktop app."""
    for variable in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        base = os.environ.get(variable)
        if not base:
            continue
        for relative in ("Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe"):
            exe = Path(base) / relative
            if exe.is_file():
                try:
                    subprocess.Popen([str(exe), f"--app={url}"])
                    return
                except OSError:
                    continue
    webbrowser.open(url)


def already_running(port):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request("GET", "/api/books", headers={"Connection": "close"})
        with connection.getresponse() as response:
            product = response.getheader("Server", "").partition(" ")[0]
            return response.status == 200 and product == server.Handler.server_version
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def batch(inputs, output):
    files = []
    for item in map(Path, inputs):
        if item.is_dir():
            files += sorted(p for p in item.rglob("*") if p.is_file() and convert.extension(p.name) in convert.ALL_EXTS)
        else:
            files.append(item)
    out_dir = Path(output)
    out_dir.mkdir(parents=True, exist_ok=True)
    failed = 0
    for source in files:
        target = out_dir / (source.stem + ".pdf")
        number = 2
        while target.exists():  # never overwrite an existing PDF
            target = out_dir / f"{source.stem} ({number}).pdf"
            number += 1
        try:
            convert.to_pdf(source, target)
            _write(f"OK    {source.name} -> {target.name}")
        except convert.ConversionError as error:
            failed += 1
            _write(f"FAIL  {source.name}: {error}")
    _write(f"{len(files) - failed} converted, {failed} failed")
    return 1 if failed else 0


def _serve_fallback(app, url, *, open_browser, shutdown):
    opener = None
    if open_browser:
        opener = threading.Timer(0.3, open_window, [url])
        opener.daemon = True
        opener.start()
    try:
        app.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if opener is not None:
            opener.cancel()
        shutdown(stop_loop=False)


def main():
    parser = argparse.ArgumentParser(prog="bookforge", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-window", action="store_true")
    parser.add_argument("--browser", action="store_true",
                        help="Open BookForge in an Edge/Chrome app window instead of the native window")
    commands = parser.add_subparsers(dest="command")
    convert_cmd = commands.add_parser("convert")
    convert_cmd.add_argument("inputs", nargs="+")
    convert_cmd.add_argument("-o", "--output", default="pdf")
    args = parser.parse_args()

    if args.command == "convert":
        return batch(args.inputs, args.output)

    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")

    use_native = not args.no_window and not args.browser
    if use_native:
        desktop.set_app_id()

    try:
        app = server.create_server(args.port)
    except OSError as error:
        bind_error = (error.errno in (errno.EACCES, errno.EADDRINUSE)
                      or getattr(error, "winerror", None) in (10013, 10048))
        if bind_error and args.port and already_running(args.port):
            if not args.no_window:
                open_window(f"http://127.0.0.1:{args.port}/")
            return 0
        _write(f"Could not start BookForge on port {args.port}: {error}", stderr=True)
        return 1

    url = f"http://127.0.0.1:{app.server_port}/"
    _write(f"BookForge is running at {url}  (press Ctrl+C or close this console to stop)", flush=True)

    shutdown_lock = threading.Lock()
    shut_down = False

    def shutdown(*, stop_loop=True):
        nonlocal shut_down
        with shutdown_lock:
            if shut_down:
                return
            shut_down = True
        # Native libraries may be stuck in a non-interruptible call. Only the
        # standalone CLI owns this process, never terminate an embedding host.
        if __name__ == "__main__":
            watchdog = threading.Timer(5, os._exit, args=(0,))
            watchdog.daemon = True
            watchdog.start()
        server.STOPPING.set()
        if stop_loop:
            try:
                app.shutdown()
            except Exception:
                pass
        try:
            server.shutdown_workers()
        finally:
            try:
                if db is not None:
                    db.close_all()
            finally:
                app.server_close()

    if not use_native:
        _serve_fallback(app, url, open_browser=not args.no_window, shutdown=shutdown)
        return 0

    server_thread = threading.Thread(target=app.serve_forever, name="bookforge-server", daemon=True)
    server_thread.start()
    ran_native = False
    try:
        ran_native = desktop.run_window(
            url,
            icon_path=ICON_PATH,
            on_close=shutdown,
            get_setting=_get_setting,
            set_setting=_set_setting,
        )
    except KeyboardInterrupt:
        shutdown()
        server_thread.join(timeout=2.0)
        return 0

    if ran_native:
        shutdown()
        server_thread.join(timeout=2.0)
        return 0

    try:
        app.shutdown()
    except Exception:
        pass
    server_thread.join(timeout=2.0)
    _serve_fallback(app, url, open_browser=True, shutdown=shutdown)
    return 0


if __name__ == "__main__":
    sys.exit(main())
