"""Drive the TUI with --sink sdl through a pty (player + record + quit)."""
import glob, os, pty, select, signal, subprocess, time

master, slave = pty.openpty()
os.set_blocking(master, False)
env = {**os.environ, "TERM": "xterm-256color", "PYTHONPATH": "."}
proc = subprocess.Popen(
    [".venv/bin/python", "-u", "main.py", "--sink", "sdl",
     "--record-dir", "/tmp/ffradio_sdl_tui"],
    stdin=slave, stdout=slave, stderr=open("/tmp/ffradio_sdl_err.log", "w"),
    env=env, preexec_fn=os.setsid)
os.close(slave)

def read_once():
    try:
        chunk = os.read(master, 65536)
    except BlockingIOError:
        return b""
    except OSError:
        return b""
    return chunk or b""

def snap(tag, wait=1.5, send=None):
    if send:
        os.write(master, send)
    end = time.monotonic() + wait
    acc = b""
    while time.monotonic() < end:
        r, _, _ = select.select([master], [], [], min(0.2, end - time.monotonic()))
        if r:
            chunk = read_once()
            if not chunk:
                break
            acc += chunk
    print(f"[{tag}] bytes={len(acc)} nowplaying={b'now playing' in acc} "
          f"title={b'title' in acc} sdl_shown={b'(sdl)' in acc}", flush=True)
    return acc

snap("menu")
snap("play", 2.5, b"\r")         # play first station with the SDL sink
snap("record", 3.0, b"r")
snap("stop", 1.0, b"s")
snap("quit", 2.0, b"q")

deadline = time.monotonic() + 8
exit_code = None
while time.monotonic() < deadline:
    try:
        wpid, wstatus = os.waitpid(proc.pid, os.WNOHANG)
    except ChildProcessError:
        exit_code = 0
        break
    if wpid != 0:
        exit_code = wstatus
        break
    time.sleep(0.25)
print("process exited:", exit_code, flush=True)
if exit_code is None:
    os.kill(proc.pid, signal.SIGKILL)
    print("HUNG — killed")

recs = glob.glob("/tmp/ffradio_sdl_tui/*.mka")
print("recordings:", recs)
for rec in recs:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "default=noprint_wrappers=1", rec],
                       capture_output=True, text=True)
    print("ffprobe:", os.path.basename(rec), "->", r.stdout.strip())
