#include "radio.h"
#include "visualizer.h"

#include <curses.h>
#include <libavutil/time.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <wchar.h>

enum {
    LOGO_HEIGHT = 7, LOGO_WIDTH = 33, PIXEL_ROWS = (LOGO_HEIGHT - 1) * 2,
    ANTENNA_WIDTH = 9, WAVE_FRAMES = 8, WAVE_CYCLE_US = 3000000
};

static const char antenna[PIXEL_ROWS][ANTENNA_WIDTH + 1] = {
    ".........",
    ".........",
    "...###...",
    "..#####..",
    "..#####..",
    "...###...",
    "...###...",
    "..##.##..",
    "..#####..",
    ".##...##.",
    ".#######.",
    "#########",
};

static const char *const crossbones[] = {
    "o\\               /o",
    "  \\             /",
    "   \\           /",
    "    \\         /",
    "   /           \\",
    "o_/             \\_o",
};

static const char *const crossbones_side[] = {
    "oo", " |", " |", " |", " |", "oo",
};

static const char *const skull_faces[][5] = {
    {" .------.", "/ X    O \\", "|    ^   |", " \\_||||_/", "   '---'"},
    {"   .---.", "  /    O\\", "  |     _)", "   \\_|||", "     '--'"},
    {" .------.", "/        \\", "|        |", " \\______/", "   '---'"},
    {"  .---.", " /O    \\", "(_     |", " |||_/ ", " '--'"},
};

static int least(int a, int b)
{
    return a < b ? a : b;
}

static void text_at(int row, int col, int width, const char *text, int style)
{
    if (row < 0 || row >= LINES || col < 0 || col >= COLS)
        return;
    width = least(width, COLS - col - (row == LINES - 1));
    if (width <= 0)
        return;

    attrset(style);
    move(row, col);
    mbstate_t state = {0};
    while (*text) {
        wchar_t character;
        size_t length = mbrtowc(&character, text, MB_CUR_MAX, &state);
        int cells = 1;
        if (length == (size_t)-1 || length == (size_t)-2) {
            memset(&state, 0, sizeof(state));
            length = 1;
            addch('?');
        } else if ((cells = wcwidth(character)) < 0) {
            cells = 1;
            addch(' ');
        } else {
            if (cells > width)
                break;
            addnstr(text, (int)length);
        }
        width -= cells;
        text += length;
        if (width == 0)
            break;
    }
    attrset(A_NORMAL);
}

static void line_at(int row, const char *text, int style)
{
    int bytes = (int)strlen(text);
    int col = bytes < COLS ? (COLS - bytes) / 2 : 0;
    text_at(row, col, COLS - col, text, style);
}

static void draw_wave(bool pixels[PIXEL_ROWS][LOGO_WIDTH], int phase)
{
    const int center_x = LOGO_WIDTH / 2;
    const int center_y = 4;
    const int radius = 5 + phase;
    const int height = 2 + phase / 3;
    for (int dy = -height; dy <= height; dy++) {
        int x = radius - (dy * dy + height) / (2 * height);
        pixels[center_y + dy][center_x - x] = true;
        pixels[center_y + dy][center_x + x] = true;
    }
}

static void draw_antenna(bool playing, int style)
{
    bool pixels[PIXEL_ROWS][LOGO_WIDTH] = {{false}};
    int antenna_x = (LOGO_WIDTH - ANTENNA_WIDTH) / 2;
    for (int row = 0; row < PIXEL_ROWS; row++)
        for (int col = 0; col < ANTENNA_WIDTH; col++)
            pixels[row][antenna_x + col] = antenna[row][col] == '#';

    if (playing) {
        int phase = (int)(av_gettime_relative() / (WAVE_CYCLE_US / WAVE_FRAMES) % WAVE_FRAMES);
        draw_wave(pixels, phase);
        draw_wave(pixels, (phase + WAVE_FRAMES / 2) % WAVE_FRAMES);
    }

    // One terminal cell packs two pixel rows. Keep a fallback for the C locale.
    const char *const blocks[] = {" ", "▀", "▄", "█"};
    const char *const fallback[] = {" ", "^", "_", "#"};
    const char *const *glyphs = wcwidth(L'▀') == 1 && wcwidth(L'▄') == 1 &&
        wcwidth(L'█') == 1 ? blocks : fallback;
    int x = (COLS - LOGO_WIDTH) / 2;
    for (int row = 0; row < PIXEL_ROWS; row += 2) {
        char line[LOGO_WIDTH * 3 + 1];
        size_t offset = 0;
        for (int col = 0; col < LOGO_WIDTH; col++) {
            int index = pixels[row][col] + 2 * pixels[row + 1][col];
            const char *glyph = glyphs[index];
            size_t bytes = strlen(glyph);
            memcpy(line + offset, glyph, bytes);
            offset += bytes;
        }
        line[offset] = '\0';
        text_at(row / 2, x, LOGO_WIDTH, line, style);
    }
    text_at(LOGO_HEIGHT - 1, (COLS - 7) / 2, 7, "FFRADIO", style);
}

