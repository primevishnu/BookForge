"""Bootstrap the local Python environment and portable converters on Windows."""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV = ROOT / ".venv"
PYTHON = ENV / "Scripts" / "python.exe"
CACHE = ROOT / "_dl"
TOOLS = ROOT / "tools"

PACKAGES = (
    ("calibre", ("ebook-convert.exe", "calibre-debug.exe"), "calibre.msi",
     "https://github.com/kovidgoyal/calibre/releases/download/v9.21.0/calibre-64bit-9.21.0.msi",
     "7cf0b104dc427adebd89284b6d3324da687be29a14a956ec734c14557d9d682c"),
    ("djvulibre", ("ddjvu.exe", "djvused.exe", "djvutxt.exe"), "djvu.exe",
     "https://downloads.sourceforge.net/project/djvu/DjVuLibre_Windows/3.5.29%2B4.12/DjVuLibre-3.5.29_DjView-4.12_Setup.exe",
     "92233fbf891c63f3fb7a0b5e1ce108baa4c29a40c89a442d1313f883aae84670"),
)
# Only fetched when 7-Zip is not installed. The small 7zr.exe can unpack the full 7-Zip,
# which is what unpacks DjVuLibre and reads .cbr and .cb7 comics.
SEVEN_ZIP = ("7zip", ("7z.exe", "7z.dll"), "7z-setup.exe",
             "https://github.com/ip7z/7zip/releases/download/25.01/7z2501-x64.exe",
             "78afa2a1c773caf3cf7edf62f857d2a8a5da55fb0fff5da416074c0d28b2b55f")
SEVEN_ZIP_BOOTSTRAP = ("7zr.exe", "https://github.com/ip7z/7zip/releases/download/25.01/7zr.exe",
                       "27cbe3d5804ad09e90bbcaa916da0d5c3b0be9462d0e0fb6cb54be5ed9030875")


def contains_executables(folder, names):
    return all(any(path.is_file() for path in folder.rglob(name)) for name in names)


def check_hash(path, expected):
    with path.open("rb") as source:
        actual = hashlib.file_digest(source, "sha256").hexdigest()
    if actual != expected:
        raise RuntimeError(f"SHA-256 mismatch for {path}. Remove this file and run setup again.")


def download(filename, url, expected):
    path = CACHE / filename
    if path.exists():
        check_hash(path, expected)
        return path
    CACHE.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="download-", dir=CACHE) as work:
        partial = Path(work) / filename
        print(f"Downloading {filename}...", flush=True)
        with urllib.request.urlopen(url, timeout=60) as response, partial.open("wb") as output:
            shutil.copyfileobj(response, output, length=1 << 20)
        check_hash(partial, expected)
        partial.replace(path)
    return path


def find_7zip():
    """Path of 7z.exe in tools or installed on this computer, or None."""
    portable = next((TOOLS / SEVEN_ZIP[0]).rglob("7z.exe"), None)
    if portable:
        return str(portable)
    found = shutil.which("7z.exe")
    if found:
        return found
    for variable in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(variable)
        if base:
            candidate = Path(base) / "7-Zip" / "7z.exe"
            if candidate.is_file():
                return str(candidate)
    return None


def setup_tool(name, executables, filename, url, expected):
    target = TOOLS / name
    if target.exists():
        if (CACHE / filename).exists():
            check_hash(CACHE / filename, expected)
        if not contains_executables(target, executables):
            raise RuntimeError(f"{target} exists without {' and '.join(executables)}. Let any current extraction finish, then run setup again.")
        return

    installer = download(filename, url, expected)
    TOOLS.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f"{name}-", dir=CACHE) as work:
        stage = Path(work) / name
        print(f"Extracting {name}...", flush=True)
        if name == "calibre":
            msiexec = Path(os.environ["SystemRoot"]) / "System32" / "msiexec.exe"
            subprocess.run([str(msiexec), "/a", str(installer), "/qn", "/norestart",
                            f"TARGETDIR={stage}"], check=True)
        else:
            unpacker = str(download(*SEVEN_ZIP_BOOTSTRAP)) if name == SEVEN_ZIP[0] else find_7zip()
            subprocess.run([unpacker, "x", "-y", f"-o{stage}", str(installer)], check=True)
        if not contains_executables(stage, executables):
            raise RuntimeError(f"Extraction did not produce {' and '.join(executables)}.")
        try:
            stage.rename(target)
        except FileExistsError:
            if not contains_executables(target, executables):
                raise


def parse_requirements(path):
    requirements = []
    for raw in path.read_text("utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if "==" in line:
            name, version = (part.strip() for part in line.split("==", 1))
            requirements.append((name, version))
        else:
            requirements.append((line, None))
    return requirements


def check_environment():
    if not PYTHON.is_file() or not all(contains_executables(TOOLS / name, exes) for name, exes, *_ in PACKAGES):
        return 1
    if not find_7zip():
        return 1
    requirements = parse_requirements(ROOT / "requirements.txt")
    check = (
        "import importlib.metadata as m, json, sys; "
        "reqs = json.loads(sys.argv[1]); "
        "bad = [n for n, v in reqs if v is not None and m.version(n) != v]; "
        "import pymupdf, webview; "
        "sys.exit(1 if bad else 0)"
    )
    result = subprocess.run([str(PYTHON), "-c", check, json.dumps(requirements)], capture_output=True)
    return result.returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Check the environment and portable tools")
    args = parser.parse_args()
    if args.check:
        return check_environment()

    if sys.platform != "win32" or sys.version_info < (3, 12) or sys.maxsize <= 2**32:
        print("Setup requires 64-bit Python 3.12 or later on Windows.", file=sys.stderr)
        return 1
    try:
        if not PYTHON.is_file():
            venv.EnvBuilder(with_pip=True).create(ENV)
        subprocess.run([str(PYTHON), "-m", "pip", "install", "-r", str(ROOT / "requirements.txt")], check=True)
        if not find_7zip():
            setup_tool(*SEVEN_ZIP)
        for package in PACKAGES:
            setup_tool(*package)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"Setup failed: {error}", file=sys.stderr)
        return 1
    launcher = ROOT / "BookForge.exe"
    if launcher.is_file():
        print("BookForge is ready. Double-click BookForge.exe (or start.bat).")
    else:
        print("BookForge is ready. Double-click start.bat.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
