#!/usr/bin/env python3
"""ffradio — icecast player on the FFmpeg libraries. Entry point."""

from __future__ import annotations

import argparse
import faulthandler
import os
import sys
import tempfile

from app import __version__
from app.config import ConfigError, load_radios


def main() -> None:
    ap = argparse.ArgumentParser(
        prog="ffradio",
        description="Play icecast streams via the FFmpeg libraries (in-process), "
                    "with stop/record controls and a live-metadata TUI.",
    )
    ap.add_argument("stations", nargs="?", default=None,
                    help="path to a stations JSON file (default: radios.json)")
    ap.add_argument("--record-dir", default="recordings",
                    help="where recordings are written (default: ./recordings)")
    ap.add_argument("--sink", default=None, choices=["auto", "portaudio", "sdl"],
                    help="audio backend (default: auto — portaudio on macOS, "
                         "SDL2 elsewhere; SDL2 uses sndio on OpenBSD)")
    ap.add_argument("--trace", metavar="FILE", help="write playback diagnostics to a new JSONL file")
    ap.add_argument("--version", action="version", version=f"ffradio {__version__}")
    args = ap.parse_args()

    # FFRADIO_DEBUG=1 → periodic thread dumps, helps debugging freezes
    if os.environ.get("FFRADIO_DEBUG"):
        faulthandler.dump_traceback_later(20, repeat=True,
                                          file=open(tempfile.gettempdir() + "/ffradio_debug.log", "w"))

    try:
        radios = load_radios(args.stations)
    except ConfigError as exc:
        sys.exit(f"error: {exc}")

    record_dir = os.path.abspath(args.record_dir)
    sink = None if args.sink in (None, "auto") else args.sink
    from app.trace import PlaybackTrace
    from app.tui import run

    trace = None
    if args.trace is not None:
        try:
            trace = PlaybackTrace(args.trace)
        except OSError as exc:
            ap.error(f"cannot create trace file: {exc}")
    try:
        run(radios, record_dir, sink=sink, trace=trace)
    finally:
        if trace is not None:
            trace.close()
            if trace.error is not None:
                print(f"ffradio: trace: {trace.error}", file=sys.stderr)


if __name__ == "__main__":
    main()