static void draw_logo(bool skull, bool playing)
{
    if (COLS < LOGO_WIDTH || LINES < LOGO_HEIGHT + 6)
        return;
    int style = COLOR_PAIR(5) | A_BOLD;
    if (skull) {
        int x = (COLS - 19) / 2;
        size_t phase = playing ? (size_t)(av_gettime_relative() / 750000) % 4 : 0;
        const char *const *bones = phase % 2 ? crossbones_side : crossbones;
        int bone_x = x + (phase == 1 ? 4 : phase == 3 ? 13 : 0);
        if (phase != 2)
            for (size_t row = 0; row < sizeof(crossbones) / sizeof(crossbones[0]); row++)
                text_at((int)row, bone_x, 19, bones[row], style);
        for (size_t row = 0; row < sizeof(skull_faces[0]) / sizeof(skull_faces[0][0]); row++)
            text_at((int)row, x + 4, 11, skull_faces[phase][row], style);
        if (phase == 2)
            for (size_t row = 0; row < sizeof(crossbones) / sizeof(crossbones[0]); row++)
                for (int col = 0; bones[row][col]; col++)
                    if (bones[row][col] != ' ')
                        mvaddch((int)row, bone_x + col, (chtype)bones[row][col] | style);
        text_at(LOGO_HEIGHT - 1, (COLS - 7) / 2, 7, "FFRADIO", style);
        return;
    }

    draw_antenna(playing, style);
}

static void panel(int row, int col, int height, int width, const char *title)
{
    if (height < 2 || width < 4 || row + height > LINES)
        return;
    mvhline(row, col + 1, ACS_HLINE, width - 2);
    mvhline(row + height - 1, col + 1, ACS_HLINE, width - 2);
    mvvline(row + 1, col, ACS_VLINE, height - 2);
    mvvline(row + 1, col + width - 1, ACS_VLINE, height - 2);
    mvaddch(row, col, ACS_ULCORNER);
    mvaddch(row, col + width - 1, ACS_URCORNER);
    mvaddch(row + height - 1, col, ACS_LLCORNER);
    mvaddch(row + height - 1, col + width - 1, ACS_LRCORNER);
    text_at(row, col + 2, width - 4, title, A_BOLD);
}

static void label(int row, int col, int width, const char *name, const char *value, int style)
{
    int label_width = width >= 30 ? 11 : 8;
    text_at(row, col, label_width - 1, name, COLOR_PAIR(3));
    text_at(row, col + label_width, width - label_width, value, style);
}

static bool show_logo(bool playing_view)
{
    return COLS >= LOGO_WIDTH && LINES >= (playing_view ? 21 : LOGO_HEIGHT + 6);
}

static void draw_header(bool skull, bool playing, bool inline_logo)
{
    if (inline_logo)
        text_at(LOGO_HEIGHT - 1, (COLS - 7) / 2, 7, "FFRADIO", COLOR_PAIR(5) | A_BOLD);
    else
        draw_logo(skull, playing);
}

