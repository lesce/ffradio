#include "visualizer.h"

#include <SDL.h>
#include <errno.h>
#include <libavcodec/avcodec.h>
#include <libavformat/avformat.h>
#include <libavutil/base64.h>
#include <libavutil/mem.h>
#include <libavutil/random_seed.h>
#include <libavutil/time.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <termios.h>
#include <unistd.h>
#include <wchar.h>
#include <zlib.h>

enum {
    WIDTH = 192, HEIGHT = 108, CENTER = WIDTH / 2, EMITTER_Y = 38,
    CYCLE_US = 3000000, CYCLE_FRAMES = 38, TMUX_DIRECT_FRAMES = 24,
    PALETTE_START = 16, PALETTE_SIZE = 256
};

struct Visualizer {
    SDL_Surface *surface;
    SDL_Renderer *renderer;
    unsigned char *compressed;
    char *encoded;
    char *encoded_gif;
    int gif_size;
    unsigned image;
    int rows;
    int cols;
    int frame;
    int64_t playing_since;
    int64_t last_sent;
    int64_t geometry_checked;
    int pane_row;
    int pane_col;
    int image_width;
    bool pane_visible;
    bool tmux;
    bool tmux_direct;
    bool playing;
    bool visible;
    bool gif_visible;
};

static void color(SDL_Renderer *renderer, Uint32 rgb)
{
    SDL_SetRenderDrawColor(renderer, (Uint8)(rgb >> 16), (Uint8)(rgb >> 8), (Uint8)rgb, 255);
}

static void rect(SDL_Renderer *renderer, int x, int y, int width, int height, Uint32 rgb)
{
    SDL_Rect area = {x, y, width, height};
    color(renderer, rgb);
    SDL_RenderFillRect(renderer, &area);
}

static void ridge(SDL_Renderer *renderer, const int heights[WIDTH / 8 + 1], Uint32 rgb)
{
    color(renderer, rgb);
    for (int x = 0; x < WIDTH; x++) {
        int segment = x / 8;
        int step = x % 8;
        int y = (heights[segment] * (8 - step) + heights[segment + 1] * step) / 8;
        SDL_RenderDrawLine(renderer, x, y, x, HEIGHT - 1);
    }
}

static void draw_landscape(SDL_Renderer *renderer)
{
    static const int far_ridge[WIDTH / 8 + 1] = {
        79, 73, 62, 65, 75, 70, 66, 71, 80, 75, 72, 77, 83,
        73, 63, 67, 74, 69, 58, 67, 78, 74, 66, 62, 68
    };
    static const int near_ridge[WIDTH / 8 + 1] = {
        89, 86, 82, 85, 88, 91, 88, 87, 90, 92, 88, 81, 80,
        83, 88, 92, 91, 87, 84, 89, 83, 80, 84, 89, 90
    };
    static const SDL_Point stars[] = {
        {13, 22}, {23, 44}, {27, 10}, {41, 19}, {52, 30}, {61, 13}, {70, 52},
        {83, 8}, {98, 18}, {108, 9}, {121, 21}, {132, 48}, {138, 12},
        {158, 10}, {170, 35}, {178, 17}, {184, 48}
    };

    rect(renderer, 0, 0, WIDTH, HEIGHT, 0x11162a);
    rect(renderer, 0, 33, WIDTH, 30, 0x19213b);
    rect(renderer, 0, 63, WIDTH, 21, 0x253050);
    color(renderer, 0x6883a3);
    SDL_RenderDrawPoints(renderer, stars, (int)(sizeof(stars) / sizeof(stars[0])));

    rect(renderer, 148, 20, 14, 10, 0xe8c994);
    rect(renderer, 150, 18, 10, 14, 0xe8c994);
    rect(renderer, 153, 24, 3, 2, 0xc5a775);
    rect(renderer, 149, 27, 2, 2, 0xc5a775);

    ridge(renderer, far_ridge, 0x344661);
    ridge(renderer, near_ridge, 0x202d47);
    rect(renderer, 0, 96, WIDTH, 12, 0x131d32);
    rect(renderer, CENTER - 21, 98, 43, 2, 0x0b1120);
}

