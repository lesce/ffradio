"""Curses interface: station menu + now-playing view.

Design rules (the actual point of the rework):
  * show only information that comes from the stream and is actionable —
    live "now playing" title, station identity, technical format,
    connection state, volume, recording indicator;
  * no ffmpeg stderr spam (there is no subprocess at all now);
  * every key that does something is listed in the footer.
"""

from __future__ import annotations

import curses
import time
import unicodedata
from itertools import zip_longest

from .player import PlayState, Player
from .trace import PlaybackTrace, ms, slow

LOGO = [
    "     _   _           _   _",
    "    /   /             \\   \\",
    "   (   (  (` (-o-) `)  )   )",
    "    \\   \\_ `  -+-  ` _/   /",
    "     \\_       -+-       _/",
    "              -+-",
    "            FFRADIO",
]

# Each frame moves the visible wave farther from the antenna.
LOGO_WAVE_FRAMES = (
    (
        "",
        "",
        "          (` (-o-) `)",
        "           `  -+-  `",
        "              -+-",
    ),
    (
        "",
        "          /         \\",
        "         (   (-o-)   )",
        "          \\   -+-   /",
        "              -+-",
    ),
    (
        "          _         _",
        "         /           \\",
        "        (    (-o-)    )",
        "         \\    -+-    /",
        "              -+-",
    ),
    (
        "         _           _",
        "        /             \\",
        "       (     (-o-)     )",
        "        \\_    -+-    _/",
        "              -+-",
    ),
    (
        "        _             _",
        "       /               \\",
        "      (      (-o-)      )",
        "       \\      -+-      /",
        "        _     -+-     _",
    ),
    (
        "       _               _",
        "      /                 \\",
        "     (       (-o-)       )",
        "      \\       -+-       /",
        "       \\_     -+-     _/",
    ),
    (
        "      _                 _",
        "     /                   \\",
        "    (        (-o-)        )",
        "     \\        -+-        /",
        "      \\_      -+-      _/",
    ),
    (
        "     _                   _",
        "    /                     \\",
        "   (         (-o-)         )",
        "    \\         -+-         /",
        "     \\_       -+-       _/",
    ),
)
LOGO_WIDTH = max(map(len, LOGO))
LOGO_CYCLE_SECONDS = 3.0
LOGO_FRAME_SECONDS = LOGO_CYCLE_SECONDS / len(LOGO_WAVE_FRAMES)

MENU_KEYS = "↑/↓ (or j/k) select · ⏎ play · q quit"
PLAYER_KEYS = "s stop · r record · m mute · +/− volume · ↑/↓ volume · n/p station · q quit"


def _clip(text: str, width: int) -> str:
    if width <= 1:
        return ""
    text = text or ""
    cells = 0
    clip_at = 0
    for index, char in enumerate(text):
        if unicodedata.category(char) not in ("Mn", "Me", "Cf"):
            cells += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        if cells < width:
            clip_at = index + 1
        elif cells > width:
            return text[:clip_at] + "…"
    return text


def _mmss(seconds: float) -> str:
    s = int(seconds)
    if s >= 3600:
        return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"
    return f"{s // 60:02d}:{s % 60:02d}"


def _init_colors() -> None:
    try:
        curses.use_default_colors()
        bg = -1
    except curses.error:
        bg = curses.COLOR_BLACK
    curses.init_pair(1, curses.COLOR_BLACK, curses.COLOR_MAGENTA) # selection
    curses.init_pair(2, curses.COLOR_RED, bg)                     # REC/errors
    curses.init_pair(3, curses.COLOR_CYAN, bg)                    # labels
    curses.init_pair(4, curses.COLOR_GREEN, bg)                   # healthy state
    curses.init_pair(5, curses.COLOR_YELLOW, bg)                  # logo
    curses.init_pair(6, curses.COLOR_BLACK, curses.COLOR_WHITE)   # footer


def _box(scr, y: int, x: int, h: int, w: int, title: str = "") -> int:
    """Draw a box, return the row where content starts."""
    scr.addstr(y, x, "┌" + "─" * (w - 2) + "┐")
    for i in range(1, h - 1):
        scr.addstr(y + i, x, "│" + " " * (w - 2) + "│")
    scr.addstr(y + h - 1, x, "└" + "─" * (w - 2) + "┘")
    if title:
        scr.addstr(y, x + 2, f" {title} ")
    return y + 1


