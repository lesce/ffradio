"""Playback engine: libav demux/decode + CoreAudio output + recording.

Architecture
------------
The :class:`Player` owns one worker thread per station session. The worker:

    connect (libavformat) -> demux packets -> decode (libavcodec)
        -> resample to stereo float (libswresample) -> ring buffer
        -> PortAudio/CoreAudio callback pulls samples

The UI thread talks to the worker only through:
    * a stop event and the buffer-close flag (controls), and
    * an atomic status snapshot (information).

That means *stop* is just a flag flip and a join: no subprocess is ever
created, so there is no Ctrl+C-vs-subshell problem. Ctrl+C itself is
left to the curses layer (which sees it as a key with ``raw()`` on).

Recording taps the *compressed* packets before decoding and remuxes them
with libavformat into a Matroska (.mka) file — no re-encoding, exact
quality, and it survives the decoder entirely.

Reconnection: any transport/decode failure (radio streams drop all the
time) triggers an exponential-backoff reconnect while the user has not
stopped. Recording continues into a new file segment per connection.
"""

from __future__ import annotations

import datetime
import os
import re
import threading
from collections import deque
from dataclasses import dataclass
from enum import Enum, auto

import av
import numpy as np


class PlayState(Enum):
    IDLE = auto()
    CONNECTING = auto()
    BUFFERING = auto()
    PLAYING = auto()
    RECONNECTING = auto()
    STOPPING = auto()
    STOPPED = auto()
    FAILED = auto()  # gave up reconnecting


# Options for the HTTP protocol stack (icecast). rw_timeout keeps a dead
# connection from hanging the worker forever; the reconnect flags make
# libavformat itself do a first pass at recovery.
_HTTP_OPTIONS = {
    "icy": "1",
    "rw_timeout": "8000000",  # 8 s, microseconds
    "reconnect": "1",
    "reconnect_streamed": "1",
    "reconnect_delay_max": "4",
}

_PREFILL_S = 0.35  # wait for this much audio before opening the output device
_BUFFER_S = 1.5  # ring buffer capacity (backpressure on the network read)
_MAX_RETRIES = 6
_FALLBACK_RATE = 48000  # used if the audio device rejects the stream rate


@dataclass(frozen=True)
class Status:
    """Immutable snapshot of everything the TUI is allowed to display."""

    station: str = ""
    state: PlayState = PlayState.IDLE
    message: str = ""  # transient state message (connecting, retry #2, …)
    error: str = ""  # last fatal/noticeable error, sticky for the menu

    # stream technicals
    codec: str = ""
    sample_rate: int = 0
    channels: int = 0
    bitrate_kbps: int = 0

    # now playing
    icy_name: str = ""
    icy_genre: str = ""
    icy_description: str = ""
    stream_title: str = ""

    # session
    elapsed_s: float = 0.0
    buffered_s: float = 0.0
    underruns: int = 0
    sink_backend: str = ""

    # controls state
    volume: int = 80  # 0..100
    muted: bool = False

    # recording
    recording: bool = False
    rec_path: str = ""


class _AudioBuffer:
    """Producer/consumer ring of small float32 ``(n, 2)`` blocks."""

    def __init__(self, capacity_frames: int):
        self._cond = threading.Condition()
        self._chunks: deque[np.ndarray] = deque()
        self._frames = 0
        self._capacity = capacity_frames
        self.closed = False

    def put(self, block: np.ndarray, timeout: float = 0.1) -> bool:
        """Append a block, blocking while full (backpressure). False if closed."""
        with self._cond:
            while self._frames >= self._capacity and not self.closed:
                self._cond.wait(timeout)
            if self.closed:
                return False
            self._chunks.append(block)
            self._frames += block.shape[0]
            self._cond.notify_all()
            return True

    def get(self, max_frames: int) -> np.ndarray:
        """Drain up to ``max_frames`` frames, zero-padded when short."""
        with self._cond:
            out: list[np.ndarray] = []
            need = max_frames
            while need > 0 and self._chunks:
                chunk = self._chunks[0]
                if chunk.shape[0] <= need:
                    out.append(chunk)
                    self._frames -= chunk.shape[0]
                    need -= chunk.shape[0]
                    self._chunks.popleft()
                else:
                    out.append(chunk[:need])
                    self._chunks[0] = chunk[need:]
                    self._frames -= need
                    need = 0
            self._cond.notify_all()
        if out:
            data = np.concatenate(out) if len(out) > 1 else out[0]
        else:
            data = np.empty((0, 2), dtype=np.float32)
        if data.shape[0] < max_frames:
            pad = np.zeros((max_frames - data.shape[0], 2), dtype=np.float32)
            data = np.concatenate((data, pad))
        return data

    def clear(self) -> None:
        with self._cond:
            self._chunks.clear()
            self._frames = 0
            self._cond.notify_all()

    def frames(self) -> int:
        with self._cond:
            return self._frames


def _sanitize(name: str) -> str:
    return re.sub(r"[^\w\-. ]+", "_", name).strip() or "stream"


