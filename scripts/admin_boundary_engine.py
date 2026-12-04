"""Compatibility launcher for :mod:geocarto_pro.admin_boundary_engine.

The implementation lives in `src/geocarto_pro/admin_boundary_engine.py`.  This file keeps the
three historical launch styles working unchanged:

* `python scripts/admin_boundary_engine.py`
* `from scripts import admin_boundary_engine`
* `sys.path.insert(0, "scripts"); import admin_boundary_engine`
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from geocarto_pro import admin_boundary_engine as _impl  # noqa: E402

if __name__ == "__main__":
    _main = getattr(_impl, "main", None)
    if _main is not None:
        raise SystemExit(_main())
else:
    # Reuse the exact module object so monkeypatching module constants and any
    # module-level caches keeps behaving like the pre-migration code.
    sys.modules[__name__] = _impl