static void draw_antenna(SDL_Renderer *renderer, bool playing)
{
    const Uint32 shadow = 0x10182a;
    const Uint32 frame = 0x8ea6b3;
    const Uint32 highlight = 0xdbe1ce;
    for (int y = EMITTER_Y + 4; y <= 96; y++) {
        int spread = 2 + (y - EMITTER_Y - 4) / 6;
        rect(renderer, CENTER - spread, y, 3, 1, shadow);
        rect(renderer, CENTER + spread - 1, y, 3, 1, shadow);
        rect(renderer, CENTER - spread, y, 1, 1, highlight);
        rect(renderer, CENTER + spread, y, 1, 1, frame);
    }
    for (int y = 50; y < 94; y += 10) {
        int top = 2 + (y - EMITTER_Y - 4) / 6;
        int bottom = top + 1;
        color(renderer, frame);
        SDL_RenderDrawLine(renderer, CENTER - top, y, CENTER + bottom, y + 8);
        SDL_RenderDrawLine(renderer, CENTER + top, y, CENTER - bottom, y + 8);
        SDL_RenderDrawLine(renderer, CENTER - bottom, y + 8, CENTER + bottom, y + 8);
    }
    rect(renderer, CENTER - 12, 94, 25, 3, frame);
    rect(renderer, CENTER - 15, 97, 31, 2, 0x526d83);
    rect(renderer, CENTER - 4, EMITTER_Y - 2, 9, 5, shadow);
    rect(renderer, CENTER - 2, EMITTER_Y - 4, 5, 9, shadow);
    rect(renderer, CENTER - 3, EMITTER_Y - 1, 7, 3, playing ? 0xffc06f : 0xa58265);
    rect(renderer, CENTER - 1, EMITTER_Y - 3, 3, 5, playing ? 0xfff1be : 0xccaa7a);
}

static void draw_wave(SDL_Renderer *renderer, unsigned phase)
{
    int radius = 9 + (int)(phase * 48 / 3000);
    int height = 4 + radius / 3;
    Uint32 rgb = phase < 1000 ? 0xffc278 : phase < 2000 ? 0xe18e63 : 0x916284;
    for (int dy = -height; dy <= height; dy++) {
        int distance = radius - dy * dy / (height + 2) / 2;
        rect(renderer, CENTER - distance - 1, EMITTER_Y + dy, 2, 1, rgb);
        rect(renderer, CENTER + distance, EMITTER_Y + dy, 2, 1, rgb);
    }
}

static void render_scene(SDL_Renderer *renderer, bool playing, unsigned phase)
{
    draw_landscape(renderer);
    if (playing) {
        draw_wave(renderer, (phase + 1500) % 3000);
        draw_wave(renderer, phase);
    }
    draw_antenna(renderer, playing);
    SDL_RenderPresent(renderer);
}

