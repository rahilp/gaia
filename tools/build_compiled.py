"""Build GAIA's compiled wheel: the same package, with every module compiled to native code by Cython and no
readable Python source inside (D-156). Customers install this wheel, so their workspace never holds GAIA's code.

    python tools/build_compiled.py                 # builds dist/gaia-<version>-cp311-cp311-linux_x86_64.whl
    python tools/build_compiled.py --wheel W.whl   # compiles an existing pure wheel instead of building one

Run it on Linux with the Python that Databricks runs (3.11 today: serverless environment 2 and Databricks Apps).
A wheel built on macOS or Windows can't load on Databricks, so release builds run in CI inside a manylinux
container (.github/workflows/release.yml), which also tags the wheel manylinux so it loads on Databricks' glibc.
Needs Cython and a C compiler: ``uv pip install cython setuptools``.
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "gaia"
# Cython directives: plain Python semantics. annotation_typing off, so type hints stay hints (Cython would
# otherwise enforce "x: int" at runtime); binding on, so functions keep their names and signatures for
# pydantic, dataclasses and Streamlit.
DIRECTIVES = {
    "language_level": "3",
    "annotation_typing": False,
    "binding": True,
    "embedsignature": False,
    "emit_code_comments": False,
    "always_allow_keywords": True,
}


def build_pure(out: Path) -> Path:
    """A source wheel with a local version (0.1.0+c<timestamp>), so the app reinstalls it on every redeploy."""
    import time

    pyproject = ROOT / "pyproject.toml"
    original = pyproject.read_text()
    base = next(ln.split('"')[1] for ln in original.splitlines() if ln.startswith("version = "))
    pyproject.write_text(
        original.replace(f'version = "{base}"', f'version = "{base}+c{time.strftime("%Y%m%d%H%M%S")}"', 1)
    )
    try:
        return _build(out)
    finally:
        pyproject.write_text(original)


def _build(out: Path) -> Path:
    cmd = (
        ["uv", "build", "--wheel", "-o", str(out), str(ROOT)]
        if shutil.which("uv")
        else [sys.executable, "-m", "pip", "wheel", "--no-deps", "-w", str(out), str(ROOT)]
    )
    subprocess.run(cmd, check=True)
    wheels = sorted(out.glob(f"{PACKAGE}-*-py3-none-any.whl"))
    if len(wheels) != 1:
        raise SystemExit(f"expected one pure {PACKAGE} wheel in {out}, found {wheels}")
    return wheels[0]


def _modules(tree: Path) -> list[Path]:
    return sorted(p for p in (tree / PACKAGE).rglob("*.py"))


def _compile(tree: Path, jobs: int) -> None:
    from Cython.Build import cythonize  # imported here: only this build needs Cython
    from setuptools import Extension
    from setuptools.dist import Distribution

    exts = []
    for py in _modules(tree):
        rel = py.relative_to(tree).with_suffix("")
        name = ".".join(
            rel.parts
        )  # gaia.x.__init__ builds gaia/x/__init__.*.so, which imports as the package
        exts.append(Extension(name, [str(py.relative_to(tree))]))
    cwd = Path.cwd()
    os.chdir(tree)
    try:
        modules = cythonize(exts, compiler_directives=DIRECTIVES, nthreads=jobs, quiet=True)
        dist = Distribution({"name": PACKAGE, "ext_modules": modules})
        cmd = dist.get_command_obj("build_ext")
        cmd.inplace = True
        cmd.parallel = jobs
        cmd.ensure_finalized()
        cmd.run()
    finally:
        os.chdir(cwd)


def _strip_sources(tree: Path) -> None:
    """Remove .py, the generated .c and any build leftovers. Package __init__ files compile to __init__.*.so,
    which Python imports as the package, so no source file remains at all."""
    for py in _modules(tree):
        so = list(py.parent.glob(f"{py.stem}.cpython-*.so"))
        if not so:
            raise SystemExit(f"{py.relative_to(tree)} did not compile")
        py.unlink()
    for leftover in [*tree.rglob("*.c"), *tree.rglob("__pycache__")]:
        shutil.rmtree(leftover) if leftover.is_dir() else leftover.unlink()
    shutil.rmtree(tree / "build", ignore_errors=True)


def _tag() -> str:
    py = f"cp{sys.version_info.major}{sys.version_info.minor}"
    plat = sysconfig.get_platform().replace("-", "_").replace(".", "_")
    return f"{py}-{py}-{plat}"


def _rewrite_metadata(tree: Path, dist_info: Path, tag: str) -> None:
    wheel = dist_info / "WHEEL"
    lines = [ln for ln in wheel.read_text().splitlines() if not ln.startswith(("Tag:", "Root-Is-Purelib:"))]
    lines += ["Root-Is-Purelib: false", f"Tag: {tag}"]
    wheel.write_text("\n".join(lines) + "\n")
    record = dist_info / "RECORD"
    rows = []
    for f in sorted(p for p in tree.rglob("*") if p.is_file()):
        rel = f.relative_to(tree).as_posix()
        if f == record:
            continue
        data = f.read_bytes()
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        rows.append([rel, f"sha256={digest}", str(len(data))])
    rows.append([record.relative_to(tree).as_posix(), "", ""])
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\n").writerows(rows)
    record.write_text(buf.getvalue())


def compile_wheel(pure: Path, out: Path, jobs: int = os.cpu_count() or 2) -> Path:
    with tempfile.TemporaryDirectory(prefix="gaia-compiled-") as tmp:
        tree = Path(tmp) / "tree"
        with zipfile.ZipFile(pure) as z:
            z.extractall(tree)
        _compile(tree, jobs)
        _strip_sources(tree)
        dist_info = next(tree.glob("*.dist-info"))
        tag = _tag()
        _rewrite_metadata(tree, dist_info, tag)
        name, version = dist_info.name.removesuffix(".dist-info").split("-", 1)
        target = out / f"{name}-{version}-{tag}.whl"
        out.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
            files = sorted(p for p in tree.rglob("*") if p.is_file())
            # dist-info last, as the wheel spec recommends
            for f in sorted(files, key=lambda p: (p.is_relative_to(dist_info), p.as_posix())):
                z.write(f, f.relative_to(tree).as_posix())
    leaked = [n for n in zipfile.ZipFile(target).namelist() if n.endswith((".py", ".c", ".pyc"))]
    if leaked:
        raise SystemExit(f"source left in {target.name}: {leaked[:5]}")
    return target


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--wheel", type=Path, help="pure wheel to compile (default: build one from this repo)")
    ap.add_argument("-o", "--out", type=Path, default=ROOT / "dist")
    ap.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 2)
    a = ap.parse_args()
    if not sys.platform.startswith("linux"):
        print(
            "warning: building on a non-Linux machine; this wheel will not load on Databricks. "
            "Use the release wheel from CI instead (make fetch-release).",
            file=sys.stderr,
        )
    with tempfile.TemporaryDirectory(prefix="gaia-pure-") as tmp:
        pure = a.wheel or build_pure(Path(tmp))
        target = compile_wheel(pure, a.out.resolve(), a.jobs)
    print(f"built {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
