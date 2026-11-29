"""Prepare and verify the Python runtime Terminal runs from the project.

A relocatable CPython (python-build-standalone, as uv installs it) with the
locked dependencies in its own site-packages, and a .pth that imports
Terminal's Python code from the project's sources and build: a change to
them needs only a Lab restart, never this script again. No virtual environment: a venv records absolute paths, the
standalone interpreter finds its prefix from where it is. Programs run as
`python3 -I -B -m <module>`: no user site, no environment, no bytecode written
into a signed or shared installation.
"""
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile

from generated_resources import publish_tree
import runtime_manifest


ROOT = Path(__file__).resolve().parents[2]
PROJECT = ROOT / "apps/services/lab"
DESTINATION = ROOT / "build/electron-resources/python"
PYTHON = "3.12.12"
SITE = "lib/python3.12/site-packages"
# Parts of the standalone distribution nothing in Terminal uses.
UNUSED = ["include", "share", "lib/python3.12/test", "lib/python3.12/idlelib",
          "lib/python3.12/tkinter", "lib/python3.12/turtledemo", "lib/python3.12/ensurepip",
          "lib/python3.12/lib2to3",
          # Linux's link-time copy; the interpreter loads libpython3.12.so.1.0. On
          # macOS libpython3.12.dylib is the library the interpreter loads.
          "lib/libpython3.12.so",
          # The stable-ABI shim for embedding; no extension here loads it.
          "lib/libpython3.so"]


def executable(directory=DESTINATION):
    return directory / "bin/python3"


def library_directories(directory=DESTINATION):
    """Where the runtime's own shared libraries live, for dependency analysis."""
    return [directory / "lib", *sorted((directory / SITE).glob("*.libs"))]


def source_path(build):
    return "".join(f"{path}\n" for path in (
        PROJECT, ROOT / "apps/services/common/python",
        build / "generated-python", build / "engine-python"))


def verify(directory=DESTINATION, build=None):
    build = build or Path(os.environ.get("ASTERION_CPP_BUILD", ROOT / "build/Debug"))
    if not (directory / "manifest.json").is_file():
        raise ValueError("Python runtime missing; run pnpm prepare:python")
    manifest = json.loads((directory / "manifest.json").read_text())
    if manifest["platform"] != [sys.platform, platform.machine()]:
        raise ValueError("Python runtime is built for another platform; run pnpm prepare:python")
    if not executable(directory).is_file() or not os.access(executable(directory), os.X_OK):
        raise ValueError("Bundled Python is not executable")
    if manifest["python"] != PYTHON:
        raise ValueError("Python runtime needs updating")
    if (directory / SITE / "asterion-source.pth").read_text() != source_path(build):
        raise ValueError("Python runtime does not use the current project and build")
    if (directory / "uv.lock").read_bytes() != (PROJECT / "uv.lock").read_bytes():
        raise ValueError("Python runtime dependencies need updating")


def ensure(build):
    try:
        verify(DESTINATION, build)
    except (FileNotFoundError, ValueError):
        print("Preparing Python runtime for the current project and dependencies", flush=True)
        prepare(build)
    else:
        if not (runtime_manifest.DESTINATION / "manifest.json").is_file():
            runtime_manifest.main()
        application_code(build, runtime_manifest.DESTINATION / "app")