static bool encode_gif(Visualizer *visualizer)
{
    const AVCodec *encoder = avcodec_find_encoder(AV_CODEC_ID_GIF);
    AVCodecContext *codec = encoder ? avcodec_alloc_context3(encoder) : NULL;
    AVFormatContext *format = NULL;
    AVFrame *frame = av_frame_alloc();
    AVPacket *packet = av_packet_alloc();
    uint8_t *gif = NULL;
    bool ok = false;

    if (!codec || !frame || !packet ||
        avformat_alloc_output_context2(&format, NULL, "gif", NULL) < 0)
        goto done;
    codec->width = WIDTH;
    codec->height = HEIGHT;
    codec->pix_fmt = AV_PIX_FMT_PAL8;
    codec->time_base = (AVRational){1, 100};
    codec->framerate = (AVRational){8, 1};
    if (avcodec_open2(codec, encoder, NULL) < 0)
        goto done;
    AVStream *stream = avformat_new_stream(format, NULL);
    if (!stream || avcodec_parameters_from_context(stream->codecpar, codec) < 0)
        goto done;
    stream->time_base = codec->time_base;
    if (avio_open_dyn_buf(&format->pb) < 0)
        goto done;
    if (avformat_write_header(format, NULL) < 0)
        goto done;

    frame->width = WIDTH;
    frame->height = HEIGHT;
    frame->format = codec->pix_fmt;
    if (av_frame_get_buffer(frame, 0) < 0)
        goto done;

    // Include all wave colors in the GIF's first palette.
    uint32_t palette[256] = {0xffffc278, 0xffe18e63, 0xff916284};
    size_t colors = 3;
    for (int i = 0; i < TMUX_DIRECT_FRAMES; i++) {
        render_scene(visualizer->renderer, true, (unsigned)i * 3000 / TMUX_DIRECT_FRAMES);
        if (av_frame_make_writable(frame) < 0 || SDL_LockSurface(visualizer->surface) != 0)
            goto done;
        for (int y = 0; y < HEIGHT; y++) {
            const uint8_t *pixel = (const uint8_t *)visualizer->surface->pixels +
                y * visualizer->surface->pitch;
            uint8_t *index = frame->data[0] + y * frame->linesize[0];
            for (int x = 0; x < WIDTH; x++, pixel += 3) {
                uint32_t rgb = 0xff000000U | (uint32_t)pixel[0] << 16 |
                    (uint32_t)pixel[1] << 8 | pixel[2];
                size_t color = 0;
                while (color < colors && palette[color] != rgb)
                    color++;
                if (color == colors && colors < 256)
                    palette[colors++] = rgb;
                index[x] = color < 256 ? (uint8_t)color : 0;
            }
        }
        SDL_UnlockSurface(visualizer->surface);
        memcpy(frame->data[1], palette, sizeof(palette));
        frame->pts = i * 300 / TMUX_DIRECT_FRAMES;
        if (avcodec_send_frame(codec, frame) < 0 || avcodec_receive_packet(codec, packet) < 0)
            goto done;
        packet->duration = (i + 1) * 300 / TMUX_DIRECT_FRAMES - frame->pts;
        av_packet_rescale_ts(packet, codec->time_base, stream->time_base);
        packet->stream_index = stream->index;
        int error = av_write_frame(format, packet);
        av_packet_unref(packet);
        if (error < 0)
            goto done;
    }
    if (av_write_trailer(format) < 0)
        goto done;
    int size = avio_close_dyn_buf(format->pb, &gif);
    format->pb = NULL;
    if (size <= 0)
        goto done;
    visualizer->encoded_gif = malloc(AV_BASE64_SIZE(size));
    if (visualizer->encoded_gif &&
        av_base64_encode(visualizer->encoded_gif, AV_BASE64_SIZE(size), gif, size)) {
        visualizer->gif_size = size;
        ok = true;
    }

done:
    if (format && format->pb)
        avio_close_dyn_buf(format->pb, &gif);
    av_free(gif);
    avformat_free_context(format);
    av_packet_free(&packet);
    av_frame_free(&frame);
    avcodec_free_context(&codec);
    return ok;
}

static bool supports_graphics(void)
{
    const char *term = getenv("TERM");
    const char *program = getenv("TERM_PROGRAM");
    if (term && (strncmp(term, "screen", 6) == 0 || strncmp(term, "tmux", 4) == 0))
        return false;
    if (program && strcmp(program, "iTerm.app") == 0) {
        const char *version = getenv("TERM_PROGRAM_VERSION");
        int major, minor;
        return version && sscanf(version, "%d.%d", &major, &minor) == 2 &&
            (major > 3 || (major == 3 && minor >= 6));
    }
    return (term && (strcmp(term, "xterm-kitty") == 0 || strcmp(term, "xterm-ghostty") == 0)) ||
        (program && strcmp(program, "ghostty") == 0) || getenv("KITTY_WINDOW_ID");
}

