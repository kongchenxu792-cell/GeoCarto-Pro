"""Compatibility launcher for :mod:geocarto_pro.benchmark_experiments.

The implementation lives in `src/geocarto_pro/benchmark_experiments.py`.  This file keeps the
three historical launch styles working unchanged:

* `python scripts/benchmark_experiments.py`
* `from scripts import benchmark_experiments`
* `sys.path.insert(0, "scripts"); import benchmark_experiments`
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from geocarto_pro import benchmark_experiments as _impl  # noqa: E402

if __name__ == "__main__":
    _main = getattr(_impl, "main", None)
    if _main is not None:
        raise SystemExit(_main())
else:
    # Reuse the exact module object so monkeypatching module constants and any
    # module-level caches keeps behaving like the pre-migration code.
    sys.modules[__name__] = _impl