# ffradio

A terminal icecast/radio player built **directly on the FFmpeg libraries**
(`libavformat` / `libavcodec` / `libswresample` via [PyAV](https://github.com/pyav-org/pyav)),
with output straight to CoreAudio (`sounddevice`) — no `ffplay` subprocess.

## Why the rewrite

The original version ([`main.rb`](main.rb)) was a curses wrapper around
`ffplay`. That had a structural flaw worth fixing properly:

| | v1 (main.rb) | v2 (this) |
|---|---|---|
| Playback | `ffplay` subprocess | libav decode in-process |
| Stop | Ctrl+C (kills the whole app's subshell dance) | `s` key — clean thread teardown, app keeps running |
| Record | — | `r` — remuxes compressed packets to `.mka` (no re-encode) |
| Now playing | — | live icy `StreamTitle` from the stream itself |
| Info shown | raw ffmpeg stderr spam | only actionable stream info |
| Failure handling | dies silently / hangs | auto-reconnect with backoff, status shown in TUI |

## Language note

Using the FFmpeg *libraries* (not the CLI) means FFmpeg binding quality per
language decides the options. Rust was the classic answer but has no bindings
for FFmpeg 9 yet (and no toolchain was present); Go's bindings unverified for
9; C means reimplementing a TUI from scratch. **Python + PyAV** ships wheels
that bundle the exact FFmpeg in use (9.0.2), decodes at C speed, and keeps a
tiny dependency list. Sonically and API-wise you're still talking to FFmpeg
itself — PyAV is just the thinnest way there today.

## Platform notes (audio sinks)

The decoder pipeline is sink-agnostic (`app/audio.py`, two backends):

| Sink | Uses | Default on | OpenBSD sound |
|---|---|---|---|
| `portaudio` | PortAudio → CoreAudio/ALSA/PulseAudio | macOS | ✗ (no sndio backend) |
| `sdl` | SDL2 → **sndio** on OpenBSD, CoreAudio elsewhere | OpenBSD + other BSDs/Linux | ✓ |

Pick with `--sink portaudio` / `--sink sdl` / `--sink auto` (default).
The active backend is shown in the TUI's format line, e.g. `AAC · 44.1 kHz · 192 kbps · (sdl)`.

On OpenBSD, install the system dependencies with `pkg_add ffmpeg sdl2`, then
create the virtual environment as shown below. The pip install builds `av`
and `numpy` from source.

**OpenBSD build snag:** the ports' `ffmpeg` pkg-config files emit
`-Wl,-rpath-link,…` flags that PyAV's build script rejects
(`pkg-config returned flags we don't understand`). Shim pkg-config to
filter them while building:

```sh
mkdir -p ~/bin
printf '#!/bin/sh\nexec /usr/bin/pkg-config "$@" | sed -E "s/-Wl,-rpath-link,[^ ]*//g"\n' \
    > ~/bin/pkg-config
chmod +x ~/bin/pkg-config

PATH="$HOME/bin:$PATH" .venv/bin/pip install -r requirements.txt
```

(The dropped flags are link-time hints for /usr/local and X11 rpaths, which
are already in OpenBSD's default library search path — dropping them is safe.)

## Install & run

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python main.py
```

Optional:

```bash
.venv/bin/python main.py path/to/radios.json      # other stations file
.venv/bin/python main.py --record-dir ~/Music/ff  # where recordings go
.venv/bin/python main.py --sink sdl               # force SDL2 (sndio) output
FFRADIO_DEBUG=1 .venv/bin/python main.py          # periodic thread dumps (debugging)
```

## Keys

**Menu:** `↑/↓` or `j/k` select · `Enter` play · `q` quit (Ctrl+C too)

**Player:**

| Key | Action |
|-----|--------|
| `s` / `Esc` | stop, back to menu |
| `r` | toggle recording → `recordings/<Station>-<ts>-part1.mka` |
| `m` | mute |
| `+` / `-` (or `↑/↓`) | volume |
| `n` / `p` | next / previous station |
| `q` | stop and quit |

## What the TUI shows

Only what comes from the stream and is actionable:

- **station** and **title** — the live icy `StreamTitle`, plus name/genre
- **format** — codec, sample rate, bitrate (from icy headers or the codec)
- **elapsed + buffer** — listen time and network buffer depth
- **state** — connecting / buffering / playing / reconnecting, with errors
- **record** — live `●` indicator with the file being written

## Design

```
        UI thread (curses)                worker thread (one per session)
   ┌───────────────────────┐    play/stop flags   ┌──────────────────────────┐
   │  menu / now-playing   │ ───────────────────► │ av.open → demux packets  │
   │  keys: stop, record,  │ ◄─────────────────── │  → decode (libavcodec)   │
   │  volume, mute, switch │   Status snapshot    │  → resample to stereo    │
   └───────────────────────┘                      │  → ring buffer           │
                                                  └────────────┬─────────────┘
                                                recording taps │ packets (codec copy)
                                                               ▼
                              AudioSink (portaudio | SDL2) ◄─ buffer
                              callback pulls samples          → .mka remux
```

- **Stop is a flag flip + join.** No subprocess exists to kill, so Ctrl+C has
  nothing it can take down by accident.
- **Recording** happens before decode: compressed packets are remuxed with
  libavformat into Matroska — exact quality, any codec, tiny overhead.
- **Reconnect** with exponential backoff on any transport failure; if
  recording was active it continues into a new file segment.
- Tuning knobs live at the top of [`app/player.py`](app/player.py)
  (buffer depth, prefill, retry count, fallback sample rate).

## Tests

```bash
PYTHONPATH=. .venv/bin/python scripts/test_engine.py   # headless engine smoke test
PYTHONPATH=. .venv/bin/python scripts/test_tui.py      # drives the real TUI through a pty
```

Note: these play audio out loud for a few seconds.
