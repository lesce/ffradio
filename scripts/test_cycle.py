"""Multi-session cycle test: play -> stop -> play same -> stop (both sinks)."""
import sys, time
sys.path.insert(0, ".")

from ffradio.config import load_radios
from ffradio.player import PlayState, Player
from ffradio.audio import SinkError, create_sink
import numpy as np

radios = load_radios()
name, url = list(radios.items())[1]  # Nicecream Red

def can_use(sink_name):
    try:
        s = create_sink(44100, 2, lambda n: np.zeros((n, 2), np.float32), prefer=sink_name)
        s.close()
        return True
    except SinkError as e:
        print(f"[{sink_name}] backend unavailable: {e}")
        return False

def wait_playing(p, timeout=15):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if p.status().state is PlayState.PLAYING:
            return True
        time.sleep(0.2)
    return False

for backend in ("sdl", "portaudio"):
    if not can_use(backend):
        print(f"--- SKIP {backend}: unavailable on this machine")
        continue
    print(f"--- {backend}: 3 cycles of play->stop")
    p = Player(record_dir="/tmp/ffradio_cycle", sink=backend)
    p.set_volume(15)
    for i in range(3):
        p.play(name, url)
        ok = wait_playing(p)
        st = p.status()
        print(f"  cycle {i}: playing={ok} state={st.state.name} "
              f"backend={st.sink_backend} msg={st.message!r} err={st.error!r}")
        if not ok:
            print(f"  CYCLE {i} FAILED on {backend}")
            break
        (p.stop())
        time.sleep(0.3)
    p.shutdown()
print("DONE")
