"""GeoCarto-Pro: AI Agent x ArcGIS Pro academic cartography engine.

The importable package keeps the original implementation modules while the
repository-level ``scripts/*.py`` files remain compatibility launchers.  Importing
this package has no ArcGIS dependency; ``arcpy`` and ``osgeo`` are still imported
lazily by the modules that need them.
"""

from __future__ import annotations

__version__ = "0.6.0"

__all__ = ["__version__"]