def draw_logo(scr, width: int, *, playing: bool = False) -> None:
    lines = LOGO
    if playing:
        frame_count = len(LOGO_WAVE_FRAMES)
        frame = int(time.monotonic() / LOGO_FRAME_SECONDS) % frame_count
        first_wave = LOGO_WAVE_FRAMES[frame]
        second_wave = LOGO_WAVE_FRAMES[(frame + frame_count // 2) % frame_count]
        waves = [
            "".join(
                first if first != " " else second
                for first, second in zip_longest(first_row, second_row, fillvalue=" ")
            )
            for first_row, second_row in zip(first_wave, second_wave)
        ]
        lines = (*waves, *LOGO[len(first_wave):])

    x = (width - LOGO_WIDTH) // 2
    #style = curses.color_pair(3) | curses.A_BOLD
    for row, line in enumerate(lines):
        if line:
            scr.addstr(row, x, line)


def _fmt_elapsed(status) -> str:
    return _mmss(status.elapsed_s)


def _volume_bar(status, width: int) -> str:
    filled = round(width * status.volume / 100)
    return "[" + "█" * filled + "·" * (width - filled) + "]"


def draw_player(scr, status, tracing: bool = False) -> None:
    h, w = scr.getmaxyx()
    scr.erase()
    draw_logo(scr, w, playing=status.state is PlayState.PLAYING)

    box_w = min(w - 4, 64)
    box_h = 12
    x = max(2, (w - box_w) // 2)
    y = len(LOGO) + 1
    ty = _box(scr, y, x, box_h, box_w, "now playing")
    inner_w = box_w - 4

    state = status.state
    rec_color = curses.color_pair(2) | curses.A_BLINK if status.recording else 0

    def label(row, lab, text, attr=0):
        scr.addstr(row, x + 2, _clip(lab.ljust(11), 11), curses.color_pair(3))
        scr.addstr(row, x + 13, _clip(text, inner_w - 12), attr)

    label(ty + 0, "station", status.station)
    title = status.stream_title or "(radio silence so far…)"
    label(ty + 1, "title", title, curses.A_BOLD)
    station_line = " · ".join(
        part for part in (status.icy_name, status.icy_genre) if part
    )
    label(ty + 2, "who", station_line)
    tech = " · ".join(filter(None, [
        status.codec,
        f"{status.sample_rate / 1000:g} kHz" if status.sample_rate else "",
        f"{status.bitrate_kbps} kbps" if status.bitrate_kbps else "",
        f"({status.sink_backend})" if status.sink_backend else "",
    ]))
    label(ty + 3, "format", tech)
    label(ty + 4, "elapsed", f"{_fmt_elapsed(status)}  (buffer {status.buffered_s:.1f} s)")
    label(ty + 5, "volume",
          f"{_volume_bar(status, inner_w - 26):{inner_w - 26}} "
          f"{status.volume:>3d}%{'  MUTE' if status.muted else ''}")
    state_msg = status.message or state.name.lower()
    label(ty + 6, "state", state_msg,
          curses.color_pair(4) if state is PlayState.PLAYING else curses.color_pair(2))
    rec_text = f"● {status.rec_path}" if status.recording else "—"
    label(ty + 7, "record", rec_text, rec_color)
    if status.underruns:
        underruns = f"Underruns {status.underruns} · {status.missed_frames} missing frames"
        scr.addstr(ty + 8, x + 2,
                   _clip(underruns, inner_w),
                   curses.color_pair(3))

    history_y = y + box_h
    footer_y = h - 1
    history_rows = footer_y - history_y - 1 - bool(status.error)
    if history_rows > 0:
        scr.addstr(history_y, x + 2, "Track history", curses.color_pair(3) | curses.A_BOLD)
        titles = status.track_history or ("No previous tracks yet",)
        for row, title in enumerate(titles[:history_rows], history_y + 1):
            scr.addstr(row, x + 2, _clip(title, inner_w))

    footer = PLAYER_KEYS
    if tracing and w > len(footer) + len(" · ! mark"):
        footer += " · ! mark"
    scr.addstr(footer_y, max(0, (w - len(footer)) // 2), footer, curses.color_pair(6))
    if status.error:
        scr.addstr(h - 2, 3, _clip(f"last error: {status.error}", w - 6),
                   curses.color_pair(2))
    scr.refresh()


def draw_menu(scr, names: list[str], index: int, status=None) -> None:
    h, w = scr.getmaxyx()
    scr.erase()
    draw_logo(scr, w)

    box_w = min(w - 4, max(24, max((len(n) for n in names), default=0) + 10))
    box_h = len(names) + 4
    x = max(2, (w - box_w) // 2)
    y = len(LOGO) + 1
    ty = _box(scr, y, x, box_h, box_w, "stations")
    for i, name in enumerate(names):
        scr.addstr(ty + i, x + 2, "  ")
        if i == index:
            scr.addstr(ty + i, x + 4, _clip(name, box_w - 8),
                       curses.color_pair(1) | curses.A_BOLD)
        else:
            scr.addstr(ty + i, x + 4, _clip(name, box_w - 8))

    if status and status.error and status.state is PlayState.FAILED:
        scr.addstr(y + box_h + 1, x + 2,
                   _clip(f"unable to play {status.station}: {status.error}", w - x - 4),
                   curses.color_pair(2))

    footer = MENU_KEYS
    scr.addstr(h - 1, max(0, (w - len(footer)) // 2), footer, curses.color_pair(6))
    scr.refresh()


def run(radios: dict[str, str], record_dir: str, sink: str | None = None,
        trace: PlaybackTrace | None = None) -> None:
    player = Player(record_dir=record_dir, sink=sink, trace=trace)
    names = list(radios.keys())
    try:
        curses.wrapper(_event_loop, player, names, radios, trace)
    finally:
        player.shutdown()


def _event_loop(scr, player: Player, names: list[str], radios: dict[str, str],
                trace: PlaybackTrace | None = None) -> None:
    curses.raw()  # Ctrl+C reaches us as a key, no traceback, no signal circus
    scr.keypad(True)
    _init_colors()

    page = "menu"
    index = 0
    next_sample = 0.0
    last_state = None

    while True:
        started = time.monotonic() if trace is not None else 0.0
        status = player.status()
        if trace is not None and (status.state is not last_state or started >= next_sample):
            trace.event("playback", state=status.state.name, sink=status.sink_backend,
                        elapsed_ms=ms(status.elapsed_s), pcm_buffer_ms=ms(status.buffered_s),
                        underruns=status.underruns, missed_frames=status.missed_frames,
                        muted=status.muted, recording=status.recording)
            next_sample = started + 1
            last_state = status.state
        if page == "player":
            draw_player(scr, status, tracing=trace is not None)
            if status.state in (PlayState.STOPPED, PlayState.FAILED):
                page = "menu"  # connection died for good: back to the menu
        else:
            draw_menu(scr, names, index, status)

        if trace is not None:
            slow(trace.event, "tui_draw_slow", started)
        if page == "player":
            scr.timeout(100 if status.state is PlayState.PLAYING else 200)
        else:
            scr.timeout(400)
        key = scr.getch()
        if trace is not None and key == ord("!"):
            status = player.status()
            trace.event("listener_mark", state=status.state.name,
                        elapsed_ms=ms(status.elapsed_s), pcm_buffer_ms=ms(status.buffered_s),
                        missed_frames=status.missed_frames)
            continue
        if key == curses.KEY_RESIZE:
            continue

        if page == "menu":
            if key in (ord("q"), 3, 27):
                return
            elif key in (curses.KEY_UP, ord("k")):
                index = (index - 1) % len(names)
            elif key in (curses.KEY_DOWN, ord("j")):
                index = (index + 1) % len(names)
            elif key in (10, 13, curses.KEY_ENTER):
                player.play(names[index], radios[names[index]])
                page = "player"
        else:  # player
            if key in (ord("q"), 3):
                player.stop()
                return
            elif key in (ord("s"), 27):
                player.stop()
                page = "menu"
            elif key == ord("r"):
                player.toggle_record()
            elif key == ord("m"):
                player.toggle_mute()
            elif key in (ord("+"), ord("="), curses.KEY_UP):
                player.nudge_volume(+5)
            elif key in (ord("-"), ord("_"), curses.KEY_DOWN):
                player.nudge_volume(-5)
            elif key == ord("n"):
                index = (index + 1) % len(names)
                player.play(names[index], radios[names[index]])
            elif key == ord("p"):
                index = (index - 1) % len(names)
                player.play(names[index], radios[names[index]])
