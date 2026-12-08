"""Allow `python -m agentic_sre` execution."""

from __future__ import annotations

import sys

from agentic_sre.cli import main

if __name__ == "__main__":
    sys.exit(main())
