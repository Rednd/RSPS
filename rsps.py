#!/usr/bin/env python3
"""Entry point:  python rsps.py [gui|host|join|list|master|detect|capture-args|config] ..."""

import sys

if sys.version_info < (3, 9):
    sys.exit("RSPS needs Python 3.9 or newer")

from rsps.cli import main

if __name__ == "__main__":
    main()
