"""Opt-in playback events written as JSON Lines on a background thread."""

from __future__ import annotations

import json
import os
import platform
import queue
import sys
import threading
import time
from typing import Callable

try:
    import resource
except ImportError:
    resource = None


Emit = Callable[..., None]
SLOW_S = 0.05


def ms(seconds: float) -> float:
    return round(seconds * 1000, 2)


def slow(emit: Emit, event: str, started: float) -> None:
    elapsed = time.monotonic() - started
    if elapsed >= SLOW_S:
        emit(event, duration_ms=ms(elapsed))


def timed(emit: Emit, event: str, operation):
    """Time a playback operation only while tracing is enabled."""
    def run(*args, **kwargs):
        started = time.monotonic()
        try:
            return operation(*args, **kwargs)
        finally:
            slow(emit, event, started)

    return run


def trace_packets(emit: Emit, packets):
    read_packet = timed(emit, "demux_wait", packets.__next__)
    while True:
        try:
            packet = read_packet()
        except StopIteration:
            return
        yield packet


def _process_usage():
    if resource is not None:
        return resource.getrusage(resource.RUSAGE_SELF)
    return None


def _load_average() -> float | None:
    try:
        return os.getloadavg()[0]
    except (AttributeError, OSError):
        return None


class PlaybackTrace:
    def __init__(self, path: str):
        self._file = open(path, "x", encoding="utf-8", buffering=1)
        self._start = time.monotonic()
        self._events = queue.Queue(maxsize=2048)
        self._closed = threading.Event()
        self._dropped = 0
        self.error: OSError | None = None
        self.event("trace_start", schema=1, unix_ns=time.time_ns(), pid=os.getpid(),
                   system=platform.system(), release=platform.release(), machine=platform.machine(),
                   python=sys.version.split()[0], ssh="SSH_CONNECTION" in os.environ,
                   tmux="TMUX" in os.environ)
        self._writer = threading.Thread(target=self._write, name="ffradio-trace", daemon=True)
        self._writer.start()

    def event(self, name: str, **fields) -> None:
        if self._closed.is_set():
            return
        try:
            self._events.put_nowait((time.monotonic(), name, fields))
        except queue.Full:
            self._dropped += 1

    def close(self) -> None:
        self._closed.set()
        try:
            self._events.put_nowait(None)
        except queue.Full:
            pass
        self._writer.join(timeout=3)
        if self._writer.is_alive():
            self.error = TimeoutError("trace writer did not finish")

    def _line(self, at: float, name: str, fields: dict) -> None:
        record = {"t_ms": ms(at - self._start), "event": name, **fields}
        self._file.write(json.dumps(record, separators=(",", ":")) + "\n")

    def _write(self) -> None:
        last_sample = time.monotonic()
        last_cpu = time.process_time()
        last_usage = _process_usage()
        try:
            with self._file:
                while not self._closed.is_set() or not self._events.empty():
                    deadline = last_sample + 1
                    try:
                        event = self._events.get(timeout=max(0, deadline - time.monotonic()))
                    except queue.Empty:
                        event = None
                    if event is not None:
                        self._line(*event)
                    now = time.monotonic()
                    if now >= deadline:
                        cpu = time.process_time()
                        usage = _process_usage()
                        sample = {
                            "interval_ms": ms(now - last_sample),
                            "wake_late_ms": ms(now - deadline),
                            "cpu_pct": round(100 * (cpu - last_cpu) / (now - last_sample), 1),
                            "load_1m": _load_average(),
                        }
                        if usage is not None and last_usage is not None:
                            sample.update(major_faults=usage.ru_majflt - last_usage.ru_majflt,
                                          voluntary_switches=usage.ru_nvcsw - last_usage.ru_nvcsw,
                                          involuntary_switches=usage.ru_nivcsw - last_usage.ru_nivcsw)
                        self._line(now, "process", sample)
                        last_sample, last_cpu, last_usage = now, cpu, usage
                self._line(time.monotonic(), "trace_end", {"dropped_events": self._dropped})
        except OSError as exc:
            self.error = exc
            self._closed.set()
