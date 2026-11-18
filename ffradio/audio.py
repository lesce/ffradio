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
import threading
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


# ---------------------------------------------------------------------------
# SDL2 sink. The audio device is opened ONCE per process and only paused
# between sessions: on some platform backends (notably OpenBSD's sndio)
# repeatedly cycling SDL_Init/SDL_OpenAudioDevice/SDL_CloseAudioDevice inside
# one process breaks, and the second station after a stop refuses to play.
# Each SDLSink instance is a lightweight session: `start()` registers its
# sample provider as active and unpauses the shared device; `stop()` pauses
# only if that session is still the active one; `close()` never touches the
# device itself.

class _SDLGlobal:
    """Process-wide SDL audio device shared by all SDLSink sessions."""

    def __init__(self):
        import ctypes
        import sdl2
        self.ctypes = ctypes
        self.sdl2 = sdl2
        if sdl2.SDL_InitSubSystem(sdl2.SDL_INIT_AUDIO) != 0:
            raise SinkError(
                f"SDL_Init(AUDIO): {sdl2.SDL_GetError().decode()}")
        self.lock = threading.Lock()
        self.dev = 0
        self.rate = 0
        self.channels = 0
        self.cb_ref = None  # keep the C trampoline alive
        self.active_id = 0
        self.fills: dict[int, Callable[[int], np.ndarray]] = {}

    def _tramp(self, _userdata, stream, length):
        fill = self.fills.get(self.active_id)
        if fill is None or length <= 0:
            # no active session: keep the device fed with silence
            self.ctypes.memset(stream, 0, length)
            return
        frames = length // (self.channels * 4)  # AUDIO_F32SYS = 4 B/sample
        data = fill(frames).ravel()
        n = min(data.nbytes, length)
        self.ctypes.memmove(stream, data.ctypes.data, n)
        if n < length:
            rest = self.ctypes.cast(stream.value + n, self.ctypes.c_void_p)
            self.ctypes.memset(rest, 0, length - n)

    def acquire(self, rate: int, channels: int) -> None:
        """Make sure the shared device exists (opened paused).

        Once a device is open it is KEPT at its original spec: callers must
        resample to `self.rate` if it differs from what they wanted. This
        avoids ever re-cycling the device inside the process, which is what
        breaks on some backends (sndio on OpenBSD).
        """
        with self.lock:
            if self.dev:
                return
            self.cb_ref = self.sdl2.SDL_AudioCallback(self._tramp)
            desired = self.sdl2.SDL_AudioSpec(rate, self.sdl2.AUDIO_F32SYS,
                                              channels, 1024)
            desired.callback = self.cb_ref
            obtained = self.sdl2.SDL_AudioSpec(0, 0, 0, 0)
            self.dev = self.sdl2.SDL_OpenAudioDevice(
                None, 0, self.ctypes.byref(desired),
                self.ctypes.byref(obtained), 0)
            if not self.dev:
                msg = self.sdl2.SDL_GetError().decode()
                raise SinkError(f"SDL_OpenAudioDevice: {msg}")
            self.rate = rate
            self.channels = channels

    def activate(self, sid: int, fill_fn) -> None:
        with self.lock:
            self.fills[sid] = fill_fn
            self.active_id = sid
            self.sdl2.SDL_PauseAudioDevice(self.dev, 0)

    def deactivate(self, sid: int) -> None:
        with self.lock:
            self.fills.pop(sid, None)
            if self.active_id == sid:
                self.active_id = 0
                self.sdl2.SDL_PauseAudioDevice(self.dev, 1)


_SDL: _SDLGlobal | None = None
_SDL_INIT_LOCK = threading.Lock()


class SDLSink:
    """SDL2 audio output (uses sndio on OpenBSD, CoreAudio elsewhere)."""

    name = "sdl"

    def __init__(self, rate: int, channels: int,
                 fill_fn: Callable[[int], np.ndarray]):
        global _SDL
        self._sid = id(self)
        self._fill_fn = fill_fn
        self._rate = rate
        self._channels = channels
        self.pcm_rate = rate  # actual device rate, final after start()
        if _SDL is None:
            with _SDL_INIT_LOCK:
                if _SDL is None:
                    try:
                        _SDL = _SDLGlobal()
                    except Exception as exc:
                        raise SinkError(f"sdl2: {exc}") from exc

    def prepare(self) -> None:
        """Open the shared device (paused) early, so `pcm_rate` is final
        before the caller builds its resampler."""
        _SDL.acquire(self._rate, self._channels)
        self.pcm_rate = _SDL.rate

    def start(self) -> None:
        self.prepare()
        _SDL.activate(self._sid, self._fill_fn)

    def stop(self) -> None:
        _SDL.deactivate(self._sid)

    def close(self) -> None:
        # the device deliberately outlives sessions; unregister only
        _SDL.deactivate(self._sid)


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
