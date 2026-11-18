"""ffradio — an icecast player built directly on the FFmpeg libraries.

Replaces the original ffplay-wrapper (main.rb): instead of shelling out to a
subprocess that can only be stopped with Ctrl+C, playback runs in-process on
FFmpeg's libav libraries and exposes real controls (stop, record, volume,
mute) plus live stream metadata.

Modules:
    config  -- stations file loading (radios.json, unchanged format)
    player  -- playback engine: demux/decode/resample via libav, recording
               via libavformat remuxing
    audio   -- sink backends: sounddevice/PortAudio (native macOS/Linux)
               and SDL2 (sndio on OpenBSD)
    tui     -- curses interface (station menu + now-playing view)
"""

__version__ = "2.0.0"
