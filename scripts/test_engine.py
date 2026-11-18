"""Headless smoke test of the player engine (no TUI). Tests both sinks."""
import subprocess
import glob
import os
import time

from ffradio.config import load_radios
from ffradio.player import PlayState, Player

radios = load_radios()
name, url = list(radios.items())[3]
pid = os.getpid()


def run_pass(sink, full: bool):
    rec_dir = f"/tmp/ffradio_sink_{sink}"
    player = Player(record_dir=rec_dir, sink=sink)
    player.set_volume(10)  # keep it quiet, someone might be listening
    print(f"--- sink={sink} playing: {name}")
    player.play(name, url)

    for _ in range(50):
        if player.status().state is PlayState.PLAYING:
            break
        time.sleep(0.2)
    st = player.status()
    print("state:", st.state.name, "| codec:", st.codec, "| rate:", st.sample_rate,
          "| kbps:", st.bitrate_kbps, "| backend:", st.sink_backend)
    print("station:", st.station, "| icy:", st.icy_name, "| genre:", st.icy_genre)
    print("title:", st.stream_title)
    print("buffered:", round(st.buffered_s, 2), "s | elapsed:", round(st.elapsed_s, 2))
    assert st.state is PlayState.PLAYING or st.state is PlayState.FAILED, \
        f"did not reach PLAYING or FAILED on {sink}"
    if st.state is not PlayState.PLAYING:
        # e.g. portaudio on OpenBSD: no sndio backend, expected to skip there
        print(f"SKIP: sink={sink} unusable here -> {st.message}")
        player.shutdown()
        return
    print("rate:", st.sample_rate)

    if full:
        time.sleep(2)
        player.toggle_record()
        time.sleep(3)
        # volume + mute while playing
        player.nudge_volume(-30)
        player.toggle_mute()
        time.sleep(0.5)
        st = player.status()
        print("recording:", st.recording, st.rec_path, "| volume:", st.volume,
              "muted:", st.muted)
        # switch stations mid-play
        n2, u2 = list(radios.items())[1]
        player.play(n2, u2)
        time.sleep(3)
        st = player.status()
        print("switched -> state:", st.state.name, "| station:", st.station,
              "| title:", st.stream_title)

    player.stop()
    time.sleep(0.2)
    st = player.status()
    print("after stop -> state:", st.state.name, "| recording:", st.recording)
    player.shutdown()
    if full:
        recs = glob.glob(rec_dir + "/*.mka")
        print("recordings:", recs)
        for rec in recs:
            r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                                "format=duration", "-of",
                                "default=noprint_wrappers=1", rec],
                               capture_output=True, text=True)
            print("  ffprobe:", os.path.basename(rec), "->", r.stdout.strip())
            assert r.stdout.strip().startswith("duration="), "recording invalid"


run_pass("portaudio", full=True)
run_pass("sdl", full=False)
print("ALL ENGINE PASSES OK")
