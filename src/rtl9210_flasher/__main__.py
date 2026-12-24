"""Module entry point for ``python -m rtl9210_flasher``."""

from __future__ import annotations

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
