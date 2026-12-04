"""Compatibility launcher for :mod:geocarto_pro.map_qa_checker.

The implementation lives in `src/geocarto_pro/map_qa_checker.py`.  This file keeps the
three historical launch styles working unchanged:

* `python scripts/map_qa_checker.py`
* `from scripts import map_qa_checker`
* `sys.path.insert(0, "scripts"); import map_qa_checker`
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from geocarto_pro import map_qa_checker as _impl  # noqa: E402

if __name__ == "__main__":
    _main = getattr(_impl, "main", None)
    if _main is not None:
        raise SystemExit(_main())
else:
    # Reuse the exact module object so monkeypatching module constants and any
    # module-level caches keeps behaving like the pre-migration code.
    sys.modules[__name__] = _impl