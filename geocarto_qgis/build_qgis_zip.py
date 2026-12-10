#!/usr/bin/env python3
"""Build the installable QGIS plugin ZIP with pure-stdlib static checks.

Usage:
    python geocarto_qgis/build_qgis_zip.py [--output path/to/geocarto_qgis.zip]
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT_OUTPUT = ROOT / "dist" / "geocarto_qgis.zip"
REQUIRED = (
    "__init__.py",
    "metadata.txt",
    "plugin.py",
    "qt_compat.py",
    "bridge_protocol.py",
    "http_server.py",
    "qgis_operations.py",
    "console_dialog.py",
)
IGNORED_DIRS = {"dist", "__pycache__", "tests", ".git"}
FORBIDDEN_IMPORTS = (
    re.compile(r"^\s*import\s+PyQt[56]\b", re.MULTILINE),
    re.compile(r"^\s*from\s+PyQt[56]\b", re.MULTILINE),
)
FORBIDDEN_PATHS = (
    re.compile(r"[A-Za-z]:\\\\Users\\\\"),
    re.compile(r"/Users/[^/\s]+/"),
    re.compile(r"C:\\\\Program Files"),
)
FORBIDDEN_EXEC = re.compile(r"(?<!\.)\bexec\s*\(")


def metadata() -> dict:
    values = {}
    for line in (ROOT / "metadata.txt").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith(("#", ";")):
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def source_files():
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file():
            continue
        if any(part in IGNORED_DIRS for part in path.relative_to(ROOT).parts):
            continue
        if path.suffix in (".pyc", ".zip", ".pyo"):
            continue
        yield path


def audit() -> list:
    problems = []
    meta = metadata()
    expected = {
        "name": "GeoCarto HTTP Bridge",
        "qgisMinimumVersion": "3.28",
        "supportsQt6": "True",
        "author": "kongchenxu792-cell",
        "email": "kongchenxu792@gmail.com",
        "repository": "https://github.com/kongchenxu792-cell/GeoCarto-Pro",
        "version": "0.8.1",
    }
    for key, value in expected.items():
        if meta.get(key) != value:
            problems.append("metadata.txt: %s must be %r (found %r)" % (key, value, meta.get(key)))
    for name in REQUIRED:
        if not (ROOT / name).is_file():
            problems.append("missing required plugin file: %s" % name)
    for path in source_files():
        if path.suffix != ".py":
            continue
        text = path.read_text(encoding="utf-8")
        for pattern in FORBIDDEN_IMPORTS:
            if pattern.search(text):
                problems.append("%s: direct PyQt5/PyQt6 import is forbidden" % path.name)
        if path.name == "build_qgis_zip.py":
            continue
        for pattern in FORBIDDEN_PATHS:
            if pattern.search(text):
                problems.append("%s: hard-coded personal path is forbidden" % path.name)
        try:
            tree = ast.parse(text)
        except SyntaxError as exc:
            problems.append("%s: syntax error: %s" % (path.name, exc))
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "exec":
                problems.append("%s: arbitrary exec() is forbidden" % path.name)
    protocol = (ROOT / "bridge_protocol.py").read_text(encoding="utf-8")
    if "QTcpServer" not in (ROOT / "http_server.py").read_text(encoding="utf-8"):
        problems.append("http_server.py must mount QTcpServer on the main event loop")
    if "pro_rect_to_qgis" not in protocol or "qgis_rect_to_pro" not in protocol:
        problems.append("bridge_protocol.py must expose the Pro/QGIS rect transforms")
    operations = (ROOT / "qgis_operations.py").read_text(encoding="utf-8")
    # QGIS 4.4 / PyQt6 aborts with 0xc0000005 when these SIP iterators are materialised.
    for forbidden in ("layout.items(", "in item.grids("):
        if forbidden in operations:
            problems.append("qgis_operations.py must not contain the crash-prone %r" % forbidden)
    for forbidden in ("north_arrow.svg", "compass_rose.svg"):
        if forbidden in operations:
            problems.append("qgis_operations.py must render the PNG north arrow, not %s" % forbidden)
    for asset in ("assets/north_arrow.png", "assets/compass_rose.png"):
        if not (ROOT / asset).is_file():
            problems.append("missing bundled high-resolution north arrow asset: %s" % asset)
    return problems


def build(output: Path) -> Path:
    problems = audit()
    if problems:
        raise SystemExit("GeoCarto QGIS plugin audit failed:\n- " + "\n- ".join(problems))
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in source_files():
            relative = path.relative_to(ROOT)
            archive.write(path, "geocarto_qgis/" + relative.as_posix())
    return output


def verify_zip(path: Path) -> list:
    problems = []
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
    if not names:
        return ["ZIP is empty"]
    if not all(name.startswith("geocarto_qgis/") for name in names):
        problems.append("all ZIP members must live under the top-level geocarto_qgis/ directory")
    for required in REQUIRED:
        if "geocarto_qgis/" + required not in names:
            problems.append("ZIP is missing geocarto_qgis/" + required)
    if any("/dist/" in name or "/__pycache__/" in name for name in names):
        problems.append("ZIP must not contain dist/ or __pycache__/")
    return problems


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    args = parser.parse_args(argv)
    output = Path(args.output)
    path = build(output)
    problems = verify_zip(path)
    if problems:
        for problem in problems:
            print("ERROR:", problem, file=sys.stderr)
        return 1
    print("QGIS plugin ZIP: %s (%d bytes)" % (path, path.stat().st_size))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
