#!/usr/bin/env python3
"""Compatibility entrypoint for capability discovery."""
import sys
from tool_first.cli import main

if __name__ == "__main__":
    raise SystemExit(main(["scan", *sys.argv[1:]]))
