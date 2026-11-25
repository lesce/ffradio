# ffradio

A terminal Icecast player written in C. It uses FFmpeg libraries for streaming,
decoding and lossless remuxing to Matroska, and curses for the terminal UI.

## Build and run

The build needs a C11 compiler, make, pkg-config, ncurses, FFmpeg 5.1 or later,
SDL2, json-c and zlib.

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
./ffradio --visualizer
```

The optional visualizer draws a pixel-art satellite dish inside the terminal.
During playback, the dish sends two pulses diagonally into the sky. Run the
visualizer directly in Kitty, Ghostty, or iTerm2 3.6+. Press `l` to switch
between the dish and the pirate skull and crossbones.

### SSH

In a regular iTerm2, Kitty or Ghostty session, connect with `ssh -t` and run
`./ffradio --visualizer` on the remote host. Ffradio queries the local
terminal when SSH exposes only a generic terminal type such as
`xterm-256color`. If iTerm2 does not answer the query, run
`./ffradio --visualizer=iterm2` to select inline graphics explicitly.

### SSH and tmux

Use a current iTerm2, Kitty, or Ghostty as your local terminal, then connect
with `ssh -t` and open tmux on the remote host. In iTerm2, use a regular
terminal session and regular tmux attach, since this setup forwards graphics
through the terminal's escape sequences. Inside the pane that will run the
player, enable passthrough and start ffradio:

```sh
tmux set-option -p allow-passthrough on
LC_CTYPE=en_US.UTF-8 ./ffradio --visualizer
```

In iTerm2 use `./ffradio --visualizer=iterm2` inside tmux. This places the
image directly over the active pane. During playback, ffradio sends a looping
GIF that iTerm2 animates locally.
Use one attached tmux client and a normal attach session. If the client
cannot show the image at the pane's coordinates, ffradio shows the
terminal logo.

To pause visualizer updates when switching away from the iTerm2 tab, enable
tmux focus reporting with `tmux set-option -s focus-events on`, then detach
and reattach. Audio keeps playing while the tab is in the background.

The default tmux path uses Unicode placeholders and needs a UTF-8 locale
and 256-color support. Both paths need passthrough, and support one tmux layer.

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
starts a new file when the connection resumes. During playback, the pixel-art
antenna emits two expanding waves and the skull and crossbones turn together.

## Tests

```sh
make check
```

The smoke test generates a local audio fixture, runs three playback and recording
cycles using SDL's dummy driver, and checks the recorded codec with `ffprobe`.
To verify actual OpenBSD audio, run the player with `SDL_AUDIODRIVER=sndio`, play a
station, stop it, and play another station in the same process.
