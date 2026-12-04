# ffradio
![screenshot](image.png)
A terminal icecast/radio player built **directly on the FFmpeg libraries**
(`libavformat` / `libavcodec` / `libswresample` via [PyAV](https://github.com/pyav-org/pyav)),
with output straight to CoreAudio (`sounddevice`) — no `ffplay` subprocess.

| | v1 (main.rb) | v2 (this) |
|---|---|---|
| Playback | `ffplay` subprocess | libav decode in-process |
| Stop | Ctrl+C (kills the whole app's subshell dance) | `s` key — clean thread teardown, app keeps running |
| Record | — | `r` — remuxes compressed packets to `.mka` (no re-encode) |
| Now playing | — | live icy `StreamTitle` from the stream itself |
| Info shown | raw ffmpeg stderr spam | only actionable stream info |
| Failure handling | dies silently / hangs | auto-reconnect with backoff, status shown in TUI |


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
pkg_add py3-numpy
python3 -m venv --system-site-packages .venv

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

## Trace audio dropouts

```sh
.venv/bin/python main.py --trace "ffradio-$(date +%Y%m%d-%H%M%S).jsonl"
```

Play a station as usual and press `!` right after you hear a dropout. Quit with
`q` to finish writing the trace. The file records stream reads, decoding, PCM
buffering, SDL queue timing, terminal redraws, and process CPU and scheduling
samples. Station URLs, station names, track titles, and audio stay out of the
trace.

On OpenBSD, you can collect a host-wide sample alongside the trace in a second
shell. Start it just before playing and stop it with Ctrl+C after the dropout.

```sh
{
    date -u '+%Y-%m-%dT%H:%M:%SZ'
    vmstat -w 1
} > ffradio-vmstat.txt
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
- **track history** — up to 20 completed tracks across stations, newest first,
  kept until the app exits. A new ICY title on the same stream marks the end
  of the previous track.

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
                              outputs PCM samples             → .mka remux
```

- **Stop and station switching** cancel the current session without waiting
  for the stream to respond. The UI stays responsive while the worker cleans up.
- **Buffering** starts playback with 2 seconds of audio and can hold 4 seconds.
  After an underrun, playback waits for 150 ms of audio before resuming.
- **SDL2 output** keeps up to 200 ms of audio in SDL's native queue so short
  delays in Python do not interrupt delivery to the audio device. Volume and
  mute changes apply as the queue refills.
- **Recording** remuxes the original compressed packets into Matroska without
  re-encoding.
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