static void draw_player(const Station *station, const Status *status, bool skull,
                        bool inline_logo)
{
    int footer = LINES - 1;
    int width = least(COLS - 2, 64);
    if (width < 16 || LINES < 5) {
        line_at(0, "Resize terminal or press q", A_BOLD);
        return;
    }
    int x = (COLS - width) / 2;
    int y = show_logo(true) ? LOGO_HEIGHT + 1 : 0;
    if (y)
        draw_header(skull, status->state == PLAYING, inline_logo);

    bool error = *status->error && LINES >= 7;
    int body_end = footer - error;
    int height = least(12, body_end - y);
    panel(y, x, height, width, " now playing ");

    char description[600];
    int row = y + 1;
    int bottom = y + height - 1;
    if (row < bottom)
        label(row++, x + 2, width - 4, "station", station->name, A_NORMAL);
    if (row < bottom)
        label(row++, x + 2, width - 4, "title", *status->title ?
              status->title : "(radio silence so far…)", A_BOLD);
    if (row < bottom)
        label(row++, x + 2, width - 4, "state", *status->message ?
              status->message : "playing", COLOR_PAIR(status->state == PLAYING ? 4 : 2));
    if (row < bottom) {
        snprintf(description, sizeof(description), "%d%%%s", status->volume,
                 status->muted ? "  MUTE" : "");
        label(row++, x + 2, width - 4, "volume", description, A_NORMAL);
    }
    if (row < bottom) {
        snprintf(description, sizeof(description), "%s%s%s", status->icy_name,
                 *status->icy_name && *status->icy_genre ? " · " : "", status->icy_genre);
        label(row++, x + 2, width - 4, "who", description, A_NORMAL);
    }
    if (row < bottom) {
        description[0] = '\0';
        if (*status->codec)
            snprintf(description, sizeof(description), "%s · %g kHz · %d kbps (%s)",
                     status->codec, status->sample_rate / 1000.0,
                     status->bitrate, status->backend);
        label(row++, x + 2, width - 4, "format", description, A_NORMAL);
    }
    if (row < bottom) {
        long seconds = (long)status->elapsed;
        snprintf(description, sizeof(description), "%02ld:%02ld  (buffer %.1f s)",
                 seconds / 60, seconds % 60, status->buffered);
        label(row++, x + 2, width - 4, "elapsed", description, A_NORMAL);
    }
    if (row < bottom) {
        const char *name = strrchr(status->recording, '/');
        if (*status->recording)
            snprintf(description, sizeof(description), "● %.580s",
                     name ? name + 1 : status->recording);
        label(row++, x + 2, width - 4, "record", *status->recording ?
              description : "—", *status->recording ? COLOR_PAIR(2) | A_BOLD : A_NORMAL);
    }
    if (row < bottom && status->underruns) {
        snprintf(description, sizeof(description), "(%u audio underruns)", status->underruns);
        text_at(row, x + 2, width - 4, description, COLOR_PAIR(3));
    }

    int history = y + height;
    if (history + 1 < body_end) {
        text_at(history++, x + 2, width - 4, "Track history", COLOR_PAIR(3) | A_BOLD);
        if (!status->history_count)
            text_at(history, x + 2, width - 4, "No previous tracks yet", A_NORMAL);
        for (size_t i = 0; i < status->history_count && history < body_end; i++)
            text_at(history++, x + 2, width - 4, status->history[i], A_NORMAL);
    }
    if (error)
        text_at(footer - 1, 1, COLS - 2, status->error, COLOR_PAIR(2));
    line_at(footer, "s stop · r rec · m mute · +/- vol · n/p station · l logo · q quit", COLOR_PAIR(6));
}

static void draw_menu(const Station *stations, size_t count, size_t index,
                      const Status *status, bool skull, bool inline_logo)
{
    if (LINES < 5 || COLS < 16) {
        line_at(0, "Resize terminal or press q", A_BOLD);
        return;
    }
    int y = show_logo(false) ? LOGO_HEIGHT + 1 : 0;
    if (y)
        draw_header(skull, false, inline_logo);
    int width = least(64, COLS - 2);
    int x = (COLS - width) / 2;
    int footer = LINES - 1;
    bool error = status->state == FAILED && *status->error;
    int rows = footer - error - y - 2;
    size_t visible = (size_t)rows < count ? (size_t)rows : count;
    size_t first = index < visible ? 0 : index - visible + 1;
    panel(y, x, (int)visible + 2, width, " stations ");
    for (size_t i = 0; i < visible; i++) {
        size_t station = first + i;
        text_at(y + 1 + (int)i, x + 2, width - 4, stations[station].name,
                station == index ? COLOR_PAIR(1) | A_REVERSE | A_BOLD : A_NORMAL);
    }
    if (error)
        text_at(footer - 1, 1, COLS - 2, status->error, COLOR_PAIR(2));
    line_at(footer, "Up/Down or j/k select · Enter play · l logo · q quit", COLOR_PAIR(6));
}

