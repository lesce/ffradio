#ifndef FFRADIO_RADIO_H
#define FFRADIO_RADIO_H

#include <stdbool.h>
#include <stddef.h>

#define TRACK_LIMIT 20
#define TITLE_SIZE 1024

typedef enum { IDLE, CONNECTING, BUFFERING, PLAYING, RECONNECTING, STOPPED, FAILED } PlayState;
typedef enum { SINK_AUTO, SINK_SDL, SINK_PORTAUDIO } Sink;

typedef struct {
    const char *name;
    const char *url;
} Station;

typedef struct {
    PlayState state;
    char message[128];
    char error[256];
    char codec[32];
    char backend[32];
    int sample_rate;
    int bitrate;
    char icy_name[256];
    char icy_genre[256];
    char title[TITLE_SIZE];
    char history[TRACK_LIMIT][TITLE_SIZE];
    size_t history_count;
    int volume;
    bool muted;
    double elapsed;
    double buffered;
    unsigned underruns;
    char recording[1024];
} Status;

typedef struct Player Player;

Player *player_create(const char *record_dir, Sink preference);
void player_destroy(Player *player);
void player_play(Player *player, const Station *station);
void player_stop(Player *player);
void player_status(Player *player, Status *status);
void player_adjust_volume(Player *player, int delta);
void player_toggle_mute(Player *player);
void player_toggle_record(Player *player);
typedef enum { VISUALIZER_OFF, VISUALIZER_AUTO, VISUALIZER_ITERM } VisualizerMode;
int run_tui(Player *player, const Station *stations, size_t count, VisualizerMode visualizer_mode);

#endif
