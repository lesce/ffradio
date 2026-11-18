"""Audio output abstractions.

The decoder pipeline is sink-agnostic: it produces interleaved stereo
float32 and asks whichever sink is active to pull it. Two backends ship:

* :class:`PortAudioSink` — `sounddevice` (PortAudio). Native CoreAudio on
  macOS; standard on Linux (ALSA/PulseAudio). **Does not work on OpenBSD**:
  PortAudio has no sndio backend (there is no OSS emulation to lean on).
* :class:`SDLSink` — SDL2 audio (pysdl2). SDL ships an ``sndio`` backend on
  OpenBSD, so this is the way to get sound there; also fine on macOS/Linux.

``create_sink`` tries backends in a preference order (auto = native-first)
and falls through to the next candidate when one cannot be initialised
(missing library, no usable device, unsupported rate).
"""

from __future__ import annotations

import sys
from typing import Callable

import numpy as np


class SinkError(Exception):
    """A sink backend could not be initialised or used."""


class PortAudioSink:
    """sounddevice/PortAudio output. `fill_fn(frames) -> (frames, 2) f32`."""

    name = "portaudio"

    def __init__(self, rate: int, channels: int,
                 fill_fn: Callable[[int], np.ndarray]):
        import sounddevice as sd
        self._sd = sd
        self._fill_fn = fill_fn
        self._stream = sd.OutputStream(
            samplerate=rate, channels=channels, dtype="float32",
            blocksize=0, callback=self._cb)
        self.samples = 1024  # not used by PortAudio; informational

    def _cb(self, outdata, frames, _time, _status_flags):
        outdata[:] = self._fill_fn(frames)

    def start(self) -> None:
        self._stream.start()

    def stop(self) -> None:
        try:
            self._stream.stop(ignore_errors=True)
        except self._sd.PortAudioError:
            pass

    def close(self) -> None:
        try:
            self._stream.close()
        except Exception:
            pass


class SDLSink:
    """SDL2 audio output (uses sndio on OpenBSD, CoreAudio on macOS)."""

    name = "sdl"

    def __init__(self, rate: int, channels: int,
                 fill_fn: Callable[[int], np.ndarray]):
        import ctypes
        import sdl2
        self._ctypes = ctypes
        self._sdl2 = sdl2
        self._fill_fn = fill_fn
        err = sdl2.SDL_InitSubSystem(sdl2.SDL_INIT_AUDIO)
        if err != 0:
            raise SinkError(f"SDL_Init(AUDIO): {sdl2.SDL_GetError().decode()}")

        # keep the trampoline alive for the lifetime of the C callback
        def _tramp(_userdata, stream, length):
            frames = length // (channels * 4)  # AUDIO_F32SYS
            data = self._fill_fn(frames).ravel()
            n = min(data.nbytes, length)
            ctypes.memmove(stream, data.ctypes.data, n)

        self._cb_ref = sdl2.SDL_AudioCallback(_tramp)
        desired = sdl2.SDL_AudioSpec(rate, sdl2.AUDIO_F32SYS, channels, 1024)
        desired.callback = self._cb_ref
        obtained = sdl2.SDL_AudioSpec(0, 0, 0, 0)
        # allow_changes=0: SDL converts internally, so `rate` is guaranteed.
        self._dev = sdl2.SDL_OpenAudioDevice(
            None, 0, ctypes.byref(desired), ctypes.byref(obtained), 0)
        if not self._dev:
            sdl2.SDL_QuitSubSystem(sdl2.SDL_INIT_AUDIO)
            raise SinkError(f"SDL_OpenAudioDevice: {sdl2.SDL_GetError().decode()}")
        self._started = False

    def start(self) -> None:
        self._sdl2.SDL_PauseAudioDevice(self._dev, 0)
        self._started = True

    def stop(self) -> None:
        if self._started:
            self._sdl2.SDL_PauseAudioDevice(self._dev, 1)
            self._started = False

    def close(self) -> None:
        if self._dev:
            self._sdl2.SDL_CloseAudioDevice(self._dev)
            self._dev = 0
        self._sdl2.SDL_QuitSubSystem(self._sdl2.SDL_INIT_AUDIO)


def _candidates(prefer: str | None) -> list[str]:
    if prefer in ("portaudio", "sdl"):
        return [prefer]
    # auto: native backend first, SDL2 elsewhere (sndio on OpenBSD)
    return ["portaudio", "sdl"] if sys.platform == "darwin" else ["sdl", "portaudio"]


def create_sink(rate: int, channels: int,
                fill_fn: Callable[[int], np.ndarray],
                prefer: str | None = None):
    """Open the first working sink backend. Raises SinkError if none works."""
    backends = {"portaudio": PortAudioSink, "sdl": SDLSink}
    errors = []
    for name in _candidates(prefer):
        try:
            sink = backends[name](rate, channels, fill_fn)
            sink.samples = 1024
            return sink
        except ImportError as exc:
            errors.append(f"{name}: {exc}")
        except SinkError as exc:
            errors.append(f"{name}: {exc}")
        except Exception as exc:  # device busy, unsupported rate, …
            errors.append(f"{name}: {type(exc).__name__}: {exc}")
    raise SinkError("; ".join(errors))
