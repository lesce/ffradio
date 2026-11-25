# ffradio

A terminal Icecast player written in C. It uses FFmpeg libraries for streaming,
decoding and lossless remuxing to Matroska, and curses for the terminal UI.

## Build and run

The build needs a C11 compiler, make, pkg-config, ncurses, FFmpeg 5.1 or later,
SDL2 and json-c.

### OpenBSD

Install the packages for your OpenBSD release. The compiler, make, pkg-config
and curses come from the base system.

```sh
doas pkg_add ffmpeg sdl2 json-c
make
LC_CTYPE=en_US.UTF-8 ./ffradio --sink sdl
```

SDL2 uses sndio on OpenBSD. The player pauses and reuses the same device
across station changes. To select a specific sndio device, set `AUDIODEVICE`
before launching. The format line reports the active SDL audio driver.

### macOS

```sh
brew install ffmpeg sdl2 json-c pkgconf
make
./ffradio
```

On other Unix systems, install the same libraries and their development
headers through your package manager. For an optional PortAudio build, install
its development package before running `make clean && make`. Auto mode tries
PortAudio first on macOS when built with it and SDL2 first elsewhere. OpenBSD
builds use SDL2.

```sh
./ffradio path/to/radios.json
./ffradio --record-dir ~/Music/ff
./ffradio --sink auto
```

The station file is a JSON object mapping station names to stream URLs.
By default, the player looks for `radios.json` next to the executable.
Set `FFRADIO_DEBUG=1` to print FFmpeg warnings to stderr.

## Keys

| Key | Action |
|-----|--------|
| ↑/↓ or j/k | Select a station in the menu |
| Enter | Play the selected station |
| s or Esc | Stop and return to the menu |
| n or p | Switch to the next or previous station |
| +/− or ↑/↓ | Adjust volume during playback |
| m | Toggle mute |
| r | Toggle recording |
| l | Switch between the radio logo and the skull |
| q or Ctrl+C | Quit |

The now-playing panel shows the live ICY title, stream format, buffer and
connection status. A new non-empty title on the same connection marks the end of
the previous track. The twenty most recent completed tracks stay in memory
across station switches until the app exits.

Recording copies the original compressed packets into `recordings/*.mka`.
If the stream drops, playback retries with backoff and an active recording
starts a new file when the connection resumes. Both logos animate during
playback.

## Tests

```sh
make check
```

The smoke test generates a local audio fixture, runs three playback and recording
cycles using SDL's dummy driver, and checks the recorded codec with `ffprobe`.
To verify actual OpenBSD audio, run the player with `SDL_AUDIODRIVER=sndio`, play a
station, stop it, and play another station in the same process.