static bool probe_graphics(void)
{
    struct termios saved;
    if (tcgetattr(STDIN_FILENO, &saved) != 0)
        return false;
    struct termios input = saved;
    input.c_lflag &= ~(ICANON | ECHO | ISIG);
    input.c_cc[VMIN] = 0;
    input.c_cc[VTIME] = 0;
    if (tcsetattr(STDIN_FILENO, TCSANOW, &input) != 0)
        return false;

    // Query a one-pixel image without displaying it. DA marks the end of the
    // response even on terminals that ignore the graphics query.
    bool supported = false;
    char reply[512] = {0};
    size_t used = 0;
    fputs("\033_Ga=q,i=31,t=d,f=24,s=1,v=1;AAAA\033\\\033[c", stdout);
    fflush(stdout);
    const int64_t deadline = av_gettime_relative() + 750000;
    while (used < sizeof(reply) - 1) {
        int64_t remaining = deadline - av_gettime_relative();
        if (remaining <= 0)
            break;
        struct pollfd tty = {.fd = STDIN_FILENO, .events = POLLIN};
        int ready = poll(&tty, 1, (int)((remaining + 999) / 1000));
        if (ready < 0 && errno == EINTR)
            continue;
        if (ready <= 0 || !(tty.revents & POLLIN))
            break;
        ssize_t count = read(STDIN_FILENO, reply + used, sizeof(reply) - used - 1);
        if (count <= 0)
            break;
        used += (size_t)count;
        reply[used] = '\0';
        supported = strstr(reply, "\033_Gi=31;OK\033\\") != NULL;
        const char *attributes = strstr(reply, "\033[?");
        if (attributes && strchr(attributes + 3, 'c'))
            break;
    }

    while (tcsetattr(STDIN_FILENO, TCSANOW, &saved) != 0 && errno == EINTR)
        ;
    return supported;
}

static bool tmux_passthrough_enabled(void)
{
    FILE *query = popen("tmux show-options -pAv -t \"$TMUX_PANE\" allow-passthrough 2>/dev/null",
                        "r");
    if (!query)
        return false;
    char value[16];
    bool enabled = fgets(value, sizeof(value), query) &&
        (strcmp(value, "on\n") == 0 || strcmp(value, "all\n") == 0);
    return pclose(query) == 0 && enabled;
}

static void begin_graphics(bool escape, bool wrap)
{
    if (wrap)
        fputs("\033Ptmux;", stdout);
    if (escape)
        fputs("\033", stdout);
    fputs("\033_G", stdout);
}

static void end_graphics(bool escape, bool wrap)
{
    if (escape)
        fputs("\033", stdout);
    fputs("\033\\", stdout);
    if (wrap)
        fputs("\033\\", stdout);
}

static void place_tmux_image(unsigned image, int row, int col, int width, int rows)
{
    // This runs inside the same passthrough as the image upload.
    printf("\033\0337\033\033[?25l\033\033[%d;%dH"
           "\033\033_Ga=p,q=2,i=%u,p=1,c=%d,r=%d,C=1;\033\033\\"
           "\033\0338",
           row + 1, col + 1, image, width, rows);
}

static void hide_image(Visualizer *visualizer)
{
    if (visualizer->visible) {
        if (visualizer->gif_visible) {
            if (visualizer->pane_visible) {
                int col = visualizer->pane_col + (visualizer->cols - visualizer->image_width) / 2;
                fputs("\033Ptmux;\033\0337", stdout);
                for (int row = 0; row < visualizer->rows; row++)
                    printf("\033\033[%d;%dH%*s", visualizer->pane_row + row + 1,
                           col + 1, visualizer->image_width, "");
                fputs("\033\0338\033\\", stdout);
            }
            visualizer->gif_visible = false;
        } else {
            begin_graphics(visualizer->tmux, visualizer->tmux);
            printf("a=d,d=I,i=%u,q=2;", visualizer->image);
            end_graphics(visualizer->tmux, visualizer->tmux);
        }
        if (visualizer->tmux_direct)
            fputs("\033[?25l", stdout);
        fflush(stdout);
        visualizer->visible = false;
    }
}

