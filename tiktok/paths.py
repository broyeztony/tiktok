"""Paths shared by the source-checkout harness, independent of the working directory.

Runtime state stays in the checkout's ignored .local directory. Static UI assets
live beside their Python modules; operational data and scripts stay in the checkout.
"""
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent
ROOT = PACKAGE.parent
