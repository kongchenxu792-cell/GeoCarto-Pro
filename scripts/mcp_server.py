"""Compatibility launcher for :mod:geocarto_pro.mcp_server.

The implementation lives in `src/geocarto_pro/mcp_server.py`.  This file keeps the
three historical launch styles working unchanged:

* `python scripts/mcp_server.py`
* `from scripts import mcp_server`
* `sys.path.insert(0, "scripts"); import mcp_server`
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from geocarto_pro import mcp_server as _impl  # noqa: E402

if __name__ == "__main__":
    # Reuse the implementation's hardening so this historical entry point cannot
    # start under a cp936/gbk Windows code page and corrupt Chinese JSON-RPC.
    _ensure = getattr(_impl, "_ensure_stdio_utf8", None)
    if callable(_ensure):
        _ensure()
    _main = getattr(_impl, "main", None)
    if _main is not None:
        raise SystemExit(_main())
else:
    # Reuse the exact module object so monkeypatching module constants and any
    # module-level caches keeps behaving like the pre-migration code.
    sys.modules[__name__] = _impl