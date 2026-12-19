"""Allow `python -m live_monitor` execution."""

from __future__ import annotations

import sys

from live_monitor.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
