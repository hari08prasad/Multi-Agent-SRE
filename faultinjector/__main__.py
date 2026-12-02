"""Module entry point for `python -m faultinjector`."""

import sys

from faultinjector.cli import main

if __name__ == "__main__":
    sys.exit(main())
