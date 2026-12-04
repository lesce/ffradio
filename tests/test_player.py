import threading
import unittest
from unittest.mock import Mock, patch

import numpy as np

from app.player import Player, PlayState, _AudioBuffer, _Playback


class PlayerTests(unittest.TestCase):
    def test_partial_underrun_counts_missing_frames_until_recovery(self):
        player = Player()
        buffer = _AudioBuffer(8000)
        session = _Playback("Station", "url", buffer=buffer)
        player._active = session
        player.set_volume(100)
        player._publish(session, state=PlayState.PLAYING)
        buffer.put(np.ones((256, 2), dtype=np.float32))

        data = player._fill(session, buffer, 1024)
        np.testing.assert_array_equal(data[:256], 1)
        np.testing.assert_array_equal(data[256:], 0)
        status = player.status()
        self.assertIs(status.state, PlayState.BUFFERING)
        self.assertEqual(status.elapsed_s, 0.032)
        self.assertEqual(status.underruns, 1)
        self.assertEqual(status.missed_frames, 768)

        buffer.put(np.ones((1024, 2), dtype=np.float32))
        np.testing.assert_array_equal(player._fill(session, buffer, 1024), 0)
        self.assertEqual(buffer.frames(), 1024)
        self.assertEqual(player.status().underruns, 1)
        self.assertEqual(player.status().missed_frames, 1792)

        buffer.put(np.ones((256, 2), dtype=np.float32))
        np.testing.assert_array_equal(player._fill(session, buffer, 1024), 1)
        self.assertIs(player.status().state, PlayState.PLAYING)
        self.assertEqual(player.status().underruns, 1)

    def test_stop_wakes_a_full_buffer(self):
        buffer = _AudioBuffer(1000)
        capacity = 4000
        buffer.put(np.ones((capacity, 2), dtype=np.float32))
        result = []
        producer = threading.Thread(
            target=lambda: result.append(buffer.put(np.zeros((1, 2), dtype=np.float32))),
            daemon=True,
        )
        producer.start()
        try:
            self.assertTrue(producer.is_alive())
        finally:
            buffer.close()
            producer.join(timeout=1)
        self.assertEqual(result, [False])
        self.assertEqual(buffer.frames(), 0)

    def test_switch_and_stop_while_connections_are_blocked(self):
        player = Player()
        opened = {url: threading.Event() for url in ("first", "second")}
        release = {url: threading.Event() for url in opened}
        closed_first = threading.Event()
        containers = {url: Mock() for url in opened}
        containers["first"].close.side_effect = closed_first.set

        def open_stream(url, **_):
            opened[url].set()
            if not release[url].wait(timeout=10):
                raise TimeoutError("test did not release the connection")
            return containers[url]

        with patch("app.player.av.open", side_effect=open_stream):
            player.play("First", "first")
            try:
                self.assertTrue(opened["first"].wait(timeout=1))
                # The first connection stays blocked throughout the switch.
                switch = threading.Thread(target=lambda: player.play("Second", "second"))
                switch.start()
                switch.join(timeout=1)
                self.assertFalse(switch.is_alive())
                self.assertTrue(opened["second"].wait(timeout=1))

                release["first"].set()
                self.assertTrue(closed_first.wait(timeout=1))
                self.assertEqual(player.status().station, "Second")
                self.assertIs(player.status().state, PlayState.CONNECTING)

                stop = threading.Thread(target=player.stop)
                stop.start()
                stop.join(timeout=1)
                self.assertFalse(stop.is_alive())
            finally:
                for event in release.values():
                    event.set()
                player.shutdown()

        self.assertIs(player.status().state, PlayState.STOPPED)
        self.assertEqual(player.status().station, "Second")
        for container in containers.values():
            container.close.assert_called_once_with()
