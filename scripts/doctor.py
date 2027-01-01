"""Read-only checks for portable Tool-first skill integrations."""
import sys

sys.dont_write_bytecode = True

from tool_first.doctor import main

if __name__ == "__main__":
    raise SystemExit(main())