static void colors(void)
{
    if (!has_colors())
        return;
    start_color();
    int background = use_default_colors() == OK ? -1 : COLOR_BLACK;
    init_pair(1, COLOR_YELLOW, background);
    init_pair(2, COLOR_RED, background);
    init_pair(3, COLOR_CYAN, background);
    init_pair(4, COLOR_GREEN, background);
    init_pair(5, COLOR_YELLOW, background);
    init_pair(6, COLOR_WHITE, background);
}

int run_tui(Player *player, const Station *stations, size_t count, VisualizerMode visualizer_mode)
{
    if (!isatty(STDIN_FILENO) || !isatty(STDOUT_FILENO)) {
        fputs("ffradio requires an interactive terminal\n", stderr);
        return 1;
    }
    Visualizer *visualizer = visualizer_mode == VISUALIZER_OFF ?
        NULL : visualizer_open(visualizer_mode == VISUALIZER_ITERM);
    WINDOW *screen = initscr();
    if (!screen) {
        visualizer_close(visualizer);
        return 1;
    }
    raw();
    noecho();
    keypad(screen, TRUE);
    curs_set(0);
    colors();

    enum { FOCUS_IN = KEY_MAX + 1, FOCUS_OUT };
    bool iterm_tmux = visualizer && visualizer_mode == VISUALIZER_ITERM && getenv("TMUX");
    bool track_focus = iterm_tmux &&
        define_key("\033[I", FOCUS_IN) == OK && define_key("\033[O", FOCUS_OUT) == OK;
    if (track_focus) {
        fputs("\033[?1004h", stdout);
        fflush(stdout);
    }

    size_t index = 0;
    bool playing_view = false;
    bool skull = false;
    bool focused = true;
    bool previous_inline_logo = false;
    for (;;) {
        Status status;
        player_status(player, &status);
        if (status.state == FAILED || status.state == STOPPED)
            playing_view = false;

        bool inline_logo = show_logo(playing_view) &&
            (focused ? visualizer_ready(visualizer) : previous_inline_logo);
        if (!inline_logo)
            visualizer_update(visualizer, false, false, 0, 0, 0, 0);
        if (inline_logo != previous_inline_logo)
            clearok(screen, TRUE);
        previous_inline_logo = inline_logo;
        erase();
        if (playing_view)
            draw_player(&stations[index], &status, skull, inline_logo);
        else
            draw_menu(stations, count, index, &status, skull, inline_logo);
        if (iterm_tmux)
            move(1, COLS / 2);
        refresh();
        int row, col;
        getyx(screen, row, col);
        if (focused && inline_logo)
            visualizer_update(visualizer, status.state == PLAYING, skull,
                              inline_logo ? LOGO_HEIGHT - 1 : 0, COLS, row, col);
        timeout(!focused ? 400 : iterm_tmux ? 200 :
                inline_logo && status.state == PLAYING ? 50 : playing_view ? 100 : 400);

        int key = getch();
        if (track_focus && (key == FOCUS_IN || key == FOCUS_OUT)) {
            if (!focused && key == FOCUS_IN)
                visualizer_update(visualizer, false, false, 0, 0, 0, 0);
            focused = key == FOCUS_IN;
            continue;
        }
        if (key == KEY_RESIZE) {
            visualizer_update(visualizer, false, false, 0, 0, 0, 0);
            clearok(screen, TRUE);
            continue;
        }
        if (key == 'q' || key == 3 || (!playing_view && key == 27))
            break;
        if (key == 'l') {
            skull = !skull;
        } else if (playing_view) {
            switch (key) {
            case 's': case 27:
                player_stop(player);
                playing_view = false;
                break;
            case 'r': player_toggle_record(player); break;
            case 'm': player_toggle_mute(player); break;
            case '+': case '=': case KEY_UP: player_adjust_volume(player, 5); break;
            case '-': case '_': case KEY_DOWN: player_adjust_volume(player, -5); break;
            case 'n': case 'p':
                index = key == 'n' ? (index + 1) % count : (index + count - 1) % count;
                player_play(player, &stations[index]);
                break;
            }
        } else {
            switch (key) {
            case 'k': case KEY_UP: index = (index + count - 1) % count; break;
            case 'j': case KEY_DOWN: index = (index + 1) % count; break;
            case '\n': case '\r': case KEY_ENTER:
                player_play(player, &stations[index]);
                playing_view = true;
                break;
            }
        }
    }
    visualizer_close(visualizer);
    if (track_focus) {
        fputs("\033[?1004l", stdout);
        fflush(stdout);
    }
    endwin();
    player_stop(player);
    return 0;
}
