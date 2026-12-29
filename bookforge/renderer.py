"""Keep native page decoding in one reusable child, outside the desktop process."""
import atexit
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

from . import convert, reader


def serve():
    # Reserve stdout for replies. A native library may print diagnostics to fd 1.
    replies = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    operations = {fn.__name__: fn for fn in (
        reader.book_info, reader.render_page, reader.page_words, reader.release
    )}
    for line in sys.stdin.buffer:
        name, folder, args = json.loads(line)
        try:
            result = operations[name](Path(folder), *args)
            if isinstance(result, bytes):
                replies.write(f"{len(result)}\n".encode())
                replies.write(result)
            else:
                replies.write(json.dumps({"result": result}, separators=(",", ":")).encode() + b"\n")
        except (FileNotFoundError, IndexError):
            replies.write(b'{"missing":true}\n')
        except Exception as error:
            replies.write(json.dumps({"error": str(error) or "Unreadable page"}).encode() + b"\n")
        replies.flush()


class Renderer:
    """Calls run serially on READER_WORKER. A timeout or broken pipe discards the child."""

    def __init__(self):
        self.process = None
        self.folder = None

    def close(self):
        proc, self.process = self.process, None
        self.folder = None
        if proc is not None:
            convert._finish(proc)
            try:
                proc.stdin.close()
            except OSError:
                pass  # the child may have closed its pipe mid-request
            proc.stdout.close()

    def close_book(self, folder):
        if self.folder == folder:
            self.close()

    def call(self, operation, folder, *args):
        if self.process is not None and self.process.poll() is not None:
            self.close()
        if self.process is None:
            if operation is reader.release:
                return True
            code = "import sys; sys.path.insert(0, sys.argv[1]); from bookforge.renderer import serve; serve()"
            self.process = convert._spawn(
                [sys.executable, "-P", "-c", code, str(convert.ROOT)], cwd=convert.ROOT,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        proc = self.process
        is_cover = operation is reader.render_page and args[1:] == (0, reader.COVER_WIDTH)
        if operation is not reader.release and (not is_cover or self.folder is None):
            self.folder = folder

        def stop_stalled_child():
            # On Windows python.exe may be a venv launcher. Stop its entire job.
            with convert._CHILDREN_LOCK:
                if proc in convert._CHILDREN:
                    convert._kill(proc, convert._CHILDREN[proc])

        watchdog = threading.Timer(90, stop_stalled_child)
        watchdog.daemon = True
        watchdog.start()
        try:
            proc.stdin.write(json.dumps([operation.__name__, str(folder), args]).encode() + b"\n")
            proc.stdin.flush()
            response = json.loads(proc.stdout.readline())
            if isinstance(response, int):
                if not 0 < response <= 64 * 1024 * 1024:
                    raise ValueError("Invalid image size")
                image = proc.stdout.read(response)
                if len(image) != response:
                    raise EOFError()
                return image
        except (OSError, ValueError, EOFError) as error:
            self.close()
            raise convert.ConversionError("Page renderer stopped. Retry the page or reopen the book.") from error
        finally:
            watchdog.cancel()
        if response.get("missing"):
            raise FileNotFoundError(folder)
        if "error" in response:
            raise convert.ConversionError(response["error"])
        return response["result"]


worker = Renderer()
atexit.register(worker.close)
