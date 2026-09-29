#!/usr/bin/env python3
"""Maintainer CLI: fetch a Codex build and extract the Computer Use runtime.

The implementation lives in lib/vendor_fetch.py, because the shipped single-file
artifact exposes the same operation as `cua.py --fetch-vendor`. One
implementation on purpose: a second copy would drift (AGENTS.md invariant 7b).

The only difference between the two entry points is the default destination —
this one provisions the checkout, the artifact provisions the per-user install.

    python3 tools/fetch-vendor.py --list                    # what is published
    python3 tools/fetch-vendor.py --dry-run                 # plan only
    python3 tools/fetch-vendor.py                           # verified -> vendor/macos
    python3 tools/fetch-vendor.py --latest --force
    python3 tools/fetch-vendor.py --from-app                # offline, from installed Codex
    python3 tools/fetch-vendor.py --check vendor/macos      # re-verify a tree
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lib import vendor_fetch

DEFAULT_DEST = os.path.join(ROOT, "vendor", "macos")


if __name__ == "__main__":
    sys.exit(vendor_fetch.main(default_dest=DEFAULT_DEST))