Visualizer *visualizer_open(bool force_iterm)
{
    bool tmux = getenv("TMUX") && getenv("TMUX_PANE");
    if (tmux && ((!force_iterm && wcwidth(L'\U0010eeee') != 1) ||
                 !tmux_passthrough_enabled())) {
        fputs("visualizer: tmux needs a UTF-8 locale and allow-passthrough on; "
              "using the terminal logo\n", stderr);
        return NULL;
    }
    if (!tmux && !force_iterm && !supports_graphics() &&
        !(getenv("SSH_TTY") && probe_graphics())) {
        fputs("visualizer: terminal graphics unavailable; using the terminal logo\n", stderr);
        return NULL;
    }

    Visualizer *visualizer = calloc(1, sizeof(*visualizer));
    if (!visualizer)
        return NULL;
    visualizer->tmux = tmux;
    visualizer->tmux_direct = tmux && force_iterm;
    // Use an indexed foreground and a third placeholder mark through tmux.
    // iTerm2 often advertises xterm-256color over SSH, even with RGB support.
    unsigned seed = av_get_random_seed();
    unsigned palette_colors = PALETTE_SIZE - PALETTE_START;
    visualizer->image = tmux && !force_iterm ?
        ((seed / palette_colors % 32) << 24) | (PALETTE_START + seed % palette_colors) :
        0x010000U | (seed & 0xfeffffU);
    visualizer->surface = SDL_CreateRGBSurfaceWithFormat(0, WIDTH, HEIGHT, 24,
                                                        SDL_PIXELFORMAT_RGB24);
    if (visualizer->surface)
        visualizer->renderer = SDL_CreateSoftwareRenderer(visualizer->surface);
    if (!visualizer->renderer) {
        fprintf(stderr, "visualizer: %s\n", SDL_GetError());
        visualizer_close(visualizer);
        return NULL;
    }

    size_t bound = compressBound(WIDTH * HEIGHT * 3);
    visualizer->compressed = malloc(bound);
    visualizer->encoded = malloc(AV_BASE64_SIZE(bound));
    if (!visualizer->compressed || !visualizer->encoded) {
        fputs("visualizer: out of memory\n", stderr);
        visualizer_close(visualizer);
        return NULL;
    }
    if (visualizer->tmux_direct && !encode_gif(visualizer))
        fputs("visualizer: GIF encoding unavailable; using a still image in iTerm2\n", stderr);
    return visualizer;
}

bool visualizer_ready(Visualizer *visualizer)
{
    if (!visualizer || !visualizer->tmux_direct)
        return visualizer != NULL;

    int64_t now = av_gettime_relative();
    if (visualizer->geometry_checked && now - visualizer->geometry_checked < 250000)
        return visualizer->pane_visible;
    visualizer->geometry_checked = now;
    FILE *query = popen(
        "tmux display-message -p -t \"$TMUX_PANE\" "
        "'#{pane_left} #{pane_top} #{window_width} #{window_height} "
        "#{client_width} #{client_height} #{status-position} "
        "#{pane_active} #{window_active} #{window_active_clients} "
        "#{pane_in_mode} #{client_control_mode}' 2>/dev/null", "r");
    if (!query) {
        visualizer->pane_visible = false;
        return false;
    }
    int col, row, window_width, window_height, client_width, client_height;
    int pane_active, window_active, viewers, pane_in_mode, control_mode;
    char status_position[8];
    char reply[128];
    int fields = fgets(reply, sizeof(reply), query) ?
        sscanf(reply, "%d %d %d %d %d %d %7s %d %d %d %d %d",
               &col, &row, &window_width, &window_height, &client_width, &client_height,
               status_position, &pane_active, &window_active, &viewers, &pane_in_mode,
               &control_mode) : 0;
    visualizer->pane_visible = pclose(query) == 0 && fields == 12 && pane_active &&
        window_active && viewers == 1 && !pane_in_mode && !control_mode &&
        window_width == client_width && client_height >= window_height &&
        client_height - window_height <= 5;
    if (visualizer->pane_visible) {
        if (strcmp(status_position, "top") == 0)
            row += client_height - window_height;
        if (row != visualizer->pane_row || col != visualizer->pane_col)
            hide_image(visualizer);
        visualizer->pane_row = row;
        visualizer->pane_col = col;
    }
    return visualizer->pane_visible;
}

