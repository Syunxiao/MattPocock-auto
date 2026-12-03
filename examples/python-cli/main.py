#!/usr/bin/env python3
"""Tiny Python CLI with a dependency-free declared verification command."""
import sys

if len(sys.argv) == 2 and sys.argv[1] == "check":
    print("python-cli check passed")
elif len(sys.argv) == 2 and sys.argv[1] == "fail":
    print("python-cli intentional failure", file=sys.stderr)
    raise SystemExit(11)
else:
    print("Usage: python main.py <check|fail>", file=sys.stderr)
    raise SystemExit(2)
