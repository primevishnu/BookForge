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
    ("calibre", "ebook-convert.exe", "calibre.msi",
     "https://github.com/kovidgoyal/calibre/releases/download/v9.21.0/calibre-64bit-9.21.0.msi",
     "7cf0b104dc427adebd89284b6d3324da687be29a14a956ec734c14557d9d682c"),
    ("djvulibre", "ddjvu.exe", "djvu.exe",
     "https://downloads.sourceforge.net/project/djvu/DjVuLibre_Windows/3.5.29%2B4.12/DjVuLibre-3.5.29_DjView-4.12_Setup.exe",
     "92233fbf891c63f3fb7a0b5e1ce108baa4c29a40c89a442d1313f883aae84670"),
)


def contains_executable(folder, executable):
    return any(path.is_file() for path in folder.rglob(executable))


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
    found = shutil.which("7z.exe")
    if found:
        return found
    for variable in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(variable)
        if base:
            candidate = Path(base) / "7-Zip" / "7z.exe"
            if candidate.is_file():
                return str(candidate)
    raise RuntimeError("DjVuLibre extraction requires 7z.exe. Put portable 7-Zip on PATH or use an existing installation.")


def setup_tool(name, executable, filename, url, expected):
    target = TOOLS / name
    if target.exists():
        if (CACHE / filename).exists():
            check_hash(CACHE / filename, expected)
        if not contains_executable(target, executable):
            raise RuntimeError(f"{target} exists without {executable}. Let any current extraction finish, then run setup again.")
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
            subprocess.run([find_7zip(), "x", "-y", f"-o{stage}", str(installer)], check=True)
        if not contains_executable(stage, executable):
            raise RuntimeError(f"Extraction did not produce {executable}.")
        try:
            stage.rename(target)
        except FileExistsError:
            if not contains_executable(target, executable):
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
    if not PYTHON.is_file() or not all(contains_executable(TOOLS / name, exe) for name, exe, *_ in PACKAGES):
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
