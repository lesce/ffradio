"""Decode radio streams and remux compressed packets for recording.

The playback worker demuxes and decodes audio into a bounded buffer.
The audio sink pulls stereo float32 samples from that buffer, while
the TUI reads immutable status snapshots and issues playback controls.
"""

from __future__ import annotations

import datetime
import os
import re
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from enum import Enum, auto
from functools import partial
from itertools import count
from typing import Callable

import av
import numpy as np

from .trace import Emit, PlaybackTrace, ms, timed, trace_packets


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

_PREFILL_S = 2.0
_BUFFER_S = 4.0
_REBUFFER_S = 0.15
_IO_TIMEOUT_S = 8.0
_MAX_RETRIES = 6
_FALLBACK_RATE = 48000  # used if the audio device rejects the stream rate

_TITLE_POLL_S = 0.5
_TRACK_HISTORY_LIMIT = 20
_STREAM_TITLE_LINE = re.compile(r"^ {4}StreamTitle[ \t]*:([^\r\n]*)", re.I | re.M)
_FORMAT_LOG_LOCK = threading.Lock()


def _read_stream_title(container: av.container.InputContainer) -> str | None:
    """Return the current ICY title, or None if no title is present."""
    # PyAV snapshots container.metadata at open. dumps_format reads FFmpeg's
    # live metadata and captures it through PyAV's process-wide log settings.
    with _FORMAT_LOG_LOCK:
        level = av.logging.get_level()
        if level is None or level < av.logging.INFO:
            av.logging.set_level(av.logging.INFO)
            try:
                format_dump = container.dumps_format()
            finally:
                av.logging.set_level(level)
        else:
            format_dump = container.dumps_format()

    match = _STREAM_TITLE_LINE.search(format_dump)
    return match[1].strip() if match else None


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
    track_history: tuple[str, ...] = ()  # completed tracks, newest first

    # session
    elapsed_s: float = 0.0
    buffered_s: float = 0.0
    underruns: int = 0
    missed_frames: int = 0
    sink_backend: str = ""

    # controls state
    volume: int = 80  # 0..100
    muted: bool = False

    # recording
    recording: bool = False
    rec_path: str = ""


class _AudioBuffer:
    """Bounded queue of interleaved stereo float32 samples."""

    def __init__(self, rate: int):
        self._cond = threading.Condition()
        self._chunks: deque[np.ndarray] = deque()
        self._frames = 0
        self.rate = rate
        self._capacity = int(_BUFFER_S * rate)
        self._recovery_frames = int(_REBUFFER_S * rate)
        self._rebuffering = False
        self._finished = False
        self._closed = False

    def put(self, block: np.ndarray) -> bool:
        """Append PCM, waiting for space or a stop request."""
        with self._cond:
            while len(block):
                self._cond.wait_for(lambda: self._closed or self._frames < self._capacity)
                if self._closed:
                    return False
                size = min(len(block), self._capacity - self._frames)
                self._chunks.append(block[:size])
                self._frames += size
                block = block[size:]
            return not self._closed

    def get(self, max_frames: int) -> tuple[np.ndarray, int, int, bool]:
        """Return PCM, consumed frames, missing frames, and rebuffering state."""
        with self._cond:
            if self._closed:
                return np.zeros((max_frames, 2), dtype=np.float32), 0, 0, False
            if self._rebuffering and not self._finished:
                target = min(self._capacity, max(self._recovery_frames, max_frames))
                if self._frames < target:
                    return np.zeros((max_frames, 2), dtype=np.float32), 0, max_frames, True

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
            consumed = max_frames - need
            missing = 0 if self._finished else need
            self._rebuffering = bool(missing)
            if consumed:
                self._cond.notify_all()
        if need:
            data = np.zeros((max_frames, 2), dtype=np.float32)
            offset = 0
            for chunk in out:
                data[offset:offset + len(chunk)] = chunk
                offset += len(chunk)
        elif out:
            data = np.concatenate(out) if len(out) > 1 else out[0]
        else:
            data = np.empty((0, 2), dtype=np.float32)
        return data, consumed, missing, bool(missing)

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._chunks.clear()
            self._frames = 0
            self._cond.notify_all()

    def frames(self) -> int:
        with self._cond:
            return self._frames

    def finish(self) -> None:
        with self._cond:
            self._finished = True

    def wait_drained(self) -> None:
        with self._cond:
            self._cond.wait_for(lambda: self._frames == 0,
                                timeout=self._frames / self.rate + 1)