class _Recorder:
    """Remuxes compressed packets into .mka via libavformat (codec copy)."""

    def __init__(self, base_dir: str, station: str, template: av.AudioStream):
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        self.part = 1
        os.makedirs(base_dir, exist_ok=True)
        self._pattern = os.path.join(
            base_dir, f"{_sanitize(station)}-{stamp}-part{{n}}.mka"
        )
        self._container = av.open(self._pattern.format(n=1), "w")
        self._out_stream = self._container.add_stream_from_template(template=template)

    def write(self, pkt: av.Packet) -> None:
        pkt.stream = self._out_stream
        self._container.mux(pkt)

    def close(self) -> None:
        try:
            self._container.close()
        finally:
            self.part += 1

    @property
    def path(self) -> str:
        return self._pattern.format(n=self.part)


class Player:
    """One shared player; the UI drives it with play()/stop() and keys."""

    def __init__(self, record_dir: str = "recordings", sink: str | None = None):
        self._record_dir = record_dir
        self._sink_pref = sink
        self._lock = threading.Lock()
        self._fields = {f.name: getattr(Status(), f.name) for f in Status.__dataclass_fields__.values() if f.name not in ("state",)}
        self._state = PlayState.IDLE

        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._station = ""

        self._buf = _AudioBuffer(int(_BUFFER_S * 48000))
        self._sink = None
        self._sink_lock = threading.Lock()

        # playback controls
        self._volume = 80
        self._muted = False

        # per-session
        self._url = ""
        self._played_frames = 0
        self._rate = 44100

        # recorder (owned by the worker thread)
        self._want_record = False
        self._recorder: _Recorder | None = None

    # ------------------------------------------------------------------ API

    def play(self, station: str, url: str) -> None:
        self.stop()
        with self._lock:
            self._stop_event = threading.Event()
            self._station = station
            self._url = url
            self._played_frames = 0
            self._want_record = False
            self._recorder = None
            self._set_state(station=station, state=PlayState.CONNECTING,
                            message="connecting…")
        self._buf.clear()
        self._buf.closed = False
        self._thread = threading.Thread(target=self._worker, daemon=True,
                                        name=f"ffradio-{station}")
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._buf.closed = True
        with self._lock:
            if self._state not in (PlayState.IDLE, PlayState.STOPPED):
                self._set_state(state=PlayState.STOPPING)
        thread, self._thread = self._thread, None
        if thread and thread.is_alive():
            thread.join(timeout=3.0)

    def shutdown(self) -> None:
        self.stop()
        with self._sink_lock:
            sink, self._sink = self._sink, None
        if sink is not None:
            try:
                sink.close()
            except Exception:
                pass

    def toggle_record(self) -> None:
        """Request recording on/off; applied by the worker on the next packet."""
        self._want_record = not self._want_record

    def set_volume(self, volume: int) -> None:
        volume = max(0, min(100, int(volume)))
        with self._lock:
            self._volume = volume

    def nudge_volume(self, delta: int) -> None:
        with self._lock:
            self._volume = max(0, min(100, self._volume + delta))

    def toggle_mute(self) -> None:
        with self._lock:
            self._muted = not self._muted

    def status(self) -> Status:
        with self._lock:
            vol, muted = self._volume, self._muted
            rec_on = self._want_record
            rec_path = self._recorder.path if self._recorder else ""
            base = dict(self._fields)
            base.update(state=self._state, volume=vol, muted=muted,
                        recording=rec_on and self._state is PlayState.PLAYING,
                        rec_path=rec_path if rec_on else "",
                        elapsed_s=self._played_frames / max(self._rate, 1),
                        buffered_s=self._buf.frames() / max(self._rate, 1),
                        station=self._station)
            return Status(**base)

    # -------------------------------------------------------------- worker

    def _set_state(self, **kw) -> None:
        self._state = kw.pop("state", self._state)
        self._fields.update(kw)

    def _fill(self, frames: int) -> np.ndarray:
        """The one audio producer shared by every sink backend."""
        with self._lock:
            empty = self._buf.frames() == 0
            gain = 0.0 if self._muted else self._volume / 100.0
        if frames and empty:
            with self._lock:
                self._fields["underruns"] = self._fields.get("underruns", 0) + 1
        data = self._buf.get(frames)
        if gain != 1.0:
            data = data * gain
        self._played_frames += frames
        return data

    def _worker(self) -> None:
        stop = self._stop_event
        retry = 0
        try:
            while not stop.is_set():
                ok = self._session(stop)
                if ok or stop.is_set() or retry >= _MAX_RETRIES:
                    break
                retry += 1
                wait = min(2 ** retry, 10)
                with self._lock:
                    self._set_state(state=PlayState.RECONNECTING,
                                    message=f"reconnecting (attempt {retry}/{_MAX_RETRIES}) in {wait}s…")
                if stop.wait(wait):
                    break
        finally:
            if self._stop_event is stop:
                # superseded sessions leave their state alone
                self._recorder_close()
                self._buf.clear()
                self._buf.closed = True
                with self._lock:
                    self._set_state(state=PlayState.STOPPED if stop.is_set()
                                    else PlayState.FAILED)

    def _session(self, stop: threading.Event) -> bool:
        """One connection lifetime. Returns True when ended by user stop."""
        from .audio import SinkError, create_sink
        container: av.container.InputContainer | None = None
        sink = None
        try:
            with self._lock:
                self._set_state(state=PlayState.CONNECTING, message="connecting…")
            container = av.open(self._url, options=_HTTP_OPTIONS)
            streams = [s for s in container.streams if isinstance(s, av.AudioStream)]
            if not streams:
                raise av.FFmpegError("no audio stream in source")
            stream = streams[0]
            cc = stream.codec_context
            rate = int(cc.sample_rate or 44100)
            self._rate = rate
            resampler = av.AudioResampler(format="flt", layout="stereo", rate=rate)

            md = dict(container.metadata)
            bitrate = cc.bit_rate or int(md.get("Icy-Br") or md.get("bitrate") or 0)
            with self._lock:
                self._set_state(
                    codec=(cc.name or "?").upper(),
                    sample_rate=rate,
                    channels=2,  # we always render stereo
                    bitrate_kbps=bitrate // 1000,
                    icy_name=md.get("Icy-Name", ""),
                    icy_genre=md.get("Icy-Genre", ""),
                    icy_description=md.get("Icy-Description", ""),
                    stream_title=md.get("StreamTitle", ""),
                    message="buffering…",
                )

            # --- buffering pass on the same demux loop: prefill, then start
            self._buf.clear()
            sink = self._open_output()
            if self._rate != rate:
                # the sink device asked for a different rate than the stream
                rate = self._rate
                resampler = av.AudioResampler(
                    format="flt", layout="stereo", rate=rate)
            prefill_target = int(_PREFILL_S * rate)
            state_did_start = False

            for pkt in container.demux(stream):
                if stop.is_set():
                    return True
                # icy "now playing" arrives in container metadata over time
                if opke := self._poll_icy(container):
                    with self._lock:
                        self._fields.update(opke)

                self._recorder_tick(pkt, stream)

                try:
                    decoded = stream.decode(pkt)
                except av.FFmpegError:
                    continue  # first packets of a join are often truncated
                for frame in decoded:
                    for rf in resampler.resample(frame):
                        pcm = rf.to_ndarray().reshape(-1, 2).astype(np.float32)
                        if pcm.shape[0] and not self._buf.put(pcm):
                            return True  # buffer closed => stopping
                if not state_did_start and self._buf.frames() >= prefill_target:
                    sink.start()
                    with self._lock:
                        self._set_state(state=PlayState.PLAYING, message="")
                    state_did_start = True

            # container ended gracefully (server closed): treat as drop
            return False
        except SinkError as exc:
            if not stop.is_set():
                with self._lock:
                    self._set_state(error=str(exc), message="audio device failed")
            return False
        except av.FFmpegError as exc:
            if not stop.is_set():
                with self._lock:
                    self._set_state(error=str(exc), message="connection lost")
            return False
        finally:
            if sink is not None:
                try:
                    sink.stop()
                    sink.close()
                except Exception:
                    pass
            if container is not None:
                try:
                    container.close()
                except Exception:
                    pass

    def _poll_icy(self, container) -> dict:
        md = dict(container.metadata)
        return {"stream_title": md.get("StreamTitle", "")}

    def _open_output(self):
        from .audio import SinkError, create_sink
        try:
            sink = create_sink(self._rate, 2, self._fill, prefer=self._sink_pref)
            # SDL: open the shared device (paused) NOW, so its final rate is
            # known before the resampler is built. PortAudio has no prepare().
            prep = getattr(sink, "prepare", None)
            if prep is not None:
                prep()
            pr = getattr(sink, "pcm_rate", None)
            if pr and pr != self._rate:
                # device runs at a different rate than the stream; adopt it
                self._rate = pr
        except SinkError:
            if self._rate != _FALLBACK_RATE:
                # device refuses the stream's native rate; resample instead
                self._rate = _FALLBACK_RATE
                sink = create_sink(self._rate, 2, self._fill, prefer=self._sink_pref)
                prep = getattr(sink, "prepare", None)
                if prep is not None:
                    prep()
                pr = getattr(sink, "pcm_rate", None)
                if pr and pr != self._rate:
                    self._rate = pr
            else:
                raise
        with self._sink_lock:
            old, self._sink = self._sink, sink
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        with self._lock:
            self._fields["sink_backend"] = sink.name if hasattr(sink, "name") else "?"
        return sink

    # ------------------------------------------------------------ recording

    def _recorder_tick(self, pkt: av.Packet, stream: av.AudioStream) -> None:
        want = self._want_record
        if want and self._recorder is None:
            try:
                self._recorder = _Recorder(self._record_dir, self._station, stream)
            except Exception as exc:
                self._want_record = False
                with self._lock:
                    self._fields["message"] = f"record failed: {exc}"
                return
        elif not want and self._recorder is not None:
            self._recorder_close()
            return
        if self._recorder is not None:
            try:
                self._recorder.write(pkt)
            except Exception:
                self._recorder_close()

    def _recorder_close(self) -> None:
        if self._recorder is not None:
            try:
                self._recorder.close()
            except Exception:
                pass
            self._recorder = None
