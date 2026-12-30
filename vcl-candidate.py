#!/usr/bin/env python3
"""Compatibility launcher for tiktok.vcl_candidate; implementation lives in tiktok/."""
from pathlib import Path
import runpy
import sys

# Resolve the checkout even when invoked through `make install`'s symlink or with -I.
sys.path.insert(0, str(Path(__file__).resolve().parents[0]))

if __name__ == '__main__':
    runpy.run_module('tiktok.vcl_candidate', run_name='__main__')
