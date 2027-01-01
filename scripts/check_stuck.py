#!/usr/bin/env python3
"""Compatibility entrypoint for the shared progress monitor."""
import sys
from tool_first.cli import main

if __name__ == "__main__":
    raise SystemExit(main(["check", *sys.argv[1:]]))