def application_code(build: Path, target: Path):
    """The Terminal's own Python code: lab, its protocol types and the
    backtest engine built for this interpreter."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".application-", dir=target.parent) as temporary:
        prepared = Path(temporary) / "app"
        prepared.mkdir()
        shutil.copytree(build / "generated-python/asterion", prepared / "asterion")
        for engine in (build / "engine-python").glob("asterion_engine.*"):
            shutil.copy2(engine, prepared / engine.name)
        shutil.copytree(PROJECT / "asterion_lab", prepared / "asterion_lab",
                        ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(ROOT / "apps/services/common/python/asterion_strategy",
                        prepared / "asterion_strategy",
                        ignore=shutil.ignore_patterns("__pycache__"))
        product = json.loads((build / "product.json").read_text())
        (prepared / "asterion_lab/version.py").write_text(
            f"VERSION = {product['version']!r}\n"
            f"COMMIT = {product['commit']!r}\n"
            f"TRADING_PROTOCOL = {product['trading_protocol']!r}\n"
            f"WAREHOUSE_PROTOCOL = {product['warehouse_protocol']!r}\n")
        publish_tree(prepared, target)


def prepare(build=None):
    if (sys.platform, platform.machine()) not in (("linux", "x86_64"), ("darwin", "arm64")):
        raise SystemExit("The Python runtime supports Linux x86_64 and macOS Apple Silicon")
    build = build or Path(os.environ.get("ASTERION_CPP_BUILD", ROOT / "build/Debug"))
    environment = dict(os.environ, MACOSX_DEPLOYMENT_TARGET="13.0")

    def run(args, **options):
        return subprocess.run(list(map(str, args)), cwd=ROOT, check=True, env=environment, **options)

    # Development builds prepare dependencies explicitly; installed apps use PythonRuntime.
    run(["uv", "python", "install", PYTHON])
    found = run(["uv", "python", "find", "--no-project", PYTHON], capture_output=True, text=True)
    standalone = Path(found.stdout.strip()).resolve().parents[1]
    # The backtest engine is built for this interpreter's headers.
    run(["cmake", build, f"-DASTERION_PYTHON_HOME={standalone}"])
    run(["cmake", "--build", build, "--target", "asterion_python_protocol", "asterion_engine"])
    requirements = run(["uv", "export", "--project", PROJECT, "--frozen", "--only-group", "runtime",
                        "--quiet"], capture_output=True, text=True).stdout
    staging = ROOT / "build/python"
    staging.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="prepare-", dir=staging) as temporary:
        temporary = Path(temporary)
        prepared = temporary / "python"
        # Symlinks dereferenced: packaging owns one regular tree.
        shutil.copytree(standalone, prepared)
        (prepared / "lib/python3.12/EXTERNALLY-MANAGED").unlink(missing_ok=True)
        for name in UNUSED:
            path = prepared / name
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
        for pattern in ("lib/libtcl*", "lib/libtk*", "lib/tcl*", "lib/tk*", "lib/itcl*",
                        "lib/thread*", "lib/python3.12/lib-dynload/_tkinter*"):
            for path in prepared.glob(pattern):
                shutil.rmtree(path) if path.is_dir() else path.unlink()
        locked = temporary / "requirements.txt"
        locked.write_text(requirements)
        python = executable(prepared)
        # Install only platform wheels pinned by the lock.
        run(["uv", "pip", "install", "--python", python, "--require-hashes",
             "--only-binary=:all:",
             "--no-python-downloads", "--python-platform",
             "aarch64-apple-darwin" if sys.platform == "darwin" else "x86_64-manylinux_2_28",
             "-r", locked])
        # Polars needs one CPU runtime: the compatible one, not the default AVX2 build.
        run(["uv", "pip", "uninstall", "--python", python, "polars-runtime-32"])
        site = prepared / SITE
        (site / "asterion-source.pth").write_text(source_path(build))
        shutil.copyfile(PROJECT / "uv.lock", prepared / "uv.lock")
        # Installed command scripts name the staging interpreter, and nothing
        # installs packages into a prepared runtime: keep the interpreter only.
        for path in (prepared / "bin").iterdir():
            if path.name not in ("python3", "python3.12"):
                path.unlink()
        for path in [prepared / "share", prepared / "lib/pkgconfig", *site.glob("pip"),
                     *site.glob("pip-*.dist-info"), *prepared.glob("lib/python3.12/config-*"),
                     *prepared.rglob("__pycache__")]:
            shutil.rmtree(path)
        (prepared / "manifest.json").write_text(json.dumps(
            {"platform": [sys.platform, platform.machine()], "python": PYTHON}, indent=2) + "\n")
        verify(prepared, build)
        # The relocated runtime imports Terminal's Python code without a system Python.
        run([python, "-I", "-B", "-c", "import asterion_engine, asterion_lab.__main__"])
        DESTINATION.parent.mkdir(parents=True, exist_ok=True)
        publish_tree(prepared, DESTINATION)
    print(f"Prepared offline Python runtime: {DESTINATION}")
    # What an installed application ships instead: the manifest the first
    # launch installs from, and its own code beside it.
    runtime_manifest.main()
    application_code(build, runtime_manifest.DESTINATION / "app")
    print(f"Prepared the first-launch runtime manifest: {runtime_manifest.DESTINATION}")


if __name__ == "__main__":
    prepare()
