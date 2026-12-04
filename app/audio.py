"""Audio output abstractions.

The decoder pipeline supplies interleaved stereo float32 to either sink:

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
import time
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
# Keep a short native queue so SDL's audio thread can run during GIL delays.
_SDL_QUEUE_S = 0.20
_SDL_REFILL_S = 0.025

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
        self._condition = threading.Condition()
        self.dev = 0
        self.rate = 0
        self._bytes_per_frame = 0
        self._period = 0.0
        self._active_id = 0
        self._fill = None
        self._on_error = None

    def acquire(self, rate: int, channels: int) -> None:
        """Make sure the shared device exists (opened paused).

        Once a device is open it is KEPT at its original spec: callers must
        resample to `self.rate` if it differs from what they wanted. This
        avoids ever re-cycling the device inside the process, which is what
        breaks on some backends (sndio on OpenBSD).
        """
        with self._condition:
            if self.dev:
                return
            desired = self.sdl2.SDL_AudioSpec(rate, self.sdl2.AUDIO_F32SYS,
                                              channels, 1024)
            obtained = self.sdl2.SDL_AudioSpec(0, 0, 0, 0)
            self.dev = self.sdl2.SDL_OpenAudioDevice(
                None, 0, self.ctypes.byref(desired),
                self.ctypes.byref(obtained), 0)
            if not self.dev:
                msg = self.sdl2.SDL_GetError().decode()
                raise SinkError(f"SDL_OpenAudioDevice: {msg}")
            self.rate = obtained.freq
            self._bytes_per_frame = obtained.channels * 4  # AUDIO_F32SYS
            self._period = obtained.samples / self.rate
            threading.Thread(target=self._pump, name="ffradio-sdl", daemon=True).start()

    def activate(self, sid: int, fill_fn, on_error) -> None:
        with self._condition:
            if self._active_id == sid:
                return
            if self._active_id:
                self._deactivate_locked()
            self._refill_locked(fill_fn)
            self._active_id = sid
            self._fill = fill_fn
            self._on_error = on_error
            self.sdl2.SDL_PauseAudioDevice(self.dev, 0)
            self._condition.notify()

    def deactivate(self, sid: int) -> None:
        with self._condition:
            if self._active_id == sid:
                self._deactivate_locked()

    def _deactivate_locked(self) -> None:
        self.sdl2.SDL_PauseAudioDevice(self.dev, 1)
        self.sdl2.SDL_ClearQueuedAudio(self.dev)
        self._active_id = 0
        self._fill = None
        self._on_error = None

    def _refill_locked(self, fill_fn) -> None:
        queued = self.sdl2.SDL_GetQueuedAudioSize(self.dev) // self._bytes_per_frame
        frames = int(_SDL_QUEUE_S * self.rate) - queued
        if frames > 0:
            data = fill_fn(frames).ravel()
            if self.sdl2.SDL_QueueAudio(self.dev, data.ctypes.data, data.nbytes) < 0:
                raise SinkError(f"SDL_QueueAudio: {self.sdl2.SDL_GetError().decode()}")

    def _pump(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._fill is not None)
                try:
                    self._refill_locked(self._fill)
                except SinkError as exc:
                    on_error = self._on_error
                    self._deactivate_locked()
                    if on_error is not None:
                        on_error(exc)
                self._condition.wait(timeout=_SDL_REFILL_S)

    def drain(self, sid: int, stopped: threading.Event) -> None:
        # At EOF the decoder has handed off its last block. Let SDL play it.
        with self._condition:
            if self._active_id != sid:
                return
            self._fill = None
        deadline = time.monotonic() + _SDL_QUEUE_S + 1
        while time.monotonic() < deadline and not stopped.wait(_SDL_REFILL_S):
            with self._condition:
                if self._active_id != sid:
                    return
                queued = self.sdl2.SDL_GetQueuedAudioSize(self.dev)
            if not queued:
                stopped.wait(self._period)
                return


_SDL: _SDLGlobal | None = None
_SDL_INIT_LOCK = threading.Lock()


class SDLSink:
    """SDL2 audio output (uses sndio on OpenBSD, CoreAudio elsewhere)."""

    name = "sdl"

    def __init__(self, rate: int, channels: int,
                 fill_fn: Callable[[int], np.ndarray],
                 on_error: Callable[[SinkError], None] | None = None):
        global _SDL
        self._sid = id(self)
        self._fill_fn = fill_fn
        self._on_error = on_error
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
        _SDL.activate(self._sid, self._fill_fn, self._on_error)

    def stop(self) -> None:
        _SDL.deactivate(self._sid)

    def close(self) -> None:
        self.stop()

    def drain(self, stopped: threading.Event) -> None:
        _SDL.drain(self._sid, stopped)


def _candidates(prefer: str | None) -> list[str]:
    if prefer in ("portaudio", "sdl"):
        return [prefer]
    # auto: native backend first, SDL2 elsewhere (sndio on OpenBSD)
    return ["portaudio", "sdl"] if sys.platform == "darwin" else ["sdl", "portaudio"]


def create_sink(rate: int, channels: int,
                fill_fn: Callable[[int], np.ndarray],
                prefer: str | None = None,
                on_error: Callable[[SinkError], None] | None = None):
    """Open the first working sink backend. Raises SinkError if none works."""
    errors = []
    for name in _candidates(prefer):
        try:
            if name == "sdl":
                sink = SDLSink(rate, channels, fill_fn, on_error)
            else:
                sink = PortAudioSink(rate, channels, fill_fn)
            sink.samples = 1024
            return sink
        except ImportError as exc:
            errors.append(f"{name}: {exc}")
        except SinkError as exc:
            errors.append(f"{name}: {exc}")
        except Exception as exc:  # device busy, unsupported rate, …
            errors.append(f"{name}: {type(exc).__name__}: {exc}")
    raise SinkError("; ".join(errors))
