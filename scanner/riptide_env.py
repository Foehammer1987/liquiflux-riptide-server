"""Setting names for the Riptide scanner.

Riptide was called X-Ray before 0.10.0. Every setting is read as RIPTIDE_<name> first and, when
that is unset, as the old XRAY_<name>, so an install set up before the rename keeps working.
Using an old name prints a one-line notice (once per name).
"""

import os
import sys

_noticed: set[str] = set()


def setting(name: str, default: str = "") -> str:
    """RIPTIDE_<name>, else XRAY_<name>, else default. Blank counts as unset."""
    v = os.environ.get("RIPTIDE_" + name, "").strip()
    if v:
        return v
    v = os.environ.get("XRAY_" + name, "").strip()
    if v:
        if name not in _noticed:
            _noticed.add(name)
            print(f"note: XRAY_{name} is the old name of RIPTIDE_{name}; it still works, but rename it", file=sys.stderr, flush=True)
        return v
    return default