// The Kitty protocol maps these combining marks to row and column indices.
static const unsigned short cell_offsets[] = {
    0x0305, 0x030d, 0x030e, 0x0310, 0x0312, 0x033d, 0x033e, 0x033f,
    0x0346, 0x034a, 0x034b, 0x034c, 0x0350, 0x0351, 0x0352, 0x0357,
    0x035b, 0x0363, 0x0364, 0x0365, 0x0366, 0x0367, 0x0368, 0x0369,
    0x036a, 0x036b, 0x036c, 0x036d, 0x036e, 0x036f, 0x0483, 0x0484
};

static void send_placeholders(unsigned image, int rows, int col, int width)
{
    for (int row = 0; row < rows; row++) {
        printf("\033[%d;%dH\033[38;5;%um", row + 1, col + 1, image & 255);
        for (int x = 0; x < width; x++)
            printf("%lc%lc%lc%lc", (wint_t)L'\U0010eeee',
                   (wint_t)cell_offsets[row], (wint_t)cell_offsets[x],
                   (wint_t)cell_offsets[image >> 24]);
        fputs("\033[39m", stdout);
    }
}

static bool send_image(Visualizer *visualizer, int rows, int cols, int width,
                       bool place, int cursor_row, int cursor_col)
{
    SDL_Surface *surface = visualizer->surface;
    uLongf size = compressBound(WIDTH * HEIGHT * 3);
    if (SDL_LockSurface(surface) != 0)
        return false;
    int error = compress2(visualizer->compressed, &size, surface->pixels,
                          WIDTH * HEIGHT * 3, Z_BEST_SPEED);
    SDL_UnlockSurface(surface);
    if (error != Z_OK)
        return false;
    if (!av_base64_encode(visualizer->encoded, AV_BASE64_SIZE(size),
                          visualizer->compressed, (int)size))
        return false;

    int col = (cols - width) / 2;
    bool placeholders = visualizer->tmux && !visualizer->tmux_direct;
    if (!visualizer->tmux)
        printf("\033[1;%dH", col + 1);
    else if (visualizer->tmux_direct)
        fputs("\033Ptmux;", stdout);
    const char *data = visualizer->encoded;
    size_t length = strlen(data);
    const size_t chunk_size = 4096;
    for (size_t offset = 0; offset < length; offset += chunk_size) {
        size_t remaining = length - offset;
        int more = remaining > chunk_size;
        begin_graphics(visualizer->tmux, placeholders);
        if (offset == 0) {
            printf("a=%c,q=2,f=24,o=z,s=%d,v=%d,i=%u",
                   visualizer->tmux ? 't' : 'T', WIDTH, HEIGHT, visualizer->image);
            if (!visualizer->tmux)
                printf(",p=1,c=%d,r=%d,C=1", width, rows);
            printf(",m=%d;", more);
        } else {
            printf("m=%d;", more);
        }
        fwrite(data + offset, 1, more ? chunk_size : remaining, stdout);
        end_graphics(visualizer->tmux, placeholders);
    }
    // Let tmux position the image cells so split panes can move or be clipped.
    if (placeholders) {
        begin_graphics(true, true);
        printf("a=p,q=2,i=%u,p=1,U=1,c=%d,r=%d;", visualizer->image, width, rows);
        end_graphics(true, true);
        if (place)
            send_placeholders(visualizer->image, rows, col, width);
    }
    if (visualizer->tmux_direct) {
        place_tmux_image(visualizer->image, visualizer->pane_row,
                         visualizer->pane_col + col, width, rows);
        // tmux resets the real terminal after passthrough. Set cursor
        // visibility on the pane itself after ending the passthrough.
        fputs("\033\\\033[?25l", stdout);
    } else if (!visualizer->tmux || place)
        printf("\033[%d;%dH", cursor_row + 1, cursor_col + 1);
    fflush(stdout);
    return true;
}