def _sanitize(name: str) -> str:
    return re.sub(r"[^\w\-. ]+", "_", name).strip() or "stream"


class _Recorder:
    """Remuxes compressed packets into .mka via libavformat (codec copy)."""

    def __init__(self, base_dir: str, station: str, template: av.AudioStream):
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        os.makedirs(base_dir, exist_ok=True)
        for part in count(1):
            self.path = os.path.join(base_dir, f"{_sanitize(station)}-{stamp}-part{part}.mka")
            try:
                with open(self.path, "xb"):
                    pass
            except FileExistsError:
                continue
            break

        try:
            self._container = av.open(self.path, "w")
            try:
                self._out_stream = self._container.add_stream_from_template(template=template)
            except Exception:
                self._container.close()
                raise
        except Exception:
            os.unlink(self.path)
            raise

    def write(self, pkt: av.Packet) -> None:
        pkt.stream = self._out_stream
        self._container.mux(pkt)

    def close(self) -> None:
        self._container.close()


@dataclass(eq=False)
class _Playback:
    station: str
    url: str
    stopped: threading.Event = field(default_factory=threading.Event)
    buffer: _AudioBuffer | None = None
    want_record: bool = False
    trace_id: int = 0


class Player:
    """One shared player; the UI drives it with play()/stop() and keys."""

    def __init__(self, record_dir: str = "recordings", sink: str | None = None,
                 trace: PlaybackTrace | None = None):
        self._record_dir = record_dir
        self._sink_pref = sink
        self._lock = threading.Lock()
        self._fields = asdict(Status())
        self._active: _Playback | None = None
        self._threads: set[threading.Thread] = set()
        self._completed_tracks: deque[str] = deque(maxlen=_TRACK_HISTORY_LIMIT)
        self._volume = 80
        self._muted = False
        self._trace = trace
        self._session_ids = count(1)
        if trace is not None:
            trace.event("playback_config", pyav=av.__version__, libraries=av.library_versions,
                        prefill_ms=ms(_PREFILL_S), capacity_ms=ms(_BUFFER_S),
                        rebuffer_ms=ms(_REBUFFER_S), sink=sink or "auto")

        # Native device calls can wait for an audio callback, which takes _lock.
        # Only worker threads take _sink_lock.
        self._sink_lock = threading.Lock()
        self._sink = None

    def play(self, station: str, url: str) -> None:
        session = _Playback(station, url)
        with self._lock:
            self._cancel_locked(reason="switch")
            if self._trace is not None:
                session.trace_id = next(self._session_ids)
                self._trace.event("play", session=session.trace_id)
            self._active = session
            self._fields = asdict(Status(station=station, state=PlayState.CONNECTING,
                                        message="connecting…"))
            self._start_thread_locked(self._worker, session)

    def stop(self) -> None:
        with self._lock:
            if self._cancel_locked():
                self._fields.update(state=PlayState.STOPPED, message="", rec_path="")

    def shutdown(self) -> None:
        self.stop()
        with self._lock:
            threads = tuple(self._threads)
        deadline = time.monotonic() + 3.0
        for thread in threads:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))

    def toggle_record(self) -> None:
        """Request recording on/off; applied by the worker on the next packet."""
        with self._lock:
            if self._active is not None and not self._active.stopped.is_set():
                self._active.want_record = not self._active.want_record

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
            session = self._active
            buffer = session.buffer if session else None
            base = dict(self._fields)
            recording = bool(base["rec_path"] and session and session.want_record)
            base.update(volume=self._volume, muted=self._muted,
                        recording=recording, rec_path=base["rec_path"] if recording else "",
                        buffered_s=buffer.frames() / buffer.rate if buffer else 0.0,
                        track_history=tuple(self._completed_tracks))
            return Status(**base)

    def _start_thread_locked(self, target: Callable[[_Playback], None], session: _Playback) -> None:
        def run() -> None:
            try:
                target(session)
            finally:
                with self._lock:
                    self._threads.discard(threading.current_thread())

        thread = threading.Thread(target=run, daemon=True, name=f"ffradio-{session.station}")
        self._threads.add(thread)
        try:
            thread.start()
        except RuntimeError:
            self._threads.discard(thread)
            raise

    def _cancel_locked(self, reason: str = "stop") -> bool:
        session = self._active
        if session is None or session.stopped.is_set():
            return False
        session.stopped.set()
        if self._trace is not None:
            self._trace.event("stop", session=session.trace_id, reason=reason)
        if session.buffer is not None:
            session.buffer.close()
            self._start_thread_locked(self._release_output, session)
        return True

    def _publish(self, session: _Playback, **fields) -> bool:
        with self._lock:
            if self._active is not session or session.stopped.is_set():
                return False
            self._fields.update(fields)
            return True

    def _fill(self, session: _Playback, buffer: _AudioBuffer, frames: int,
              emit: Emit | None = None) -> np.ndarray:
        data, played, missing, rebuffering = buffer.get(frames)
        with self._lock:
            if self._active is not session or session.stopped.is_set() or session.buffer is not buffer:
                return np.zeros((frames, 2), dtype=np.float32)
            self._fields["missed_frames"] += missing
            if rebuffering:
                if self._fields["state"] is not PlayState.BUFFERING:
                    self._fields["underruns"] += 1
                    self._fields.update(state=PlayState.BUFFERING, message="rebuffering…")
                    if emit is not None:
                        emit("pcm_underrun", requested_frames=frames, missing_frames=missing)
            elif self._fields["state"] is PlayState.BUFFERING:
                self._fields.update(state=PlayState.PLAYING, message="")
                if emit is not None:
                    emit("pcm_recovered", total_missing_frames=self._fields["missed_frames"])
            self._fields["elapsed_s"] += played / buffer.rate
            gain = 0.0 if self._muted else self._volume / 100.0
        return data if gain == 1.0 else data * gain

    def _worker(self, session: _Playback) -> None:
        try:
            for retry in range(_MAX_RETRIES + 1):
                if session.stopped.is_set() or self._play_connection(session, retry + 1):
                    break
                if retry == _MAX_RETRIES:
                    break
                wait = min(2 ** (retry + 1), 10)
                if self._trace is not None:
                    self._trace.event("reconnect_wait", session=session.trace_id,
                                      attempt=retry + 1, duration_ms=ms(wait))
                self._publish(
                    session, state=PlayState.RECONNECTING,
                    message=f"reconnecting (attempt {retry + 1}/{_MAX_RETRIES}) in {wait}s…",
                )
                if session.stopped.wait(wait):
                    break
        finally:
            self._publish(session, state=PlayState.FAILED)

    def _play_connection(self, session: _Playback, attempt: int) -> bool:
        """One connection lifetime. Return True when cancelled."""
        from .audio import SinkError

        container = None
        sink = None
        buffer: _AudioBuffer | None = None
        recorder = None
        emit = (partial(self._trace.event, session=session.trace_id, attempt=attempt)
                if self._trace is not None else None)

        def fill(frames: int) -> np.ndarray:
            if buffer is None:
                return np.zeros((frames, 2), dtype=np.float32)
            return self._fill(session, buffer, frames, emit)

        def output_failed(exc: SinkError) -> None:
            if buffer is not None:
                buffer.close()
            if emit is not None:
                emit("sink_error", kind=type(exc).__name__)
            self._publish(session, state=PlayState.RECONNECTING,
                          error=str(exc), message="audio device failed")

        try:
            if not self._publish(session, state=PlayState.CONNECTING, message="connecting…"):
                return True
            url = session.url
            poll_title = url.lower().startswith(("http://", "https://"))
            if emit is not None:
                opened_at = time.monotonic()
                emit("connection_open", http=poll_title)
            container = av.open(url, options=_HTTP_OPTIONS, timeout=(_IO_TIMEOUT_S, _IO_TIMEOUT_S))
            if emit is not None:
                emit("connection_ready", duration_ms=ms(time.monotonic() - opened_at))
            if session.stopped.is_set():
                return True
            stream = next(iter(container.streams.audio), None)
            if stream is None:
                if emit is not None:
                    emit("no_audio_stream")
                self._publish(session, error="no audio stream in source")
                return False

            cc = stream.codec_context
            source_rate = int(cc.sample_rate or 44100)
            metadata = container.metadata
            stream_title = metadata.get("StreamTitle", "")
            next_title_poll = time.monotonic()
            try:
                icy_bitrate = int(metadata.get("Icy-Br", "0")) * 1000
                bitrate = cc.bit_rate or icy_bitrate or int(metadata.get("bitrate", "0"))
            except ValueError:
                bitrate = cc.bit_rate or 0
            if not self._publish(
                session,
                state=PlayState.BUFFERING, message="buffering…",
                codec=(cc.name or "?").upper(), sample_rate=source_rate,
                channels=2, bitrate_kbps=bitrate // 1000,
                icy_name=metadata.get("Icy-Name", ""),
                icy_genre=metadata.get("Icy-Genre", ""),
                icy_description=metadata.get("Icy-Description", ""),
                stream_title=stream_title,
            ):
                return True

            sink, rate = self._open_output(session, source_rate, fill, output_failed, emit)
            if sink is None:
                return True
            if emit is not None:
                emit("audio_format", codec=cc.name, source_rate=source_rate,
                     pcm_rate=rate, sink=sink.name, bitrate_kbps=bitrate // 1000)
            buffer = _AudioBuffer(rate)
            with self._lock:
                if session.stopped.is_set():
                    return True
                session.buffer = buffer
                self._fields["sink_backend"] = sink.name

            resampler = av.AudioResampler(format="flt", layout="stereo", rate=rate)
            prefill_target = int(_PREFILL_S * rate)
            output_started = False
            playing_title = ""

            packets = container.demux(stream)
            decode = stream.decode
            resample = resampler.resample
            put_pcm = buffer.put
            read_title = _read_stream_title
            record_packet = self._record_packet
            if emit is not None:
                packets = trace_packets(emit, packets)
                decode = timed(emit, "decode_slow", decode)
                resample = timed(emit, "resample_slow", resample)
                put_pcm = timed(emit, "pcm_backpressure", put_pcm)
                read_title = timed(emit, "icy_poll_slow", read_title)
                record_packet = timed(emit, "record_slow", record_packet)

            for pkt in packets:
                if session.stopped.is_set():
                    return True
                if poll_title and (now := time.monotonic()) >= next_title_poll:
                    next_title_poll = now + _TITLE_POLL_S
                    title = read_title(container)
                    if title is not None and title != stream_title:
                        stream_title = title
                        with self._lock:
                            if session.stopped.is_set():
                                return True
                            self._fields["stream_title"] = stream_title
                            # A new non-empty title marks the end of the prior track.
                            if output_started and title and title != playing_title:
                                if playing_title:
                                    self._completed_tracks.appendleft(playing_title)
                                playing_title = title

                try:
                    decoded = decode(pkt)
                except av.FFmpegError as exc:
                    if emit is not None:
                        emit("decode_error", kind=type(exc).__name__, errno=exc.errno)
                    decoded = []  # first packets of a join can be truncated
                if pkt.size:
                    recorder = record_packet(session, recorder, pkt, stream)

                for frame in decoded:
                    for resampled in resample(frame):
                        pcm = resampled.to_ndarray().reshape(-1, 2)
                        if not output_started and buffer.frames() + len(pcm) >= prefill_target:
                            # Start after prefill even if one frame is larger than the ring.
                            prefill = prefill_target - buffer.frames()
                            if not put_pcm(pcm[:prefill]) or not self._start_output(session, sink, emit):
                                return session.stopped.is_set()
                            pcm = pcm[prefill:]
                            output_started = True
                            playing_title = stream_title
                        if not put_pcm(pcm):
                            return session.stopped.is_set()

            # Finite sources can end before prefill. Drain whatever was decoded.
            if emit is not None:
                emit("stream_eof")
            buffer.finish()
            if buffer.frames() and not output_started:
                if not self._start_output(session, sink, emit):
                    return True
                output_started = True
            if output_started:
                buffer.wait_drained()
                drain = getattr(sink, "drain", None)
                if drain is not None:
                    drain(session.stopped)
            return session.stopped.is_set()
        except SinkError as exc:
            if emit is not None:
                emit("sink_error", kind=type(exc).__name__)
            self._publish(session, error=str(exc), message="audio device failed")
            return False
        except av.FFmpegError as exc:
            if emit is not None:
                emit("stream_error", kind=type(exc).__name__, errno=exc.errno)
            self._publish(session, error=str(exc), message="connection lost")
            return False
        finally:
            if emit is not None:
                emit("connection_end", cancelled=session.stopped.is_set())
            if buffer is not None:
                buffer.close()
            if sink is not None:
                self._release_output(session)
            if recorder is not None:
                self._close_recording(session, recorder)
            if container is not None:
                try:
                    container.close()
                except av.FFmpegError as exc:
                    self._publish(session, error=str(exc))

    def _open_output(self, session: _Playback, source_rate: int, fill, on_error, emit):
        from .audio import SinkError, create_sink

        with self._sink_lock:
            if session.stopped.is_set():
                return None, source_rate
            self._close_output_locked()
            for rate in dict.fromkeys((source_rate, _FALLBACK_RATE)):
                try:
                    sink = create_sink(rate, 2, fill, prefer=self._sink_pref,
                                       on_error=on_error, emit=emit)
                    try:
                        prepare = getattr(sink, "prepare", None)
                        if prepare is not None:
                            prepare()
                    except Exception:
                        sink.close()
                        raise
                except SinkError:
                    if rate == _FALLBACK_RATE:
                        raise
                    continue
                if session.stopped.is_set():
                    sink.close()
                    return None, source_rate
                self._sink = (session, sink)
                return sink, getattr(sink, "pcm_rate", rate)

    def _start_output(self, session: _Playback, sink, emit: Emit | None) -> bool:
        from .audio import SinkError

        with self._sink_lock:
            if not self._publish(session, state=PlayState.PLAYING, message=""):
                return False
            try:
                sink.start()
            except Exception as exc:
                raise SinkError(str(exc)) from exc
            if emit is not None:
                emit("output_started")
            return True

    def _release_output(self, session: _Playback) -> None:
        with self._sink_lock:
            if self._sink is not None and self._sink[0] is session:
                self._close_output_locked()

    def _close_output_locked(self) -> None:
        if self._sink is not None:
            _, sink = self._sink
            self._sink = None
            try:
                sink.close()
            except Exception:
                pass

    def _record_packet(self, session: _Playback, recorder: _Recorder | None,
                       pkt: av.Packet, stream: av.AudioStream) -> _Recorder | None:
        with self._lock:
            want_record = session.want_record and not session.stopped.is_set()
        if not want_record:
            if recorder is not None:
                self._close_recording(session, recorder)
            return None
        try:
            if recorder is None:
                recorder = _Recorder(self._record_dir, session.station, stream)
                self._publish(session, rec_path=recorder.path)
            recorder.write(pkt)
            return recorder
        except Exception as exc:
            if recorder is not None:
                self._close_recording(session, recorder)
            with self._lock:
                session.want_record = False
            self._publish(session, error=f"record failed: {exc}")
            return None

    def _close_recording(self, session: _Playback, recorder: _Recorder) -> None:
        try:
            recorder.close()
        except Exception as exc:
            self._publish(session, error=f"record close failed: {exc}")
        finally:
            self._publish(session, rec_path="")
