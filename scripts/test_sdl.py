import numpy as np, time, sys
sys.path.insert(0, ".")
from ffradio.audio import SDLSink, create_sink

t = 0.0

def tone(frames):
    global t
    f = np.arange(t, t + frames, dtype=np.float32) / 44100 * 440
    t += frames
    sig = (0.05 * np.sin(2 * np.pi * f)).astype(np.float32)
    return np.stack([sig, sig], axis=1)

for prefer in (None, "sdl"):
    try:
        sink = create_sink(44100, 2, tone, prefer=prefer)
        print("opened:", sink.name)
        sink.start()
        time.sleep(1.0)
        sink.stop()
        sink.close()
        print("ok, played 1s on", sink.name)
    except Exception as e:
        print("FAILED", type(e).__name__, e)