static void send_gif(Visualizer *visualizer, int rows, int cols, int width)
{
    int col = visualizer->pane_col + (cols - width) / 2;
    // iTerm2 animates the GIF itself, so tmux only forwards this once.
    printf("\033Ptmux;\033\0337\033\033[?25l\033\033[%d;%dH"
           "\033\033]1337;File=inline=1;size=%d;width=%d;height=%d:%s\007"
           "\033\0338\033\\\033[?25l",
           visualizer->pane_row + 1, col + 1, visualizer->gif_size,
           width, rows, visualizer->encoded_gif);
    fflush(stdout);
    visualizer->gif_visible = true;
}

void visualizer_update(Visualizer *visualizer, bool playing, int rows, int cols,
                       int cursor_row, int cursor_col)
{
    if (!visualizer)
        return;
    if (rows <= 0 || cols <= 0) {
        visualizer->playing = false;
        hide_image(visualizer);
        return;
    }

    int64_t now = av_gettime_relative();
    if (playing && !visualizer->playing)
        visualizer->playing_since = now;
    visualizer->playing = playing;
    bool use_gif = visualizer->tmux_direct && playing && visualizer->gif_size > 0;
    int frame = !playing ? -1 : visualizer->tmux_direct ? 0 :
        (int)(((now - visualizer->playing_since) % CYCLE_US) * CYCLE_FRAMES / CYCLE_US);
    bool place = !visualizer->visible || rows != visualizer->rows || cols != visualizer->cols;
    // An idle pane may have been redrawn by a newly attached terminal.
    bool refresh_idle = visualizer->tmux && !visualizer->tmux_direct && !playing &&
        now - visualizer->last_sent >= 1000000;
    if (!place && frame == visualizer->frame && !refresh_idle)
        return;

    struct winsize window;
    int width = rows * 2 * WIDTH / HEIGHT;
    if (ioctl(STDOUT_FILENO, TIOCGWINSZ, &window) == 0 && window.ws_row && window.ws_col &&
        window.ws_xpixel && window.ws_ypixel) {
        double cell_aspect = ((double)window.ws_ypixel / window.ws_row) /
                             ((double)window.ws_xpixel / window.ws_col);
        width = (int)(rows * cell_aspect * WIDTH / HEIGHT + 0.5);
    }
    if (width < 1)
        width = 1;
    if (width > cols)
        width = cols;
    int max_width = (int)(sizeof(cell_offsets) / sizeof(cell_offsets[0]));
    if (visualizer->tmux && width > max_width)
        width = max_width;

    if (visualizer->tmux_direct && visualizer->visible &&
        (place || visualizer->gif_visible != use_gif))
        hide_image(visualizer);
    if (use_gif) {
        send_gif(visualizer, rows, cols, width);
    } else {
        render_scene(visualizer->renderer, playing, frame < 0 ? 0 :
                     (unsigned)frame * 3000 / CYCLE_FRAMES);
        if (!send_image(visualizer, rows, cols, width, place, cursor_row, cursor_col))
            return;
    }
    visualizer->visible = true;
    visualizer->frame = frame;
    visualizer->rows = rows;
    visualizer->cols = cols;
    visualizer->image_width = width;
    visualizer->last_sent = now;
}

void visualizer_close(Visualizer *visualizer)
{
    if (!visualizer)
        return;
    hide_image(visualizer);
    if (visualizer->renderer)
        SDL_DestroyRenderer(visualizer->renderer);
    if (visualizer->surface)
        SDL_FreeSurface(visualizer->surface);
    free(visualizer->compressed);
    free(visualizer->encoded);
    free(visualizer->encoded_gif);
    free(visualizer);
}
