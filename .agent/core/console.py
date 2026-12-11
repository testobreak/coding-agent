# core/console.py
#
# On Windows, when stdout/stderr are redirected to a pipe or file (subprocesses,
# log files, CI), Python encodes them with the ANSI code page (cp1252), so any
# print() containing an emoji or box-drawing character raises UnicodeEncodeError
# and aborts whatever was running. Call ensure_utf8_stdio() once at every entry
# point to make console output encoding-safe.

import sys


def ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
