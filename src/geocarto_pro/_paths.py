"""Path resolution shared by source checkouts and installed packages.

The package is usable in three layouts:

* ``src/geocarto_pro`` in this repository (namespace import without installation);
* ``pip install -e .`` (editable install, still backed by ``src/geocarto_pro``);
* ``pip install .`` (wheel, only ``geocarto_pro`` and its packaged assets exist).

Asset lookups therefore prefer the repository ``assets/`` directory when a
``pyproject.toml`` is reachable, then fall back to the assets bundled inside the
installed package.  Nothing here imports ``arcpy``, ``osgeo`` or third-party
packages.
"""

from __future__ import annotations

from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent
PACKAGE_ASSETS_DIR = PACKAGE_ROOT / "assets"


def find_repo_root(start=None):
    """Return the nearest ancestor containing ``pyproject.toml``, or ``None``.

    ``start`` may be a file or a directory.  A directory that also contains
    ``AGENT_SKILL.md`` is preferred, which keeps the lookup unambiguous when a
    virtual environment or a build directory happens to carry its own
    ``pyproject.toml`` above the checkout.
    """
    start_path = Path(start).resolve() if start is not None else PACKAGE_ROOT
    if start_path.is_file():
        start_path = start_path.parent

    candidates = (start_path, *start_path.parents)
    for candidate in candidates:
        if (candidate / "pyproject.toml").is_file() and (candidate / "AGENT_SKILL.md").is_file():
            return candidate
    for candidate in candidates:
        if (candidate / "pyproject.toml").is_file():
            return candidate

    cwd = Path.cwd().resolve()
    if (cwd / "pyproject.toml").is_file():
        return cwd
    return None


def repo_root(start=None):
    """Return the detected repository root, falling back to the current directory."""
    return find_repo_root(start) or Path.cwd().resolve()


def asset_path(name):
    """Resolve one ``assets/*.json`` file for source and installed layouts.

    The repository copy wins when present so a source checkout edits the
    canonical data.  A wheel has no repository root, so the copy bundled in
    ``geocarto_pro/assets`` is returned instead.
    """
    repo = find_repo_root()
    if repo is not None and (repo / "scripts" / "mcp_server.py").is_file():
        canonical = repo / "assets" / name
        if canonical.is_file():
            return canonical
    return PACKAGE_ASSETS_DIR / name
