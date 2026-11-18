"""Drive the real TUI through a pty: menu -> play -> record -> stop -> quit."""
import faulthandler, glob, os, pty, select, signal, subprocess, sys, time

faulthandler.dump_traceback_later(45, exit=True)

master, slave = pty.openpty()
env = {**os.environ, "TERM": "xterm-256color", "PYTHONPATH": ".",
       "FFRADIO_DEBUG": "1"}
proc = subprocess.Popen(
    [".venv/bin/python", "-u", "main.py", "--record-dir", "/tmp/ffradio_tui_rec"],
    stdin=slave, stdout=slave, stderr=open("/tmp/ffradio_tui_err.log", "w"),
    env=env, preexec_fn=os.setsid,
)
os.close(slave)
os.set_blocking(master, False)

def snap(tag, wait=1.5):
    end = time.monotonic() + wait
    acc = b""
    while time.monotonic() < end:
        r, _, _ = select.select([master], [], [], min(0.2, end - time.monotonic()))
        if r:
            try:
                chunk = os.read(master, 65536)
                if not chunk:
                    break
                acc += chunk
            except (BlockingIOError, OSError):
                break
    print(f"[{tag}] bytes={len(acc)} stations={b'stations' in acc} "
          f"nowplaying={b'now playing' in acc} title={b'title' in acc} "
          f"mka={b'.mka' in acc}", flush=True)
    with open(f"/tmp/ffradio_pty_{tag}.raw", "wb") as fh:
        fh.write(acc)
    return acc

def send(data: bytes, wait=1.0):
    print(f"    send {data!r}", flush=True)
    try:
        os.write(master, data)
    except OSError as exc:
        print(f"    !! child died at this key ({exc}); poll={proc.poll()}", flush=True)
    time.sleep(wait)

snap("menu")
send(b"k", 0.5)        # up? no: k = up/down per vim... use j twice -> third station
send(b"j", 0.5)        # down -> Nicecream Blue
send(b"j", 0.5)        # down -> Nicecream Green
send(b"\r", 1.0)       # play (CR in raw mode)
snap("player", 2.0)
send(b"r", 3.0)        # record ~3s
snap("recording", 0.5)
send(b"m", 0.5)        # mute
send(b"s", 1.0)        # stop -> menu
snap("back-to-menu", 1.0)
send(b"q", 1.0)        # quit

exit_code = None
eof = False
acc_all = b""
end = time.monotonic() + 15
while time.monotonic() < end:
    readable = select.select([master], [], [], 0.2)[0]
    if readable and not eof:
        try:
            chunk = os.read(master, 65536)
        except BlockingIOError:
            chunk = None  # EAGAIN — no data yet, child alive, select lied
        except OSError:
            chunk = True  # EIO — all slave fds closed, child is going away
        if chunk is True:
            eof = True
        elif chunk == b"":  # EOF: child closed its terminal
            eof = True
        else:
            acc_all += chunk
    try:
        wait_pid, wait_status = os.waitpid(proc.pid, os.WNOHANG)
    except ChildProcessError:
        wait_pid = proc.pid
        wait_status = 0
    if wait_pid != 0:  # reaped (or already gone): child finished
        exit_code = 0 if wait_status == 0 else wait_status
        break
    if eof:
        continue  # child closed the terminal but is still tearing down
print("process exited:", exit_code, flush=True)
if exit_code is None:
    os.kill(proc.pid, signal.SIGKILL)
    print("HUNG — killed", flush=True)

out = b""
while True:
    r, _, _ = select.select([master], [], [], 0.2)
    if not r:
        break
    try:
        chunk = os.read(master, 65536)
    except (BlockingIOError, OSError):
        break
    if not chunk:  # EOF
        break
    out += chunk
if out_and_traces := [l for l in acc_all.decode(errors="replace").splitlines() if "Traceback" in l]:
    print(out_and_traces)

print("recordings made:", glob.glob("/tmp/ffradio_tui_rec/*"))

# validate the TUI-made recording
for rec in glob.glob("/tmp/ffradio_tui_rec/*.mka"):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "default=noprint_wrappers=1", rec],
                       capture_output=True, text=True)
    print("ffprobe:", rec.split("/")[-1], "->", r.stdout.strip())
