#!/usr/bin/env python3
"""Command entrypoint for verified tool execution."""
import sys
from tool_first.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:] or ["demo"]))
