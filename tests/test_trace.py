import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app.trace import PlaybackTrace, trace_packets


class TraceTests(unittest.TestCase):
    def test_trace_flushes_events_and_preserves_existing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "playback.jsonl"
            trace = PlaybackTrace(path)
            try:
                trace.event("listener_mark", state="PLAYING")
            finally:
                trace.close()
            self.assertIsNone(trace.error)
            with self.assertRaises(FileExistsError):
                PlaybackTrace(path)
            records = [json.loads(line) for line in path.read_text().splitlines()]

        records = [row for row in records if row["event"] != "process"]
        self.assertEqual([row["event"] for row in records],
                         ["trace_start", "listener_mark", "trace_end"])
        self.assertEqual(records[1]["state"], "PLAYING")
        self.assertEqual(records[-1]["dropped_events"], 0)

    def test_slow_demux_read_is_traced_before_packet_processing(self):
        emit = Mock()
        with patch("app.trace.time.monotonic", side_effect=[0.0, 0.125, 1.0, 1.001]):
            self.assertEqual(list(trace_packets(emit, iter(["packet"]))), ["packet"])
        emit.assert_called_once_with("demux_wait", duration_ms=125.0)
